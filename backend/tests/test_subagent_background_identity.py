"""Background identity across overlapping native submissions."""
from uuid import uuid4

import pytest
import redis

from agent.conversation_system import store
from agent.tools.subagent.data import record_codex_receipt


def test_same_session_start_continue_steer_share_background_identity():
    r = redis.Redis()
    user = f"test-{uuid4().hex}"
    parent = "test-parent"
    device = "test-device"

    def receipt(task, turn, sequence, *, session="native-session", finished=False):
        return record_codex_receipt(r, user, device, parent, {
            "session_id": session, "task_id": task, "turn_id": turn,
            "turn_sequence": sequence, "message_id": task,
            "delivery": {"status": "accepted"}, "subagent_track": "notify",
            "execution_status": "completed" if finished else "running",
        }, finished=finished)

    def active():
        return set(store.running_bg_task_ids_by_conversation_checked(r, user, [parent]).get(parent, []))

    receipt("start", "first", 1)
    original = active()
    receipt("continue", "second", 2)
    receipt("steer", "second", 2)
    assert active() == original
    receipt("other", "first", 1, session="other-session")
    store.add_running_bg_task(r, user, parent, "command-one")
    store.add_running_bg_task(r, user, parent, "command-two")
    assert len(active()) == 4
    receipt("start", "first", 1, finished=True)
    receipt("continue", "second", 2, finished=True)
    assert original <= active()
    receipt("steer", "second", 2, finished=True)
    receipt("continue", "second", 2)
    assert not original & active()
    assert len(active()) == 3
    assert store.get_subagent_session(r, user, "native-session")["status"] == "done"
    assert all(store.get_subagent_task_assoc(r, user, task)["completed"] for task in ("start", "continue", "steer"))
    assert [event["turn_id"] for event in store.drain_pending_task_events(r, user, parent)] == ["first", "second"]


def test_late_legacy_finish_does_not_replace_current_session_or_lose_notice(monkeypatch):
    import server

    r = redis.Redis()
    monkeypatch.setattr(server, "redis_client_user", r)
    user = f"test-{uuid4().hex}"
    session, parent, device = "legacy-session", "test-parent", "test-device"
    assoc = {"kind": "cursor", "track": "notify", "session_id": session,
             "spawner_conversation_id": parent, "device_id": device}
    for task in ("old", "new"):
        store.set_subagent_task_assoc(r, user, task, assoc)
        store.upsert_subagent_session(r, user, session, {**assoc, "task_id": task, "status": "running"})
        store.add_running_bg_task(r, user, parent, task)
    store.remove_running_bg_task(r, user, parent, "old")
    server._subagent_cli_task_finished_push(user, "old", assoc, {"status": "exited", "exit_code": 0})
    assert store.get_subagent_session(r, user, session)["task_id"] == "new"
    assert store.get_subagent_session(r, user, session)["status"] == "running"
    assert store.get_subagent_task_assoc(r, user, "old") == assoc
    store.remove_running_bg_task(r, user, parent, "new")
    server._subagent_cli_task_finished_push(user, "new", assoc, {"status": "failed", "exit_code": 1})
    assert store.get_subagent_session(r, user, session)["status"] == "failed"
    assert [evt["task_id"] for evt in store.drain_pending_task_events(r, user, parent)] == ["old", "new"]


