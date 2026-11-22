"""Compaction boundary consistency across real storage round trips (root-conftest sandbox).

Real: FlopsDatabase + sync_session writes, hybrid_store reloads (incl. bounded decryption),
context_policy.ensure/refresh/compact, _run_compaction_worker_sync, the hard-drain loop and
the continue-strip helper. Fake: only the summary model call. No live traffic.
"""
import asyncio
import functools
import json
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from uuid import uuid4

import pytest
import redis

from infra import redis_clients
from agent.conversation_system import compress, context_policy
from agent.conversation_system.data import context_policy as persistence
from agent.conversation_system.data import hybrid_store
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_runner import CHAT_INTERRUPT_MARK
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.session_ops import maybe_convert_continue_to_regenerate
from agent.conversation_system.store import save_merged_conversation
from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from flops_agent import Runtime
from flops_agent.engine import stable_compaction as stable
from flops_agent.engine.compaction import CompactionPolicy, ProjectionConfig
from flops_agent.seams.database import sync_session

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_REPO = os.path.dirname(_BACKEND)
UID = "boundary-owner-" + uuid4().hex[:6]
MODEL = f"{UID}:synthetic/model"
V2_FIELDS = ("history_digest_version", "prefix_history_sha256", "prefix_last_message_sha256", "summary_checkpoints",
             "history_identity_field", "identity_adopted_from")


class _Store:  # same calls as server._RedisConversationStore.save
    def __init__(self, r):
        self.r = r

    def save(self, owner, cid, meta, *, unchanged_prefix_len=None):
        save_merged_conversation(self.r, f"conversation:{owner}:{cid}", meta,
                                 unchanged_prefix_len=unchanged_prefix_len)


@pytest.fixture
def env(monkeypatch):
    r = redis.Redis(decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(context_policy, "ENABLED", True)
    monkeypatch.setattr(compress, "context_compress_enabled", lambda: True)
    policy = CompactionPolicy(enabled=True, reserved_tail_messages=6, verbatim_min_tail_tokens_abs=0,
                              quality_gate_enabled=False)
    monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), policy))
    monkeypatch.setattr(compress, "model_max_input_tokens_for", lambda _m: 200_000)
    monkeypatch.setattr(compress, "context_wire_safe_tokens", lambda _m: 10**9)
    calls = []

    def summary(_prompt, _model):
        calls.append(1)
        hook = getattr(env_ns, "during_summary", None)
        if hook is not None:
            env_ns.during_summary = None
            hook()
        return f"## Goals\nSynthetic summary number {len(calls)} for boundary consistency tests. " * 3

    monkeypatch.setattr(compress, "call_context_summary", summary)
    monkeypatch.setattr(compress, "check_context_summary", lambda *_a: None)
    db = FlopsDatabase(r)
    env_ns = SimpleNamespace(r=r, db=db, rt=Runtime(database=db, llm=None, session_class=FlopsSession),
                             store=_Store(r), calls=calls, during_summary=None)
    return env_ns


def rounds(n, *, start=0, toolcall_text=None, tool_chars=3000):
    """In-memory shapes exactly as FlopsRunner.build_reply / build_tool_message produce them."""
    out = []
    for i in range(start, start + n):
        out.append({"role": "user", "content": f"synthetic question {i}"})
        out.append({"role": "assistant", "content": toolcall_text,  # build_reply: text if text else None
                    "tool_calls": [{"id": f"call-{i}", "type": "function",
                                    "function": {"name": "synthetic_tool", "arguments": "{}"}}],
                    "run_id": "run-a"})
        out.append({"role": "tool", "tool_call_id": f"call-{i}", "run_id": "run-a",
                    "content": json.dumps({"result": f"r{i} " + "x" * tool_chars})})
        out.append({"role": "assistant", "content": f"done {i}", "run_id": "run-a"})
    return out


class Conv:
    def __init__(self, env, msgs, *, encrypted=False):
        self.env = env
        self.cid = "boundary-" + uuid4().hex[:10]
        self.k = os.urandom(32) if encrypted else None
        self.keys = {"k_conv": self.k} if self.k else None
        env.db.create_session(self.cid, meta={"id": self.cid, "model": MODEL, "encrypted": encrypted}, owner_id=UID)
        self.session = self.load_session()
        for m in msgs:
            self.session.append(dict(m))
        self.sync(self.session)

    @property
    def key(self):
        return f"conversation:{UID}:{self.cid}"

    def scope(self):
        k = self.k

        class _Scope:
            def __enter__(self):
                if k:
                    set_active_kconv(k)

            def __exit__(self, *_a):
                if k:
                    clear_active_kconv()
        return _Scope()

    def load_session(self):
        return self.env.rt.load_session_sync(self.cid, owner_id=UID, keys=self.keys)

    def sync(self, session):
        sync_session(self.env.db, session, keys=self.keys)

    def reloaded(self):
        with self.scope():
            return hybrid_store.load_merged_conversation(None, UID, self.cid)["messages"]

    def compact(self, *, force=True):
        with self.scope():
            return compress._run_compaction_worker_sync(
                redis_client=self.env.r, redis_key=self.key, main_model_id=MODEL,
                primary_system_l1_chars=0, tools_schema_l1_chars=0, request_id="boundary", force=force)

    def project(self, messages):
        """What a request does: ensure (reconcile) then build the projection."""
        with self.scope():
            conv = {**(self.env.db.load_meta(self.cid, owner_id=UID) or {}), "messages": messages}
            try:
                context_policy.ensure(UID, self.cid, conv, MODEL)
                projection = compress.prepare_context_projection(conv, model_id=MODEL)
                return "ok", projection
            except stable.ProjectionFailure as exc:
                return f"fail:{exc}", None

    def state(self):
        return persistence.load(UID, self.cid)

    def legacyize(self, view):
        """Rewrite the committed generation as a v1 one hashed over ``view``."""
        state, _active = self.state()
        old = {k: v for k, v in state.items() if k not in V2_FIELDS}
        start, count = int(old["tail_start"]), int(old["boundary_count"])
        old["boundary_history_sha256"] = stable.history_digest(view[start:count])
        assert persistence.compare_and_swap(UID, self.cid, state["projection_id"], old)
        return old


