"""
助手消息里「思考 / 推理」字段在不同 OpenAI-兼容实现里名称不一（reasoning_content、thinking、reasoning 等）。

Flops 在 Redis 与内部逻辑中优先使用 **reasoning_content** 作为统一存储；在发给 litellm 前按需映射为
当前模型供应商在 wire 上要求的键（见 ``reasoning_wire_key_for_model``，可按供应商追加分支）。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, List, Literal, cast

from agent.llm_system.model_identity import market_id_of

#: 读取「思考 / 推理」文本时尝试的键顺序 —— 历史消息 dict 与**流式 delta** 共用这一份
#: （流式侧见 ``agent.llm_system.stream_chunks``）。litellm 对非一线供应商不做归一化：
#: 供应商发 ``reasoning`` / ``thinking``，``Delta`` 就原样带这个属性、没有
#: ``reasoning_content``，所以两侧必须认同一组别名。
INBOUND_REASONING_ALIASES = ("reasoning_content", "thinking", "reasoning")
ReasoningHistoryPolicy = Literal["required_with_tools", "preserve_with_tools", "omit"]


def extract_canonical_reasoning_text(m: Dict[str, Any]) -> str:
    """从单条 message 中取出非空的推理文本（多别名择一）。"""
    # 类型标注是契约；跨多模块调用（含解密后的历史消息），防调用方传入非 dict
    if not isinstance(m, dict) or m.get("role") != "assistant":  # pyright: ignore[reportUnnecessaryIsInstance]
        return ""
    for k in INBOUND_REASONING_ALIASES:
        v = m.get(k)
        if isinstance(v, str) and v.strip():
            return v
    return ""


def merge_reasoning_aliases_to_canonical(m: Dict[str, Any]) -> None:
    """
    将 thinking / reasoning 等合并进 reasoning_content 并仅保留统一键（助理消息就地修改）。
    无推理内容时不动。
    """
    if not isinstance(m, dict) or m.get("role") != "assistant":  # pyright: ignore[reportUnnecessaryIsInstance]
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


def reasoning_history_policy_for_model(model_id: str) -> ReasoningHistoryPolicy:
    """Return whether this route accepts historical reasoning on the chat wire.

    Historical reasoning is provider protocol state, not ordinary assistant text.  The
    conservative default is therefore ``omit``: sending an unknown provider an
    OpenAI-compatible-looking ``reasoning_content`` can produce a 4xx or corrupt its
    reasoning protocol.

    ``required_with_tools`` is for DeepSeek thinking routes.  Its tool-calling
    protocol requires the complete prior ``reasoning_content`` on subsequent requests.
    ``preserve_with_tools`` is for GLM interleaved-thinking routes: preserving the
    block alongside tool results is supported/recommended, while the provider's
    preserved-thinking switch decides whether older turns remain active.

    Opaque provider state (for example Responses reasoning items / previous-response
    IDs, or Anthropic thinking blocks) is intentionally ``omit`` until it has a
    dedicated protocol implementation; it must not be guessed as this string field.
    """
    mid = market_id_of(str(model_id or "")).lower()
    if mid.startswith(("deepseek/", "openrouter/deepseek/")):
        return "required_with_tools"
    if (
        mid.startswith(("zhipu/", "zhipu-coding/", "z-ai/glm"))
        or mid.startswith("openrouter/z-ai/glm")
    ):
        return "preserve_with_tools"
    return "omit"


def wire_assistant_messages_for_model(
    model_id: str,
    messages: List[Any],
    *,
    has_tools: bool = False,
) -> List[Any]:
    """
    深拷贝 messages，按供应商策略决定是否回传历史推理；要回传时整理为**单一** wire 键，
    避免多别名并发导致下游歧义。``has_tools`` 必须反映本次请求最终是否携带 tools。

    同时清理 assistant 消息里**任何非法**的 ``tool_calls`` 值——DeepSeek 等供应商
    强校验 ``messages[i].tool_calls`` 必须是「非空的 tool_call 对象数组」。以下几类历史
    损伤都会被 400 拒绝，一律移除该键（等价于「本轮无工具调用」）：
      - ``tool_calls: null`` / ``tool_calls: []``（历史打断残留 / 旧格式消息）；
      - ``tool_calls`` 是**非列表**值——典型来源：某条消息的 ``tool_calls_ciphertext``
        用当前 K_conv 解不开（跨密钥/外来消息，AesGcmError），
        ``decrypt_message_for_use`` 会把 tool_calls 替换成 sentinel **字符串**
        ``"[encrypted tool_calls — decrypt failed: ...]"``。该字符串非列表，下游
        litellm/供应商按空数组处理 → ``tool_calls: empty array`` 400（曾整条对话卡死）；
      - 列表里混入非 dict 元素（不是合法 tool_call 对象）。
    只作用于发往模型的 wire 副本，不动 canonical 存储。

    使用场景：在构造最终 ``litellm.acompletion(..., messages=...)`` 之前调用一次。
    """
    out = copy.deepcopy(messages)
    wire_key = reasoning_wire_key_for_model(model_id)
    policy = reasoning_history_policy_for_model(model_id)
    replay_reasoning = has_tools and policy != "omit"
    for m in out:
        if not isinstance(m, dict):
            continue
        m = cast(Dict[str, Any], m)
        if m.get("role") != "assistant":
            continue
        text = extract_canonical_reasoning_text(m)
        for k in INBOUND_REASONING_ALIASES:
            m.pop(k, None)
        # 清理非法 tool_calls：只有「非空、且每个元素都是 dict 的 list」才是合法工具调用，
        # 其余一切形态（None / [] / 字符串 sentinel / 混入非 dict 元素）一律移除该键
        # （等价于「本轮无工具调用」）。真实工具调用的 tool_calls 必是非空 dict list，不受影响。
        _tc_valid = False
        if "tool_calls" in m:
            _tc = m.get("tool_calls")
            _tc_valid = (
                isinstance(_tc, list)
                and len(cast(List[Any], _tc)) > 0
                and all(isinstance(_t, dict) for _t in cast(List[Any], _tc))
            )
            if not _tc_valid:
                m.pop("tool_calls", None)
        if replay_reasoning and text:
            m[wire_key] = text
        elif (
            has_tools
            and policy == "required_with_tools"
            and _tc_valid
            and any(
                isinstance(cast(Dict[str, Any], _t).get("id"), str)
                and str(cast(Dict[str, Any], _t).get("id")).endswith(
                    ("_flops_ref_auto_open", "_flops_direct_subagent")
                )
                for _t in cast(List[Any], m.get("tool_calls") or [])
            )
        ):
            # Programmatic pre-LLM / direct-subagent turns intentionally store no synthetic
            # reasoning_content in canonical history/UI; DeepSeek thinking routes still
            # require the wire key to be present on assistant tool-call turns.
            m[wire_key] = ""
    return out
