"""Atomic product integration on root-conftest SQLite; no live model traffic."""
import asyncio
from copy import deepcopy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from agent.conversation_system import compress, context_policy
from agent.conversation_system.data import conversation as conversations
from agent.conversation_system.data import context_policy as persistence
from agent.llm_system import request_capture
from flops_agent.engine import stable_compaction as stable
from flops_agent.engine.compaction import CompactionPolicy, ProjectionConfig
from flops_agent.seams.compaction_store import CompactionRecord, ContextGenerationStore
from infra.sqlite import get_conn

USER = "context-policy-test-owner"


def stored(cid, msgs):
    """Commit synthetic history to the isolated SQLite store, as production does before
    compaction: every message gets its storage identity (``_msg_id``) and a row."""
    from agent.conversation_system.data import message as message_rows
    out = []
    for index, message in enumerate(msgs):
        item = {**deepcopy(message), "_msg_id": message.get("_msg_id") or f"{cid}-m{index}", "_msg_index": index}
        message_rows.save_message({**item, "conversation_id": cid, "user_id": USER, "created_at": 1.0 + index})
        out.append(item)
    return out


def messages(count=30, chars=1000):
    result = [{"role": "user", "content": "Synthetic instruction: retain this condition."}]
    for i in range(count):
        result += [
            {"role": "assistant", "content": "", "tool_calls": [{"id": f"call-{i}", "type": "function",
                "function": {"name": "synthetic_tool", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": f"call-{i}", "content": f"result-{i} " + "x" * chars},
        ]
    return result


@pytest.fixture
def owned(request, monkeypatch):
    monkeypatch.setattr(context_policy, "ENABLED", True)
    cid = "test-policy-" + request.node.name
    conversations.save_conversation({"id": cid, "user_id": USER})
    conv = {"messages": stored(cid, messages(0)), "context_summaries": [], "active_context_summary_id": None}
    context_policy.ensure(USER, cid, conv, None)
    return cid, conv


def test_store_implements_framework_atomic_seam():
    assert isinstance(persistence, ContextGenerationStore)


def test_owned_adoption_and_restore_survive_stale_conversation_save(owned):
    cid, conv = owned
    old_state = deepcopy(conv[stable.STATE_KEY])
    conv["messages"] = stored(cid, messages())
    record = CompactionRecord("summary-generation", 11, "synthetic summary")
    state = stable.next_generation(ProjectionConfig(), CompactionPolicy(), conv["messages"], old_state, record,
        format_metadata=lambda _: "", target_tokens=100_000, fixed_overhead_tokens=0)
    assert persistence.compare_and_swap(USER, cid, old_state["projection_id"], state, record)
    stale = {"id": cid, "user_id": USER, "meta": {stable.STATE_KEY: old_state}, "active_context_summary_id": None}
    conversations.save_conversation(stale)
    saved, active = persistence.load(USER, cid)
    assert saved == state and active.id == record.id
    assert stale["meta"][stable.STATE_KEY] == state
    assert stale["active_context_summary_id"] == record.id
    recovered = {"messages": deepcopy(conv["messages"])}
    context_policy.ensure(USER, cid, recovered, None)
    first = context_policy.project(recovered, fixed_overhead_tokens=0, format_metadata=lambda _: "")
    context_policy.ensure(USER, cid, recovered, None)
    assert context_policy.project(recovered, fixed_overhead_tokens=0, format_metadata=lambda _: "").messages == first.messages
    with pytest.raises(ValueError, match="not_owned_or_missing"):
        persistence.load("another-synthetic-owner", cid)


def test_failed_transaction_cannot_leave_half_generation_or_rewrite_messages(owned):
    cid, conv = owned
    original, _ = persistence.load(USER, cid)
    record = CompactionRecord("rollback-summary", 3, "synthetic summary")
    candidate = {**original, "projection_id": "rollback-id", "generation": 1,
                 "active_summary_id": record.id, "tail_start": 3}
    db = get_conn()
    count_before = db.execute("SELECT count(*) FROM messages").fetchone()[0]
    db.execute("""CREATE TEMP TRIGGER context_policy_abort BEFORE UPDATE OF meta_json ON conversations
                  BEGIN SELECT RAISE(ABORT, 'synthetic transaction failure'); END""")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            persistence.compare_and_swap(USER, cid, original["projection_id"], candidate, record)
    finally:
        db.execute("DROP TRIGGER context_policy_abort")
    assert persistence.load(USER, cid) == (original, None)
    assert not db.execute("SELECT 1 FROM compactions WHERE conversation_id=? AND id=?", (cid, record.id)).fetchone()
    assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == count_before
    assert [{k: v for k, v in m.items() if not k.startswith("_")} for m in conv["messages"]] == messages(0)


def test_concurrent_stale_generation_cannot_activate_or_insert_summary(owned):
    cid, conv = owned
    original = conv[stable.STATE_KEY]
    changed = {**original, "projection_id": "winner"}
    assert persistence.compare_and_swap(USER, cid, original["projection_id"], changed)
    record = CompactionRecord("loser-summary", 3, "synthetic summary")
    assert not persistence.compare_and_swap(USER, cid, original["projection_id"],
        {**original, "projection_id": "loser", "active_summary_id": record.id, "tail_start": 3}, record)
    assert persistence.load(USER, cid)[0]["projection_id"] == "winner"
    assert not get_conn().execute("SELECT 1 FROM compactions WHERE conversation_id=? AND id=?", (cid, record.id)).fetchone()


def test_legacy_summary_char_cap_no_longer_refuses_before_model_call(owned, monkeypatch):
    cid, conv = owned
    conv["messages"] = stored(cid, messages(40, 2000))
    policy = CompactionPolicy(enabled=True, verbatim_max_tokens_abs=3000, verbatim_min_tail_tokens_abs=0,
                              reserved_tail_messages=4, max_transcript_chars=200, quality_gate_enabled=False)
    monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), policy))
    monkeypatch.setattr(compress, "model_max_input_tokens_for", lambda _: 0)
    seen: list[str] = []

    def fake_summary(prompt: str, _model: str) -> str:
        seen.append(prompt)
        return "Faithful complete summary with retained constraints. " * 12

    monkeypatch.setattr(compress, "call_context_summary", fake_summary)
    monkeypatch.setattr(compress, "check_context_summary", lambda *_: None)
    monkeypatch.setattr(compress, "load_merged_conversation", lambda *_: deepcopy(conv))
    result = context_policy.compact(conv, user_id=USER, conversation_id=cid,
        redis_key=f"conversation:{USER}:{cid}", main_model_id="synthetic-model", request_id="synthetic",
        fixed_overhead_tokens=0)
    assert result == "ok:generation=1"
    assert len(seen) == 1 and len(seen[0]) > policy.max_transcript_chars
    state, active = persistence.load(USER, cid)
    assert state is not None and state["generation"] == 1 and active is not None


def test_synthetic_compaction_commits_budgeted_summary_tail_and_projection_together(owned, monkeypatch):
    cid, conv = owned
    conv["messages"] = stored(cid, messages(80, 800))
    original_messages = deepcopy(conv["messages"])
    policy = CompactionPolicy(enabled=True, verbatim_max_tokens_abs=5000, verbatim_min_tail_tokens_abs=2000,
                              reserved_tail_messages=8, max_transcript_chars=500_000, quality_gate_enabled=False)
    monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), policy))
    monkeypatch.setattr(compress, "model_max_input_tokens_for", lambda _: 0)
    seen = []
    def fake_summary(prompt, _model):
        seen.append(prompt)
        return "Faithful synthetic summary with retained constraints. " * 20
    monkeypatch.setattr(compress, "call_context_summary", fake_summary)
    monkeypatch.setattr(compress, "check_context_summary", lambda *_: None)
    monkeypatch.setattr(compress, "load_merged_conversation", lambda *_: deepcopy(conv))
    monkeypatch.setattr(request_capture, "owner_control", lambda *_: None)
    result = context_policy.compact(conv, user_id=USER, conversation_id=cid,
        redis_key=f"conversation:{USER}:{cid}", main_model_id="synthetic-model", request_id="synthetic",
        fixed_overhead_tokens=100)
    assert result == "ok:generation=1"
    state, active = persistence.load(USER, cid)
    assert active.id == state["active_summary_id"]
    assert active.covers_exclusive_end == state["tail_start"]
    assert state["committed_tokens"] <= state["target_tokens"]
    assert len(seen) == 1 and "previous_summary" in seen[0]
    assert conv["messages"] == original_messages