def _wire_summary(projection):
    first = projection.messages[0] if projection.messages else {}
    return first.get("content") if first.get("role") == "system" else None


# ── 1. Shapes: in-memory vs storage round trip ─────────────────────────────────

def test_v1_history_digest_is_byte_stable():
    # run_boundary stores this digest; it must never change.
    sample = [{"role": "user", "content": "a"},
              {"role": "assistant", "content": None, "tool_calls": [{"id": "c", "type": "function",
               "function": {"name": "t", "arguments": "{}"}}]},
              {"role": "tool", "tool_call_id": "c", "content": "r"},
              {"_msg_id": "m1", "role": "assistant", "run_id": "x"}]
    assert stable.history_digest(sample) == "ab3c7c5306af793d8b1e3fcd710dbec49a0e6c717097e7d2b61348fc4d15ddaf"


def test_v2_digest_ignores_none_shape_and_chains():
    mem = rounds(3)
    stored = [{**{k: None for k in ("content", "tool_calls", "tool_call_id", "reasoning_content")}, **m,
               "_msg_id": f"m{i}"} for i, m in enumerate(mem)]
    assert stable.history_digest(mem) != stable.history_digest(stored)
    assert stable.history_digest_v2(mem) == stable.history_digest_v2(stored)
    mid = stable.chain_digest(mem, 0, 5)
    assert stable.chain_digest(mem, 5, seed=mid) == stable.chain_digest(mem)
    assert stable.chain_digests_at(mem, [0, 5, 12]) == {0: stable.chain_digest(mem, 0, 0), 5: mid,
                                                        12: stable.chain_digest(mem)}
    changed = [dict(m) for m in mem]
    changed[3]["content"] = "different"
    assert stable.history_digest_v2(changed) != stable.history_digest_v2(mem)


@pytest.mark.parametrize("encrypted", [False, True])
def test_reload_append_and_tool_pairs_after_compaction(env, encrypted):
    c = Conv(env, rounds(8, toolcall_text="t"), encrypted=encrypted)
    assert c.compact().startswith("ok:")
    state, _ = c.state()
    assert state["history_digest_version"] == stable.IDENTITY_DIGEST_VERSION and state["generation"] == 1
    assert c.reloaded()[state["tail_start"]]["role"] != "tool"
    assert c.project(c.reloaded())[0] == "ok"
    run = c.load_session()
    run.append({"role": "user", "content": "more"})
    run.append({"role": "assistant", "content": None, "tool_calls": [{"id": "call-new", "type": "function",
                "function": {"name": "synthetic_tool", "arguments": "{}"}}]})
    run.append({"role": "tool", "tool_call_id": "call-new", "content": "{}"})
    c.sync(run)
    assert c.project(run.messages)[0] == "ok"
    assert c.project(c.reloaded())[0] == "ok"
    assert c.state()[0]["generation"] == 1  # nothing needed recovering


@pytest.mark.parametrize("encrypted", [False, True])
def test_restart_in_new_process(env, encrypted):
    c = Conv(env, rounds(8), encrypted=encrypted)
    assert c.compact().startswith("ok:")
    code = textwrap.dedent(f"""
        import sys
        sys.path[:0] = [{_REPO!r}, {_BACKEND!r}, {os.path.join(_BACKEND, "flops_agent", "src")!r}]
        import redis
        from infra import redis_clients
        redis_clients.redis_client_user = redis.Redis(decode_responses=True)
        from agent.conversation_system import compress, context_policy
        from agent.conversation_system.data import hybrid_store
        from agent.crypto_system.crypto_context import set_active_kconv
        from flops_agent.engine.compaction import CompactionPolicy, ProjectionConfig
        from flops_agent.engine import stable_compaction as stable
        context_policy.ENABLED = True
        pol = CompactionPolicy(enabled=True, reserved_tail_messages=6, verbatim_min_tail_tokens_abs=0,
                               quality_gate_enabled=False)
        compress.context_policy_config = lambda: (ProjectionConfig(), pol)
        compress.model_max_input_tokens_for = lambda _m: 200_000
        k = {c.k.hex() if c.k else None!r}
        if k:
            set_active_kconv(bytes.fromhex(k))
        conv = hybrid_store.load_merged_conversation(None, {UID!r}, {c.cid!r})
        conv["messages"].append({{"role": "user", "content": "after restart"}})
        try:
            context_policy.ensure({UID!r}, {c.cid!r}, conv, {MODEL!r})
            compress.prepare_context_projection(conv, model_id={MODEL!r})
            print("RESULT ok", conv[stable.STATE_KEY]["generation"])
        except stable.ProjectionFailure as e:
            print("RESULT fail:" + str(e))
    """)
    from infra import sqlite as infra_sqlite
    # the parent's live database path (other tests may repoint it inside the sandbox)
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                               "FLOPS_SQLITE_PATH": str(infra_sqlite.DB_PATH)})
    lines = [x for x in proc.stdout.splitlines() if x.startswith("RESULT")]
    assert lines == ["RESULT ok 1"], proc.stderr[-2000:]


