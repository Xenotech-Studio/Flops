"""End-to-end backend projection, sanitization, notification survival, and non-regression tests for Codex subscription quota."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))


@pytest.fixture
def product(monkeypatch):
    import server
    from redis import Redis
    from infra import redis_clients
    from agent.tools import executor_routing
    from agent.conversation_system.chatv2_state_impl import ChatV2RunStore

    r = Redis(db=7, decode_responses=True)
    monkeypatch.setattr(server, "redis_client_user", r)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(executor_routing, "redis_client_user", r)
    monkeypatch.setattr(server, "_chatv2_store", ChatV2RunStore(r))
    monkeypatch.setattr(server, "_wake_spawner_for_subagent", AsyncMock())
    monkeypatch.setattr(server, "_inbox_sse_notify_task_status", AsyncMock())
    return server, r, "test-quota-" + uuid.uuid4().hex


def _sample_quota(status: str = "ok", *, stale: bool = False, extra_unsafe: bool = False) -> dict:
    q = {
        "provider": "codex",
        "kind": "subscription_rate_limits",
        "status": status,
        "stale": stale,
        "source": "account/rateLimits/read" if status == "ok" else "account/rateLimits/updated",
        "observed_at": "2026-11-21T10:00:00Z" if status in ("ok", "stale") else None,
        "queried_at": "2026-11-21T10:05:00Z",
        "plan_type": "pro",
        "ordinary_usage_allowed": True,
        "windows": (
            [
                {
                    "bucket": "primary",
                    "limit_id": "codex",
                    "limit_name": "Codex",
                    "used_percent": 28,
                    "remaining_percent": 72,
                    "window_duration_mins": 300,
                    "resets_at": 1763740800,
                    "resets_at_iso": "2025-11-21T16:00:00Z",
                },
                {
                    "bucket": "secondary",
                    "limit_id": "codex",
                    "limit_name": "Codex",
                    "used_percent": 11,
                    "remaining_percent": 89,
                    "window_duration_mins": 10080,
                    "resets_at": 1764288000,
                    "resets_at_iso": "2025-11-28T00:00:00Z",
                },
            ]
            if status in ("ok", "stale")
            else []
        ),
    }
    if status != "ok":
        q["error_code"] = "rate_limits_read_timeout"
        q["reason"] = "Bearer tok_secret_123 timed out"
    if extra_unsafe:
        q["accountId"] = "acct-private"
        q["email"] = "private@example.com"
        q["access_token"] = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig"
        q["monthly_quota"] = 999
        q["windows"].append({"bucket": "monthly", "used_percent": 0})
        q["windows"].append({"bucket": "primary", "used_percent": None})
    return q


def test_sanitizer_whitelists_redacts_and_formats_all_states():
    from agent.tools.subagent.quota import (
        format_codex_subscription_quota_line,
        sanitize_codex_subscription_quota,
        unsupported_codex_subscription_quota,
    )

    clean = sanitize_codex_subscription_quota(_sample_quota("stale", stale=True, extra_unsafe=True))
    assert clean is not None
    assert "accountId" not in clean and "email" not in clean and "access_token" not in clean and "monthly_quota" not in clean
    assert len(clean["windows"]) == 2
    assert "tok_secret_123" not in clean["reason"] and "[redacted]" in clean["reason"]

    ok_line = format_codex_subscription_quota_line(_sample_quota("ok"))
    assert ok_line is not None
    assert "Codex 订阅额度" in ok_line and "已用 28%" in ok_line and "剩余 72%" in ok_line and "5h" in ok_line and "7d" in ok_line

    stale_line = format_codex_subscription_quota_line(clean)
    assert stale_line is not None
    assert "stale" in stale_line and "2026-11-21T10:00:00Z" in stale_line

    unknown_line = format_codex_subscription_quota_line(_sample_quota("unknown", stale=True))
    assert unknown_line is not None
    assert "未知" in unknown_line and "0%" not in unknown_line

    unsup_line = format_codex_subscription_quota_line(
        unsupported_codex_subscription_quota("legacy_exec", "legacy_exec_unsupported", "legacy exec")
    )
    assert unsup_line is not None
    assert "未支持" in unsup_line and "0%" not in unsup_line

    assert sanitize_codex_subscription_quota({"provider": "claude", "status": "ok"}) is None


def test_end_to_end_core_to_server_notification_survival_and_turn_isolation(product, tmp_path, monkeypatch):
    """Run real Core CodexSessions + BgTaskRegistry -> server._receive_codex_task_event -> task_events rendering."""
    monkeypatch.setenv("FLOPS_SUBAGENT_TITLE_DIR", str(tmp_path / "titles"))
    server, r, user = product
    from agent.conversation_system.task_events import render_task_events_as_messages

    sys.path.insert(0, str(ROOT / "FlopsDesktop"))
    spec = importlib.util.spec_from_file_location(
        "core_quota_fakes",
        ROOT / "FlopsDesktop/python_core/tests/test_codex_quota.py",
    )
    assert spec and spec.loader
    fakes = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fakes)

    from python_core.executor.bg_task_registry import BgTaskRegistry
    from python_core.executor import result_outbox
    from python_core.executor.codex_sessions import CodexSessions

    outbox = result_outbox.ResultOutbox(tmp_path / "outbox.sqlite")
    monkeypatch.setattr(result_outbox, "get_outbox", lambda: outbox)
    registry = BgTaskRegistry()
    emitted: list[dict] = []
    registry.set_async_event_sender(lambda payload: emitted.append(dict(payload)))

    fakes.QuotaFakeRPC.instances = []
    manager = CodexSessions(
        "fake",
        registry,
        tmp_path / "controller",
        factory=fakes.QuotaFakeRPC,
        probe=lambda _: {"account_rate_limits_read": True},
        idle_seconds=1000,
    )
    try:
        context = {"user_id": user, "device_id": "test-device", "conversation_id": "test-parent"}
        started = manager.run(
            {"prompt": "run bg task", "message_id": "m1", "background": True, "_subagent_track": "notify"},
            context,
            task_id="task-e2e-1",
            cwd=str(tmp_path),
        )
        rpc = fakes.QuotaFakeRPC.instances[0]
        rpc.finish()
        deadline = asyncio.get_event_loop_policy()
        del deadline
        for _ in range(200):
            if any(ev.get("type") == "task_finished" and ev.get("task_id") == "task-e2e-1" for ev in emitted):
                break
            import time
            time.sleep(0.01)

        finished_frame = next(ev for ev in emitted if ev.get("type") == "task_finished" and ev.get("task_id") == "task-e2e-1")
        assert finished_frame["subscription_quota"]["status"] == "ok"
        assert finished_frame["subscription_quota"]["windows"][0]["used_percent"] == 24

        websocket = SimpleNamespace(send_json=AsyncMock())
        asyncio.run(server._receive_codex_task_event(websocket, user, "test-device", dict(finished_frame)))

        # Verify survival in Redis session, task receipt, and pending_task_events notification
        sess = json.loads(r.get(f"subagent_session:{user}:{started['session_id']}"))
        task_rec = json.loads(r.get(f"subagent_task:{user}:task-e2e-1"))
        assert sess["subscription_quota"]["windows"][0]["used_percent"] == 24
        assert task_rec["subscription_quota"]["windows"][0]["used_percent"] == 24

        raw_events = [json.loads(x) for x in r.lrange(f"pending_task_events:{user}:test-parent", 0, -1)]
        assert len(raw_events) == 1
        assert raw_events[0]["subscription_quota"]["windows"][0]["used_percent"] == 24

        # Verify survival through render_task_events_as_messages (isMeta content + task_event metadata)
        rendered = render_task_events_as_messages(raw_events, arrival="trigger")
        assert len(rendered) == 1
        assert rendered[0]["task_event"]["subscription_quota"]["windows"][0]["used_percent"] == 24
        assert "Codex 订阅额度" in rendered[0]["content"]
        assert "已用 24%" in rendered[0]["content"]

        # Starting Turn 2 clears Turn 1's quota from the running session row, while task-e2e-1 retains it
        started2 = manager.run(
            {"prompt": "turn 2", "message_id": "m2", "resume_session_id": started["session_id"], "background": True, "_subagent_track": "none"},
            context,
            task_id="task-e2e-2",
            cwd=str(tmp_path),
        )
        started2_frame = next(ev for ev in emitted if ev.get("type") == "task_started" and ev.get("task_id") == "task-e2e-2")
        asyncio.run(server._receive_codex_task_event(websocket, user, "test-device", dict(started2_frame)))
        sess_running = json.loads(r.get(f"subagent_session:{user}:{started['session_id']}"))
        assert "subscription_quota" not in sess_running
        assert json.loads(r.get(f"subagent_task:{user}:task-e2e-1"))["subscription_quota"]["windows"][0]["used_percent"] == 24

        # Finishing Turn 2 (track=none) stores quota in Redis without pushing a second notification
        rpc.finish()
        for _ in range(200):
            if any(ev.get("type") == "task_finished" and ev.get("task_id") == "task-e2e-2" for ev in emitted):
                break
            import time
            time.sleep(0.01)
        fin2 = next(ev for ev in emitted if ev.get("type") == "task_finished" and ev.get("task_id") == "task-e2e-2")
        asyncio.run(server._receive_codex_task_event(websocket, user, "test-device", dict(fin2)))
        assert r.llen(f"pending_task_events:{user}:test-parent") == 1
        assert json.loads(r.get(f"subagent_task:{user}:task-e2e-2"))["subscription_quota"]["status"] == "ok"
    finally:
        manager.close_idle()
        registry._shutdown_event.set()
        outbox.close()


def test_old_executor_and_legacy_exec_explicitly_mark_unsupported_and_preserve_claude_agy(product, monkeypatch):
    server, r, user = product
    from agent.tools.subagent.steering import CAPABILITY, CLAUDE_CAPABILITY, QUOTA_CAPABILITY

    device, conv = "test-device", "test-parent"
    r.set(f"conversation:{user}:{conv}", json.dumps({}))
    monkeypatch.setattr(server, "_executor_online_state", lambda _: {"online": True})
    monkeypatch.setattr(server, "_resolve_executor_id", lambda *_: {"ok": True, "device_id": device})
    monkeypatch.setattr(server, "_augment_local_result_with_executor", lambda *a: None)
    monkeypatch.setattr(server, "_record_executor_memory_success", lambda **k: None)
    monkeypatch.setattr(server, "_stash_spawner_keys_for_subagent", lambda *a, **k: None)

    # 1. Old executor without executor.codex.quota.v1 (sync legacy exec)
    old_executor = {"device_id": device, "device_name": device, "capabilities": ["executor.codex.agent", "executor.subagent.title.v1"]}
    r.set(f"local_executor:{user}:{device}", json.dumps(old_executor))
    monkeypatch.setattr(server, "_list_online_local_executors", lambda _: [old_executor])
    monkeypatch.setattr(
        server,
        "_send_run_tool_and_wait_stream",
        AsyncMock(return_value={"ok": True, "stdout": "done", "exit_code": 0, "session_id": "old-sid"}),
    )
    res_old = asyncio.run(
        server._execute_via_executor(
            None,
            function_name="subagent_start",
            arguments={"agent_type": "codex", "prompt": "hi", "title": "Old exec", "device_id": device, "track": "sync"},
            tool_domains=["/tools/subagent"],
            user_id=user,
            conversation_id=conv,
        )
    )
    assert res_old["ok"] is True
    assert res_old["subscription_quota"]["status"] == "unsupported"
    assert res_old["subscription_quota"]["source"] == "old_executor"
    assert res_old["subscription_quota"]["error_code"] == "executor_upgrade_required"

    # 2. Old codex_control executor finishing a background task without subscription_quota
    ws = SimpleNamespace(send_json=AsyncMock())
    old_ctrl_done = {
        "task_id": "old-ctrl-task",
        "session_id": "old-ctrl-sid",
        "turn_id": "turn-1",
        "turn_sequence": 1,
        "codex_control": True,
        "subagent_kind": "codex",
        "subagent_track": "notify",
        "conversation_id": conv,
        "delivery": {"status": "accepted"},
        "message_id": "m-old",
        "message_ids": ["m-old"],
        "execution_status": "completed",
        "ok": True,
        "agent_ok": True,
        "type": "task_finished",
        "result_text": "completed ok",
    }
    asyncio.run(server._receive_codex_task_event(ws, user, device, dict(old_ctrl_done)))
    ev_old_ctrl = json.loads(r.lindex(f"pending_task_events:{user}:{conv}", -1))
    assert ev_old_ctrl["subscription_quota"]["status"] == "unsupported"
    assert ev_old_ctrl["subscription_quota"]["source"] == "old_executor"

    # 3. Legacy non-codex_control background completion (_subagent_cli_task_finished_push) for Codex
    server._subagent_cli_task_finished_push(
        user,
        "legacy-bg-task",
        {"session_id": "legacy-bg-sid", "kind": "codex", "track": "notify", "spawner_conversation_id": conv, "device_id": device},
        {"status": "exited", "exit_code": 0, "result_text": "legacy done"},
    )
    ev_legacy_bg = json.loads(r.lindex(f"pending_task_events:{user}:{conv}", -1))
    assert ev_legacy_bg["subscription_quota"]["status"] == "unsupported"
    assert json.loads(r.get(f"subagent_session:{user}:legacy-bg-sid"))["subscription_quota"]["status"] == "unsupported"

    # 4. Modern executor sync codex strips unsafe fields from subscription_quota
    modern_executor = {
        "device_id": device,
        "device_name": device,
        "capabilities": ["executor.codex.agent", "executor.subagent.title.v1", CAPABILITY, QUOTA_CAPABILITY, "executor.claude.agent", CLAUDE_CAPABILITY],
    }
    r.set(f"local_executor:{user}:{device}", json.dumps(modern_executor))
    monkeypatch.setattr(server, "_list_online_local_executors", lambda _: [modern_executor])
    monkeypatch.setattr(
        server,
        "_send_run_tool_and_wait_stream",
        AsyncMock(
            return_value={
                "ok": True,
                "codex_control": True,
                "task_id": "sync-modern",
                "session_id": "modern-sid",
                "turn_id": "turn-1",
                "turn_sequence": 1,
                "message_id": "m-sync",
                "message_ids": ["m-sync"],
                "delivery": {"status": "accepted"},
                "execution_status": "completed",
                "background": False,
                "stdout": "modern ok",
                "subscription_quota": _sample_quota("ok", extra_unsafe=True),
            }
        ),
    )
    res_modern = asyncio.run(
        server._execute_via_executor(
            None,
            function_name="subagent_start",
            arguments={"agent_type": "codex", "prompt": "hi", "title": "Modern sync", "device_id": device, "track": "sync"},
            tool_domains=["/tools/subagent"],
            user_id=user,
            conversation_id=conv,
        )
    )
    assert res_modern["subscription_quota"]["status"] == "ok"
    assert "email" not in res_modern["subscription_quota"]
    assert "accountId" not in res_modern["subscription_quota"]

    # 5. Claude and AGY are completely unaffected (no subscription_quota ever attached)
    claude_done = {
        "task_id": "claude-task-1",
        "session_id": "claude-sid-1",
        "turn_id": "claude-turn-1",
        "turn_sequence": 1,
        "claude_control": True,
        "subagent_kind": "claude",
        "subagent_track": "notify",
        "conversation_id": conv,
        "delivery": {"status": "accepted"},
        "message_id": "m-claude",
        "message_ids": ["m-claude"],
        "execution_status": "completed",
        "ok": True,
        "agent_ok": True,
        "type": "task_finished",
        "result_text": "claude ok",
        "subscription_quota": _sample_quota("ok"),  # even if injected, must be ignored for claude
    }
    asyncio.run(server._receive_codex_task_event(ws, user, device, dict(claude_done)))
    ev_claude = json.loads(r.lindex(f"pending_task_events:{user}:{conv}", -1))
    assert ev_claude["subagent_kind"] == "claude"
    assert "subscription_quota" not in ev_claude
    assert "subscription_quota" not in json.loads(r.get(f"subagent_session:{user}:claude-sid-1"))

    server._subagent_cli_task_finished_push(
        user,
        "agy-bg-task",
        {"session_id": "agy-bg-sid", "kind": "agy", "track": "notify", "spawner_conversation_id": conv, "device_id": device},
        {"status": "exited", "exit_code": 0, "result_text": "agy done", "subscription_quota": _sample_quota("ok")},
    )
    ev_agy = json.loads(r.lindex(f"pending_task_events:{user}:{conv}", -1))
    assert ev_agy["subagent_kind"] == "agy"
    assert "subscription_quota" not in ev_agy
    assert "subscription_quota" not in json.loads(r.get(f"subagent_session:{user}:agy-bg-sid"))
