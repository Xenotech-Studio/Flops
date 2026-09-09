"""命令安全审查 —— 让「在用户机器上执行」这件事可交付。

**为什么这属于框架**：一个 agent runtime 只要提供了「在用户机器上跑命令」的能力，
就必须同时提供安全层。否则等于交付了一个远程代码执行原语却不管防护 —— 使用者
各自造轮子，造错了就是事故。安全审查不是本地执行的装饰，是它**可交付**的前提。

分层
----

框架提供**流程**（本模块），产品层提供**尺度**：

    扫描命中规则？ ──否──→ 放行
          │是
          ↓
    落在免审沙箱内？ ──是──→ 放行（带「已批准」标记重跑）
          │否
          ↓
    交审核员判定 ───→ allow          放行
                  ├─→ need_confirm   问用户（挂起 或 原地等待）
                  ├─→ withdraw       退回让 agent 换个做法（不惊动用户）
                  └─→ dangerous      直接拒绝

三个决定点全是产品层的判断，框架不预设：**哪些命令算危险**（规则表）、
**审核员多严格**（提示词与模型）、**要用户确认时是挂起还是原地等**（产品形态）。

失败时的默认
------------

审核员调不通、返回不可解析、超时 —— 一律**按需要确认处理，而非放行**。
安全机制的失败方向必须是保守的：审核挂了就多问用户一次，比默默放行一条 ``rm -rf``
好得多。这条在 :func:`fallback_decision` 里固化，不由产品层选择。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Protocol, cast, runtime_checkable


def _empty_matched() -> List[Dict[str, Any]]:
    return []


class Verdict(str, Enum):
    """审查结论。"""

    ALLOW = "allow"
    """放行。"""

    NEED_CONFIRM = "need_confirm_after_warning"
    """要用户拍板。**兜底值** —— 任何不确定都落到这里。"""

    WITHDRAW = "withdraw_and_rethink"
    """退回让 agent 换个做法。不惊动用户 —— 这不是用户拒绝，是审核建议改道。"""

    DANGEROUS = "dangerous_without_confirm"
    """直接拒绝，连问都不问。"""

    @classmethod
    def parse(cls, raw: Any) -> "Verdict":
        """把审核员给的字符串解析成结论；**认不出就要确认**，绝不默认放行。"""
        try:
            return cls(str(raw or "").strip())
        except ValueError:
            return cls.NEED_CONFIRM


@dataclass
class Rule:
    """一条危险命令规则。"""

    id: str
    pattern: str
    label: str
    """给用户看的说明 —— 「你要跑的这条命令会删文件」。"""
    risk: str = "medium"
    """``high`` / ``medium``。影响提示措辞，不改变流程走向。"""


@dataclass
class Review:
    """审查结果。"""

    verdict: Verdict
    reason: str = ""
    """为什么这么判 —— 给用户看的。"""
    advice: str = ""
    """更稳妥的做法 —— 给 agent 看的。"""
    matched: List[Dict[str, Any]] = field(default_factory=_empty_matched)
    command: str = ""
    raw: Optional[Dict[str, Any]] = None
    """审核员的原始输出，便于排查。"""

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW

    @property
    def needs_user(self) -> bool:
        """要不要惊动用户。``WITHDRAW`` 不算 —— 它是让 agent 自己换做法。"""
        return self.verdict is Verdict.NEED_CONFIRM


@runtime_checkable
class Inspector(Protocol):
    """审核员：给它命令与上下文，让它判断。

    通常是一次 LLM 调用，但也可以是规则引擎、人工队列、或直接返回固定结论。
    **判断尺度由实现决定**，框架不预设。
    """

    def review(
        self,
        command: str,
        *,
        cwd: str = "",
        matched: Optional[List[Dict[str, Any]]] = None,
        context: Any = None,
    ) -> Review:
        ...


def scan(command: str, rules: List[Any]) -> List[Dict[str, Any]]:
    """按规则表扫命令，返回命中项。

    一条规则的正则写错不该让整张表失效 —— 逐条容错，坏的跳过。
    否则某天有人手滑写了个不合法正则，整个安全层静默失守。
    """
    import re

    matched: List[Dict[str, Any]] = []
    text = (command or "").strip()
    if not text:
        return matched
    for rule in rules or []:
        if isinstance(rule, dict):
            rule_dict = cast(Dict[str, Any], rule)
            pattern = rule_dict.get("pattern")
        else:
            pattern = getattr(rule, "pattern", "")
        if not pattern:
            continue
        try:
            if not re.search(str(pattern), text, flags=re.IGNORECASE):
                continue
        except re.error:
            continue                      # 坏正则跳过，不影响其余规则
        if isinstance(rule, dict):
            rule_dict = cast(Dict[str, Any], rule)
            matched.append({
                "id": str(rule_dict.get("id") or ""),
                "label": str(rule_dict.get("label") or ""),
                "risk": str(rule_dict.get("risk") or "medium"),
                "pattern": str(pattern),
            })
        else:
            matched.append({
                "id": rule.id, "label": rule.label,
                "risk": rule.risk, "pattern": rule.pattern,
            })
    return matched


def fallback_decision(command: str, matched: List[Dict[str, Any]], reason: str) -> Review:
    """审核员不可用时的结论 —— **一律要求确认，绝不放行**。

    安全机制的失败方向必须保守：审核挂了就多问用户一次，
    比默默放行一条 ``rm -rf`` 好得多。这条不由产品层选择。
    """
    return Review(
        verdict=Verdict.NEED_CONFIRM,
        reason=reason or "安全审核不可用，出于谨慎需要你确认。",
        advice="请确认这条命令的影响范围后再决定是否执行。",
        matched=list(matched or []),
        command=command,
    )


__all__ = ["Verdict", "Rule", "Review", "Inspector", "scan", "fallback_decision"]