@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("toolcall_text", [None, "calling tool"])
def test_running_run_keeps_its_in_memory_history_after_commit(env, encrypted, toolcall_text):
    """Async compaction commits from storage while the run keeps run-created dicts."""
    c = Conv(env, rounds(8, toolcall_text=toolcall_text), encrypted=encrypted)
    assert c.compact().startswith("ok:")
    status, projection = c.project(c.session.messages)   # never reloaded
    assert status == "ok" and _wire_summary(projection)
    assert c.state()[0]["generation"] == 1               # matched, not "recovered"


@pytest.mark.parametrize("encrypted", [False, True])
def test_real_hard_drain_loop_continues_after_success(env, encrypted, monkeypatch):
    monkeypatch.setattr(compress, "_run_compaction_worker_sync",
                        functools.partial(compress._run_compaction_worker_sync, force=True))
    c = Conv(env, rounds(6, toolcall_text="t"), encrypted=encrypted)
    assert c.project(c.reloaded())[0] == "ok"            # adopted from the storage view
    run = c.load_session()
    for m in rounds(2, start=6, toolcall_text="t"):      # this run's steps, in memory
        run.append(dict(m))
    c.sync(run)
    with c.scope():
        meta = {**(env.db.load_meta(c.cid, owner_id=UID) or {}), "messages": run.messages}
        asyncio.run(compress.await_context_compaction_if_past_hard_limit(
            user_id=UID, conversation_id=c.cid, redis_client=env.r, redis_key=c.key, meta=meta,
            main_model_id=MODEL, request_id="drain", max_drain_rounds=1, budget_tokens=1))
    state, _ = c.state()
    assert state["generation"] == 1 and meta[stable.STATE_KEY]["projection_id"] == state["projection_id"]


@pytest.mark.parametrize("encrypted", [False, True])
def test_reasoning_only_reply_does_not_flip_flop_generations(env, encrypted):
    msgs = rounds(8, toolcall_text="t") + [
        {"role": "user", "content": "think only"},
        {"role": "assistant", "content": "", "reasoning_content": "synthetic thinking", "run_id": "run-a"},
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": "answer", "run_id": "run-a"}]
    c = Conv(env, msgs, encrypted=encrypted)
    assert c.compact().startswith("ok:")
    for view in (c.session.messages, c.reloaded(), c.session.messages, c.reloaded()):
        assert c.project(view)[0] == "ok"
    assert c.state()[0]["generation"] == 1


def test_adoption_from_in_memory_list_survives_reload(env):
    c = Conv(env, rounds(1, toolcall_text="t"))
    run = c.load_session()
    run.append({"role": "user", "content": "new request user turn"})   # endpoint-appended, not reloaded
    assert c.project(run.messages)[0] == "ok"                          # adoption hashes this view
    for m in rounds(6, start=1, toolcall_text="t"):
        run.append(dict(m))
    c.sync(run)
    assert c.project(c.reloaded())[0] == "ok"
    assert c.compact().startswith("ok:")


# ── 2. Legitimate rewrites after the summary boundary ──────────────────────────

def _continue_strip(c, messages):
    with c.scope():
        meta = c.env.db.load_meta(c.cid, owner_id=UID) or {}
        meta["messages"] = messages
        req = SimpleNamespace(continue_agent=True, regenerate=False, body={})
        maybe_convert_continue_to_regenerate(
            req, session=SimpleNamespace(messages=meta["messages"]), meta=meta, store=c.env.store,
            redis_client=c.env.r, conv_key=c.key, user_id=UID, conversation_id=c.cid,
            log=SimpleNamespace(info=lambda *_: None), log_prefix=lambda: "")
    return req


@pytest.mark.parametrize("encrypted", [False, True])
def test_cancel_mark_then_continue_reanchors_same_summary(env, encrypted):
    """Production 94c595ac timeline: cancel during drain, commit includes the mark, continue strips it."""
    c = Conv(env, rounds(8, toolcall_text="t") + [{"role": "user", "content": "pending"}], encrypted=encrypted)
    c.session.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})   # FlopsRunner.on_cancelled
    c.sync(c.session)
    assert c.compact().startswith("ok:")
    before, active = c.state()
    req = _continue_strip(c, c.reloaded())
    assert req.regenerate is True
    status, projection = c.project(c.reloaded())
    after, after_active = c.state()
    assert status == "ok" and _wire_summary(projection) is not None
    assert after["generation"] == before["generation"] + 1 and after["reason"] == "history_rewritten"
    assert after_active.id == active.id and after["tail_start"] == before["tail_start"]
    assert after["boundary_count"] == before["boundary_count"] - 1
    run = c.load_session()
    for m in rounds(3, start=8, toolcall_text="t"):
        run.append(dict(m))
    c.sync(run)
    assert c.project(c.reloaded())[0] == "ok"
    assert c.compact().startswith("ok:")


def test_cancel_mark_then_new_message_keeps_generation(env):
    c = Conv(env, rounds(8, toolcall_text="t") + [{"role": "user", "content": "pending"}])
    c.session.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
    c.sync(c.session)
    assert c.compact().startswith("ok:")
    run = c.load_session()
    run.append({"role": "user", "content": "new message instead of continue"})
    c.sync(run)
    assert c.project(c.reloaded())[0] == "ok"
    assert c.state()[0]["generation"] == 1


def _user_ordinal(messages, index):
    return sum(1 for m in messages[:index] if m.get("role") == "user" and not m.get("isMeta"))