def dialogue(count, chars):
    """Plain user/assistant turns (assistant bodies are not soft-trimmed by the projection)."""
    result = []
    for i in range(count):
        result += [{"role": "user", "content": f"question {i}"},
                   {"role": "assistant", "content": f"answer {i} " + "y" * chars}]
    return result


def _windowed_compaction(owned, monkeypatch, *, chars, summary, safe_tokens):
    """100K window, 10 recent messages; target = 33K, trigger = 66K."""
    cid, conv = owned
    conv["messages"] = stored(cid, messages(0) + dialogue(30, chars))
    original_messages = deepcopy(conv["messages"])
    policy = CompactionPolicy(enabled=True, reserved_tail_messages=10, max_output_tokens=2_000,
                              quality_gate_enabled=False)
    monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), policy))
    monkeypatch.setattr(compress, "model_max_input_tokens_for", lambda _: 100_000)
    monkeypatch.setattr(compress, "context_wire_safe_tokens", lambda _: safe_tokens)
    calls: list[str] = []

    def fake_summary(prompt: str, _model: str) -> str:
        calls.append(prompt)
        return summary

    monkeypatch.setattr(compress, "call_context_summary", fake_summary)
    monkeypatch.setattr(compress, "check_context_summary", lambda *_: None)
    monkeypatch.setattr(compress, "load_merged_conversation", lambda *_: deepcopy(conv))
    monkeypatch.setattr(request_capture, "owner_control", lambda *_: None)
    before = persistence.load(USER, cid)
    result = context_policy.compact(conv, user_id=USER, conversation_id=cid,
        redis_key=f"conversation:{USER}:{cid}", main_model_id="synthetic-model", request_id="synthetic",
        fixed_overhead_tokens=1_000)
    assert conv["messages"] == original_messages
    return result, before, persistence.load(USER, cid), calls


