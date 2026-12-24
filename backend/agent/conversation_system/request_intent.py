"""请求意图 —— 「这次调用到底想干什么」。

``/chat_v2`` 一个端点承载七种意图。它们在 HTTP 上共用一个 body（**协议不能改，前端不
跟着动**），但在架构上是很不一样的东西：有的带来一句新的用户发言，有的根本不产生新
内容，有的干脆不启动执行、只是来接一条已经在跑的流。

把它们摊平成七个布尔量再拼一个五项条件式，是这段代码最难读的地方 —— 也是最容易出错
的地方：加一种意图就要回去检查每一处条件式有没有漏掉它。这里把「是什么」判定一次，
后面按名字分派。

七种意图
--------

**带新用户发言**

- ``NEW_MESSAGE`` —— 用户发了一句话。唯一真正产生 :class:`Query` 的意图。

**不带新发言，但要跑**

- ``REGENERATE`` —— 重新生成。**它不是一种 query**：架构上是「把历史截断到某条之前」
  加「起一轮新执行」两个动作，只是 HTTP 上合成了一个请求。
- ``CONTINUE`` —— 让 agent 接着上一轮往下做。
- ``RESUME_RUN`` —— 进程重启后由 startup sweep 内部接管，以旧 run_id 接着跑。
- ``BACKGROUND_TRIGGER`` —— 后台任务跑完了，agent 空闲时自主起一轮去处理。
- ``RESUME_INTERACTION`` —— 用户回应了挂起的确认/提问，重入那个被挂起的工具调用。

**不跑**

- ``SUBSCRIBE`` —— 只接流。换设备、刷新页面、断线重连都走这里：**执行早就在后台跑
  着，来的只是一个新的读者**。这是「执行与订阅分离」在 HTTP 层的样子。

为什么后三种「跑」的意图不是 query
----------------------------------

它们都没有新的用户发言。触发物分别是进程重启、后台任务完成、用户对挂起项的回应 ——
把它们塞成 ``Query`` 就等于往对话历史里插入一条并不存在的用户消息，历史会被污染，
而且模型会以为用户刚说了话。
"""
from __future__ import annotations

import time
import uuid

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, cast

from fastapi import HTTPException

from agent.conversation_system.message_normalize import (
    _chat_multimodal_max_images,  # pyright: ignore[reportPrivateUsage]
    _client_chat_message_nonempty,  # pyright: ignore[reportPrivateUsage]
    _extract_flops_attachments_from_raw_message,  # pyright: ignore[reportPrivateUsage]
    _extract_flops_refs_from_request_body,  # pyright: ignore[reportPrivateUsage]
    _extract_text_from_message_content,  # pyright: ignore[reportPrivateUsage]
    _normalize_client_chat_message,  # pyright: ignore[reportPrivateUsage]
)


class Intent(str, Enum):
    SUBSCRIBE = "subscribe"
    NEW_MESSAGE = "new_message"
    REGENERATE = "regenerate"
    CONTINUE = "continue"
    RESUME_RUN = "resume_run"
    BACKGROUND_TRIGGER = "background_trigger"
    RESUME_INTERACTION = "resume_interaction"
    SEND_QUEUE_TRIGGER = "send_queue_trigger"

    @property
    def starts_execution(self) -> bool:
        """要不要起一轮执行。只有 :attr:`SUBSCRIBE` 不起。"""
        return self is not Intent.SUBSCRIBE

    @property
    def carries_user_message(self) -> bool:
        """是否带来一句新的用户发言（唯一该构造 Query 的情形）。"""
        return self is Intent.NEW_MESSAGE

    @property
    def is_internal(self) -> bool:
        """服务端自己发起的自调用，不出现在外部 HTTP 上。

        分辨它有实际用处：这些请求不该受「客户端版本网关」「用户配额」这类面向外部
        调用者的检查约束 —— 拦下它们等于拦下服务端自己的恢复流程。
        """
        return self in (
            Intent.RESUME_RUN, Intent.BACKGROUND_TRIGGER, Intent.RESUME_INTERACTION,
            Intent.SEND_QUEUE_TRIGGER,
        )


