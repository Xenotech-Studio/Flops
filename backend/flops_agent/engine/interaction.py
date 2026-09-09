"""工具执行后的交互 —— 「停在这里等用户拍板」。

某些工具跑完并不给出最终结果，而是**要一个人来定夺**：选择题摆出来了、危险命令
等确认。这时这一轮不能就这么往下走，有三种去向：

* **继续** —— 没有交互需求（绝大多数工具），或产品已就地把结果换成了终态
* **等待** —— 原地等用户回应。适合秒级决策：连接不断、心跳帧照发，答完接着跑
* **挂起** —— 结束本轮，把「等谁回应什么」记下来。用户在**另一次请求**里回应后
  再起一轮续上。适合可能等很久的场景（用户关掉页面去吃饭了）

「等待」与「挂起」的取舍是产品决定：等待省一次往返但占着连接与 worker，挂起更
稳健但要处理「怎么续起」。框架只提供表达方式，不替产品选。

为什么是数据而不是异常：控制流留在 ``run_step`` 里一眼可读。抛异常会把「暂停」
这件正常的事伪装成错误，且难以携带「等什么」的信息。
"""
from __future__ import annotations

from typing_extensions import override
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncIterator, Dict, List, Optional


def _empty_dict() -> Dict[str, Any]:
    return {}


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

    marker: Dict[str, Any] = field(default_factory=_empty_dict)
    """``SUSPEND``：记下「在等谁回应什么」，续起时据此重入。"""

    waiter: Optional[AsyncIterator[Any]] = None
    """``WAIT``：异步生成器，产出 ``(事件 或 None, 结果 或 UNSET)``。

    产出事件用于发心跳帧（长时间等待时保活连接）；产出非 ``UNSET`` 的结果表示
    用户回应了，该结果即工具的最终结果。生成器自然结束 = 等待超时。
    """

    @classmethod
    def proceed(cls, result: Any = UNSET) -> "Interaction":
        return cls(InteractionKind.CONTINUE, result=result)

    @classmethod
    def wait_for(cls, waiter: AsyncIterator[Any]) -> "Interaction":
        return cls(InteractionKind.WAIT, waiter=waiter)

    @classmethod
    def suspend(cls, marker: Optional[Dict[str, Any]] = None, **extra: Any) -> "Interaction":
        m = dict(marker or {})
        m.update(extra)
        return cls(InteractionKind.SUSPEND, marker=m)


@dataclass
class InteractionRequest:
    """工具 handler 的一种返回值：「这一步我做不了主，要问人」。

    框架看到它就把这一轮**挂起**（``handle_tool_call`` → SUSPEND）：发 :class:`InteractionRequested`
    与 :class:`Suspended`，在会话上记下待答交互（kind / tool_call_id / payload），本轮以 SUSPENDED
    收束。用户的回应以 ``Query(by=Contributor.ANSWER)`` 起下一轮，框架把它变成这次调用的工具结果
    （``Runner.apply_answer``），模型接着跑 —— 对模型而言这就是一个返回用户答案的普通工具。
    """

    kind: str
    payload: Dict[str, Any] = field(default_factory=_empty_dict)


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
        tool_calls: Optional[List[Any]] = None,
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
    def dispatch(cls, tool_calls: List[Any]) -> "StepPlan":
        """本步不调 LLM，直接派发这组已有的工具调用。

        「凭空注入调用」用这个，不要用 ``prepare_dispatch`` —— 后者的语义是
        「调整模型要求的那批」，模型没要求时不会被调用。
        """
        return cls(skip_llm=True, tool_calls=list(tool_calls))

    @classmethod
    def finish(cls, reason: str = "stop") -> "StepPlan":
        """本步什么都不做，直接结束这一轮。"""
        return cls(stop=True, reason=reason)

    @override
    def __repr__(self) -> str:
        if self.stop:
            return f"<StepPlan finish {self.reason!r}>"
        if self.skip_llm:
            return f"<StepPlan dispatch {len(self.tool_calls)} calls>"
        return "<StepPlan call_llm>"


# ── 工具门禁（before_tool）与回合收束（on_turn_end）——原 hooks.py 词汇并入 ──


class ToolAction(Enum):
    PROCEED = "proceed"    # 照原样执行
    REWRITE = "rewrite"    # 改跑 ``gate.call``
    DENY = "deny"          # 跳过执行，用 ``gate.result`` 作结果
    SUSPEND = "suspend"    # 挂起本轮；``gate.marker`` 是续起负载


@dataclass
class ToolGate:
    """``before_tool`` 的裁决：放行 / 改写 / 拒绝 / 挂起。"""

    action: ToolAction = ToolAction.PROCEED
    call: Any = None                              # REWRITE：替换调用
    result: Any = None                            # DENY：短路结果
    marker: Dict[str, Any] = field(default_factory=_empty_dict)  # SUSPEND：续起负载

    @classmethod
    def proceed(cls) -> "ToolGate":
        return cls(ToolAction.PROCEED)

    @classmethod
    def rewrite(cls, call: Any) -> "ToolGate":
        return cls(ToolAction.REWRITE, call=call)

    @classmethod
    def deny(cls, result: Any) -> "ToolGate":
        return cls(ToolAction.DENY, result=result)

    @classmethod
    def suspend(cls, marker: Dict[str, Any]) -> "ToolGate":
        return cls(ToolAction.SUSPEND, marker=marker)

    @property
    def proceeding(self) -> bool:
        return self.action in (ToolAction.PROCEED, ToolAction.REWRITE)

    @property
    def effective_call(self) -> Any:
        return self.call if self.action is ToolAction.REWRITE else None


class TurnAction(Enum):
    AUTO = "auto"            # 框架默认：本步派发过工具才继续
    CONTINUE = "continue"    # 无工具也继续（回合边界有新输入等）
    STOP = "stop"            # 就此收束


@dataclass
class TurnDecision:
    """``on_turn_end`` 的裁决 —— 同一 run 续步还是收束。"""

    action: TurnAction = TurnAction.AUTO
    reason: str = ""

    @classmethod
    def auto(cls) -> "TurnDecision":
        return cls(TurnAction.AUTO)

    @classmethod
    def keep_going(cls) -> "TurnDecision":
        return cls(TurnAction.CONTINUE)

    @classmethod
    def stop(cls, reason: str = "stop") -> "TurnDecision":
        return cls(TurnAction.STOP, reason=reason)

    def should_continue(self, had_tools: bool) -> bool:
        if self.action is TurnAction.CONTINUE:
            return True
        if self.action is TurnAction.STOP:
            return False
        return had_tools


__all__ = [
    "Interaction",
    "InteractionKind",
    "StepPlan",
    "ToolAction",
    "ToolGate",
    "TurnAction",
    "TurnDecision",
    "UNSET",
]