def test_recent_tail_over_target_still_compacts_and_commits_within_send_safety(owned, monkeypatch):
    # The 10 recent messages alone exceed the 33% target: the recent boundary is chosen
    # and the generation is committed above target because it is under the safety line.
    result, _before, (state, active), calls = _windowed_compaction(
        owned, monkeypatch, chars=40_000, summary="Faithful synthetic summary. " * 40, safe_tokens=85_000)
    assert result == "ok:generation=1" and len(calls) == 1
    assert state is not None and active is not None
    assert state["tail_start"] == active.covers_exclusive_end == 61 - 10
    assert state["target_tokens"] == 33_000 < state["committed_tokens"] <= 85_000
    assert state["target_missed"] is True


def test_recent_tail_over_send_safety_is_refused_before_model_call(owned, monkeypatch):
    result, before, after, calls = _windowed_compaction(
        owned, monkeypatch, chars=40_000, summary="Faithful synthetic summary. " * 40, safe_tokens=40_000)
    assert result == "skip:recent_tail_exceeds_send_safety" and not calls
    assert after[0] == before[0] and after[1] == before[1]


def test_summary_pushing_request_over_send_safety_is_not_committed(owned, monkeypatch):
    # Tail fits the safety line on its own, but tail + the real summary does not.
    result, before, after, calls = _windowed_compaction(
        owned, monkeypatch, chars=40_000, summary="Long faithful summary sentence. " * 2_000, safe_tokens=70_000)
    assert len(calls) == 1
    assert result == "skip:post_compaction_send_safety_exceeded"
    assert after[0] == before[0] and after[1] == before[1]