@pytest.mark.parametrize("encrypted", [False, True])
def test_regenerate_inside_tail_reanchors(env, encrypted):
    c = Conv(env, rounds(8, toolcall_text="t"), encrypted=encrypted)
    assert c.compact().startswith("ok:")
    before, active = c.state()
    run = c.load_session()
    run.rewind_to_user_turn(-1, consent=True)              # the entity op chat_v2 regenerate uses
    c.sync(run)
    assert c.project(c.reloaded())[0] == "ok"
    run.append({"role": "assistant", "content": "regenerated answer", "run_id": "run-b"})
    c.sync(run)
    assert c.project(c.reloaded())[0] == "ok"
    after, after_active = c.state()
    assert after_active.id == active.id and after["tail_start"] == before["tail_start"]


# ── 3. Rewrites of summarized history ──────────────────────────────────────────

def _two_generations(env, encrypted):
    c = Conv(env, rounds(8, toolcall_text="t"), encrypted=encrypted)
    assert c.compact().startswith("ok:")
    first, first_active = c.state()
    run = c.load_session()
    for m in rounds(4, start=8, toolcall_text="t"):
        run.append(dict(m))
    c.sync(run)
    assert c.compact().startswith("ok:")
    second, second_active = c.state()
    assert second["tail_start"] > first["tail_start"]
    assert [cp["summary_id"] for cp in second["summary_checkpoints"]] == [first_active.id, second_active.id]
    return c, first, first_active, second, second_active


@pytest.mark.parametrize("encrypted", [False, True])
def test_rewind_into_newest_summary_falls_back_to_older_exact_summary(env, encrypted):
    c, first, first_active, second, second_active = _two_generations(env, encrypted)
    messages = c.reloaded()
    target = next(i for i in range(first["tail_start"], second["tail_start"]) if messages[i]["role"] == "user")
    run = c.load_session()
    run.rewind_to_user_turn(_user_ordinal(messages, target), consent=True)
    c.sync(run)
    status, projection = c.project(c.reloaded())
    state, active = c.state()
    assert status == "ok"
    assert active.id == first_active.id and state["tail_start"] == first["tail_start"]
    assert state["reason"] == "summarized_history_rewritten"
    assert _wire_summary(projection).endswith(first_active.summary_text.strip())
    assert [cp["summary_id"] for cp in state["summary_checkpoints"]] == [first_active.id]
    # the rewound summary is archived, not deleted
    assert persistence.load_record(UID, c.cid, second_active.id) is not None


@pytest.mark.parametrize("encrypted", [False, True])
def test_rewind_before_every_summary_drops_summary_and_keeps_all_history(env, encrypted):
    c, first, *_ = _two_generations(env, encrypted)
    messages = c.reloaded()
    # rewinding to the user turn at tail_start-1 would keep the first summary exact;
    # go strictly further back so every summary is stale
    target = next(i for i in range(first["tail_start"] - 2, 0, -1) if messages[i]["role"] == "user")
    run = c.load_session()
    run.rewind_to_user_turn(_user_ordinal(messages, target), consent=True)
    c.sync(run)
    current = c.reloaded()
    status, projection = c.project(current)
    state, active = c.state()
    assert status == "ok" and active is None and state["tail_start"] == 0
    assert _wire_summary(projection) is None
    assert len(projection.messages) == len(current)        # every raw message retained
    assert c.compact().startswith("ok:")                   # rebuilds from complete history


def test_summarized_history_rewritten_during_summary_is_not_committed(env):
    c = Conv(env, rounds(8, toolcall_text="t"))
    assert c.compact().startswith("ok:")
    run = c.load_session()
    for m in rounds(4, start=8, toolcall_text="t"):
        run.append(dict(m))
    c.sync(run)
    before, _ = c.state()

    def rewind_into_new_range():
        rr = c.load_session()
        msgs = rr.messages
        idx = next(i for i in range(before["tail_start"] + 1, len(msgs) - 8) if msgs[i]["role"] == "user")
        rr.rewind_to_user_turn(_user_ordinal(msgs, idx), consent=True)
        c.sync(rr)
    env.during_summary = rewind_into_new_range
    assert c.compact() == "skip:summary_source_changed"
    assert c.state()[0]["projection_id"] == before["projection_id"]


def test_cancel_mark_written_during_summary_is_committed_then_recovers(env):
    c = Conv(env, rounds(8, toolcall_text="t") + [{"role": "user", "content": "pending"}])

    def cancel_now():
        rr = c.load_session()
        rr.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
        c.sync(rr)
    env.during_summary = cancel_now
    assert c.compact().startswith("ok:")
    state, _ = c.state()
    assert state["boundary_count"] == len(c.reloaded())   # mark arrived during summarization
    _continue_strip(c, c.reloaded())
    assert c.project(c.reloaded())[0] == "ok"


# ── 4. Old generations (v1) ────────────────────────────────────────────────────

@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("toolcall_text", [None, "t"])
def test_v1_generation_rebuilds_without_using_unproven_summary(env, encrypted, toolcall_text):
    c = Conv(env, rounds(8, toolcall_text=toolcall_text), encrypted=encrypted)
    assert c.compact().startswith("ok:")
    old = c.legacyize(c.reloaded())          # as the old worker hashed it (storage shape)
    assert c.project(c.session.messages)[0] == "ok"   # in-run, run-created shapes
    upgraded, _ = c.state()
    assert upgraded["projection_id"] != old["projection_id"]
    # v1 -> v2 (content-verified) -> v3 (re-keyed onto the stored ids it just proved)
    assert upgraded["history_digest_version"] == stable.IDENTITY_DIGEST_VERSION
    assert upgraded["tail_start"] == 0 and not upgraded["summary_checkpoints"]
    assert c.project(c.reloaded())[0] == "ok"
    run = c.load_session()
    for m in rounds(3, start=8, toolcall_text="t"):
        run.append(dict(m))
    c.sync(run)
    assert c.compact().startswith("ok:")


