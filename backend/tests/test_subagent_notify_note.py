"""Immediate dispatch replies retain query hints and explain notify delivery."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from test_subagent_models import functions


NOTICE = "无需等待；你可以继续完成后续工作，或结束本轮对话。任务完成后会主动通知。"
OPERATIONS = ("subagent_start", "subagent_continue")
MODES = [(kind, track) for kind in ("claude", "cursor", "codex")
         for track in ("notify", "none", "sync")] + [("flops", "notify"), ("flops", "none")]


@pytest.fixture
def reply():
    # Load the real return boundary without server startup/configuration/key reads.
    routing = functions("backend/agent/tools/tool_routing.py", ["_subagent_track", "_subagent_agent_type"])

    def run(original, kind="codex", track="notify", operation="subagent_start"):
        inner = AsyncMock(return_value=deepcopy(original))
        server = functions("server.py", ["_execute_via_executor"], {
            "_execute_via_executor_inner": inner,
            "_subagent_track": routing._subagent_track,
            "_subagent_agent_type": routing._subagent_agent_type,
        })
        result = asyncio.run(server._execute_via_executor(
            None, function_name=operation, arguments={"agent_type": kind, "track": track},
            tool_domains=["/tools/subagent"], user_id="test-notify-note-user",
            conversation_id="test-notify-note-parent",
        ))
        inner.assert_awaited_once()
        return result

    return run


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("kind,track", MODES)
def test_dispatch_note_preserves_fields_and_query_instructions(reply, operation, kind, track):
    original = {"agent_type": kind, "session_id": "test-session"}
    if kind == "flops":
        original.update(success=True, status="spawned", track=track,
                        authorization="not_required", authorized_at=None, agent_key_source="not_needed")
        if operation == "subagent_start":
            original.update(child_conversation_id="test-session", note=(
                "本次操作无需用户授权。已异步开启 Flops 子 agent 对话；它会在后台自己跑。"
                + ("完成后会主动通知你。" if track == "notify"
                   else "你可用 subagent_get_session 主动查它的状态/结果。")))
        else:
            original.update(tool_name=operation, access="plaintext_own",
                            note="本次操作无需用户授权。已把消息投给目标 Flops 对话并唤醒它继续跑。")
    elif track == "sync":
        original.update(ok=True, exit_code=0, stdout="Task complete")
    else:
        original.update(ok=True, background=True, task_id="test-task", pid=123,
                        cwd="/test-project", log_path="/tmp/test-subagent.log", device_id="test-device",
                        note=(f"{kind} 子 agent 已在后台独立运行（task_id=test-task），不占用本轮对话；"
                              "完成后经 task_finished 回收。期间可用 subagent_get_session 查 session_id=test-session。"))
    result = reply(original, kind, track, operation)
    expected = deepcopy(original)
    if track == "notify":
        expected["note"] += "\n" + NOTICE
    assert result == expected
    if track != "notify":
        assert "主动通知" not in result.get("note", "")


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("note", [None, "稍后会随 task_started/task_finished 补上，届时用 task_id 关联即可。"])
def test_cli_pending_session_still_explains_notification(reply, operation, note):
    original = {"ok": True, "background": True, "task_id": "test-task", "session_id_pending": True}
    if note is not None:
        original["note"] = note
    result = reply(original, operation=operation)
    assert result == {**original, "note": (note + "\n" if note else "") + NOTICE}


@pytest.mark.parametrize("track", ["notify", "none"])
def test_flops_deduplicated_start_keeps_original_note(reply, track):
    original = {"success": True, "agent_type": "flops", "session_id": "test-session",
                "track": track, "status": "spawned", "deduped": True,
                "note": "近 60s 内已用相同委托开过一个 Flops 子 agent，复用它（未重复新建）。"}
    expected = {**original, "note": original["note"] + ("\n" + NOTICE if track == "notify" else "")}
    assert reply(original, "flops", track) == expected


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("kind,original", [
    ("codex", {"success": False, "error": "executor offline", "task_id": "test-task"}),
    ("codex", {"ok": False, "error": "spawn failed", "task_id": "test-task"}),
    ("codex", {"ok": True, "success": False, "error": "refused", "task_id": "test-task"}),
    ("codex", {"success": True, "ok": False, "error": "refused", "task_id": "test-task"}),
    ("codex", {"ok": True, "session_id": "test-session", "exit_code": 0, "stdout": "Legacy sync reply"}),
    ("flops", {"success": False, "status": "spawned", "track": "notify", "error": "spawn failed"}),
    ("flops", {"success": True, "status": "authorization_pending", "track": "notify", "note": "等待授权。"}),
    ("flops", {"success": True, "status": "spawned", "track": "none", "note": "已把消息投给目标 Flops 对话。"}),
    ("flops", {"success": True, "status": "spawned", "track": None, "note": "已把消息投给目标 Flops 对话。"}),
])
def test_non_notify_dispatches_and_failures_are_unchanged(reply, operation, kind, original):
    assert reply(original, kind, operation=operation) == original


def test_session_query_is_unchanged_even_with_task_id(reply):
    original = {"ok": True, "task_id": "test-task", "session_id": "test-session", "note": "查询结果。"}
    assert reply(original, operation="subagent_get_session") == original
