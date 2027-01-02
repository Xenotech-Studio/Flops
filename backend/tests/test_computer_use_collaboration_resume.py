"""End-to-end tests for direct paused-window-border collaboration decisions & dual-surface dedup.

Covers:
1. Window overlay click resolves suspended ask_user_question via atomic CAS -> spawns 1 resume run;
   subsequent chat /ask/answer is deduplicated (0 second resume).
2. Chat /ask/answer wins first -> subsequent window overlay click is deduplicated (already_resolved, 0 second resume).
3. Early window click before ask_user_question -> FlopsRunner.on_interaction_request consumes decision immediately without suspending.
4. Unrelated ask_user_question (missing or mismatched binding_id / device_id) is refused & untouched.
5. interrupted_dispatched=true carries strict no-blind-retry constraint into answers.
6. No pending run returns honest state='no_pending_run', resumed=False.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest


def _make_fake_redis(monkeypatch: pytest.MonkeyPatch) -> Any:
    import redis
    import server
    from infra import redis_clients

    # Root conftest.py redirects redis.Redis() to the isolated temporary sandbox redis-server
    client = redis.Redis(decode_responses=True)
    client.flushdb()
    monkeypatch.setattr(server, "redis_client_user", client)
    monkeypatch.setattr(redis_clients, "redis_client_user", client)
    return client


def _seed_conversation(redis_client: Any, user_id: str, cid: str) -> None:
    redis_client.set(
        f"conversation:{user_id}:{cid}",
        json.dumps({"id": cid, "user_id": user_id, "title": "CU Collab Test", "messages": []}),
    )


def test_window_overlay_resumes_suspended_ask_and_dedups_chat_card(monkeypatch: pytest.MonkeyPatch) -> None:
    import server
    from agent.conversation_system.interrupt_helpers import (
        record_cu_collab_pause,
        set_inflight_awaiting,
    )
    from agent.tools.sensitive.review import _get_ask_user_question_key  # pyright: ignore[reportPrivateUsage]

    r = _make_fake_redis(monkeypatch)
    uid = "u_cu_collab_1"
    cid = "conv_cu_collab_1"
    _seed_conversation(r, uid, cid)

    record_cu_collab_pause(
        r, uid, cid,
        device_id="mac_dev_1",
        binding_id="bind_win_a",
        run_id="run_1",
        interrupted_dispatched=True,
    )
    aq_key = _get_ask_user_question_key(uid, cid)
    r.set(
        aq_key,
        json.dumps({
            "status": "pending",
            "questions": [{"header": "协作选择", "question": "是否允许继续协作？"}],
            "tool_index": 0,
            "run_id": "run_1",
            "created_at": "2026-12-30T10:00:00+00:00",
            "cu_collab_device_id": "mac_dev_1",
            "cu_collab_binding_id": "bind_win_a",
            "cu_collab_interrupted_dispatched": True,
        }),
        ex=3600,
    )
    set_inflight_awaiting(r, uid, cid, kind="ask_user_question", run_id="run_1", created_at="2026-12-30T10:00:00+00:00")

    spawned_runs: List[Dict[str, Any]] = []
    sse_notifies: List[Dict[str, Any]] = []

    async def fake_spawn(user_id: str, conversation_id: str, k_conv_wire: Any, k_agent_wire: Any, *, answers: Any = None) -> None:
        spawned_runs.append({
            "user_id": user_id,
            "conversation_id": conversation_id,
            "answers": answers,
        })

    async def fake_sse(user_id: str, conversation_id: str, awaiting: bool, *, kind: str = "", reason: str = "") -> None:
        sse_notifies.append({"user_id": user_id, "conversation_id": conversation_id, "awaiting": awaiting, "kind": kind, "reason": reason})

    monkeypatch.setattr(server, "_spawn_user_interaction_resume_run", fake_spawn)
    monkeypatch.setattr(server, "_inbox_sse_notify_conversation_awaiting_user", fake_sse)
    monkeypatch.setattr(server, "SUSPEND_RESUME_USER_INPUT", True)

    async def _run() -> None:
        # 1. Window overlay click wins CAS -> spawns 1 resume run with no-blind-retry answer!
        res = await server.submit_computer_use_collaboration_decision(
            cid,
            {
                "device_id": "mac_dev_1",
                "binding_id": "bind_win_a",
                "decision": "allow_for_binding",
                "interrupted_dispatched": True,
                "source": "window_overlay",
            },
            user_id=uid,
            x_flops_device_id="mac_dev_1",
        )
        await asyncio.sleep(0)
        assert res["ok"] is True
        assert res["matched_pending_ask"] is True
        assert res["resumed"] is True
        assert res["already_resolved"] is False
        assert len(spawned_runs) == 1
        ans0 = spawned_runs[0]["answers"][0]
        assert ans0["source"] == "window_overlay"
        assert ans0["decision"] == "allow_for_binding"
        assert ans0["interrupted_dispatched"] is True
        assert "严禁盲目重试" in ans0["answer"]
        assert any(n["awaiting"] is False for n in sse_notifies)

        # 2. Late chat card click on /ask/answer MUST deduplicate (0 second resume run!)
        chat_res = await server.submit_ask_user_question_answer(
            cid,
            {"answers": [{"header": "协作选择", "question": "是否允许继续协作？", "answer": "允许"}]},
            user_id=uid,
            x_flops_device_id="web_1",
        )
        await asyncio.sleep(0)
        assert chat_res["ok"] is True
        assert chat_res.get("message") == "already resolved"
        assert len(spawned_runs) == 1, "Chat card MUST NOT trigger a second resume run!"

    asyncio.run(_run())


def test_chat_card_first_dedups_late_window_overlay_click(monkeypatch: pytest.MonkeyPatch) -> None:
    import server
    from agent.conversation_system.interrupt_helpers import record_cu_collab_pause
    from agent.tools.sensitive.review import _get_ask_user_question_key  # pyright: ignore[reportPrivateUsage]

    r = _make_fake_redis(monkeypatch)
    uid = "u_cu_collab_2"
    cid = "conv_cu_collab_2"
    _seed_conversation(r, uid, cid)

    record_cu_collab_pause(r, uid, cid, device_id="mac_dev_2", binding_id="bind_win_b", run_id="run_2")
    aq_key = _get_ask_user_question_key(uid, cid)
    r.set(
        aq_key,
        json.dumps({
            "status": "pending",
            "questions": [{"header": "协作选择", "question": "是否继续？"}],
            "tool_index": 0,
            "run_id": "run_2",
            "created_at": "2026-12-30T10:05:00+00:00",
            "cu_collab_device_id": "mac_dev_2",
            "cu_collab_binding_id": "bind_win_b",
            "cu_collab_interrupted_dispatched": False,
        }),
        ex=3600,
    )

    spawned: List[Any] = []

    async def fake_spawn(*args: Any, **kwargs: Any) -> None:
        spawned.append((args, kwargs))

    async def fake_sse(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(server, "_spawn_user_interaction_resume_run", fake_spawn)
    monkeypatch.setattr(server, "_inbox_sse_notify_conversation_awaiting_user", fake_sse)
    monkeypatch.setattr(server, "SUSPEND_RESUME_USER_INPUT", True)

    async def _run() -> None:
        # Chat wins first
        chat_res = await server.submit_ask_user_question_answer(
            cid,
            {"answers": [{"header": "协作选择", "question": "是否继续？", "answer": "停止并解绑"}]},
            user_id=uid,
            x_flops_device_id="web_2",
        )
        await asyncio.sleep(0)
        assert chat_res["ok"] is True
        assert len(spawned) == 1

        # Window click arrives 100ms later -> deduplicated!
        ov_res = await server.submit_computer_use_collaboration_decision(
            cid,
            {"device_id": "mac_dev_2", "binding_id": "bind_win_b", "decision": "allow_for_binding"},
            user_id=uid,
            x_flops_device_id="mac_dev_2",
        )
        await asyncio.sleep(0)
        assert ov_res["ok"] is True
        assert ov_res["already_resolved"] is True
        assert ov_res["resumed"] is False
        assert len(spawned) == 1, "Late window click MUST NOT spawn a second resume run!"

    asyncio.run(_run())


def test_unrelated_ask_user_question_is_refused_and_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    import server
    from agent.tools.sensitive.review import _get_ask_user_question_key  # pyright: ignore[reportPrivateUsage]

    r = _make_fake_redis(monkeypatch)
    uid = "u_cu_collab_3"
    cid = "conv_cu_collab_3"
    _seed_conversation(r, uid, cid)

    # An ordinary unrelated ask_user_question (no cu_collab_binding_id)
    aq_key = _get_ask_user_question_key(uid, cid)
    r.set(
        aq_key,
        json.dumps({
            "status": "pending",
            "questions": [{"header": "部署环境", "question": "发到 staging 还是 prod？"}],
            "tool_index": 0,
            "run_id": "run_unrelated",
            "created_at": "2026-12-30T10:10:00+00:00",
        }),
        ex=3600,
    )

    spawned: List[Any] = []

    async def fake_spawn(*args: Any, **kwargs: Any) -> None:
        spawned.append((args, kwargs))

    monkeypatch.setattr(server, "_spawn_user_interaction_resume_run", fake_spawn)

    async def _run() -> None:
        res = await server.submit_computer_use_collaboration_decision(
            cid,
            {"device_id": "mac_dev_3", "binding_id": "bind_win_x", "decision": "allow_for_binding"},
            user_id=uid,
            x_flops_device_id="mac_dev_3",
        )
        assert res["ok"] is False
        assert res["error_code"] == "unrelated_pending_question"
        assert res["resumed"] is False
        assert spawned == []

        # Original unrelated ask_user_question MUST still be pending and unmodified!
        stored = json.loads(r.get(aq_key))
        assert stored["status"] == "pending"
        assert stored["questions"][0]["header"] == "部署环境"

    asyncio.run(_run())


def test_early_window_click_before_ask_user_question_resolves_in_runner_without_suspend(monkeypatch: pytest.MonkeyPatch) -> None:
    import server
    from agent.conversation_system.flops_runner import FlopsRunner
    from agent.conversation_system.interrupt_helpers import record_cu_collab_pause
    from flops_agent.engine.interaction import InteractionRequest

    r = _make_fake_redis(monkeypatch)
    uid = "u_cu_collab_4"
    cid = "conv_cu_collab_4"
    _seed_conversation(r, uid, cid)

    record_cu_collab_pause(
        r, uid, cid,
        device_id="mac_dev_4",
        binding_id="bind_early_1",
        run_id="run_early_1",
        interrupted_dispatched=False,
    )

    async def _run() -> None:
        # User clicks "允许 AI 继续协作" on window border BEFORE LLM even emits ask_user_question!
        res = await server.submit_computer_use_collaboration_decision(
            cid,
            {"device_id": "mac_dev_4", "binding_id": "bind_early_1", "decision": "allow_for_binding"},
            user_id=uid,
            x_flops_device_id="mac_dev_4",
        )
        assert res["ok"] is True
        assert res["state"] == "early_resolved"
        assert res["resumed"] is False

        # Now FlopsRunner receives ask_user_question -> MUST consume early click and return answered directly!
        fake_runner = SimpleNamespace(
            user_id=uid,
            conversation_id=cid,
            chat_run_id="run_early_1",
            bridge_subagent_ctx=None,
        )
        req = InteractionRequest(
            kind="ask_user_question",
            payload={"questions": [{"header": "协作", "question": "是否继续？"}]},
        )
        out = await FlopsRunner.on_interaction_request(fake_runner, None, 0, req)  # type: ignore[arg-type]
        assert isinstance(out, dict)
        assert out["success"] is True
        assert out["status"] == "answered"
        assert out["resolved_by"] == "window_overlay"
        assert out["answers"][0]["decision"] == "allow_for_binding"

        # And no_pending_run returns cleanly without faking resume
        res_none = await server.submit_computer_use_collaboration_decision(
            cid,
            {"device_id": "mac_dev_4", "binding_id": "bind_early_1", "decision": "allow_for_binding"},
            user_id=uid,
            x_flops_device_id="mac_dev_4",
        )
        assert res_none["ok"] is True
        assert res_none["state"] == "no_pending_run"
        assert res_none["resumed"] is False

    asyncio.run(_run())


def test_window_observe_requires_user_choice_records_cu_collab_pause_for_overlay_click() -> None:
    """When local_computer_window_observe returns requires_user_choice=True (paused_for_human),
    FlopsRunner must also record cu_collab_pause so the subsequent ask_user_question binds
    cu_collab_binding_id for window-overlay button clicks."""
    from pathlib import Path

    runner_src = (
        Path(__file__).resolve().parents[1]
        / "agent"
        / "conversation_system"
        / "flops_runner.py"
    ).read_text(encoding="utf-8")
    assert 'tool_name in ("local_computer_window_action", "local_computer_window_observe")' in runner_src
    assert 'result.get("requires_user_choice") is True' in runner_src
