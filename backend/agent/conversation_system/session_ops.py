"""会话输入操作 —— 一次 chat 调用对历史的写行为（端点按意图分派执行）。

**没有「贡献步」这种 API 概念**（用户定界）：端点看到的是意图分派 + 会话实体操作
（session.truncate_after / session.append / meta patch…），本模块只是这些操作的
实现集合。标题命名在框架 Session（第一条用户发言自动命名 + renamed 事实）；
续写口径的 ZWSP 占位由 Runner 起跑时自推导 —— 两者都不再跨层传递。

- ``maybe_convert_continue_to_regenerate`` —— continue 前置：剥打断尾注，剥出锚点
  则就地把 req 改写成 regenerate（含 req.body）
- ``append_user_message`` —— 新消息落历史（经 session.append，框架自动命名标题；
  附件/引用 isMeta、设备绑定、落库），返回框架 Query —— 六种写行为里唯一产生
  Query 的
- ``apply_regenerate_edit`` / ``persist_rewound_history`` —— 重答的编辑与落库
  （锚定与截断全在框架：rewind_to_user_turn / truncate_after + consent 守卫；
  task 锚定位在 FlopsSession）
- ``prepare_continue`` / ``prepare_internal_resume`` / ``prepare_background_trigger`` /
  ``prepare_resume_interaction`` —— 各自的可续检查与 meta patch，无返回值
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, cast

from fastapi import HTTPException

from flops_agent import Contributor, Query

from agent.conversation_system.message_normalize import (
    _USER_INTERRUPT_TRAILING_MARK,  # pyright: ignore[reportPrivateUsage]
    _append_conversation_attachment,  # pyright: ignore[reportPrivateUsage]
    _extract_text_from_message_content,  # pyright: ignore[reportPrivateUsage]
    _format_flops_attachment_is_meta_content,  # pyright: ignore[reportPrivateUsage]
    _format_flops_refs_is_meta_content,  # pyright: ignore[reportPrivateUsage]
    _is_standalone_user_turn,  # pyright: ignore[reportPrivateUsage]
    _maybe_enqueue_video_preview,  # pyright: ignore[reportPrivateUsage]
    _touch_conversation_mentioned_device,  # pyright: ignore[reportPrivateUsage]
    replay_opened_tool_packages_from_messages,
    with_user_attachment_context,
)

from . import regenerate_prep as _regen_prep
from .data import message as message_data
from .flops_database import FlopsDatabase
from .message_list import MessageList
from .store import (
    append_conversation_attachment_to_root_meta,
    conversation_meta_key,
    patch_conversation_root_meta,
)


def _persist_session_and_meta(
    session: Any,
    meta: Dict[str, Any],
    *,
    store: Any,
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    unchanged_prefix_len: int,
    meta_patch_keys: Sequence[str],
) -> None:
    """Persist session history delta in O(k) via ``FlopsDatabase`` when bound.

    Falls back to ``store.save`` only for unbound/mock-store unit tests so real
    sessions never regress to full-history ``save_merged_conversation`` scans.
    """
    msgs = getattr(session, "messages", None)
    if (
        isinstance(msgs, MessageList)
        and msgs.is_bound_to(conversation_id, user_id)
        and redis_client is not None
    ):
        db = FlopsDatabase(redis_client)
        db.synchronize_session(session)
        patch = {k: meta[k] for k in meta_patch_keys if k in meta}
        if patch:
            db.patch_meta(conversation_id, patch, owner_id=user_id)
        return
    store.save(user_id, conversation_id, meta, unchanged_prefix_len=unchanged_prefix_len)


def _standalone_user_ordinal_at(
    messages: Sequence[Dict[str, Any]],
    index: int,
    *,
    user_id: str,
    conversation_id: str,
) -> int:
    """0-based standalone user-turn ordinal of ``messages[index]`` without full prefix scan."""
    if not (0 <= index < len(messages)) or not _is_standalone_user_turn(messages[index]):
        return -1
    if isinstance(messages, MessageList) and messages.is_windowed and messages.base_head is not None:
        if index >= messages.window_start:
            slot = message_data.canonical_slot_at_logical_index(
                conversation_id,
                messages.window_start,
                owner_id=user_id,
                canonical_count=messages.base_head.canonical_count,
            )
            prefix_turns = message_data.count_user_turns_in_db(
                conversation_id,
                max_storage_index=(slot[1] - 1) if slot is not None else None,
                owner_id=user_id,
            )
            window_before = sum(
                1 for k in range(messages.window_start, index) if _is_standalone_user_turn(messages[k])
            )
            return prefix_turns + window_before
    return sum(1 for k in range(index) if _is_standalone_user_turn(messages[k]))


def prepare_queued_user_message(
    message: Dict[str, Any], *, redis_client: Any, user_id: str, conversation_id: str,
) -> List[Dict[str, Any]]:
    """解密后的待发/穿插消息共用落位：补附件提示，并立即持久化根附件清单。"""
    messages = with_user_attachment_context([message])
    meta = cast(Dict[str, Any], messages[0].get("metadata") or {})
    for attachment in cast(List[Dict[str, Any]], meta.get("flops_attachments") or []):
        try:
            append_conversation_attachment_to_root_meta(
                redis_client, conversation_meta_key(user_id, conversation_id),
                url=attachment["url"], filename=attachment["filename"],
                mime_type=attachment.get("mime_type"), source="user",
                created_at=meta.get("timestamp"),
            )
        except Exception:
            # 队列已弹出，辅助清单写失败不能让 Inbox 吞掉整条用户输入。
            # 消息本身仍携带附件 metadata/isMeta，后续按正常消息路径落库。
            logging.getLogger(__name__).exception("queued attachment root-meta persistence failed")
    return messages


def maybe_convert_continue_to_regenerate(
    req: Any,
    *,
    session: Any,
    meta: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> None:
    """continue 的前置整形：若尾部是「[用户手动打断回复]」或正文后的打断后缀，
    先剥掉/删空；剥出 after_user_index 锚则**就地把 req 改写成 regenerate**。"""
    if not (req.continue_agent and not req.regenerate):
        return
    messages = session.messages
    if not messages:
        return
    request = req.body
    _MARK = _USER_INTERRUPT_TRAILING_MARK

    def _tail_non_is_meta_index() -> int:
        k = len(messages) - 1
        while k >= 0 and messages[k].get("role") == "user" and messages[k].get("isMeta"):
            k -= 1
        return k

    # Fast check: mutate only the active tail in place without copying full history.
    changed = False
    while True:
        j = _tail_non_is_meta_index()
        if j < 0 or messages[j].get("role") != "assistant":
            break
        m = messages[j]
        tcs = m.get("tool_calls")
        has_tcs = bool(tcs) and isinstance(tcs, list) and len(cast(List[Any], tcs)) > 0
        c = m.get("content")
        if not isinstance(c, str):
            break
        t = c.rstrip()
        if t == _MARK and not has_tcs:
            del messages[j]
            changed = True
            j2 = _tail_non_is_meta_index()
            if j2 >= 0 and messages[j2].get("role") == "user" and not messages[j2].get("isMeta"):
                break
            continue
        break

    j = _tail_non_is_meta_index()
    if j >= 0 and messages[j].get("role") == "assistant":
        m = messages[j]
        c = m.get("content")
        tcs = m.get("tool_calls")
        has_tcs = bool(tcs) and isinstance(tcs, list) and len(cast(List[Any], tcs)) > 0
        if isinstance(c, str):
            t = c.rstrip()
            if t.endswith(_MARK) and t != _MARK:
                new_t = t[: -len(_MARK)].rstrip()
                if not new_t and not has_tcs:
                    del messages[j]
                    changed = True
                elif not new_t and has_tcs:
                    updated = {**m, "content": "", "_content_is_replacement": True}
                    updated.pop("content_ciphertext", None)
                    messages[j] = updated
                    changed = True
                else:
                    updated = {**m, "content": new_t, "_content_is_replacement": True}
                    updated.pop("content_ciphertext", None)
                    messages[j] = updated
                    changed = True

    if not changed:
        return

    raui: Optional[int] = None
    j_end = _tail_non_is_meta_index()
    if j_end >= 0 and messages[j_end].get("role") == "user" and not messages[j_end].get("isMeta"):
        uix = _standalone_user_ordinal_at(
            messages, j_end, user_id=user_id, conversation_id=conversation_id,
        )
        raui = uix if uix >= 0 else 0

    meta["messages"] = messages
    meta["updated_at"] = datetime.now(timezone.utc).isoformat()
    _persist_session_and_meta(
        session,
        meta,
        store=store,
        redis_client=redis_client,
        user_id=user_id,
        conversation_id=conversation_id,
        unchanged_prefix_len=max(0, len(messages) - 1),
        meta_patch_keys=("updated_at",),
    )
    if raui is not None:
        req.regenerate, req.continue_agent = True, False
        request["regenerate"] = True
        request["after_user_index"] = raui
        log.info(
            f"{log_prefix()}continue_agent: 去打断后改走 regenerate, after_user_index={raui}"
        )
    else:
        log.info(
            f"{log_prefix()}continue_agent: 已剥除[用户手动打断回复] 后缀或空占位"
        )


def regenerate_anchor_index(session: Any, index: int) -> int:
    """Locate the retained contribution, skipping its trailing companion rows."""
    while index >= 0:
        message = session.messages[index]
        if (session.is_user_turn(message)
                or (message.get("role") == "user" and message.get("kind") == "task_event")):
            return index
        if not session.is_companion(message):
            break
        index -= 1
    raise ValueError("regenerate_anchor_missing")


def apply_regenerate_edit(
    req: Any, *, session: Any, meta: Dict[str, Any], log: Any, log_prefix: Callable[[], str],
    redis_client: Any = None,
) -> Optional[int]:
    """编辑后重答：把客户端改写的 user 正文就地落到截断后的尾部（附件/引用/设备一并）。

    返回 ``unchanged_prefix_len``（被改 user 的下标，供落库快路径；非编辑路径
    None）。编辑后全历史仅剩一条 user 时经 ``session.title`` 重命名（框架 renamed
    事实置位，改名帧由 Runner 发）。"""
    messages = session.messages
    is_encrypted = bool(meta.get("encrypted"))
    if req.raw_client_message is None:
        if messages and messages[-1].get("role") == "user":
            if is_encrypted:
                log.info(f"{log_prefix()}[用户消息全文-重新生成] (encrypted)")
            else:
                log.info(
                    f"{log_prefix()}[用户消息全文-重新生成]\n"
                    f"{_extract_text_from_message_content(messages[-1].get('content') or '')}"
                )
        return None
    meta_refs_override: Optional[List[Dict[str, Any]]] = None
    if req.refs and is_encrypted:
        from agent.conversation_system.conversation_refs import resolve_meta_refs
        from agent.crypto_system.crypto_context import get_active_kconv
        from infra import redis_clients
        r_client = redis_client if redis_client is not None else redis_clients.redis_client_user
        uid = str(meta.get("user_id") or getattr(session, "user_id", "") or "")
        cid = str(meta.get("id") or getattr(session, "conversation_id", "") or "")
        if r_client is not None and uid and cid:
            meta_refs_override = resolve_meta_refs(r_client, uid, cid, get_active_kconv(), req.refs)
    unchanged_prefix_len, new_title = _regen_prep.apply_client_edit(
        messages, req.message, req.attachments, req.refs,
        active_device_id=req.active_device_id, meta=meta,
        meta_refs_override=meta_refs_override,
    )
    if new_title:
        session.title = new_title   # 框架 renamed 置位 → Runner 发改名帧
        if is_encrypted:
            log.info(f"{log_prefix()}编辑后仅一条 user，已更新标题 (encrypted)")
        else:
            log.info(f"{log_prefix()}编辑后仅一条 user，已更新标题: {new_title}")
    if is_encrypted:
        log.info(f"{log_prefix()}[用户消息-编辑后重新生成] (encrypted)")
    else:
        log.info(
            f"{log_prefix()}[用户消息-编辑后重新生成]\n"
            f"{req.message if isinstance(req.message, str) else _extract_text_from_message_content(req.message)}"
        )
    return unchanged_prefix_len


def persist_rewound_history(
    session: Any,
    meta: Dict[str, Any],
    *,
    store: Any,
    user_id: str,
    conversation_id: str,
    unchanged_prefix_len: Optional[int] = None,
    log: Any,
    log_prefix: Callable[[], str],
    redis_client: Any = None,
) -> None:
    """截断/编辑后的历史落库：按新历史重放 opened_tool_packages、updated_at，
    经 ``FlopsDatabase`` 走 O(k) 增量落库（非绑定单测回落 ``store.save``）。"""
    messages = session.messages
    meta["messages"] = messages
    # If truncation dropped zero assistant tool-call messages and opened_tool_packages is
    # already recorded, the opened package set is invariant — skip decrypting up to
    # thousands of encrypted historical assistant rows.
    if getattr(session, "_rewind_dropped_tool_calls", None) is False and isinstance(
        meta.get("opened_tool_packages"), list
    ):
        pass
    elif hasattr(session, "replay_opened_tool_packages"):
        meta["opened_tool_packages"] = session.replay_opened_tool_packages()
    else:
        meta["opened_tool_packages"] = replay_opened_tool_packages_from_messages(messages)
    meta["updated_at"] = datetime.now(timezone.utc).isoformat()
    log.info(
        f"{log_prefix()}重答截断后 {len(messages)} 条；"
        f"重放 opened_tool_packages: {meta['opened_tool_packages']}"
    )
    _persist_session_and_meta(
        session,
        meta,
        store=store,
        redis_client=redis_client,
        user_id=user_id,
        conversation_id=conversation_id,
        unchanged_prefix_len=(unchanged_prefix_len if unchanged_prefix_len is not None else len(messages)),
        meta_patch_keys=("opened_tool_packages", "updated_at", "title", "attachments"),
    )

def prepare_continue(
    req: Any,
    *,
    session: Any,
    meta: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> None:
    """CONTINUE：不新增消息 —— 校验尾部形态（400 守卫）+ meta-only patch。"""
    messages = meta.get("messages", [])
    active_device_id = req.active_device_id
    if messages and messages[-1].get("role") == "user" and messages[-1].get("isMeta"):
        raise HTTPException(
            status_code=400,
            detail="Cannot continue: meta ends with a meta user message; refresh the page and try again",
        )
    i = len(messages) - 1
    while i >= 0 and messages[i].get("role") == "user" and messages[i].get("isMeta"):
        i -= 1
    if i < 0:
        raise HTTPException(status_code=400, detail="No messages to continue from")
    last_role = messages[i].get("role")
    if last_role not in ("assistant", "tool"):
        raise HTTPException(
            status_code=400, detail="continue_agent only applies when the last turn is assistant or tool"
        )
    current_timestamp = datetime.now(timezone.utc).isoformat()
    meta["updated_at"] = current_timestamp
    # continue_agent 不新增消息（messages 仅是 list() 拷贝、内容与库内一致）——只需更新
    # updated_at + 设备绑定等 meta；原 save_merged_conversation 会全量重写所有消息
    # （加密大会话约 3s+）。改 meta-only patch。
    _ca_patch: Dict[str, Any] = {"updated_at": current_timestamp}
    if active_device_id:
        if not meta.get("bound_device_id"):
            meta["bound_device_id"] = active_device_id
            _ca_patch["bound_device_id"] = active_device_id
        meta["active_device_id"] = active_device_id
        _ca_patch["active_device_id"] = active_device_id
        _touch_conversation_mentioned_device(
            meta, device_id=active_device_id, at=current_timestamp,
        )
        _ca_patch["mentioned_devices"] = meta["mentioned_devices"]
    patch_conversation_root_meta(redis_client, conv_key, _ca_patch)
    log.info(f"{log_prefix()}continue_agent: last={last_role}")


def prepare_internal_resume(
    req: Any,
    *,
    session: Any,
    meta: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> None:
    """RESUME_RUN（reload 恢复）：从库内现状续跑 step 循环（可续检查）。"""
    messages = meta.get("messages", [])
    # startup recovery sweep 内部触发：从 Redis 当前 messages 状态接着跑 step 循环。
    # 与 continue_agent 不同：不要求 last_role 是 assistant/tool——LLM 还没产出 assistant 时
    # 被 SIGTERM，messages 末尾可能仍是 user。也不写 Redis：messages 本就是 Redis 状态。
    if not messages:
        raise HTTPException(status_code=400, detail="internal_resume: no messages to resume from")
    i = len(messages) - 1
    while i >= 0 and messages[i].get("role") == "user" and messages[i].get("isMeta"):
        i -= 1
    if i < 0:
        raise HTTPException(status_code=400, detail="internal_resume: no resumable message")
    last_role = messages[i].get("role")
    log.info(
        f"{log_prefix()}internal_resume: "
        f"run_id={req.internal_resume_run_id}, last_role={last_role}"
    )


def prepare_background_trigger(
    req: Any,
    *,
    session: Any,
    meta: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> None:
    """BACKGROUND_TRIGGER（自主 run）：不写新用户消息，触发物是入口 drain 的 task_event。"""
    # executor 后台任务在 agent 空闲时自主起的 run：不写任何新用户消息。
    # 触发物是 chat-entry drain 出来的 task_event（盖 arrival='trigger'），
    # drain 后 messages 末尾即该 isMeta user 消息，LLM 下一轮就看到。
    log.info(f"{log_prefix()}background_trigger run starting")


def prepare_resume_interaction(
    req: Any,
    *,
    session: Any,
    meta: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> None:
    """RESUME_INTERACTION（挂起回应续跑）：末尾应是带未应答 tool_calls 的 assistant。"""
    messages = meta.get("messages", [])
    # 用户回应了挂起的敏感确认/提问：从 Redis 当前 messages 续跑。messages 末尾应是挂起本轮时
    # 落库的、带未应答 tool_calls 的 assistant 消息。step-0 的 resume 重入会检测
    # pending_user_interaction 标记、重派那个 tool_call 并应用已存回应，不经 LLM。
    if not messages:
        raise HTTPException(status_code=400, detail="resume_user_interaction: no messages to resume from")
    log.info(f"{log_prefix()}resume_user_interaction run starting")


def append_user_message(
    req: Any,
    *,
    session: Any,
    meta: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> Query:
    """新消息落历史：经 session.append（第一条用户发言由框架自动命名标题），
    附件/引用 isMeta 伴随、设备绑定、落库。返回框架 Query。"""
    messages = meta.get("messages", [])
    # 本函数只会往 messages 尾部 session.append（用户消息 + 可选附件/引用 isMeta），
    # 不会改动已存的前缀；显式声明 unchanged_prefix_len 让 store.save 有机会走前缀不变
    # 快路径（O(新增)），不必依赖 _append_messages_incremental 的隐式纯追加探测——
    # 探测本身没错，但只是安全网，显式声明才是本该有的写法（防御性修复，见排查记录）。
    _unchanged_prefix_len = len(messages)
    message = req.message
    flops_attachment_meta = req.attachments
    flops_refs_meta = req.refs
    active_device_id = req.active_device_id
    # 获取当前时间戳
    current_timestamp = datetime.now(timezone.utc).isoformat()

    # 添加用户消息（包含时间戳 metadata；非图片附件摘要写入 metadata 供桌面端渲染，正文仍为 OpenAI 可识别的 text/image_url）
    _umeta: Dict[str, Any] = {
        "timestamp": current_timestamp,
        "device_id": active_device_id if active_device_id else None,
        "origin_device_id": getattr(req, 'origin_device_id', ''),
    }
    if flops_attachment_meta:
        _umeta["flops_attachments"] = flops_attachment_meta
        for _att in flops_attachment_meta:
            _att_url = str(_att.get("url") or "")
            _att_mime = _att.get("mime_type") if isinstance(_att.get("mime_type"), str) else None
            _att_name = str(_att.get("filename") or "")
            _append_conversation_attachment(
                meta,
                url=_att_url,
                filename=_att_name,
                mime_type=_att_mime,
                source="user",
                created_at=current_timestamp,
            )
            _maybe_enqueue_video_preview(
                user_id=user_id,
                conversation_id=conversation_id,
                url=_att_url,
                filename=_att_name,
                mime_type=_att_mime,
            )
    if flops_refs_meta:
        _umeta["flops_refs"] = flops_refs_meta
    _req_body_raw: Any = getattr(req, "body", None)
    _req_body_map: Dict[str, Any] = cast(Dict[str, Any], _req_body_raw) if isinstance(_req_body_raw, dict) else {}
    _raw_slash_skill: Any = _req_body_map.get("slash_skill")
    if isinstance(_raw_slash_skill, dict) and _raw_slash_skill:
        from agent.tools.slash_skill import SLASH_SKILL_METADATA_KEY, normalize_slash_skill_payload
        _norm_skill, _skill_err = normalize_slash_skill_payload(_raw_slash_skill)
        if _norm_skill is not None and not _skill_err:
            _umeta[SLASH_SKILL_METADATA_KEY] = _norm_skill
    user_message = {
        "role": "user",
        "content": message,
        "metadata": _umeta,
        # P1：用户从 composer 发起的消息一律是触发（agent 据此渲染为独立 turn 头 + 结尾按钮）。
        # 队列/穿插（P2）会在那时改盖 'injection'。
        "arrival": "trigger",
    }
    session.append(user_message)   # 第一条用户发言 → 框架自动命名标题（session.renamed 置位）
    if flops_attachment_meta:
        session.append(
            {
                "role": "user",
                "content": _format_flops_attachment_is_meta_content(flops_attachment_meta),
                "isMeta": True,
            }
        )
    if flops_refs_meta:
        from agent.conversation_system.conversation_refs import resolve_meta_refs
        from agent.crypto_system.crypto_context import get_active_kconv
        meta_refs = (
            resolve_meta_refs(redis_client, user_id, conversation_id, get_active_kconv(), flops_refs_meta)
            if meta.get("encrypted") and redis_client is not None
            else flops_refs_meta
        )
        session.append(
            {
                "role": "user",
                "content": _format_flops_refs_is_meta_content(meta_refs),
                "isMeta": True,
            }
        )

    if session.renamed:
        # meta 视图与 session.meta 尚未统一（ARCHITECTURE.md §6 殿后项）：
        # 落库走 meta dict，这里镜像一行。改名帧由 Runner 经 take_renamed 发。
        meta["title"] = session.title
        if meta.get("encrypted"):
            log.info(f"{log_prefix()}这是第一条消息，设置对话标题 (encrypted)")
        else:
            log.info(f"{log_prefix()}这是第一条消息，设置对话标题: {meta['title']}")

    # 更新对话时间
    meta["updated_at"] = current_timestamp
    if active_device_id:
        if not meta.get("bound_device_id"):
            meta["bound_device_id"] = active_device_id
        meta["active_device_id"] = active_device_id
        _touch_conversation_mentioned_device(
            meta, device_id=active_device_id, at=current_timestamp,
        )

    # 先保存用户消息（O(k) 增量追加 + 根 meta patch）
    log.info(f"{log_prefix()}保存用户消息到Redis")
    meta["messages"] = session.messages
    _patch_keys: List[str] = ["updated_at"]
    if session.renamed:
        _patch_keys.append("title")
    if active_device_id:
        _patch_keys.extend(["bound_device_id", "active_device_id", "mentioned_devices"])
    if flops_attachment_meta:
        _patch_keys.append("attachments")
    _persist_session_and_meta(
        session,
        meta,
        store=store,
        redis_client=redis_client,
        user_id=user_id,
        conversation_id=conversation_id,
        unchanged_prefix_len=_unchanged_prefix_len,
        meta_patch_keys=_patch_keys,
    )

    return Query(
        content=message,
        by=Contributor.USER,
        attachments=list(flops_attachment_meta or []),
        refs=list(flops_refs_meta or []),
        metadata=dict(_umeta),
    )


__all__ = [
    "prepare_queued_user_message",
    "maybe_convert_continue_to_regenerate",
    "append_user_message",
    "apply_regenerate_edit",
    "persist_rewound_history",
    "prepare_continue",
    "prepare_internal_resume",
    "prepare_background_trigger",
    "prepare_resume_interaction",
]