@pytest.mark.asyncio
async def test_executor_poll_and_inbox_emit_the_same_logical_identity(monkeypatch):
    from unittest.mock import AsyncMock
    import server

    r = redis.Redis()
    monkeypatch.setattr(server, "redis_client_user", r)
    user = f"test-{uuid4().hex}"
    parent, device = "test-parent", "test-device"
    tasks = [
        {"kind": "subagent", "subagent_kind": "agy", "session_id": "same", "task_id": "older", "turn_sequence": 1},
        {"kind": "subagent", "subagent_kind": "agy", "session_id": "same", "task_id": "newer", "turn_sequence": 2},
        {"kind": "subagent", "subagent_kind": "codex", "session_id": "same", "task_id": "other-kind"},
        {"kind": "command", "task_id": "cmd", "command": "synthetic"},
    ]
    for task in tasks:
        task["conversation_id"] = parent
        tid = task["task_id"]
        store.add_running_bg_task(r, user, parent, tid)
        store.add_running_bg_task_device_index(r, user, device, parent, tid)
        store.remember_subagent_background(r, user, tid, device, parent, task.get("subagent_kind"), task.get("session_id"))
    monkeypatch.setattr(server, "_load_accessible_device", lambda *_: {})
    monkeypatch.setattr(server, "_executor_online_state", lambda *_: {"online": True})
    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", AsyncMock(return_value={"tasks": tasks}))
    poll = await server.list_local_executor_bg_tasks(device, running_only=True, user_id=user)
    assert poll["count"] == 3
    assert [task.get("execution_task_id", task["task_id"]) for task in poll["tasks"]] == ["newer", "other-kind", "cmd"]
    assert poll["tasks"][0]["task_id"] == poll["tasks"][0]["logical_task_id"]
    task_api = AsyncMock(side_effect=[{"tasks": tasks}, {"task": tasks[1]}])
    monkeypatch.setattr(server, "_load_accessible_device", lambda *_: {"capabilities": ["executor.task.detail"]})
    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", task_api)
    detail = await server.get_local_executor_bg_task_detail(device, poll["tasks"][0]["task_id"], user_id=user)
    assert detail["task"]["task_id"] == "newer"
    assert task_api.await_args.kwargs["arguments"]["task_id"] == "newer"
    task_api_legacy = AsyncMock(return_value={"tasks": tasks})
    monkeypatch.setattr(server, "_load_accessible_device", lambda *_: {})
    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", task_api_legacy)
    detail = await server.get_local_executor_bg_task_detail(device, poll["tasks"][0]["task_id"], user_id=user)
    assert detail["task"]["task_id"] == "newer"
    assert detail["log_tail_supported"] is False
    task_api_legacy.assert_awaited_once()
    identity = poll["tasks"][0]["logical_task_id"]
    assert set(store.running_bg_task_ids_by_conversation_checked(r, user, [parent])[parent]) == {
        identity, poll["tasks"][1]["logical_task_id"], "cmd",
    }

    emit = AsyncMock()
    monkeypatch.setattr(server, "_inbox_sse_notify_task_status", emit)
    await server._inbox_sse_notify_executor_task(user, parent, "newer", "running", device, "", None)
    store.remove_running_bg_task(r, user, parent, "older")
    await server._inbox_sse_notify_executor_task(user, parent, "older", "failed", device, "", 1)
    store.remove_running_bg_task(r, user, parent, "newer")
    await server._inbox_sse_notify_executor_task(user, parent, "newer", "exited", device, "", 0)
    await server._inbox_sse_notify_executor_task(user, parent, "older", "running", device, "", None)
    assert [(call.args[2], call.args[3]) for call in emit.await_args_list] == [
        (identity, "running"), (identity, "running"), (identity, "exited"),
    ]


@pytest.mark.asyncio
async def test_executor_bg_tasks_and_task_events_propagate_agy_titles_with_legacy_fallback(monkeypatch):
    from unittest.mock import AsyncMock
    import server

    r = redis.Redis()
    monkeypatch.setattr(server, "redis_client_user", r)
    user = f"test-{uuid4().hex}"
    parent, device = "test-parent", "test-device"

    # Redis already knows the title for an older-Core AGY session whose bg task row lacks title.
    store.upsert_subagent_session(
        r, user, "agy-legacy-titled",
        {"kind": "agy", "title": "来自会话记录的 AGY 标题", "title_source": "flops.explicit_title", "status": "running"},
    )
    tasks = [
        {
            "kind": "subagent", "subagent_kind": "agy", "session_id": "agy-new",
            "task_id": "t-agy-new", "conversation_id": parent,
            "title": "AGY 新标题", "title_source": "flops.explicit_title", "description": "AGY 新标题",
        },
        {
            "kind": "subagent", "subagent_kind": "agy", "session_id": "agy-legacy-titled",
            "task_id": "t-agy-legacy-titled", "conversation_id": parent,
            "description": "Antigravity ACP",
        },
        {
            "kind": "subagent", "subagent_kind": "agy", "session_id": "agy-legacy-untitled",
            "task_id": "t-agy-legacy-untitled", "conversation_id": parent,
            "description": "Antigravity ACP",
        },
        {
            "kind": "subagent", "subagent_kind": "codex", "session_id": "codex-1",
            "task_id": "t-codex-1", "conversation_id": parent,
            "title": "Codex 标题", "description": "codex 子 agent：旧摘要",
        },
    ]
    monkeypatch.setattr(server, "_load_accessible_device", lambda *_: {})
    monkeypatch.setattr(server, "_executor_online_state", lambda *_: {"online": True})
    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", AsyncMock(return_value={"tasks": tasks}))

    poll = await server.list_local_executor_bg_tasks(device, running_only=True, user_id=user)
    by_exec = {t.get("execution_task_id", t["task_id"]): t for t in poll["tasks"]}
    assert by_exec["t-agy-new"]["title"] == "AGY 新标题"
    assert by_exec["t-agy-new"]["description"] == "AGY 新标题"
    assert by_exec["t-agy-legacy-titled"]["title"] == "来自会话记录的 AGY 标题"
    assert by_exec["t-agy-legacy-titled"]["description"] == "来自会话记录的 AGY 标题"
    assert "title" not in by_exec["t-agy-legacy-untitled"]
    assert by_exec["t-agy-legacy-untitled"]["description"] == "Antigravity CLI"
    assert by_exec["t-codex-1"]["title"] == "Codex 标题"

    # Inbox task event label prefers explicit title and scrubs internal ACP placeholders.
    assert server._executor_task_event_label(
        {"kind": "subagent", "title": "AGY 标题", "description": "Antigravity ACP"}
    ) == "AGY 标题"
    assert server._executor_task_event_label(
        {"kind": "subagent", "title": "Codex 标题", "description": "codex 子 agent：prompt"}
    ) == "Codex 标题"
    assert server._executor_task_event_label(
        {"kind": "subagent", "description": "Antigravity ACP"}
    ) == "Antigravity CLI"
    assert server._executor_task_event_label(
        {"kind": "subagent", "title": "[encrypted title]", "description": "Antigravity ACP recovery"}
    ) == "Antigravity CLI"
    assert server._executor_task_event_label(
        {"kind": "command", "description": "Antigravity ACP"}
    ) == "Antigravity ACP"