def test_v1_generation_with_tail_rewrite_recovers_all_raw_history(env):
    c = Conv(env, rounds(8, toolcall_text="t") + [{"role": "user", "content": "pending"}])
    c.session.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
    c.sync(c.session)
    assert c.compact().startswith("ok:")
    old = c.legacyize(c.reloaded())
    _continue_strip(c, c.reloaded())
    status, projection = c.project(c.reloaded())
    state, active = c.state()
    assert status == "ok" and _wire_summary(projection) is None
    assert active is None and state["tail_start"] == 0
    assert state["projection_id"] != old["projection_id"]
    assert persistence.load_record(UID, c.cid, old["active_summary_id"]) is not None



def test_v1_generation_truncated_below_summary_drops_summary(env):
    c = Conv(env, rounds(8, toolcall_text="t"))
    assert c.compact().startswith("ok:")
    old = c.legacyize(c.reloaded())
    run = c.load_session()
    messages = run.messages
    target = next(i for i in range(old["tail_start"] - 2, 0, -1) if messages[i]["role"] == "user")
    run.rewind_to_user_turn(_user_ordinal(messages, target), consent=True)
    c.sync(run)
    status, projection = c.project(c.reloaded())
    state, active = c.state()
    assert status == "ok" and active is None and state["tail_start"] == 0
    assert _wire_summary(projection) is None


# ── 5. Concurrent CAS ──────────────────────────────────────────────────────────

def test_stale_reconciler_loses_cas_and_adopts_winner(env):
    c = Conv(env, rounds(8, toolcall_text="t") + [{"role": "user", "content": "pending"}])
    c.session.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
    c.sync(c.session)
    assert c.compact().startswith("ok:")
    stale, stale_active = c.state()
    _continue_strip(c, c.reloaded())
    assert c.project(c.reloaded())[0] == "ok"            # winner re-anchors
    winner, _ = c.state()
    conv = {"messages": c.reloaded()}
    got, _ = context_policy._reconcile(UID, c.cid, conv, stale, stale_active)  # pyright: ignore[reportPrivateUsage]
    assert got["projection_id"] == winner["projection_id"]
    assert c.state()[0]["generation"] == winner["generation"]


def test_compaction_racing_a_reanchor_is_rejected_by_cas(env):
    c = Conv(env, rounds(8, toolcall_text="t") + [{"role": "user", "content": "pending"}])
    c.session.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
    c.sync(c.session)
    assert c.compact().startswith("ok:")
    committed, _ = c.state()                       # its tail ends with the cancel mark
    run = c.load_session()
    for m in rounds(1, start=8, toolcall_text="t"):
        run.append(dict(m))
    c.sync(run)
    pending_index = committed["boundary_count"] - 2

    def reanchor_meanwhile():
        # regenerate from "pending": rewrites the committed tail (drops the mark) but
        # not the range now being summarized; a request re-anchors meanwhile
        rr = c.load_session()
        rr.rewind_to_user_turn(_user_ordinal(rr.messages, pending_index), consent=True)
        c.sync(rr)
        seen.append((c.project(c.reloaded())[0], c.state()[0]["reason"]))
    seen = []
    env.during_summary = reanchor_meanwhile
    result = c.compact()
    assert seen == [("ok", "history_rewritten")]
    assert result == "skip:concurrent_generation"   # CAS on the examined generation
    state, _ = c.state()
    assert state["reason"] == "history_rewritten" and state["generation"] == committed["generation"] + 1
    assert c.project(c.reloaded())[0] == "ok"


# ── 6. Operator recovery for already-wedged v1 generations ─────────────────────

def test_read_only_audit_reports_legacy_rebuild(env):
    sys.path.insert(0, os.path.join(_BACKEND, "scripts"))
    import context_boundary_recovery as recovery  # pyright: ignore[reportMissingImports]

    c = Conv(env, rounds(8, toolcall_text="t") + [{"role": "user", "content": "pending"}])
    c.session.append({"role": "assistant", "content": CHAT_INTERRUPT_MARK})
    c.sync(c.session)
    assert c.compact().startswith("ok:")
    old = c.legacyize(c.reloaded())
    _continue_strip(c, c.reloaded())
    report = {row["conversation_id"]: row for row in recovery.audit()}
    assert report[c.cid]["recovery"] == "rebuild_from_canonical_history_on_next_request"
    assert c.state()[0]["projection_id"] == old["projection_id"]


def _edit_first_persisted_message(c):
    """Edit the first stored message through the real write boundary (identity reissue)."""
    from agent.conversation_system.store import replace_conversation_message

    first = dict(c.reloaded()[0])
    first.pop("content_ciphertext", None)
    first["content"] = "edited canonical source"
    first["_content_is_replacement"] = True
    with c.scope():
        replace_conversation_message(c.env.r, c.key, 0, first)


def test_early_source_edit_with_unchanged_tail_drops_active_summary(env):
    c = Conv(env, rounds(8, toolcall_text="t"))
    assert c.compact().startswith("ok:")
    before = c.reloaded()
    state, _ = c.state()
    assert state["tail_start"] > 1
    _edit_first_persisted_message(c)
    current = c.reloaded()
    # Only the successor's parent link follows the reissued id; bodies are untouched.
    strip = lambda ms: [{k: v for k, v in m.items() if k != "_parent_msg_id"} for m in ms]
    assert strip(current[1:]) == strip(before[1:])
    assert current[0]["_msg_id"] != before[0]["_msg_id"] and current[1]["_parent_msg_id"] == current[0]["_msg_id"]
    status, projection = c.project(current)
    assert status == "ok" and _wire_summary(projection) is None
    assert projection.messages[0]["content"] == "edited canonical source"


