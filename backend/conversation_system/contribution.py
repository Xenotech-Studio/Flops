"""贡献落位 —— 把这次调用的"输入"落进会话历史（端点塌缩第 2 项）。

**分派在端点**（用户定界：接口有哪几种写行为要在主函数一眼可见），本模块只提供
每种行为的实现，全部同一签名：

- ``maybe_convert_continue_to_regenerate`` —— continue 前置：剥打断尾注，剥出锚点
  则**就地把 req 改写成 regenerate**（含 req.body —— 与端点收到的 request dict
  同一对象）
- ``contribute_new_message``   —— 追加用户消息（附件/引用 isMeta、首条设标题、
  设备绑定、落库；七行为里唯一产生内核 Query 的）
- ``contribute_regenerate``    —— 截断到锚点（after_user_index / task_id 锚）
  + 可选就地编辑 + 落库（前缀截断快路径）
- ``contribute_continue``      —— 尾部形态校验 / ZWSP 注入判定 / meta-only patch
- ``contribute_internal_resume`` / ``contribute_background_trigger`` /
  ``contribute_resume_interaction`` —— 三种服务端续起：不产生新内容，只做各自的
  可续检查与列表拷贝

全部逻辑自历史端点内联块逐字迁入，行为同序同文案。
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


@dataclass
class ContributionOutcome:
    """贡献落位后的会话侧状态（端点解包沿用既有局部名）。"""

    messages: List[dict]
    inject_zwsp_user_for_llm: bool = False
    stream_initial_title: Optional[str] = None
    regenerate: bool = False
    continue_agent: bool = False
    #: 本轮的内核 Query（仅 NEW_MESSAGE 非 None——七意图里唯一真正"贡献"的那种；
    #: 重答/继续/续跑按 Query 模块的定义都不是贡献）。过渡期贡献的追加与持久化
    #: 仍由本模块完成，Query 作为实体流经 runtime.start(session, query)；emit
    #: 翻转后由 Runner.accept_query 消费。
    query: Optional[Query] = None



def maybe_convert_continue_to_regenerate(
    req: Any,
    *,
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
    if mchanged and raui is not None:
        messages = nmsgs
        conversation["messages"] = messages
        conversation["updated_at"] = datetime.now().isoformat()
        store.save(user_id, conversation_id, conversation)
        regenerate = True
        continue_agent = False
        req.regenerate, req.continue_agent = True, False
        request["regenerate"] = True
        request["after_user_index"] = raui
        log.info(
            f"{log_prefix()}continue_agent: 去打断后改走 regenerate, after_user_index={raui}"
        )
    elif mchanged and raui is None:
        messages = nmsgs
        conversation["messages"] = messages
        conversation["updated_at"] = datetime.now().isoformat()
        store.save(user_id, conversation_id, conversation)
        log.info(
            f"{log_prefix()}continue_agent: 已剥除[用户手动打断回复] 后缀或空占位"
        )


def contribute_regenerate(
    req: Any,
    *,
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
    """REGENERATE：截断历史到锚点后落库。两种锚：``after_user_index``（重新回答 /
    编辑后重答）与 ``regenerate_after_task_id``（trigger task_event 的重新处理）。"""
    messages = conversation.get("messages", [])
    request = req.body
    message = req.message
    raw_client_message = req.raw_client_message
    flops_attachment_meta = req.attachments
    flops_refs_meta = req.refs
    active_device_id = req.active_device_id
    stream_initial_title: Optional[str] = None
    # P1d：trigger task_event 的"重新处理"——按 task_event.task_id 锚定截断
    # （trigger 不是 user，无 after_user_index；task_id 在 payload 里、前端必有、不被剥离）。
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
        messages = messages[: keep_idx + 1]
        conversation["messages"] = messages
        conversation["opened_tool_packages"] = replay_opened_tool_packages_from_messages(messages)
        conversation["updated_at"] = datetime.now().isoformat()
        # 纯截断（只 slice、无 in-place 改正文）→ 保留消息全不变 → 前缀截断快路径。
        store.save(user_id, conversation_id, conversation, unchanged_prefix_len=len(messages),
        )
        log.info(
            f"{log_prefix()}"
            f"regenerate_after_task_id 截断至 {len(messages)} 条（drop_users={drop_users}）"
        )
        mark_timing("regen_truncate_done")
    else:
        # 重新回答：截断历史到目标 user 消息（含）之后重跑。逐步骤实现见
        # conversation_system.regenerate_prep（每步一个小函数，可单独单测）。
        _log_pfx = log_prefix()
        after_user_index = _regen_prep.parse_after_user_index(request)
        _regen_prep.guard_non_latest_regenerate(
            messages, after_user_index, request, log_prefix=_log_pfx
        )
        messages, _hit = _regen_prep.truncate_to_user_index(messages, after_user_index)
        if _hit:
            log.info(f"{_log_pfx}已截断至第 {after_user_index + 1} 条 user 消息，当前消息数: {len(messages)}")
        else:
            if after_user_index is not None:
                log.warning(f"{_log_pfx}after_user_index={after_user_index} 超出范围，回退到最后一条 user")
            messages = _regen_prep.truncate_to_last_user(messages)
            log.info(f"{_log_pfx}已截断至最后一条 user 消息，当前消息数: {len(messages)}")

        # 落库快路径用的"未改动前缀长度 K"：编辑后重生成 → 被改 user 的下标；
        # plain regenerate（仅截断无编辑）→ 全部原封不动 → K = len(messages)。
        _regen_unchanged_prefix_len: Optional[int] = None
        if raw_client_message is not None:
            _regen_unchanged_prefix_len, _new_title = _regen_prep.apply_client_edit(
                messages, message, flops_attachment_meta, flops_refs_meta,
                active_device_id=active_device_id, conversation=conversation,
            )
            if _new_title:
                stream_initial_title = _new_title
                log.info(f"{_log_pfx}编辑后仅一条 user，已更新标题: {_new_title}")
            log.info(
                f"{_log_pfx}[用户消息-编辑后重新生成]\n"
                f"{message if isinstance(message, str) else _extract_text_from_message_content(message)}"
            )
        elif messages and messages[-1].get("role") == "user":
            log.info(
                f"{_log_pfx}[用户消息全文-重新生成]\n"
                f"{_extract_text_from_message_content(messages[-1].get('content') or '')}"
            )

        conversation["messages"] = messages
        # 按截断后的历史重放 open/close，使 opened_tool_packages 与历史一致
        conversation["opened_tool_packages"] = replay_opened_tool_packages_from_messages(messages)
        log.info(f"{_log_pfx}重放后 opened_tool_packages: {conversation['opened_tool_packages']}")
        conversation["updated_at"] = datetime.now().isoformat()
        if _regen_unchanged_prefix_len is None:
            _regen_unchanged_prefix_len = len(messages)
        # 前缀截断快路径：不变前缀 [0:K] 跳过 re-encrypt + ratchet + upsert，只 trim 尾巴 +
        # 写改动/新增段 + meta，省掉 2500+ 条全量重写的 ~3.3s（见 store._write_messages_prefix_trim）。
        store.save(user_id, conversation_id, conversation,
            unchanged_prefix_len=_regen_unchanged_prefix_len,
        )
    return ContributionOutcome(
        messages=messages,
        stream_initial_title=stream_initial_title,
        regenerate=bool(req.regenerate),
        continue_agent=bool(req.continue_agent),
    )


def contribute_continue(
    req: Any,
    *,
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
    """CONTINUE：不新增消息，校验尾部形态、判定 ZWSP 注入、meta-only patch。"""
    messages = conversation.get("messages", [])
    active_device_id = req.active_device_id
    inject_zwsp_user_for_llm = False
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
    messages = list(messages)
    if last_role == "assistant" and not messages[i].get("tool_calls"):
        # 不写入 Redis isMeta+ZWSP；只在对 LLM 的 wire 中追加（见 build_llm_messages 之后）
        # 排除 assistant.tool_calls：那条之后正常会跟 tool result，再注 ZWSP 会被夹到
        # tool 段尾巴，DeepSeek 字面读成"用户发空消息"。
        inject_zwsp_user_for_llm = True
    current_timestamp = datetime.now().isoformat()
    conversation["messages"] = messages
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
    log.info(
        f"{log_prefix()}continue_agent: last={last_role}, "
        f"llm_only_synthetic_user={bool(inject_zwsp_user_for_llm)}"
    )
    return ContributionOutcome(
        messages=messages,
        inject_zwsp_user_for_llm=inject_zwsp_user_for_llm,
        regenerate=bool(req.regenerate),
        continue_agent=bool(req.continue_agent),
    )


def contribute_internal_resume(
    req: Any,
    *,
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
    """RESUME_RUN（reload 恢复）：从库内现状续跑 step 循环。"""
    messages = conversation.get("messages", [])
    inject_zwsp_user_for_llm = False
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
    messages = list(messages)
    if last_role == "assistant" and not messages[i].get("tool_calls"):
        # 同 continue_agent：assistant.tool_calls 后还要走 tool 回合，不能注 ZWSP
        inject_zwsp_user_for_llm = True
    log.info(
        f"{log_prefix()}internal_resume: "
        f"run_id={req.internal_resume_run_id}, last_role={last_role}, "
        f"llm_only_synthetic_user={bool(inject_zwsp_user_for_llm)}"
    )
    return ContributionOutcome(
        messages=messages,
        inject_zwsp_user_for_llm=inject_zwsp_user_for_llm,
    )


def contribute_background_trigger(
    req: Any,
    *,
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
    messages = conversation.get("messages", [])
    # executor 后台任务在 agent 空闲时自主起的 run：不写任何新用户消息。
    # 触发物是 chat-entry drain 出来的 task_event（盖 arrival='trigger'），
    # drain 后 messages 末尾即该 isMeta user 消息，LLM 下一轮就看到。
    messages = list(messages)
    log.info(f"{log_prefix()}background_trigger run starting")
    return ContributionOutcome(messages=messages)


def contribute_resume_interaction(
    req: Any,
    *,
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
    messages = list(messages)
    log.info(f"{log_prefix()}resume_user_interaction run starting")
    return ContributionOutcome(messages=messages)


def contribute_new_message(
    req: Any,
    *,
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
    """NEW_MESSAGE：追加用户消息 —— 七行为里唯一真正"贡献"、产生内核 Query 的。"""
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
    messages.append(user_message)
    if flops_attachment_meta:
        messages.append(
            {
                "role": "user",
                "content": _format_flops_attachment_is_meta_content(flops_attachment_meta),
                "isMeta": True,
            }
        )
    if flops_refs_meta:
        messages.append(
            {
                "role": "user",
                "content": _format_flops_refs_is_meta_content(flops_refs_meta),
                "isMeta": True,
            }
        )

    # 如果是第一条消息，更新对话标题
    if len(messages) == 1:
        if isinstance(message, str):
            conversation["title"] = message[:50]
        else:
            _tb = _extract_text_from_message_content(message) or (
                "图片" if any(
                    isinstance(p, dict) and p.get("type") == "image_url" for p in message
                ) else "新对话"
            )
            conversation["title"] = _tb[:50]
        stream_initial_title = conversation["title"]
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

    return ContributionOutcome(
        messages=messages,
        stream_initial_title=stream_initial_title,
        query=Query(
            content=message,
            by=Contributor.USER,
            attachments=list(flops_attachment_meta or []),
            refs=list(flops_refs_meta or []),
            metadata=dict(_umeta),
        ),
    )


__all__ = [
    "ContributionOutcome",
    "maybe_convert_continue_to_regenerate",
    "contribute_new_message",
    "contribute_regenerate",
    "contribute_continue",
    "contribute_internal_resume",
    "contribute_background_trigger",
    "contribute_resume_interaction",
]