# 内部自调用优先级最高：它们由服务端构造，语义明确，不该被 body 里的其它字段干扰。
_INTERNAL_ORDER = (
    ("internal_resume_run_id", Intent.RESUME_RUN),
    ("background_trigger", Intent.BACKGROUND_TRIGGER),
    ("resume_user_interaction", Intent.RESUME_INTERACTION),
    ("send_queue_trigger", Intent.SEND_QUEUE_TRIGGER),
)


def classify(
    body: Optional[Dict[str, Any]],
    *,
    message_nonempty: bool,
) -> Intent:
    """判定这次请求的意图。

    ``message_nonempty`` 由调用方给：判断「消息算不算空」要先做附件/引用的归一化，
    那是本模块不该知道的产品细节。

    判定顺序即优先级：

    1. **内部自调用**（仅 v2）—— 服务端自己构造，语义明确；
    2. **显式 subscribe_only** —— 客户端明说了只是来接流；
    3. **重新生成 / 继续** —— 不带新发言但要跑；
    4. **有新发言** → 新消息；
    5. **什么都没有** —— 视同接流（刷新页面、换设备的常态）。

    （v1 ``/chat`` 端点已删除；本函数只描述 chat_v2 语义。）
    """
    body = body if isinstance(body, dict) else {}

    for field, intent in _INTERNAL_ORDER:
        value = body.get(field)
        if (str(value).strip() if field.endswith("_id") else value is True) and value:
            return intent
    if bool(body.get("subscribe_only")):
        return Intent.SUBSCRIBE

    if body.get("regenerate") is True:
        return Intent.REGENERATE
    if body.get("continue_agent") is True:
        return Intent.CONTINUE
    if message_nonempty:
        return Intent.NEW_MESSAGE
    return Intent.SUBSCRIBE


def conflicting_fields(body: Optional[Dict[str, Any]], *, message_nonempty: bool) -> List[str]:
    """同时要求多件互斥的事时，把冲突的字段名列出来。

    返回空列表表示没冲突。之所以报**字段名**而不是一句「参数错误」：这些请求多半来自
    别人写的客户端，告诉他哪几个字段打架，他才知道去掉哪个。
    """
    asked: List[str] = []
    if message_nonempty:
        asked.append("message")
    for field in ("regenerate", "continue_agent", "subscribe_only"):
        if (body or {}).get(field) is True:
            asked.append(field)
    return asked if len(asked) > 1 else []


__all__ = ["Intent", "classify", "conflicting_fields"]