def test_source_edit_after_final_read_defeats_compaction_cas(env, monkeypatch):
    c = Conv(env, rounds(8, toolcall_text="t"))
    status, _ = c.project(c.reloaded())
    assert status == "ok"
    before, _ = c.state()
    compare_and_swap = persistence.compare_and_swap

    def edit_before_cas(*args, **kwargs):
        if kwargs.get("expected_prefix_ids") is not None:
            _edit_first_persisted_message(c)
        return compare_and_swap(*args, **kwargs)

    monkeypatch.setattr(persistence, "compare_and_swap", edit_before_cas)
    assert c.compact() == "skip:concurrent_generation"
    assert c.state()[0]["projection_id"] == before["projection_id"]


def test_metadata_only_refresh_does_not_reconcile_against_empty_history(env):
    c = Conv(env, rounds(8, toolcall_text="t"))
    assert c.compact().startswith("ok:")
    before, active = c.state()
    meta = {}
    assert context_policy.refresh(UID, c.cid, meta)
    assert meta[stable.STATE_KEY]["projection_id"] == before["projection_id"]
    assert meta["active_context_summary_id"] == active.id
    assert c.state()[0]["projection_id"] == before["projection_id"]


def test_pre_generation_archive_is_preserved_but_never_adopted_as_verified(env):
    c = Conv(env, rounds(8, toolcall_text="t"))
    assert c.compact().startswith("ok:")
    old, active = c.state()
    # Reproduce a database that stores summaries but predates projection generations.
    from infra.sqlite import transaction
    with transaction() as conn:
        conn.execute("UPDATE conversations SET meta_json=json_remove(meta_json, ?) WHERE id=?",
                     (f"$.{stable.STATE_KEY}", c.cid))

    status, projection = c.project(c.reloaded())
    assert status == "ok" and _wire_summary(projection) is None
    state, new_active = c.state()
    assert state["tail_start"] == 0 and new_active is None
    assert persistence.load_record(UID, c.cid, old["active_summary_id"]) == active


def test_trusted_legacy_summary_migration(env, monkeypatch):
    from scripts import trust_legacy_context_summary as migration
    from infra.sqlite import get_conn

    conv = Conv(env, rounds(24))
    assert conv.compact().startswith("ok:")
    _, archive = conv.state()
    assert archive
    summary_id = archive.id
    assert migration.migrate(UID, conv.cid, summary_id, MODEL)["status"] == "ineligible_generation"
    conv.legacyize(conv.reloaded())
    assert conv.project(conv.reloaded())[0] == "ok"
    retired, active = conv.state()
    assert active is None
    conn = get_conn()
    conn.execute(
        """UPDATE conversations SET meta_json=json_set(meta_json,'$.context_projection_snapshot',
               json('{"model_max_input_tokens":200000,"verbatim_hard_max_tokens":190000,"primary_system_tokens":100}'))
           WHERE id=?""", (conv.cid,),
    )
    rows = persistence.canonical_rows(conv.cid)
    assert migration.migrate(UID, conv.cid, summary_id, MODEL)["status"] == "ready"
    assert conv.state() == (retired, None)
    with monkeypatch.context() as patch:
        def raced(_cid):
            return rows if not conn.in_transaction else (*rows, -1)
        patch.setattr(persistence, "canonical_rows", raced)
        assert migration.migrate(UID, conv.cid, summary_id, MODEL, apply=True)["status"] == "concurrent_change"
    assert conv.state() == (retired, None)
    budget_path = "$.context_projection_snapshot.verbatim_hard_max_tokens"
    conn.execute("UPDATE conversations SET meta_json=json_set(meta_json,?,2) WHERE id=?", (budget_path, conv.cid))
    assert migration.migrate(UID, conv.cid, summary_id, MODEL, apply=True)["status"] == "post_compaction_send_safety_exceeded"
    conn.execute("UPDATE conversations SET meta_json=json_set(meta_json,?,190000) WHERE id=?", (budget_path, conv.cid))
    assert migration.migrate(UID, conv.cid, summary_id, MODEL, apply=True)["status"] == "migrated"
    migrated, current = conv.state()
    assert current == archive
    trust = dict(migrated["legacy_summary_trust"])
    assert trust.pop("accepted_at")
    assert trust == {
        "summary_id": summary_id, "source_verified": False,
        "previous_state": retired, "previous_active_summary_id": None,
        "budget_basis": {"source": "run_snapshot"},
    }
    assert stable.check_history(migrated, conv.reloaded()).status == "match"
    edited = conv.reloaded()
    edited[0]["content"] = "synthetic prefix rewrite"
    assert stable.check_history(migrated, edited).status == "prefix_changed"
    status, projected = conv.project(conv.reloaded())
    assert status == "ok" and projected.tail_start == archive.covers_exclusive_end
    adopted, current = conv.state()
    assert current == archive
    assert adopted["history_digest_version"] == stable.IDENTITY_DIGEST_VERSION
    assert adopted["reason"] == migration.REASON
    assert adopted["legacy_summary_trust"] == migrated["legacy_summary_trust"]
    assert migration.migrate(UID, conv.cid, summary_id, MODEL, apply=True)["status"] == "already_migrated"
    assert persistence.canonical_rows(conv.cid) == rows
    assert len(env.calls) == 1


