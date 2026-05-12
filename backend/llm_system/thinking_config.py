"""
思考 / Reasoning 配置：把统一的 ``reasoning_effort`` 档位翻译为下发给 litellm 的 kwargs。

LiteLLM 1.81+ 支持 ``reasoning_effort`` 这个跨供应商参数：
- Anthropic / Claude：自动映射为 ``thinking={"type":"enabled","budget_tokens":N}``
- OpenAI o-系列 / GPT-5 系列：原样透传 ``reasoning_effort``
- Gemini：映射为 thinking_budget
- DeepSeek：``deepseek-reasoner`` 自带思考链，参数被忽略不影响
- 不支持思考的模型（GPT-4o-mini 等）：供应商忽略此字段，没有副作用

Qwen 直连 DashScope（``dashscope/...``）需要 ``extra_body={"enable_thinking": True}``，
此处单独追加。

Flops Resource Node（``flops/...``，本地 Ollama）：``reasoning_effort`` 由代理层翻译为 Ollama 的
``think: true|false``，见 ``resource_node_system.api._sanitize_body_for_ollama_proxy``。
"""
from __future__ import annotations

from typing import Any, Dict

try:
    import config as _config  # type: ignore
except Exception:  # pragma: no cover
    _config = None

_VALID_EFFORTS = ("low", "medium", "high", "none")

# 各档位预估的 Anthropic budget_tokens；仅在 litellm 未自动翻译时兜底使用
_EFFORT_TO_BUDGET = {"low": 1024, "medium": 4096, "high": 16384}


def _global_default_effort() -> str:
    v = getattr(_config, "FLOPS_THINKING_DEFAULT_EFFORT", "medium") if _config else "medium"
    v = str(v or "").strip().lower()
    return v if v in _VALID_EFFORTS else "medium"


def _per_model_override(model_id: str) -> str | None:
    if not _config or not model_id:
        return None
    table = getattr(_config, "FLOPS_THINKING_PER_MODEL", None)
    if not isinstance(table, dict):
        return None
    v = table.get(model_id)
    if v is None:
        return None
    s = str(v).strip().lower()
    return s if s in _VALID_EFFORTS else None


def effort_for_model(model_id: str) -> str:
    """返回此模型应使用的思考档位（"low"/"medium"/"high"/"none"）。"""
    return _per_model_override(model_id) or _global_default_effort()


def thinking_kwargs_for_model(model_id: str) -> Dict[str, Any]:
    """
    返回应合并进 ``litellm.acompletion(**kw)`` 的思考参数。
    "none" 或空返回 ``{}``。

    ``drop_params=True`` 让 litellm 在目标供应商不识别 ``reasoning_effort`` 时静默丢弃，
    避免 dashscope / deepseek / minimax 等原生 API 报 ``UnsupportedParamsError``。
    """
    eff = effort_for_model(model_id)
    if eff == "none":
        return {}

    mid = str(model_id or "").strip()
    # Qwen 直连 DashScope：原生 API 不识别 OpenAI 的 reasoning_effort，传了会 422；
    # 只通过 extra_body.enable_thinking 打开
    if mid.startswith("dashscope/"):
        return {"extra_body": {"enable_thinking": True}}

    return {"reasoning_effort": eff, "drop_params": True}