@dataclass
class ChatRequest:
    """一次 /chat 调用的**解析结果**：归一化字段 + 意图。

    解析（本类构造）是纯函数；:meth:`validate`（组合合法性 400）与
    :meth:`log_user_message` 由端点在**原有时序位置**调用 —— 解析先于会话存在性
    404 与密钥解包，校验在其后，保持错误码优先级与历史一致。
    """

    body: Dict[str, Any]
    raw_client_message: Any
    message: Any
    attachments: List[Dict[str, Any]]
    refs: List[Dict[str, Any]]
    regenerate: bool
    continue_agent: bool
    internal_resume_run_id: str
    internal_resume: bool
    background_trigger: bool
    resume_user_interaction: bool
    send_queue_trigger: bool
    request_device_id: str
    active_device_id: str
    subscribe_only: bool
    thinking_strength: Optional[str]
    run_id_from_client: str
    replay_from: int
    msg_nonempty: bool
    # 传输层事实（内部自调用取默认；随 runtime.start(context=req) 直达 Runner）
    client_ip: str = "internal"
    authorization: str = ""
    received_at: float = 0.0
    request_id: str = ""
    origin_device_id: str = ""
    # 重答锚（协议解析在此收口；语义执行是框架会话操作）
    after_user_index: Optional[int] = None
    regenerate_after_task_id: str = ""
    regenerate_after_message_id: str = ""
    regenerate_user_message_id: str = ""
    regenerate_reply_message_id: str = ""
    confirm_truncate: bool = False
    intent: Intent = field(default=Intent.SUBSCRIBE)
    background_event_anchor: str = ""  # Assigned from canonical history by the server.
    speed_preference: Optional[str] = None

    def validate(self) -> None:
        """组合合法性检查（逐条与历史端点内联版同序同文案）。"""
        b = self
        if b.background_trigger and b.speed_preference in ("fast", "ultrafast"):
            raise HTTPException(
                status_code=400,
                detail="speed_preference_unsupported_trigger: 后台触发请求不支持加速档位。",
            )
        if b.body.get("speed_preference") is not None:
            from agent.llm_system import codex_catalog
            try:
                codex_catalog.normalize_speed_preference(b.body.get("speed_preference"))
            except codex_catalog.SpeedPreferenceError as exc:
                raise HTTPException(status_code=exc.status_code, detail=f"{exc.code}: {exc.message}") from None
        if b.regenerate_reply_message_id and b.raw_client_message is not None:
            raise HTTPException(status_code=400, detail="回复消息锚点不接受编辑正文；编辑用户消息请使用用户消息锚点。")
        stable_anchors = (bool(b.regenerate_after_message_id) + bool(b.regenerate_after_task_id)
                         + bool(b.regenerate_reply_message_id) + bool(b.regenerate_user_message_id))
        if stable_anchors and (not b.regenerate or stable_anchors > 1 or b.after_user_index is not None):
            raise HTTPException(
                status_code=400,
                detail="重新回答必须使用 regenerate，且用户消息 ID、回复消息 ID、后台提醒消息 ID、task_id、user 序号只能选择一种锚点。",
            )
        if (not b.regenerate and not b.continue_agent and not b.internal_resume
                and not b.background_trigger and not b.resume_user_interaction
                and not b.send_queue_trigger and not b.msg_nonempty):
            raise HTTPException(status_code=400, detail="Message is required")

        if b.background_trigger and (
            b.regenerate or b.continue_agent or b.internal_resume or b.msg_nonempty
            or bool(b.attachments) or bool(b.refs) or b.subscribe_only
        ):
            raise HTTPException(
                status_code=400,
                detail="background_trigger cannot combine with message, attachments, regenerate, continue_agent, internal_resume, or subscribe_only",
            )

        if b.resume_user_interaction and (
            b.regenerate or b.continue_agent or b.internal_resume or b.background_trigger
            or b.msg_nonempty or bool(b.attachments) or bool(b.refs) or b.subscribe_only
        ):
            raise HTTPException(
                status_code=400,
                detail="resume_user_interaction cannot combine with message, attachments, regenerate, continue_agent, internal_resume, background_trigger, or subscribe_only",
            )

        if b.internal_resume and (
            b.regenerate or b.continue_agent or b.msg_nonempty
            or bool(b.attachments) or bool(b.refs) or b.subscribe_only
        ):
            raise HTTPException(
                status_code=400,
                detail="internal_resume_run_id cannot combine with message, attachments, regenerate, continue_agent, or subscribe_only",
            )

        if b.continue_agent and (
            b.regenerate or b.msg_nonempty or bool(b.attachments) or bool(b.refs)
            or b.subscribe_only
        ):
            raise HTTPException(
                status_code=400,
                detail="continue_agent cannot combine with message, attachments, subscribe_only, or regenerate",
            )

        if b.regenerate and b.raw_client_message is not None and not b.msg_nonempty:
            raise HTTPException(status_code=400, detail="Edited message cannot be empty")

        _bm = b.message
        if isinstance(_bm, list):
            _bm = cast(List[Any], _bm)
            _n_img = sum(
                1 for p in _bm
                if isinstance(p, dict) and cast(Dict[str, Any], p).get("type") == "image_url"
            )
            if _n_img > _chat_multimodal_max_images():
                raise HTTPException(
                    status_code=400,
                    detail=f"单条消息图片数量超过上限（最多 {_chat_multimodal_max_images()} 张）",
                )

    def log_user_message(self, log: Any, prefix: str) -> None:
        """入站用户消息日志（与历史端点内联版同文案）。"""
        if self.regenerate or self.continue_agent:
            return
        message = self.message
        if isinstance(message, str):
            _prev = message[:100] + ("..." if len(message) > 100 else "")
            log.info(f"{prefix}用户消息: {_prev}")
            log.info(f"{prefix}[用户消息全文]\n{message}")
        elif isinstance(message, list):
            message = cast(List[Any], message)
            _txt = _extract_text_from_message_content(message)
            _prev = _txt[:100] + ("..." if len(_txt) > 100 else "")
            _nimg = sum(
                1 for p in message
                if isinstance(p, dict) and cast(Dict[str, Any], p).get("type") == "image_url"
            )
            log.info(f"{prefix}用户消息(多模态): {_prev or '(无文字)'} 含图 {_nimg} 张")
            log.info(f"{prefix}[用户消息 multimodal 共 {len(message)} 段]")