def test_trusted_legacy_summary_migration_with_operator_budget_estimate(env, monkeypatch):
    from scripts import trust_legacy_context_summary as migration
    from infra.sqlite import get_conn

    conv = Conv(env, rounds(24))
    assert conv.compact().startswith("ok:")
    _, archive = conv.state()
    assert archive
    conv.legacyize(conv.reloaded())
    assert conv.project(conv.reloaded())[0] == "ok"
    retired, active = conv.state()
    assert active is None
    conn = get_conn()
    # Old conversations never recorded a run snapshot and may have no stored model.
    conn.execute("UPDATE conversations SET model=NULL WHERE id=?", (conv.cid,))
    rows = persistence.canonical_rows(conv.cid)
    assert migration.migrate(UID, conv.cid, archive.id, MODEL)["status"] == "missing_matching_budget_snapshot"
    monkeypatch.setattr(migration.compress, "model_max_input_tokens_for", lambda _m: 200000)
    monkeypatch.setattr(migration.compress, "verbatim_hard_max_tokens", lambda _m: 190000)
    monkeypatch.setattr(migration.compress, "context_wire_safe_tokens", lambda _m: 170050)
    estimate = {"budget_model": "estimate-model", "fixed_overhead_tokens": 100}
    assert migration.migrate(UID, conv.cid, archive.id, MODEL, fixed_overhead_tokens=100,
                             )["status"] == "missing_matching_budget_snapshot"
    conn.execute(
        """UPDATE conversations SET meta_json=json_set(meta_json,'$.context_projection_snapshot',
               json('{"model_max_input_tokens":200000}')) WHERE id=?""", (conv.cid,))
    # A partial snapshot is never replaced by an estimate.
    assert migration.migrate(UID, conv.cid, archive.id, MODEL, **estimate)["status"] == "missing_matching_budget_snapshot"
    conn.execute("UPDATE conversations SET meta_json=json_remove(meta_json,'$.context_projection_snapshot') WHERE id=?",
                 (conv.cid,))
    ready = migration.migrate(UID, conv.cid, archive.id, MODEL, **estimate)
    assert ready["status"] == "ready" and ready["budget_basis"] == "operator_estimate"
    assert ready["safety_tokens"] == 170050
    assert conv.state() == (retired, None)
    assert migration.migrate(UID, conv.cid, archive.id, MODEL, apply=True, **estimate)["status"] == "migrated"
    migrated, current = conv.state()
    assert current == archive
    trust = migrated["legacy_summary_trust"]
    assert trust["source_verified"] is False
    assert trust["budget_basis"] == {"source": "operator_estimate", "model": "estimate-model",
                                     "window_tokens": 200000, "fixed_overhead_tokens": 100}
    assert migration.migrate(UID, conv.cid, archive.id, MODEL, apply=True, **estimate)["status"] == "already_migrated"
    assert persistence.canonical_rows(conv.cid) == rows
    assert len(env.calls) == 1


def test_trusted_legacy_summary_migration_refuses_encrypted_before_loading_history(env, monkeypatch):
    from scripts import trust_legacy_context_summary as migration

    conv = Conv(env, rounds(2), encrypted=True)
    def unexpected(*_args, **_kwargs):
        pytest.fail("encrypted history was loaded")
    monkeypatch.setattr(hybrid_store, "get_conv_messages", unexpected)
    assert migration.migrate(UID, conv.cid, "unused", MODEL, apply=True)["status"] == "encrypted_requires_authorized_client"


def test_account_archive_trust_encrypted_budget_and_rollback(env):
    from agent.conversation_system import legacy_summary_trust as migration
    from infra.sqlite import get_conn

    conv = Conv(env, rounds(24), encrypted=True)
    assert conv.compact().startswith("ok:")
    _, archive = conv.state()
    assert archive
    conv.legacyize(conv.reloaded())
    assert conv.project(conv.reloaded())[0] == "ok"
    retired, active = conv.state()
    assert active is None
    db = get_conn()
    db.execute(
        """UPDATE conversations SET meta_json=json_set(meta_json,'$.context_projection_snapshot',
               json('{"model_max_input_tokens":200000,"verbatim_hard_max_tokens":1000,"primary_system_tokens":1000}'))
           WHERE id=?""", (conv.cid,),
    )
    rows = persistence.canonical_rows(conv.cid)
    assert migration.accept("different-owner", conv.cid, key=conv.k, apply=True)["status"] == "missing_or_not_owned"
    assert migration.accept(UID, conv.cid, apply=True)["status"] == "client_unlock_required"
    assert migration.accept(UID, conv.cid, key=os.urandom(32), apply=True)["status"] == "history_decryption_failed"
    report = migration.accept(UID, conv.cid, key=conv.k)
    assert report["status"] == "ready"
    assert report["budget_status"] == "over_budget"
    assert conv.state() == (retired, None)
    migrated = migration.accept(UID, conv.cid, key=conv.k, apply=True)
    assert migrated["status"] == "migrated"
    assert migrated["budget_status"] == "over_budget"
    state, current = conv.state()
    assert current == archive
    assert state["legacy_summary_trust"]["source_verified"] is False
    assert stable.check_history(state, conv.reloaded()).status == "match"
    assert migration.accept(UID, conv.cid, key=conv.k, apply=True)["status"] == "already_migrated"
    assert migration.rollback(UID, conv.cid)["status"] == "rolled_back"
    assert conv.state() == (retired, None)
    assert persistence.canonical_rows(conv.cid) == rows
    assert persistence.load_record(UID, conv.cid, archive.id) == archive
    assert len(env.calls) == 1


