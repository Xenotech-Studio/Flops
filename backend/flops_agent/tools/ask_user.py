"""框架自带的「问用户」工具：``ask_user_question``。

模型给出带选项的问题 → 本工具把它规整后返回 :class:`InteractionRequest`（kind=ask_user_question）
→ 框架挂起本轮、发 ``InteractionRequested`` 与 ``Suspended`` → 用户点选 → 产品层以
``Query(by=Contributor.ANSWER, content=answers)`` 起下一轮 → 框架把 answers 注入成本工具的结果
→ 模型接着跑。产品层可传自己的工具定义（文案）替换默认。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, cast

from ..engine.interaction import InteractionRequest
from .registry import DEFAULT_REGISTRY, ToolContext, ToolRegistry

ASK_USER_QUESTION_DEF: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "ask_user_question",
        "description": "向用户提一个或多个带明确选项的问题，让用户单选/多选做决定。调用后本轮暂停等用户点选，用户的选择作为本工具的返回值 answers 回来，随即据此继续。",
        "parameters": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "description": "1~4 个问题。每个问题含 question、header(短标签)、multiSelect、options(2~4 个 {label, description})。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string"},
                            "header": {"type": "string"},
                            "multiSelect": {"type": "boolean"},
                            "options": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {"label": {"type": "string"}, "description": {"type": "string"}},
                                    "required": ["label"],
                                },
                            },
                        },
                        "required": ["question", "options"],
                    },
                }
            },
            "required": ["questions"],
        },
    },
}

MAX_QUESTIONS = 4
MAX_OPTIONS = 6


def normalize_questions(arguments: Any) -> List[Dict[str, Any]]:
    """把模型给的 questions 规整成固定形状（最多 4 题、每题最多 6 项；空题 / 空项丢弃）。"""
    out: List[Dict[str, Any]] = []
    raw = cast(Dict[str, Any], arguments).get("questions") if isinstance(arguments, dict) else None
    if not isinstance(raw, list):
        return out
    for q_raw in cast(List[Any], raw)[:MAX_QUESTIONS]:
        if not isinstance(q_raw, dict):
            continue
        q = cast(Dict[str, Any], q_raw)
        qtext = str(q.get("question") or "").strip()
        if not qtext:
            continue
        opts: List[Dict[str, str]] = []
        for o in cast(List[Any], q.get("options") or [])[:MAX_OPTIONS]:
            if isinstance(o, dict):
                od = cast(Dict[str, Any], o)
                if str(od.get("label") or "").strip():
                    opts.append({"label": str(od["label"]).strip(), "description": str(od.get("description") or "").strip()})
            elif isinstance(o, str) and o.strip():
                opts.append({"label": o.strip(), "description": ""})
        out.append({
            "question": qtext,
            "header": str(q.get("header") or "").strip()[:16],
            "multiSelect": bool(q.get("multiSelect")),
            "options": opts,
        })
    return out


async def _ask(arguments: Dict[str, Any], ctx: ToolContext) -> Any:
    qs = normalize_questions(arguments)
    if not qs:
        return {
            "success": False,
            "error": "ask_user_question 需要 questions:[{question, options:[{label, description}], multiSelect}]（1~4 个问题，每题 2~4 个选项）",
        }
    return InteractionRequest(kind="ask_user_question", payload={"questions": qs})


def register_ask_user_question(registry: Optional[ToolRegistry] = None, *, tool_def: Optional[Dict[str, Any]] = None) -> None:
    """把 ask_user_question 挂到根路径 ``/tools``（根级常驻，无需开包）。``tool_def`` 传产品层自己的文案。"""
    reg = registry if registry is not None else DEFAULT_REGISTRY
    reg.register_tool("/tools", "ask_user_question", tool_def or ASK_USER_QUESTION_DEF)
    reg.register_unified_handler("/tools", "ask_user_question", _ask)


__all__ = ["ASK_USER_QUESTION_DEF", "normalize_questions", "register_ask_user_question"]