def parse_chat_request(
    body: Any,
    *,
    device_header: Optional[str],
    client_ip: str = "internal",
    authorization: str = "",
) -> ChatRequest:
    """HTTP body → :class:`ChatRequest`（归一化 + 意图判定，纯函数不抛业务错）。

    逐字段与历史端点内联解析同语义；``thinking_strength`` 的 auto/空归一为 None
    （老前端不更新也正常），``replay_from`` 非法值静默归 0。
    """
    b: Dict[str, Any] = cast(Dict[str, Any], body) if isinstance(body, dict) else {}
    raw_client_message = b.get("message")
    attachments = _extract_flops_attachments_from_raw_message(raw_client_message)
    refs = _extract_flops_refs_from_request_body(b)
    message = _normalize_client_chat_message(raw_client_message)
    regenerate = b.get("regenerate") is True
    continue_agent = b.get("continue_agent") is True
    internal_resume_run_id = str(b.get("internal_resume_run_id") or "").strip()
    internal_resume = bool(internal_resume_run_id)
    background_trigger = b.get("background_trigger") is True
    resume_user_interaction = b.get("resume_user_interaction") is True
    send_queue_trigger = b.get("send_queue_trigger") is True
    request_device_id = (b.get("device_id") or "").strip()
    active_device_id = request_device_id or (device_header or "").strip()
    from infra.device_attribution import sanitize_device_id
    origin_device_id = sanitize_device_id(device_header)
    subscribe_only = bool(b.get("subscribe_only"))
    _raw_strength = b.get("thinking_strength")
    thinking_strength: Optional[str] = (
        str(_raw_strength).strip() if _raw_strength is not None else ""
    ) or None
    if thinking_strength and thinking_strength.lower() == "auto":
        thinking_strength = None
    _raw_speed = b.get("speed_preference")
    speed_preference: Optional[str] = (
        _raw_speed.strip().lower() if isinstance(_raw_speed, str) else None
    ) or None
    if speed_preference == "standard":
        speed_preference = None
    run_id_from_client = str(b.get("run_id") or "").strip()
    replay_from = b.get("replay_from")
    try:
        replay_from = int(replay_from) if replay_from is not None else 0
    except (TypeError, ValueError):
        replay_from = 0
    msg_nonempty = (
        _client_chat_message_nonempty(message)
        or bool(attachments)
        or bool(refs)
        or (b.get("direct_subagent") is not None)
        or (b.get("slash_skill") is not None)
    )
    _raw_aui = b.get("after_user_index")
    try:
        _aui = int(_raw_aui) if _raw_aui is not None else None
    except (TypeError, ValueError):
        _aui = None
    req = ChatRequest(
        after_user_index=_aui,
        regenerate_user_message_id=str(b.get("regenerate_user_message_id") or "").strip(),
        regenerate_reply_message_id=str(b.get("regenerate_reply_message_id") or "").strip(),
        regenerate_after_task_id=str(b.get("regenerate_after_task_id") or "").strip(),
        regenerate_after_message_id=str(b.get("regenerate_after_message_id") or "").strip(),
        confirm_truncate=bool(
            b.get("confirm_non_latest_regenerate") or b.get("force_truncate")
        ),
        client_ip=(client_ip or "internal"),
        authorization=(authorization or "").strip(),
        received_at=time.time(),
        request_id=uuid.uuid4().hex[:8],
        body=b,
        raw_client_message=raw_client_message,
        message=message,
        attachments=attachments,
        refs=refs,
        regenerate=regenerate,
        continue_agent=continue_agent,
        internal_resume_run_id=internal_resume_run_id,
        internal_resume=internal_resume,
        background_trigger=background_trigger,
        resume_user_interaction=resume_user_interaction,
        send_queue_trigger=send_queue_trigger,
        request_device_id=request_device_id,
        active_device_id=active_device_id,
        origin_device_id=origin_device_id,
        subscribe_only=subscribe_only,
        thinking_strength=thinking_strength,
        speed_preference=speed_preference,
        run_id_from_client=run_id_from_client,
        replay_from=replay_from,
        msg_nonempty=bool(msg_nonempty),
    )
    req.intent = classify(b, message_nonempty=req.msg_nonempty)
    return req
