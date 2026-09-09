"""Inbox —— 回合外到达的输入怎么进入一轮执行。

服务型 agent 的固有情形：agent 正在干活，用户又发了一条（或外部系统投来一条）。
「一轮执行不因客户端断开而中止」的另一面就是「新输入不该打断也不该丢」——
它需要一个明确的投递时机。框架承认两种：

* ``deliver="turn"`` —— **等这轮工作收束再发**。当前这段工作（工具循环）跑完、
  模型给出收尾正文后，把消息作为新的用户回合续跑同一 run。适合「你先忙完手头
  的，忙完看这条」。
* ``deliver="step"`` —— **在最近的循环间隔点插入**。本步工具全部跑完、下次调
  模型之前，把消息插进当前工作，模型下一步即见。适合「现在就看一眼这条再继续」。

turn 收束点本身也是一个间隔点：``poll("turn")`` 应同时给出两类消息 ——
一条 step 消息如果一直没等到下一个工具步（模型直接收尾了），就在收束点投递，
绝不滞留到 run 结束之后。

机制与策略的分界（与 ``Database`` 同构）：**何时轮询、怎么落历史、怎么续跑是
机制，进框架**（``Runner.run_step`` / ``should_continue`` 驱动）；**队列存在哪、
消息什么形态、跨进程怎么可见是部署事实**，产品层实现本协议注入。零配置默认是
进程内的 :class:`MemoryInbox`。

历史正确性是框架责任：投递只是把消息**原样 append** 进会话 —— 两种边界上历史
都已经是完整合法的（工具步尾是 tool 结果、收束点尾是 assistant 正文轮），
**绝不为了投递去补造 assistant 轮**。（真实事故：产品层自铸的续跑逻辑在工具步
尾补了一条空 assistant，落库成永久的「损坏消息」。）
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Protocol, runtime_checkable


@runtime_checkable
class Inbox(Protocol):
    """投递队列协议。实现方决定存储与可见性（内存 / Redis / 数据库）。"""

    async def poll(self, session: Any, boundary: str) -> List[Dict[str, Any]]:
        """取出（并移除）该边界可投递的消息，按入队序。

        Args:
            session: 当前会话（取 ``session_id`` / ``owner_id`` 定位队列）。
            boundary: ``"step"``（循环间隔点：本步工具跑完）或
                ``"turn"``（收束点：模型不再要工具）。收束点也是间隔点 ——
                ``poll("turn")`` 须同时返回两类消息。

        Returns:
            消息 dict 列表（``{"role": "user", "content": ...}`` 形态，产品层可带
            自己的元字段）。没有可投递的返回空列表。
        """
        ...


class MemoryInbox:
    """零配置默认实现：进程内队列。

    单进程部署（脚本、测试、小服务）开箱即用::

        runtime.deliver(session_id, {"role": "user", "content": "补充一句…"})

    多 worker / 跨进程部署需要共享存储，产品层自实现 :class:`Inbox` 注入。
    """

    def __init__(self) -> None:
        self._queues: Dict[str, Dict[str, List[Dict[str, Any]]]] = defaultdict(
            lambda: {"step": [], "turn": []}
        )

    def push(self, session_id: str, message: Dict[str, Any], *, deliver: str = "turn") -> None:
        """入队一条。``deliver``: ``"turn"``（等收束）| ``"step"``（最近间隔点）。"""
        if deliver not in ("turn", "step"):
            raise ValueError(f'deliver must be "turn" or "step", got {deliver!r}')
        self._queues[str(session_id)][deliver].append(dict(message))

    async def poll(self, session: Any, boundary: str) -> List[Dict[str, Any]]:
        q = self._queues.get(str(getattr(session, "session_id", session)))
        if not q:
            return []
        out: List[Dict[str, Any]] = []
        # step 消息任何边界都可投；turn 消息只在收束点投。
        out.extend(q["step"])
        q["step"] = []
        if boundary == "turn":
            out.extend(q["turn"])
            q["turn"] = []
        return out


__all__ = ["Inbox", "MemoryInbox"]