def test_below_target_keeps_as_much_raw_history_as_fits(owned, monkeypatch):
    result, _before, (state, _active), _calls = _windowed_compaction(
        owned, monkeypatch, chars=8_000, summary="Faithful synthetic summary. " * 40, safe_tokens=85_000)
    assert result == "ok:generation=1"
    assert state is not None
    assert state["tail_start"] < 61 - 10                   # kept more than 10 raw messages
    assert state["committed_tokens"] <= state["target_tokens"] == 33_000
    assert "target_missed" not in state


def test_actual_projection_trace_stays_with_body_across_retry(monkeypatch, tmp_path):
    class Store:
        path = tmp_path
    monkeypatch.setattr(request_capture, "CaptureStore", Store)
    monkeypatch.setattr(request_capture, "owner_control", lambda *_: {"enabled": True})
    runner = SimpleNamespace(session=SimpleNamespace(meta={}), user_id=USER, conversation_id="test-trace",
        model_for_user="synthetic-model", chat_run_id="synthetic-run", request_id="synthetic-request",
        step=0, _attempt_serial=1, _context_policy_trace={"strategy_version": stable.STRATEGY_VERSION, "generation": 2})
    @request_capture.capture_build_request
    async def build(_runner):
        return {"messages": [{"role": "user", "content": "synthetic"}]}
    request = asyncio.run(build(runner))
    runner._context_policy_trace = {"strategy_version": stable.STRATEGY_VERSION, "generation": 3}
    runner._attempt_serial = 2
    recorded = request[request_capture.CAPTURE_KWARG]()
    assert recorded.runner_attempt == 2
    assert recorded.projection["context_policy_v1"]["generation"] == 2
    assert "context_policy" not in json.dumps(request["messages"])


def test_legacy_trace_is_explicit_without_backfilling_records():
    runner = SimpleNamespace(session=SimpleNamespace(meta={}), user_id=USER, conversation_id="test-legacy",
        model_for_user="synthetic-model", chat_run_id="synthetic-run", request_id="synthetic-request", step=0)
    assert request_capture._runner_context(runner).projection["context_policy_v1"]["strategy_version"] == "unknown/legacy"


# Reuse the existing isolated runner/client fixture, without starting its fake stream.
from test_context_usage import path  # noqa: E402,F401


def test_actual_request_wire_keeps_first_tool_text_across_steps_and_restore(path, monkeypatch):
    monkeypatch.setattr(context_policy, "ENABLED", True)
    monkeypatch.setattr(request_capture, "owner_control", lambda *_: None)
    async def go():
        p = path
        r = p.runner()
        r.session.meta["messages"] = r.chat_messages
        context_policy.ensure(p.uid, p.cid, r.session.meta, p.model)
        original = messages(30, 20_000)[1:]
        r.chat_messages.extend(deepcopy(original[:2]))
        first = await r.build_request()
        first_tool = next(m for m in first["messages"] if m.get("role") == "tool")
        before = deepcopy(r.chat_messages)
        r.chat_messages.extend(deepcopy(original[2:]))
        r.step += 1
        second = await r.build_request()
        assert next(m for m in second["messages"] if m.get("tool_call_id") == first_tool["tool_call_id"]) == first_tool
        assert r.chat_messages[:len(before)] == before
        state, active = persistence.load(p.uid, p.cid)
        context_policy.attach(r.session.meta, json.loads(json.dumps(state)), active)
        third = await r.build_request()
        assert third["messages"] == second["messages"]
        assert r._context_policy_trace["strategy_version"] == stable.STRATEGY_VERSION
        assert r._context_policy_trace["generation"] == 0
        assert not p.wire  # No provider client / inference even through the fake stream.
    asyncio.run(go())
