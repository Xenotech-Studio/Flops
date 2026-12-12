"""重新生成（regenerate）的历史改写：把一件大事拆成有名字的小步骤。

原先这是 chat_stream 里一个 167 行的 if 分支，六件事糊在一起：解析参数、防误删
校验、定位截断点、回退、应用客户端编辑、重放工具包。每件事都不难，但连在一起
没人能一眼读懂，也没法单独测。

这里按步骤拆开，每个函数只做一件事、只依赖参数（不碰 server.py 的模块级状态），
因此可以独立单测。调用顺序见 ``prepare_regenerate_history``。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

from fastapi import HTTPException

from agent.conversation_system.message_normalize import (
    _append_conversation_attachment,  # pyright: ignore[reportPrivateUsage]
    _apply_regenerate_user_message_replace,  # pyright: ignore[reportPrivateUsage]
    _extend_slice_include_following_is_meta_user,  # pyright: ignore[reportPrivateUsage]
    _extract_text_from_message_content,  # pyright: ignore[reportPrivateUsage]
    _is_standalone_user_turn,  # pyright: ignore[reportPrivateUsage]
)

logger = logging.getLogger("server.regenerate_prep")


def parse_after_user_index(request: Dict[str, Any]) -> Optional[int]:
    """取 ``after_user_index``（0-based 第几条非 meta user 消息）。非法值当没传。"""
    raw = request.get("after_user_index")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def standalone_user_indices(messages: List[Dict[str, Any]]) -> List[int]:
    """messages 里所有"独立 user 回合"的下标（isMeta / 工具附属的 user 不算）。"""
    return [i for i, m in enumerate(messages) if _is_standalone_user_turn(m)]


def locate_target_user_index(
    messages: List[Dict[str, Any]], after_user_index: int
) -> Optional[int]:
    """第 ``after_user_index`` 条独立 user 回合在 messages 中的下标；越界返 None。"""
    idxs = standalone_user_indices(messages)
    if 0 <= after_user_index < len(idxs):
        return idxs[after_user_index]
    return None


def build_non_latest_confirm_detail(
    messages: List[Dict[str, Any]], after_user_index: int, latest_user_index: int
) -> Dict[str, Any]:
    """组装 409 的 detail：让客户端能弹出"会丢掉 N 条消息"的确认框。"""
    idx_target = locate_target_user_index(messages, after_user_index)
    idxs = standalone_user_indices(messages)
    target_text = (
        _extract_text_from_message_content(messages[idx_target].get("content") or "")
        if idx_target is not None
        else None
    )
    latest_text = (
        _extract_text_from_message_content(messages[idxs[-1]].get("content") or "")
        if idxs
        else None
    )
    msgs_to_drop = len(messages) - (idx_target + 1) if idx_target is not None else None
    return {
        "error": "non_latest_regenerate_requires_confirm",
        "message": (
            "Regenerate target 不是当前最新非 meta user 消息；"
            "继续会丢掉中间所有消息。客户端确认后请带 confirm_non_latest_regenerate=true 重试。"
        ),
        "after_user_index": after_user_index,
        "latest_user_index": latest_user_index,
        "target_preview": (target_text or "")[:120],
        "latest_preview": (latest_text or "")[:120],
        "messages_to_drop": msgs_to_drop,
        "user_messages_to_drop": (
            sum(1 for _m in messages[idx_target + 1:] if _is_standalone_user_turn(_m))
            if idx_target is not None
            else None
        ),
        "total_messages": len(messages),
    }


def guard_non_latest_regenerate(
    messages: List[Dict[str, Any]],
    after_user_index: Optional[int],
    request: Dict[str, Any],
    *,
    log_prefix: str = "",
) -> None:
    """防误删闸：target 不是最新一条独立 user 时要求客户端显式确认，否则 409。

    触发原因通常是前端 messages state 过期 / isMeta 计数口径与后端不一致；
    一旦放行就会真删掉中间所有消息，所以宁可让客户端弹确认再 retry
    （retry 时带 ``confirm_non_latest_regenerate`` 或 ``force_truncate``）。
    """
    if after_user_index is None or after_user_index < 0:
        return
    if request.get("confirm_non_latest_regenerate") or request.get("force_truncate"):
        return
    idxs = standalone_user_indices(messages)
    latest_user_index = len(idxs) - 1
    if after_user_index >= latest_user_index:
        return
    detail = build_non_latest_confirm_detail(messages, after_user_index, latest_user_index)
    logger.warning(
        f"{log_prefix}regenerate 非最新 user 命中安全闸: "
        f"after_user_index={after_user_index} latest={latest_user_index} "
        f"would_drop={detail['messages_to_drop']} target_preview={detail['target_preview'][:60]!r}"
    )
    raise HTTPException(status_code=409, detail=detail)


def truncate_to_user_index(
    messages: List[Dict[str, Any]], after_user_index: Optional[int]
) -> Tuple[List[Dict[str, Any]], bool]:
    """截断到第 ``after_user_index`` 条独立 user（含其后紧邻的 isMeta user）。

    返回 ``(截断后的 messages, 是否命中)``；越界 / 未传 → 原样返回 + False，
    由调用方回退到 :func:`truncate_to_last_user`。
    """
    if after_user_index is None or after_user_index < 0:
        return messages, False
    idx = locate_target_user_index(messages, after_user_index)
    if idx is None:
        return messages, False
    idx = _extend_slice_include_following_is_meta_user(messages, idx)
    return messages[: idx + 1], True


def truncate_to_last_user(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """回退路径：截断到最后一条非 meta user 消息（含其后紧邻的 isMeta user）。"""
    last_idx = None
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user" and not messages[i].get("isMeta"):
            last_idx = i
            break
    if last_idx is None:
        raise HTTPException(status_code=400, detail="No user message to regenerate from")
    last_idx = _extend_slice_include_following_is_meta_user(messages, last_idx)
    return messages[: last_idx + 1]


def title_from_user_message(message: Any) -> str:
    """把（可能是多模态的）user 消息压成 ≤50 字标题。"""
    if isinstance(message, str):
        return message[:50]
    text = _extract_text_from_message_content(message)
    if not text:
        parts = cast(List[Any], message) if isinstance(message, list) else []
        has_image = False
        for p in parts:
            if isinstance(p, dict) and cast(Dict[str, Any], p).get("type") == "image_url":
                has_image = True
                break
        text = "图片" if has_image else "新对话"
    return text[:50]


def apply_client_edit(
    messages: Sequence[Dict[str, Any]],
    message: Any,
    flops_attachment_meta: Any,
    flops_refs_meta: Any,
    *,
    active_device_id: Optional[str],
    meta: Dict[str, Any],
    meta_refs_override: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """把客户端改写过的 user 消息落到截断后的历史尾部（"编辑后重新生成"）。

    返回 ``(unchanged_prefix_len, new_title)``：
      unchanged_prefix_len —— 被改 user 的下标，其前的消息全未变（供落库快路径跳过重写）
      new_title —— 若编辑后全历史只剩一条 user，标题跟着更新；否则 None
    """
    edited_idx = _apply_regenerate_user_message_replace(
        cast(List[Dict[str, Any]], messages), message, flops_attachment_meta, flops_refs_meta,
        active_device_id=active_device_id,
        meta_refs_override=meta_refs_override,
    )
    for attachment in cast(List[Dict[str, Any]], flops_attachment_meta or []):
        _append_conversation_attachment(meta, url=attachment["url"], filename=attachment["filename"],
                                        mime_type=attachment.get("mime_type"), source="user")
    new_title = None
    seen_users = 0
    # Avoid scanning/decrypting unloaded prefix slots on windowed MessageList:
    # check loaded tail first, then use indexed SQLite COUNT on prefix if needed.
    from .message_list import MessageList
    if isinstance(messages, MessageList) and messages.is_windowed:
        for i in range(len(messages) - 1, messages.window_start - 1, -1):
            if _is_standalone_user_turn(messages.raw_at(i)):
                seen_users += 1
                if seen_users > 1:
                    break
        if seen_users <= 1 and messages.window_start > 0 and messages.base_head is not None and messages.conversation_id:
            from .data import message as _message_data
            slot = _message_data.canonical_slot_at_logical_index(
                messages.conversation_id,
                messages.window_start - 1,
                owner_id=messages.owner_id,
                canonical_count=messages.base_head.canonical_count,
            )
            if slot is not None:
                seen_users += _message_data.count_user_turns_in_db(
                    messages.conversation_id,
                    max_storage_index=slot[1],
                    owner_id=messages.owner_id,
                )
    else:
        for m in reversed(messages):
            if _is_standalone_user_turn(m):
                seen_users += 1
                if seen_users > 1:
                    break
    if seen_users == 1:
        new_title = title_from_user_message(message)
        meta["title"] = new_title
    return edited_idx, new_title