def test_account_archive_trust_activity_invalid_boundary_and_cas(env, monkeypatch):
    from agent.conversation_system import legacy_summary_trust as migration
    from infra.sqlite import get_conn

    conv = Conv(env, rounds(24))
    assert conv.compact().startswith("ok:")
    _, archive = conv.state()
    assert archive
    conv.legacyize(conv.reloaded())
    db = get_conn()
    db.execute(
        "UPDATE conversations SET meta_json=json_set(meta_json,'$.active_chat_v2_run_id','test-run') WHERE id=?",
        (conv.cid,),
    )
    assert migration.accept(UID, conv.cid, apply=True)["status"] == "active_work"
    db.execute(
        "UPDATE conversations SET meta_json=json_remove(meta_json,'$.active_chat_v2_run_id') WHERE id=?",
        (conv.cid,),
    )
    db.execute("UPDATE compactions SET covers_exclusive_end=10000 WHERE conversation_id=?", (conv.cid,))
    assert migration.accept(UID, conv.cid, apply=True)["status"] == "invalid_coverage"
    db.execute("UPDATE compactions SET covers_exclusive_end=? WHERE conversation_id=?",
               (archive.covers_exclusive_end, conv.cid))
    rows = persistence.canonical_rows(conv.cid)
    with monkeypatch.context() as patch:
        row_versions = iter((rows, (*rows, -1)))
        patch.setattr(persistence, "canonical_rows", lambda _: next(row_versions))
        assert migration.accept(UID, conv.cid, apply=True)["status"] == "concurrent_change"
    assert migration.accept(UID, conv.cid, apply=True)["status"] == "migrated"
    with monkeypatch.context() as patch:
        patch.setattr(persistence, "canonical_rows", lambda _: (*rows, -1))
        assert migration.rollback(UID, conv.cid)["status"] == "rollback_history_changed"
    assert len(env.calls) == 1


def test_account_archive_trust_http_auth_key_and_concurrent_submit(env, monkeypatch):
    import base64
    import threading

    import httpx
    import server
    from agent.conversation_system import legacy_summary_trust as migration
    from flops_agent.crypto import encrypt_with_transport_pub

    conv = Conv(env, rounds(24), encrypted=True)
    assert conv.compact().startswith("ok:")
    conv.legacyize(conv.reloaded())
    assert conv.project(conv.reloaded())[0] == "ok"
    retired = conv.state()
    prefix = "/api/legacy-summary-trust"
    url = f"{prefix}/{conv.cid}"
    db = env.r
    monkeypatch.setattr(server.app.state, "redis_user", db, raising=False)

    def headers(owner):
        token = uuid4().hex
        db.set(f"access_token_lookup:{token}", owner)
        db.set(f"access_token:{owner}:{token}", "fixture")
        return {"Authorization": f"Bearer {token}"}

    def wire(key):
        return base64.b64encode(encrypt_with_transport_pub(server.TRANSPORT_KEY, key)).decode("ascii")

    owner = headers(UID)
    other = headers("other-synthetic-" + uuid4().hex)
    body = {"accept_unverified_archive": True, "user_id": UID}

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as c:
            assert (await c.get(prefix)).status_code == 401
            assert (await c.post(url, json=body)).status_code == 401
            cookie = {"Cookie": "estore_access_token=" + owner["Authorization"].split()[1]}
            assert (await c.get(prefix, headers={**cookie, "Sec-Fetch-Site": "cross-site"})).status_code == 403
            same_site = {**cookie, "Sec-Fetch-Site": "same-origin"}
            assert (await c.post(url, headers=same_site, json=body)).status_code == 409
            cookie_session = {**same_site, "X-Flops-Expected-User-Id": UID}
            cookie_list = await c.get(prefix, headers=cookie_session)
            assert cookie_list.status_code == 200 and cookie_list.headers["Cache-Control"] == "no-store"
            assert (await c.get(prefix, headers=other, params={"user_id": UID})).json() == {"sessions": []}
            sessions = (await c.get(prefix, headers=owner)).json()["sessions"]
            assert {"conversation_id": conv.cid, "encrypted": 1} in sessions
            for apply, rollback in [(False, False), (True, False), (False, True)]:
                denied = await c.post(url, headers=other, json={**body, "apply": apply, "rollback": rollback})
                assert denied.status_code == 404
            assert (await c.post(url, headers=owner, json={"apply": True})).status_code == 400
            assert (await c.post(url, headers=owner, json={**body, "apply": True})).status_code == 400

            async def submit(**payload):
                response = await c.post(url, headers=owner, json={**body, **payload})
                assert response.status_code == 200, response.text
                return response.json()

            assert (await submit())["status"] == "client_unlock_required"
            assert (await submit(rollback=True))["status"] == "client_unlock_required"
            assert (await submit(k_conv_wire="bad"))["status"] == "invalid_client_envelope"
            assert (await submit(k_conv_wire=wire(os.urandom(32))))["status"] == "history_decryption_failed"
            key_wire = wire(conv.k)
            preview = await submit(k_conv_wire=key_wire)
            assert preview["status"] == "ready" and preview["source_verified"] is False
            assert conv.state() == retired
            assert (await submit(apply=True, k_conv_wire=key_wire, expected_summary_id="stale"))["status"] == "summary_changed"

            entered, release = threading.Event(), threading.Event()
            accept = migration.accept

            def delayed_accept(*args, **kwargs):
                entered.set()
                assert release.wait(5)
                return accept(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(migration, "accept", delayed_accept)
                commit = dict(apply=True, k_conv_wire=key_wire, expected_summary_id=preview["summary_id"])
                first = asyncio.create_task(submit(**commit))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    assert (await submit(**commit))["status"] == "active_work"
                finally:
                    release.set()
                assert (await first)["status"] == "migrated"
            assert (await submit(**commit))["status"] == "already_migrated"
            state, _ = conv.state()
            assert state["legacy_summary_trust"]["trusted_by"] == "user"
            assert state["legacy_summary_trust"]["source_verified"] is False

    asyncio.run(go())
