"""Agent —— 这个助手**是谁**。

人设指令、记忆、可见工具集、模型偏好。

为什么它是独立名词，而不是 Runtime 的几个配置项
-----------------------------------------------

因为**一个进程里可以有多个人设**，而它们共享同一个 LLM 客户端、同一个数据库、同一套
执行端。若把人设塞进 Runtime，两个 agent 就得两个 Runtime —— 但两者的基础设施部分
完全相同，那是错误的切分。

    Runtime   基础设施       运维关心：连哪个 provider、写哪个库
    Agent     这个助手是谁    产品关心：叫什么、记得什么、能用哪些工具
    Session   某个 Agent 的一场对话

记忆为什么属于 Agent
--------------------

记忆的三个性质都指向**身份**而非某场对话：长期属于这个助手、在拼 prompt 时被读、
回合结束后被更新。挂在 Session 上的话，换一场对话就失忆；挂在 Runtime 上的话，
同进程的两个人设会共用记忆 —— 两种都不对。

内核与产品的界
--------------

**机制进内核**：agent 有记忆；记忆在构建请求时被读入；回合结束后被更新。
**策略进产品**：记忆存哪个 key、用什么提示词蒸馏、多少天过期、要不要加密。

所以本模块只定义 :class:`Memory` 协议，一行存储代码都没有。

记忆更新为什么不挡着订阅者
--------------------------

``remember()`` 往往是几次 LLM 调用（整理、归档、去重），耗时以秒计。如果在 run 收尾
时 await 它，订阅者的流就要多等这几秒才结束 —— 用户明明已经读完回复了，界面还在转。

所以内核的约定是：**记忆更新发生在这一轮对订阅者已经结束之后**。
:meth:`Agent.schedule_remember` 把它放到后台，失败只记日志不影响这一轮 —— 记忆没更新
是「下次少记得一点」，让它把一次正常回复变成报错则是本末倒置。
"""
from __future__ import annotations

from typing_extensions import override
import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable

from flops_agent.entities.query import Query
from flops_agent.entities.session import Session

logger = logging.getLogger(__name__)


def _empty_dict() -> Dict[str, Any]:
    return {}


@runtime_checkable
class Memory(Protocol):
    """agent 的记忆。**存取方式完全由产品决定**，内核只规定何时调用。"""

    async def recall(self, session: Optional[Session], *, query: Optional[Query] = None) -> str:
        """取出要放进本次请求的记忆文本；没有可回空串。

        在**构建请求时**调用，所以它看得到本轮的 query —— 产品可以据此只取相关的
        部分，而不是每次都把全部记忆塞进 prompt。
        """
        ...

    async def remember(self, session: Session) -> None:
        """回合结束后更新记忆。在后台跑，不阻塞本轮的收尾。"""
        ...


@dataclass
class Agent:
    """一个助手的身份。

    除 :attr:`memory` 外全是数据。它对外只提供**关于自己的文本**（:meth:`persona` /
    :meth:`recall`）和回合后的记忆更新（:meth:`schedule_remember`）。怎么把这些文本
    放进 LLM 请求是 Runner 的事（``Runner.build_request`` 读、``Runner.build_system_prompt``
    组织）—— Agent 不知道请求长什么样，也不该知道：请求是 wire 层的形状，身份不是。
    """

    id: str = ""
    name: str = ""

    instructions: str = ""
    """人设指令。进 system 消息。"""

    model: Optional[str] = None
    """模型偏好。为空则用 ``Runtime.model`` —— agent 不必关心基础设施选了谁。"""

    tools: Optional[List[Dict[str, Any]]] = None
    """**可见**工具集。``None`` 表示「用 runtime 的全集」，空列表表示「一个都不给」。

    这个区分是实的：一个只聊天的人设要能明确表达「我不用工具」，而不是被当成
    「没配置，那就全给上」。
    """

    memory: Optional[Memory] = None

    metadata: Dict[str, Any] = field(default_factory=_empty_dict)
    """产品自己要挂的东西，内核不解释。"""

    # ── 给 Runner 的文本 ─────────────────────────────────────────────────────

    async def persona(self, session: Optional[Session], *, query: Optional[Query] = None) -> str:
        """这个助手的人设文本；空串表示没有。覆写点。

        默认返回 :attr:`instructions`（静态人设）。人设按会话绑定、或要从存储读的
        产品覆写本方法。签名与 :meth:`recall` 对称：两者都是「交给 Runner 的一段
        文本」，Runner 负责把它们组织进 system（``Runner.build_system_prompt``）。
        """
        return self.instructions

    async def recall(self, session: Optional[Session], *, query: Optional[Query] = None) -> str:
        """读记忆。**没有记忆、或读失败，都返回空串继续这一轮。**

        读不到记忆的回复是「今天有点健忘」，读不到就报错的回复是「这个功能坏了」。
        前者用户还能用，后者不能 —— 何况记忆后端往往是可选组件。
        """
        if self.memory is None:
            return ""
        try:
            return await self.memory.recall(session, query=query) or ""
        except Exception:
            logger.exception("agent %s recall failed", self.id or self.name)
            return ""

    def schedule_remember(self, session: Session) -> "Optional[asyncio.Task[None]]":
        """安排回合结束后的记忆更新。**立即返回**，不等它跑完。

        为什么不 await：``remember`` 往往是几次 LLM 调用，await 它意味着订阅者的流
        要多等这几秒才结束 —— 用户已经读完回复了，界面还在转。

        返回 Task 便于测试与优雅关停；调用方通常不用管它。
        """
        memory = self.memory
        if memory is None:
            return None

        async def _run() -> None:
            try:
                await memory.remember(session)
            except Exception:
                # 记忆没更新 = 下次少记得一点；让它把一次正常回复变成报错则是本末倒置。
                logger.exception("agent %s remember failed", self.id or self.name)

        try:
            return asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            return None                      # 没有事件循环（同步上下文）—— 跳过
    # ── ─────────────────────────────────────────────────────────────────────

    @override
    def __repr__(self) -> str:
        bits = [self.name or self.id or "unnamed"]
        if self.model:
            bits.append(self.model)
        if self.tools is not None:
            bits.append(f"{len(self.tools)} tools")
        if self.memory is not None:
            bits.append("memory")
        return f"<Agent {' '.join(bits)}>"


__all__ = ["Agent", "Memory"]
