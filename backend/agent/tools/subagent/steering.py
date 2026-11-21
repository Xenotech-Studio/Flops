"""Native steering routing for Codex, AGY and Claude; others keep the busy contract."""
from __future__ import annotations

from typing import Any

CAPABILITY = "executor.codex.steer.v1"
QUOTA_CAPABILITY = "executor.codex.quota.v1"
AGY_CAPABILITY = "executor.agy.steer_at_safe_boundary.v1"
CLAUDE_CAPABILITY = "executor.claude.steer.v1"


def prepare_codex_dispatch(exec_args: dict[str, Any], args: dict[str, Any], *,
                           message_id: str, legacy_busy: bool = False) -> dict[str, Any]:
    return {**exec_args, "_codex_control_v1": True,
            "message_id": str(args.get("message_id") or message_id),
            "_subagent_track": args.get("track"), "_legacy_exec_busy": legacy_busy}


def old_executor_busy(session_id: str, task_id: str) -> dict[str, Any]:
    return {"success": False, "ok": False, "agent_type": "codex", "session_id": session_id,
        "task_id": task_id, "error_code": "executor_upgrade_required",
        "required_capability": CAPABILITY, "delivery": {"status": "not_delivered"},
        "error": "当前执行端没有 Codex 原生 steering 控制通道。消息未送达；请保留现役任务，待它自然结束后更新执行端。"}


def prepare_agy_dispatch(exec_args: dict[str, Any], args: dict[str, Any], *, message_id: str,
                         legacy_busy: bool = False) -> dict[str, Any]:
    """Opt into the ACP owner.  ``accepted`` means local transport only."""
    return {**exec_args, "_agy_acp_control_v1": True,
            "message_id": str(args.get("message_id") or message_id),
            "_subagent_track": args.get("track"), "_legacy_exec_busy": legacy_busy}


def old_agy_busy(session_id: str, task_id: str) -> dict[str, Any]:
    return {"success": False, "ok": False, "agent_type": "agy", "session_id": session_id,
            "task_id": task_id, "error_code": "executor_upgrade_required",
            "required_capability": AGY_CAPABILITY, "delivery": {"status": "not_delivered"},
            "error": "该会话仍由旧版 AGY headless 进程写入；为避免双 writer，追加消息未送达。"}


def prepare_claude_dispatch(exec_args: dict[str, Any], args: dict[str, Any], *, message_id: str,
                            legacy_busy: bool = False) -> dict[str, Any]:
    """Route to the executor's single stream-json writer for this session.

    A busy session receives the message on the running writer's stdin; the
    executor reports ``queued`` until Claude echoes it, never ``delivered``.
    """
    return {**exec_args, "_claude_control_v1": True,
            "message_id": str(args.get("message_id") or message_id),
            "_subagent_track": args.get("track"), "_legacy_exec_busy": legacy_busy}
