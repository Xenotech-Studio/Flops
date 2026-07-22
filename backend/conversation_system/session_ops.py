"""会话输入操作 —— 一次 chat 调用对历史的写行为（端点按意图分派执行）。

**没有「贡献步」这种 API 概念**（用户定界）：端点看到的是意图分派 + 会话实体操作
（session.truncate_after / session.append / meta patch…），本模块只是这些操作的
实现集合。标题命名在内核 Session（第一条用户发言自动命名 + renamed 事实）；
续写口径的 ZWSP 占位由 Runner 起跑时自推导 —— 两者都不再跨层传递。

- ``maybe_convert_continue_to_regenerate`` —— continue 前置：剥打断尾注，剥出锚点
  则就地把 req 改写成 regenerate（含 req.body）
- ``append_user_message`` —— 新消息落历史（经 session.append，内核自动命名标题；
  附件/引用 isMeta、设备绑定、落库），返回内核 Query —— 六种写行为里唯一产生
  Query 的
- ``resolve_regenerate_anchor`` / ``apply_regenerate_edit`` / ``persist_rewound_history``
  —— 重答的实体操作三件套（配 session.truncate_after 用）
- ``prepare_continue`` / ``prepare_internal_resume`` / ``prepare_background_trigger`` /
  ``prepare_resume_interaction`` —— 各自的可续检查与 meta patch，无返回值
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException

from flops_agent.query import Contributor, Query

from tools.message_normalize import (
    _append_conversation_attachment,
    _continue_agent_strip_trailing_user_interrupt,
    _extend_slice_include_following_is_meta_user,
    _extract_text_from_message_content,
    _format_flops_attachment_is_meta_content,
    _format_flops_refs_is_meta_content,
    _is_standalone_user_turn,
    _maybe_enqueue_video_preview,
    _touch_conversation_mentioned_device,
    replay_opened_tool_packages_from_messages,
)

from . import regenerate_prep as _regen_prep
from .store import patch_conversation_root_meta

def maybe_convert_continue_to_regenerate(
    req: Any,
    *,
    session: Any,
    conversation: Dict[str, Any],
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
    messages = conversation.get("messages", [])
    request = req.body
    nmsgs, mchanged, raui = _continue_agent_strip_trailing_user_interrupt(messages)
    if not mchanged:
        return
    # 就地覆写：messages 与 session.messages / conversation["messages"] 是同一列表，
    # 保持身份让后续 session 实体操作（truncate_after 等）作用在同一份历史上。
    messages[:] = nmsgs
    conversation["updated_at"] = datetime.now().isoformat()
    store.save(user_id, conversation_id, conversation)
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


@dataclass
class RegenAnchor:
    """重答锚点：历史截断保留到这条消息（含）为止。id 寻址 —— 与内核
    ``Session.truncate_after`` 的哲学一致（位置寻址是错误之源）。"""

    message_id: str
    index: int
    kind: str  # "user" | "task_event"


def resolve_regenerate_anchor(req: Any, *, session: Any, log: Any, log_prefix: Callable[[], str]) -> RegenAnchor:
    """定位重答锚点，**不动历史**。两种锚与全部安全闸都在这里：

    - ``regenerate_after_task_id``（trigger task_event 的重新处理）：404 锚不存在、
      409 越过其他用户消息需确认；
    - ``after_user_index``（重新回答 / 编辑后重答）：非最新需确认（regenerate_prep
    　守卫）、越界回退最后一条 user、400 无 user 可答。

    锚点均扩到紧随的 isMeta user（附件/引用说明与正文同生死）。"""
    messages = session.messages
    request = req.body
    regen_task_id = (
        str(request.get("regenerate_after_task_id") or "").strip()
        if isinstance(request, dict)
        else ""
    )
    if regen_task_id:
        anchor_idx = None
        for _i, _m in enumerate(messages):
            if (
                isinstance(_m, dict)
                and _m.get("kind") == "task_event"
                and isinstance(_m.get("task_event"), dict)
                and str(_m["task_event"].get("task_id") or "") == regen_task_id
            ):
                anchor_idx = _i
                break
        if anchor_idx is None:
            raise HTTPException(status_code=404, detail="regenerate_after_task_id not found")
        keep_idx = _extend_slice_include_following_is_meta_user(messages, anchor_idx)
        # 安全闸：锚点之后若还有非-meta user（= 后面还有真人发言会被删）→ 要求 client 确认
        drop_users = sum(
            1
            for _m in messages[keep_idx + 1:]
            if _is_standalone_user_turn(_m)
        )
        confirm_non_latest = bool(
            request.get("confirm_non_latest_regenerate") or request.get("force_truncate")
        )
        if drop_users > 0 and not confirm_non_latest:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "non_latest_regenerate_requires_confirm",
                    "message": (
                        "重新处理的锚点之后还有用户消息，继续会丢掉它们。"
                        "客户端确认后带 confirm_non_latest_regenerate=true 重试。"
                    ),
                    "regenerate_after_task_id": regen_task_id,
                    "messages_to_drop": len(messages) - (keep_idx + 1),
                    "user_messages_to_drop": drop_users,
                    "total_messages": len(messages),
                },
            )
        log.info(
            f"{log_prefix()}regenerate_after_task_id 锚定 index={keep_idx}（drop_users={drop_users}）"
        )
        kind = "task_event"
    else:
        _log_pfx = log_prefix()
        after_user_index = _regen_prep.parse_after_user_index(request)
        _regen_prep.guard_non_latest_regenerate(
            messages, after_user_index, request, log_prefix=_log_pfx
        )
        idx = (
            _regen_prep.locate_target_user_index(messages, after_user_index)
            if after_user_index is not None and after_user_index >= 0
            else None
        )
        if idx is None:
            if after_user_index is not None:
                log.warning(f"{_log_pfx}after_user_index={after_user_index} 超出范围，回退到最后一条 user")
            for _i in range(len(messages) - 1, -1, -1):
                if messages[_i].get("role") == "user" and not messages[_i].get("isMeta"):
                    idx = _i
                    break
            if idx is None:
                raise HTTPException(status_code=400, detail="No user message to regenerate from")
        keep_idx = _extend_slice_include_following_is_meta_user(messages, idx)
        kind = "user"
    anchor = messages[keep_idx]
    mid = session.message_id(anchor)
    if not mid:
        raise HTTPException(status_code=500, detail="regenerate anchor message has no id")
    return RegenAnchor(message_id=mid, index=keep_idx, kind=kind)


def apply_regenerate_edit(
    req: Any, *, session: Any, conversation: Dict[str, Any], log: Any, log_prefix: Callable[[], str]
) -> tuple:
    """编辑后重答：把客户端改写的 user 正文就地落到截断后的尾部（附件/引用/设备一并）。

    返回 ``unchanged_prefix_len``（被改 user 的下标，供落库快路径；非编辑路径
    None）。编辑后全历史仅剩一条 user 时经 ``session.title`` 重命名（内核 renamed
    事实置位，改名帧由 Runner 发）。"""
    messages = session.messages
    if req.raw_client_message is None:
        if messages and messages[-1].get("role") == "user":
            log.info(
                f"{log_prefix()}[用户消息全文-重新生成]\n"
                f"{_extract_text_from_message_content(messages[-1].get('content') or '')}"
            )
        return None
    unchanged_prefix_len, new_title = _regen_prep.apply_client_edit(
        messages, req.message, req.attachments, req.refs,
        active_device_id=req.active_device_id, conversation=conversation,
    )
    if new_title:
        session.title = new_title   # 内核 renamed 置位 → Runner 发改名帧
        log.info(f"{log_prefix()}编辑后仅一条 user，已更新标题: {new_title}")
    log.info(
        f"{log_prefix()}[用户消息-编辑后重新生成]\n"
        f"{req.message if isinstance(req.message, str) else _extract_text_from_message_content(req.message)}"
    )
    return unchanged_prefix_len


def persist_rewound_history(
    session: Any,
    conversation: Dict[str, Any],
    *,
    store: Any,
    user_id: str,
    conversation_id: str,
    unchanged_prefix_len: Optional[int] = None,
    log: Any,
    log_prefix: Callable[[], str],
) -> None:
    """截断/编辑后的历史落库：按新历史重放 opened_tool_packages、updated_at、
    前缀截断快路径 save（不变前缀跳过 re-encrypt + ratchet + upsert，省掉加密
    大会话 ~3.3s 的全量重写）。"""
    messages = session.messages
    conversation["messages"] = messages
    conversation["opened_tool_packages"] = replay_opened_tool_packages_from_messages(messages)
    conversation["updated_at"] = datetime.now().isoformat()
    log.info(
        f"{log_prefix()}重答截断后 {len(messages)} 条；"
        f"重放 opened_tool_packages: {conversation['opened_tool_packages']}"
    )
    store.save(
        user_id, conversation_id, conversation,
        unchanged_prefix_len=(unchanged_prefix_len if unchanged_prefix_len is not None else len(messages)),
    )

def prepare_continue(
    req: Any,
    *,
    session: Any,
    conversation: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> ContributionOutcome:
    """CONTINUE：不新增消息 —— 校验尾部形态（400 守卫）+ meta-only patch。"""
    messages = conversation.get("messages", [])
    active_device_id = req.active_device_id
    if messages and messages[-1].get("role") == "user" and messages[-1].get("isMeta"):
        raise HTTPException(
            status_code=400,
            detail="Cannot continue: conversation ends with a meta user message; refresh the page and try again",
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
    current_timestamp = datetime.now().isoformat()
    conversation["updated_at"] = current_timestamp
    # continue_agent 不新增消息（messages 仅是 list() 拷贝、内容与库内一致）——只需更新
    # updated_at + 设备绑定等 meta；原 save_merged_conversation 会全量重写所有消息
    # （加密大会话约 3s+）。改 meta-only patch。
    _ca_patch: Dict[str, Any] = {"updated_at": current_timestamp}
    if active_device_id:
        if not conversation.get("bound_device_id"):
            conversation["bound_device_id"] = active_device_id
            _ca_patch["bound_device_id"] = active_device_id
        conversation["active_device_id"] = active_device_id
        _ca_patch["active_device_id"] = active_device_id
        _touch_conversation_mentioned_device(
            conversation, device_id=active_device_id, at=current_timestamp,
        )
        _ca_patch["mentioned_devices"] = conversation["mentioned_devices"]
    patch_conversation_root_meta(redis_client, conv_key, _ca_patch)
    log.info(f"{log_prefix()}continue_agent: last={last_role}")


def prepare_internal_resume(
    req: Any,
    *,
    session: Any,
    conversation: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> ContributionOutcome:
    """RESUME_RUN（reload 恢复）：从库内现状续跑 step 循环（可续检查）。"""
    messages = conversation.get("messages", [])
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
    conversation: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> ContributionOutcome:
    """BACKGROUND_TRIGGER（自主 run）：不写新用户消息，触发物是入口 drain 的 task_event。"""
    # executor 后台任务在 agent 空闲时自主起的 run：不写任何新用户消息。
    # 触发物是 chat-entry drain 出来的 task_event（盖 arrival='trigger'），
    # drain 后 messages 末尾即该 isMeta user 消息，LLM 下一轮就看到。
    log.info(f"{log_prefix()}background_trigger run starting")


def prepare_resume_interaction(
    req: Any,
    *,
    session: Any,
    conversation: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> ContributionOutcome:
    """RESUME_INTERACTION（挂起回应续跑）：末尾应是带未应答 tool_calls 的 assistant。"""
    messages = conversation.get("messages", [])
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
    conversation: Dict[str, Any],
    store: Any,
    redis_client: Any,
    conv_key: str,
    user_id: str,
    conversation_id: str,
    log: Any,
    log_prefix: Callable[[], str],
    mark_timing: Callable[[str], None] = lambda _l: None,
) -> ContributionOutcome:
    """新消息落历史：经 session.append（第一条用户发言由内核自动命名标题），
    附件/引用 isMeta 伴随、设备绑定、落库。返回内核 Query。"""
    messages = conversation.get("messages", [])
    message = req.message
    flops_attachment_meta = req.attachments
    flops_refs_meta = req.refs
    active_device_id = req.active_device_id
    stream_initial_title: Optional[str] = None
    # 获取当前时间戳
    current_timestamp = datetime.now().isoformat()

    # 添加用户消息（包含时间戳 metadata；非图片附件摘要写入 metadata 供桌面端渲染，正文仍为 OpenAI 可识别的 text/image_url）
    _umeta: Dict[str, Any] = {
        "timestamp": current_timestamp,
        "device_id": active_device_id if active_device_id else None,
    }
    if flops_attachment_meta:
        _umeta["flops_attachments"] = flops_attachment_meta
        for _att in flops_attachment_meta:
            _att_url = str(_att.get("url") or "")
            _att_mime = _att.get("mime_type") if isinstance(_att.get("mime_type"), str) else None
            _att_name = str(_att.get("filename") or "")
            _append_conversation_attachment(
                conversation,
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
    user_message = {
        "role": "user",
        "content": message,
        "metadata": _umeta,
        # P1：用户从 composer 发起的消息一律是触发（agent 据此渲染为独立 turn 头 + 结尾按钮）。
        # 队列/穿插（P2）会在那时改盖 'injection'。
        "arrival": "trigger",
    }
    session.append(user_message)   # 第一条用户发言 → 内核自动命名标题（session.renamed 置位）
    if flops_attachment_meta:
        session.append(
            {
                "role": "user",
                "content": _format_flops_attachment_is_meta_content(flops_attachment_meta),
                "isMeta": True,
            }
        )
    if flops_refs_meta:
        session.append(
            {
                "role": "user",
                "content": _format_flops_refs_is_meta_content(flops_refs_meta),
                "isMeta": True,
            }
        )

    if session.renamed:
        # conversation 视图与 session.meta 尚未统一（RUN_UNIFICATION §5 第 4 步殿后）：
        # 落库走 conversation dict，这里镜像一行。改名帧由 Runner 经 take_renamed 发。
        conversation["title"] = session.title
        log.info(f"{log_prefix()}这是第一条消息，设置对话标题: {conversation['title']}")

    # 更新对话时间
    conversation["updated_at"] = current_timestamp
    if active_device_id:
        if not conversation.get("bound_device_id"):
            conversation["bound_device_id"] = active_device_id
        conversation["active_device_id"] = active_device_id
        _touch_conversation_mentioned_device(
            conversation, device_id=active_device_id, at=current_timestamp,
        )

    # 先保存用户消息到 Redis
    log.info(f"{log_prefix()}保存用户消息到Redis")
    conversation["messages"] = messages
    store.save(user_id, conversation_id, conversation)

    return Query(
        content=message,
        by=Contributor.USER,
        attachments=list(flops_attachment_meta or []),
        refs=list(flops_refs_meta or []),
        metadata=dict(_umeta),
    )


__all__ = [
    "maybe_convert_continue_to_regenerate",
    "append_user_message",
    "RegenAnchor",
    "resolve_regenerate_anchor",
    "apply_regenerate_edit",
    "persist_rewound_history",
    "prepare_continue",
    "prepare_internal_resume",
    "prepare_background_trigger",
    "prepare_resume_interaction",
]
