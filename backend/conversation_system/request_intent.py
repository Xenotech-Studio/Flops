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

from enum import Enum
from typing import Any, Dict, Optional


class Intent(str, Enum):
    SUBSCRIBE = "subscribe"
    NEW_MESSAGE = "new_message"
    REGENERATE = "regenerate"
    CONTINUE = "continue"
    RESUME_RUN = "resume_run"
    BACKGROUND_TRIGGER = "background_trigger"
    RESUME_INTERACTION = "resume_interaction"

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
        )


# 内部自调用优先级最高：它们由服务端构造，语义明确，不该被 body 里的其它字段干扰。
_INTERNAL_ORDER = (
    ("internal_resume_run_id", Intent.RESUME_RUN),
    ("background_trigger", Intent.BACKGROUND_TRIGGER),
    ("resume_user_interaction", Intent.RESUME_INTERACTION),
)


def classify(
    body: Optional[Dict[str, Any]],
    *,
    is_chat_v2: bool,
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
    5. **什么都没有** —— v2 下视同接流（刷新页面、换设备的常态），v1 没有这个概念
       所以仍按新消息处理，由下游报参数错误。
    """
    body = body if isinstance(body, dict) else {}

    if is_chat_v2:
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
    return Intent.SUBSCRIBE if is_chat_v2 else Intent.NEW_MESSAGE


def conflicting_fields(body: Optional[Dict[str, Any]], *, message_nonempty: bool) -> list:
    """同时要求多件互斥的事时，把冲突的字段名列出来。

    返回空列表表示没冲突。之所以报**字段名**而不是一句「参数错误」：这些请求多半来自
    别人写的客户端，告诉他哪几个字段打架，他才知道去掉哪个。
    """
    asked = []
    if message_nonempty:
        asked.append("message")
    for field in ("regenerate", "continue_agent", "subscribe_only"):
        if (body or {}).get(field) is True:
            asked.append(field)
    return asked if len(asked) > 1 else []


__all__ = ["Intent", "classify", "conflicting_fields"]
