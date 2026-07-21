"""
助手消息里「思考 / 推理」字段在不同 OpenAI-兼容实现里名称不一（reasoning_content、thinking、reasoning 等）。

Flops 在 Redis 与内部逻辑中优先使用 **reasoning_content** 作为统一存储；在发给 litellm 前按需映射为
当前模型供应商在 wire 上要求的键（见 ``reasoning_wire_key_for_model``，可按供应商追加分支）。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, List

# 从消息 dict 中读取时尝试的键顺序（与流式 delta 上常用字段对齐）
_INBOUND_REASONING_ALIASES = ("reasoning_content", "thinking", "reasoning")


def extract_canonical_reasoning_text(m: Dict[str, Any]) -> str:
    """从单条 message 中取出非空的推理文本（多别名择一）。"""
    if not isinstance(m, dict) or m.get("role") != "assistant":
        return ""
    for k in _INBOUND_REASONING_ALIASES:
        v = m.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def merge_reasoning_aliases_to_canonical(m: Dict[str, Any]) -> None:
    """
    将 thinking / reasoning 等合并进 reasoning_content 并仅保留统一键（助理消息就地修改）。
    无推理内容时不动。
    """
    if not isinstance(m, dict) or m.get("role") != "assistant":
        return
    text = extract_canonical_reasoning_text(m)
    if not text:
        return
    m["reasoning_content"] = text
    for k in ("thinking", "reasoning"):
        m.pop(k, None)


def reasoning_wire_key_for_model(model_id: str) -> str:
    """
    发往 litellm 时，助理消息中「推理/思考」应使用的字段名。

    当前接入的 OpenAI 兼容线路（含 DeepSeek 思考模式回传）均使用 ``reasoning_content``。
    若某供应商文档要求其它键名（例如仅识别 ``thinking``），请在此按 ``model_id`` 前缀分支返回。
    """
    return "reasoning_content"


def wire_assistant_messages_for_model(model_id: str, messages: List[Any]) -> List[Any]:
    """
    深拷贝 messages，将助理消息中的推理字段整理为**单一** wire 键，避免多别名并发导致下游歧义。

    同时清理 assistant 消息里非法的 ``tool_calls`` 值（``None`` 或空数组）——
    DeepSeek 等供应商强校验 ``messages[i].tool_calls`` 必须非空，历史打断残留 /
    旧格式消息里的 ``tool_calls: null`` / ``tool_calls: []`` 会被 400 拒绝。
    只作用于发往模型的 wire 副本，不动 canonical 存储。

    使用场景：在构造最终 ``litellm.acompletion(..., messages=...)`` 之前调用一次。
    """
    out = copy.deepcopy(messages)
    wire_key = reasoning_wire_key_for_model(model_id)
    for m in out:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        text = extract_canonical_reasoning_text(m)
        for k in _INBOUND_REASONING_ALIASES:
            m.pop(k, None)
        if text:
            m[wire_key] = text
        # 清理非法 tool_calls：None 或空 list 直接移除该键（等价于「本轮无工具调用」）。
        # 真实工具调用的 tool_calls 必然是非空 list，不受影响。
        _tc = m.get("tool_calls")
        if "tool_calls" in m and (_tc is None or (isinstance(_tc, list) and not _tc)):
            m.pop("tool_calls", None)
    return out
