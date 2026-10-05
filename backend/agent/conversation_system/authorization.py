"""跨对话工具的授权来源字段；决策结果与凭证来源保持各自原有语义。"""

from typing import Any, Dict, Optional


AUTHZ_NOT_REQUIRED = "not_required"
AUTHZ_PRE_EXISTING = "pre_existing"
AUTHZ_JUST_GRANTED = "just_granted"

AUTHZ_NOTE: Dict[str, str] = {
    AUTHZ_NOT_REQUIRED: "本次操作不需要用户授权，没有新弹授权卡。",
    AUTHZ_PRE_EXISTING: "本次用的是**此前**用户已批准并被记住的授权凭证——这次没有新弹授权卡，用户没被打扰。",
    AUTHZ_JUST_GRANTED: "**用户刚刚为本次调用点了允许**，授权流程已完整走完一遍（不是你本来就有权）。请直接据此继续，不要重复发起授权或重复本操作。",
}


def authz_note(authorization: str) -> str:
    return AUTHZ_NOTE.get(authorization, "")


def authorization_fields(
    authorization: str, authorized_at: Optional[str] = None,
) -> Dict[str, Any]:
    """始终返回同一组字段。无需授权或历史凭证没有批准时间时用 null，不能编造时刻。

    just_granted 的时间由续起收口从批准记录 resolved_at 补齐；旧记录缺时间也用 null。
    失败或待决路径不套此字段组；标题拒绝后仍成功返回已有可见列表时描述已有访问来源。
    """
    return {"authorization": authorization, "authorized_at": authorized_at or None}


def stamp_granted(result: Dict[str, Any], resolved_at: Any) -> None:
    """仅供持有 approved 决策记录的续起收口调用，同时纠正重跑工具的旧来源文案。"""
    result.update(authorization_fields(AUTHZ_JUST_GRANTED, str(resolved_at or "").strip()))
    note = str(result.get("note") or "")
    for prefix in AUTHZ_NOTE.values():
        if note.startswith(prefix):
            note = note[len(prefix):]
            break
    result["note"] = authz_note(AUTHZ_JUST_GRANTED) + note