@pytest.mark.parametrize("control", ["codex_control", "claude_control"])
def test_newest_terminal_survives_reordered_events_and_replay(control):
    r = redis.Redis()
    user = f"test-{uuid4().hex}"
    parent, device, session = "test-parent", "test-device", "native-session"
    older = {control: True, "session_id": session, "task_id": "old", "turn_id": "one",
             "turn_sequence": 1, "message_id": "one", "subagent_track": "notify",
             "delivery": {"status": "accepted"}, "execution_status": "running"}
    newer = {**older, "task_id": "new", "turn_id": "two", "turn_sequence": 2, "message_id": "two"}
    for event in (older, newer, {**newer, "execution_status": "failed"},
                  {**older, "execution_status": "completed"}, older, newer):
        record_codex_receipt(r, user, device, parent, event)
    assert not store.running_bg_task_ids_by_conversation_checked(r, user, [parent])
    latest = store.get_subagent_session(r, user, session)
    assert latest["task_id"] == "new"
    assert latest["status"] == "failed"
    assert store.get_subagent_task_assoc(r, user, "old")["status"] == "done"
    assert [event["turn_id"] for event in store.drain_pending_task_events(r, user, parent)] == ["two", "one"]


@pytest.mark.asyncio
async def test_disconnected_reap_normalizes_status_and_clears_legacy_id(monkeypatch):
    from unittest.mock import AsyncMock
    import server

    r = redis.Redis()
    monkeypatch.setattr(server, "redis_client_user", r)
    user = f"test-{uuid4().hex}"
    parent, device = "test-parent", "test-device"

    emit = AsyncMock()
    monkeypatch.setattr(server, "_inbox_sse_notify_task_status", emit)

    # Non-subagent command reaped after disconnect normalizes "disconnected" -> "exited".
    store.add_running_bg_task(r, user, parent, "cmd-1")
    store.add_running_bg_task_device_index(r, user, device, parent, "cmd-1")
    await server._reap_dead_bg_tasks_for_device(user, device, [(parent, "cmd-1")], reason="disconnect_grace_expired")
    assert [(call.args[2], call.args[3]) for call in emit.await_args_list] == [("cmd-1", "exited")]

    # Subagent task reaped after disconnect clears both legacy raw task_id and logical subagent:<hash>.
    emit.reset_mock()
    identity = store.remember_subagent_background(r, user, "raw-sub-1", device, parent, "codex", "sess-reap")
    store.add_running_bg_task(r, user, parent, "raw-sub-1")
    store.add_running_bg_task_device_index(r, user, device, parent, "raw-sub-1")
    await server._reap_dead_bg_tasks_for_device(user, device, [(parent, "raw-sub-1")], reason="pill_live_query_diff")
    assert [(call.args[2], call.args[3]) for call in emit.await_args_list] == [
        ("raw-sub-1", "exited"),
        (identity, "exited"),
    ]
