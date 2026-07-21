"""工具执行后的交互 —— 「停在这里等用户拍板」。

某些工具跑完并不给出最终结果，而是**要一个人来定夺**：选择题摆出来了、危险命令
等确认。这时这一轮不能就这么往下走，有三种去向：

* **继续** —— 没有交互需求（绝大多数工具），或产品已就地把结果换成了终态
* **等待** —— 原地等用户回应。适合秒级决策：连接不断、心跳帧照发，答完接着跑
* **挂起** —— 结束本轮，把「等谁回应什么」记下来。用户在**另一次请求**里回应后
  再起一轮续上。适合可能等很久的场景（用户关掉页面去吃饭了）

「等待」与「挂起」的取舍是产品决定：等待省一次往返但占着连接与 worker，挂起更
稳健但要处理「怎么续起」。内核只提供表达方式，不替产品选。

为什么是数据而不是异常：控制流留在 ``run_step`` 里一眼可读。抛异常会把「暂停」
这件正常的事伪装成错误，且难以携带「等什么」的信息。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncIterator, Dict, Optional


class InteractionKind(str, Enum):
    CONTINUE = "continue"
    """无需交互，用当前结果往下走。"""

    WAIT = "wait"
    """原地等用户回应（连接不断）。"""

    SUSPEND = "suspend"
    """结束本轮，等另一次请求把它续起。"""


#: ``result`` 未被覆盖时的哨兵 —— ``None`` 是合法结果，不能拿它当「没给」。
UNSET = object()


@dataclass
class Interaction:
    """工具执行后该怎么走。"""

    kind: InteractionKind = InteractionKind.CONTINUE
    result: Any = UNSET
    """``CONTINUE``：用它替换工具结果（不给则保持原样）。"""

    marker: Dict[str, Any] = field(default_factory=dict)
    """``SUSPEND``：记下「在等谁回应什么」，续起时据此重入。"""

    waiter: Optional[AsyncIterator] = None
    """``WAIT``：异步生成器，产出 ``(事件 或 None, 结果 或 UNSET)``。

    产出事件用于发心跳帧（长时间等待时保活连接）；产出非 ``UNSET`` 的结果表示
    用户回应了，该结果即工具的最终结果。生成器自然结束 = 等待超时。
    """

    @classmethod
    def proceed(cls, result: Any = UNSET) -> "Interaction":
        return cls(InteractionKind.CONTINUE, result=result)

    @classmethod
    def wait_for(cls, waiter: AsyncIterator) -> "Interaction":
        return cls(InteractionKind.WAIT, waiter=waiter)

    @classmethod
    def suspend(cls, **marker: Any) -> "Interaction":
        return cls(InteractionKind.SUSPEND, marker=marker)


class StepPlan:
    """本步该怎么开始。

    默认是「调 LLM」，但有两类情形不该调：

    * **恢复**：上一轮已经把 tool_calls 发出去了，进程重启 / 挂起续起时要**接着
      派发**，再调一次 LLM 会让模型重复请求同一批工具
    * **桥接**：产品替 agent 直接注入一次工具调用（如把子 agent 抛回的问题原样
      转呈给用户），本步没有让模型说话的必要

两者都是「本步不调 LLM，直接派发这组已有的调用」。
    """

    __slots__ = ("skip_llm", "tool_calls", "stop", "reason")

    def __init__(
        self,
        *,
        skip_llm: bool = False,
        tool_calls: Optional[list] = None,
        stop: bool = False,
        reason: str = "",
    ):
        self.skip_llm = skip_llm
        self.tool_calls = tool_calls or []
        self.stop = stop
        self.reason = reason

    @classmethod
    def call_llm(cls) -> "StepPlan":
        """常态：调 LLM。"""
        return cls()

    @classmethod
    def dispatch(cls, tool_calls: list) -> "StepPlan":
        """本步不调 LLM，直接派发这组已有的工具调用。

        「凭空注入调用」用这个，不要用 ``prepare_dispatch`` —— 后者的语义是
        「调整模型要求的那批」，模型没要求时不会被调用。
        """
        return cls(skip_llm=True, tool_calls=list(tool_calls))

    @classmethod
    def finish(cls, reason: str = "stop") -> "StepPlan":
        """本步什么都不做，直接结束这一轮。"""
        return cls(stop=True, reason=reason)

    def __repr__(self) -> str:
        if self.stop:
            return f"<StepPlan finish {self.reason!r}>"
        if self.skip_llm:
            return f"<StepPlan dispatch {len(self.tool_calls)} calls>"
        return "<StepPlan call_llm>"


__all__ = ["Interaction", "InteractionKind", "StepPlan", "UNSET"]
