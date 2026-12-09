"""A committed summary must not replace the input explicitly selected for replay."""
import asyncio
import logging
from uuid import uuid4

import pytest
import redis

from agent.conversation_system import compress, context_policy, flops_runner, session_ops
from agent.conversation_system.data import run_boundary
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.request_intent import parse_chat_request
from agent.conversation_system.store import save_merged_conversation
from agent.llm_system.codex_stream import CODEX_BACKEND_CONFIG
from agent.llm_system.responses_backend import build_responses_payload, chat_body_from_completion_kwargs
from flops_agent.engine.runtime import Runtime
from flops_agent.seams.compaction_store import CompactionRecord

MARKER = "synthetic turn to retry " * 100
OLD_TURN = "old turn " * 150
EARLIER = "synthetic earlier checkpoint"


@pytest.mark.parametrize("entry,checkpoint,reload_run", [
    ("direct", "none", False),
    ("continue", "valid", False),
    ("direct", "invalid", True),
])
def test_regenerate_retains_user_in_codex_input(request, monkeypatch, entry, checkpoint, reload_run):
    async def exercise():
        client = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket)
        uid, cid = "test-regeneration", uuid4().hex
        run_id = uuid4().hex
        conv_key = f"conversation:{uid}:{cid}"
        model = f"{uid}:codex/gpt-6.1-terra"
        db = FlopsDatabase(client)
        runtime = Runtime(database=db, session_class=FlopsSession)
        save_merged_conversation(client, conv_key, {
            "id": cid, "user_id": uid, "title": "fixture", "messages": [
                {"role": "user", "content": OLD_TURN},
                {"role": "assistant", "content": "old reply"},
                {"role": "user", "content": MARKER, "arrival": "trigger"},
                {"role": "assistant", "content": (
                    session_ops._USER_INTERRUPT_TRAILING_MARK if entry == "continue" else "old completion"
                )},
            ],
        })

        def commit_fixture_compactions():
            source = context_policy.load_windowed_conversation_for_compaction(client, uid, cid)
            context_policy.ensure(uid, cid, source, model)
            config, policy = compress.context_policy_config()
            for cut in ([3] if checkpoint == "none" else [2, 3]):
                current, active = context_policy.persistence.load(uid, cid)
                result, _, _ = context_policy._commit_windowed_compaction(
                    conversation=source, user_id=uid, conversation_id=cid, config=config,
                    policy=policy, state=current, record=CompactionRecord(
                        id=f"checkpoint-{cut}", covers_exclusive_end=cut,
                        summary_text=EARLIER if cut == 2 else "checkpoint covering the trigger",
                        supersedes=active.id if active else None,
                    ),
                    planned={"prev_end": active.covers_exclusive_end if active else 0,
                             "new_until": cut, "target_tokens": 10_000, "minimum_tail_tokens": 0},
                    messages=context_policy._prepare_windowed_messages(source["messages"], False),
                    boundary=None, fixed_overhead_tokens=0, send_safety=0,
                    trigger_reason="context_threshold", budget={},
                )
                assert result.startswith("ok:")

        await asyncio.to_thread(commit_fixture_compactions)

        session = await runtime.load_session(cid, owner_id=uid, create_if_missing=False)
        env = dict(session=session, meta=session.meta, store=None, redis_client=client,
                   user_id=uid, conversation_id=cid, log=logging.getLogger(__name__), log_prefix=lambda: "")
        body = {"continue_agent": True} if entry == "continue" else {"regenerate": True}
        intent = parse_chat_request(body, device_header=None)
        await asyncio.to_thread(session_ops.maybe_convert_continue_to_regenerate, intent, conv_key=conv_key, **env)
        assert intent.regenerate
        await asyncio.to_thread(session.rewind_to_latest_turn)
        unchanged = session_ops.apply_regenerate_edit(intent, session=session, meta=session.meta,
                                                      log=env["log"], log_prefix=env["log_prefix"])
        await asyncio.to_thread(session_ops.persist_rewound_history, unchanged_prefix_len=unchanged, **env)
        index = await asyncio.to_thread(session.index_of, session.rewind_anchor_id)
        assert index == 2
        run_boundary.record(user_id=uid, conversation_id=cid, run_id=run_id, messages=session.messages,
                            start_exclusive_end=index, trigger_kind="regenerate")
        target_id = session.messages[index]["_msg_id"]
        if reload_run:
            session = await runtime.load_session(cid, owner_id=uid, create_if_missing=False)
            assert await asyncio.to_thread(lambda: session.messages[index]["_msg_id"]) == target_id

        async def skip_usage(*args, **kwargs):
            pass

        async def forbid_compaction(**kwargs):
            pytest.fail("regenerate must not schedule compaction of its anchor")

        monkeypatch.setattr(flops_runner, "await_context_compaction_if_past_hard_limit", forbid_compaction)
        monkeypatch.setattr(flops_runner, "schedule_async_compaction_if_idle", forbid_compaction)
        monkeypatch.setattr(flops_runner, "get_litellm_model_and_kwargs",
                            lambda _: ("openai/gpt-6.1-terra", {}))

        runner = flops_runner.FlopsRunner.__new__(flops_runner.FlopsRunner)
        runner.__dict__.update(
            runtime=runtime, keys=None, session=session, chat_messages=session.messages,
            model_for_user=model, main_model_for_compress=model, user_id=uid, conversation_id=cid,
            request_id="test", request_start_time=0., chat_run_id=run_id, conv_key=conv_key, step=0,
            request_body={"internal_resume_run_id": run_id} if reload_run else body,
            regenerate=not reload_run, continue_agent=False, background_trigger=False,
            primary_cc=0, primary_tok=0, inject_zwsp_user_for_llm=False, reply_rescue=None, mark_timing=None,
            step_timings=None, thinking_strength_request=None, _step_system_content="fixture instructions",
            _step_system_token_layers={}, _model_tools=lambda: [], _publish_context_usage=skip_usage,
        )
        await runner._prepare_context_for_request()
        assert runner._regenerate_anchor == (index, target_id)
        durable_state, _ = context_policy.persistence.load(uid, cid)
        assert durable_state["tail_start"] == 3

        if checkpoint == "invalid":
            local_state = dict(session.meta["context_projection_state_v1"])
            local_state["summary_checkpoints"] = [
                {**cp, "prefix_sha256": "invalid"} if cp["covers_exclusive_end"] == 2 else cp
                for cp in local_state["summary_checkpoints"]
            ]
            session.meta["context_projection_state_v1"] = local_state

        kwargs = await runner._build_completion_kw(context_prepared=True)
        provider_body, _ = chat_body_from_completion_kwargs(kwargs, CODEX_BACKEND_CONFIG)
        payload, _ = build_responses_payload(provider_body, CODEX_BACKEND_CONFIG)
        user_texts = [part["text"] for item in payload["input"] if item.get("role") == "user"
                      for part in item["content"] if part["type"] == "input_text"]
        assert user_texts.count(MARKER) == 1
        assert any(text.startswith("old turn ") for text in user_texts) == (checkpoint != "valid")
        assert (EARLIER in payload["instructions"]) == (checkpoint == "valid")
        assert context_policy.persistence.load(uid, cid)[0] == durable_state

        with monkeypatch.context() as stale:
            stale.setattr(runner, "_regenerate_anchor", (index, "wrong-message-id"))
            with pytest.raises(flops_runner.PreflightError):
                await runner._build_completion_kw(context_prepared=True)

        with monkeypatch.context() as budget:
            budget.setattr(flops_runner, "context_wire_safe_tokens", lambda _: 1)
            with pytest.raises(flops_runner.PreflightError):
                await runner._build_completion_kw(context_prepared=True)

        next_turn = "synthetic next request"
        next_session = await runtime.load_session(cid, owner_id=uid, create_if_missing=False)
        await asyncio.to_thread(
            session_ops.append_user_message, parse_chat_request({"message": next_turn}, device_header=None),
            **{**env, "session": next_session, "meta": next_session.meta}, conv_key=conv_key,
        )
        await asyncio.to_thread(context_policy.ensure, uid, cid, next_session.meta, model)
        next_projection = compress.prepare_context_projection(next_session.meta, model_id=model)
        assert next_projection.tail_start == 3
        assert [row["content"] for row in next_projection.messages if row["role"] == "user"] == [next_turn]

    asyncio.run(exercise())


def test_rewind_records_selected_anchor_even_with_companions():
    target = {"role": "user", "_msg_id": "trigger", "content": "trigger"}
    companion = {"role": "user", "_msg_id": "attachment", "content": "attachment", "isMeta": True}
    event = {"role": "user", "_msg_id": "event", "content": "event", "isMeta": True,
             "kind": "task_event", "task_event": {"task_id": "fixture"}}
    assistant = {"role": "assistant", "_msg_id": "reply", "content": "reply"}
    session = FlopsSession("fixture", messages=[target, companion, event, assistant])
    session.rewind_to_user_message("trigger")
    assert session.rewind_anchor_id == "trigger"
    assert session.messages[-1]["_msg_id"] == "event"
    session.rewind_to_task_event(message_id="event")
    assert session.rewind_anchor_id == "event"
