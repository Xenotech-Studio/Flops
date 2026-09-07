"""Query —— 这一轮往对话里贡献了什么。

``runtime.run(session, query)`` 的入参。**定义严格取「贡献」之义**：只有真正往对话
里添了新东西，才需要 Query。

由此排除掉几类看似相关、实则不是 Query 的东西：

* **重新生成** —— 没有贡献任何内容，它是两步：``session.truncate_after(msg_id)``
  丢弃一段历史，再 ``runtime.run(session)`` 无输入地跑。
* **续写** —— 同样无输入，就是 ``runtime.run(session)``。
* **只订阅 / 进程重启后接管** —— 根本不推进对话，是 Run 层的操作。

「重新生成」与「续写」跑起来行为不同，但**不需要调用方声明** —— 从会话状态即可判定：

    跑之前最后一条是 user 消息   → 追加一条新的 assistant（即「重新生成」）
    跑之前最后一条是半截 assistant → 接着它写（即「续写」）

二者本就是同一条落位规则的两种情形。让状态说话而非让标志说话，可以杜绝
「标志与状态不一致」这类 bug（我们真踩过：续写内容被拼了两遍）。
"""
from __future__ import annotations

from typing_extensions import override
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Union


def _empty_dict_list() -> List[Dict[str, Any]]:
    return []


def _empty_dict() -> Dict[str, Any]:
    return {}


class Contributor(str, Enum):
    """这次贡献来自谁。决定它在历史里如何被标记，以及是否算「用户回合」。"""

    USER = "user"
    """用户说话 —— 最常见的形态。"""

    ANSWER = "answer"
    """用户对挂起提问 / 确认卡的回应。内容是结构化选择，不是自由文本。"""

    SYSTEM_EVENT = "system_event"
    """系统事件（后台任务完成等）触发的自主推进 —— 没有人在等着看，但 agent 该有反应。"""


@dataclass
class Query:
    """这一轮的贡献。

    Args:
        content: 文本，或 OpenAI 风格的多模态内容块列表。
        by: 贡献者，见 :class:`Contributor`。
        attachments: 附件元数据（URL / 文件名 / MIME…）。内核不解释，原样带给产品侧。
        refs: 产品自定义引用（文档、任务、代码位置…）。内核不解释。
        metadata: 内核**绝不触碰**的产品字段（设备 id、客户端上下文…）。
            凡是内核会读的信息，都应提升为正式字段而非塞这里 ——
            否则就是又开了一个无类型的杂物抽屉。
    """

    content: Optional[Union[str, List[Dict[str, Any]]]] = None
    by: Contributor = Contributor.USER
    attachments: List[Dict[str, Any]] = field(default_factory=_empty_dict_list)
    refs: List[Dict[str, Any]] = field(default_factory=_empty_dict_list)
    metadata: Dict[str, Any] = field(default_factory=_empty_dict)

    @property
    def is_empty(self) -> bool:
        """没带来任何新东西。空 Query 等价于 ``runtime.run(session)``（从现状接着跑）。"""
        if self.attachments or self.refs:
            return False
        if isinstance(self.content, str):
            return not self.content.strip()
        return not self.content

    @property
    def is_user_initiated(self) -> bool:
        """是否有人在等这次回复（系统事件触发的自主推进不算）。"""
        return self.by is not Contributor.SYSTEM_EVENT

    # ── 常用构造 ─────────────────────────────────────────────────────────────

    @classmethod
    def text(cls, text: str, **kw: Any) -> "Query":
        """用户说了一句话。"""
        return cls(content=text, **kw)

    @classmethod
    def answer(cls, content: Any, **kw: Any) -> "Query":
        """用户回应了挂起的提问 / 确认卡。"""
        return cls(content=content, by=Contributor.ANSWER, **kw)

    @classmethod
    def event(cls, content: Any, **kw: Any) -> "Query":
        """系统事件触发的自主推进。"""
        return cls(content=content, by=Contributor.SYSTEM_EVENT, **kw)

    @override
    def __repr__(self) -> str:
        if isinstance(self.content, str):
            preview = self.content[:40].replace("\n", " ")
        elif self.content:
            preview = f"<{len(self.content)} blocks>"
        else:
            preview = ""
        extra = "".join(
            s for s in (
                f" +{len(self.attachments)}att" if self.attachments else "",
                f" +{len(self.refs)}ref" if self.refs else "",
            )
        )
        return f"<Query by={self.by.value} {preview!r}{extra}>"


__all__ = ["Query", "Contributor"]
