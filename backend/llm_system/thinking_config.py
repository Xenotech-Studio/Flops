"""
思考 / Reasoning 配置：把统一的 ``reasoning_effort`` 档位翻译为下发给 litellm 的 kwargs。

设计目标：**让模型自己决定每轮思考多少**（adaptive / dynamic / 「开关 on，无 budget」），
而不是手设固定 token 预算。各家命名不一：

- Anthropic Claude 4.6+ / 4.7 / Mythos：``extra_body={"thinking": {"type": "adaptive"}}``（原生 adaptive）
- Google Gemini 2.5+：``extra_body={"thinkingConfig": {"thinkingBudget": -1}}``（dynamic thinking）
- DashScope Qwen3：``extra_body={"enable_thinking": True}``（开 thinking、不指定 budget = 模型自决）
- DeepSeek thinking 系列：``extra_body={"thinking": {"type": "enabled"}}``
- Z.AI GLM 4.5+：``extra_body={"thinking": {"type": "enabled"}}``
- MiniMax M2 / Kimi K2.6 / Qwen3-Thinking / Magistral：模型永远思考，不传任何参数
- OpenAI GPT-5 / o-series / Mistral Small/Medium / Grok 4.3+ / 老 Claude 4.5：无真 adaptive，
  发 ``reasoning_effort`` 让 litellm 翻译，配 ``drop_params=True`` 兜底
- 完全不支持思考的（gpt-4 系、mistral large、grok 4.1-fast、gemini 1.5/2.0）：返回 {}，避免 422
- Ollama (`flops/...`)：``reasoning_effort`` 经 Resource Node 代理层翻译为 Ollama 的 ``think: bool``

注意：``extra_body`` 内容会被 litellm 原样透传给目标 API，所以模型不支持就会 4xx。
因此 adaptive 仅在确定支持的模型 id 上开启，其他走 reasoning_effort + drop_params 兜底。
"""
from __future__ import annotations

from typing import Any, Dict

try:
    import config as _config  # type: ignore
except Exception:  # pragma: no cover
    _config = None

_VALID_EFFORTS = ("low", "medium", "high", "none")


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


def _detect_thinking_profile(model_id: str) -> str:
    """
    根据 logical model_id 选一个 thinking 「档案」。返回值由 :func:`thinking_kwargs_for_model` 翻译。

    档案：
      - ``claude_adaptive``：Claude 4.6+ 原生 adaptive
      - ``gemini_dynamic``：Gemini 2.5+ thinking_budget=-1
      - ``dashscope_qwen3_on``：DashScope enable_thinking
      - ``thinking_enabled_block``：``{"thinking": {"type": "enabled"}}`` 投递（DeepSeek / GLM）
      - ``always_on_no_knob``：模型永远思考，不传参数（MiniMax M2 / Kimi K2.6 / Magistral / Qwen3-Thinking）
      - ``no_thinking_support``：模型不支持思考，传任何相关参数会 4xx，返回 {}
      - ``effort_default``：发 reasoning_effort + drop_params，让 litellm 自处理
    """
    mid = str(model_id or "").strip().lower()
    if not mid:
        return "effort_default"
    # 用 "." 统一 "-" "_" 以便简单匹配 4.6 / 4.7 等版本号
    norm = mid.replace("_", ".").replace("-", ".")

    # BoundlessAI 透传：按内部模型名递归判断
    if mid.startswith("boundlessai/"):
        inner = mid.split("boundlessai/", 1)[1]
        if "deepseek-r1" in inner or "deepseek-v3.2" in inner or "deepseek-v3.1" in inner:
            return "thinking_enabled_block"
        if "kimi-k2-thinking" in inner or "kimi-k2.6" in inner:
            return "always_on_no_knob"
        if "kimi" in inner:
            # K2.5 / K2-Instruct 等不思考的 Kimi
            return "no_thinking_support"
        if "qwen3-next-80b-a3b-thinking" in inner:
            return "always_on_no_knob"
        if "qwen3-next-80b-a3b-instruct" in inner:
            return "no_thinking_support"
        if "minimax-m2" in inner:
            return "always_on_no_knob"
        if "glm-4.6" in inner or "glm-4.7" in inner or "glm-4.5" in inner or "glm-5" in inner:
            return "thinking_enabled_block"
        if "step-3.5" in inner or "ring-flash" in inner or "ling-flash" in inner or "ling-mini" in inner:
            return "no_thinking_support"
        if "kat-dev" in inner:
            return "no_thinking_support"
        # 其他 Boundless 走默认
        return "effort_default"

    # Claude（含 aiprimetech anthropic 网关 / openrouter 路由）
    is_claude = (
        "anthropic/" in mid
        or mid.startswith("aiprimetech/")
        or "claude-" in mid
    )
    if is_claude:
        # 4.6+ 才有原生 adaptive；4.5 / 3.7 走 effort 让 litellm 翻译为 enabled+budget_tokens
        if any(p in norm for p in (
            "opus.4.6", "opus.4.7", "opus.4.8",
            "sonnet.4.6", "sonnet.4.7", "sonnet.4.8",
            "haiku.4.6", "haiku.4.7",
            "mythos",
        )):
            return "claude_adaptive"
        return "effort_default"

    # Gemini
    if "google/gemini" in mid or mid.startswith("gemini/"):
        if "gemini.2.5" in norm or "gemini.3" in norm:
            return "gemini_dynamic"
        return "no_thinking_support"

    # DashScope Qwen（OpenAI-compat enable_thinking）
    if mid.startswith("dashscope/"):
        return "dashscope_qwen3_on"

    # DeepSeek（reasoner / v3.x / v4.x 都开 thinking、模型自决深度）
    if mid.startswith("deepseek/"):
        return "thinking_enabled_block"

    # MiniMax M2 系列：永远思考
    if mid.startswith("minimax/"):
        if "minimax-m2" in mid:
            return "always_on_no_knob"
        return "no_thinking_support"

    # Moonshot Kimi K2.6 / K2 Thinking：默认开
    if "moonshotai/kimi-k2.6" in mid or "moonshotai/kimi-k2-thinking" in mid:
        return "always_on_no_knob"
    if "moonshotai/" in mid:
        return "no_thinking_support"

    # Z.AI GLM 4.5+：开 thinking、模型自决
    if "z-ai/glm" in mid:
        if any(p in norm for p in ("glm.4.5", "glm.4.6", "glm.4.7", "glm.5")):
            return "thinking_enabled_block"
        return "no_thinking_support"

    # Qwen via OpenRouter：thinking variants 默认开
    if "openrouter/qwen/" in mid:
        if "thinking" in mid:
            return "always_on_no_knob"
        return "effort_default"

    # xAI Grok：只有 4.3+ 接受 reasoning_effort；4 / 4.1-fast 传了会 400
    if "x-ai/grok" in mid:
        if "grok.4.3" in norm or "grok.4.5" in norm or "grok.5" in norm:
            return "effort_default"
        return "no_thinking_support"

    # Mistral：Magistral 永远思考；Small / Medium 接 effort；Large / Codestral 不支持
    if "mistralai/" in mid:
        if "magistral" in mid:
            return "always_on_no_knob"
        if "mistral-small" in mid or "mistral-medium" in mid:
            return "effort_default"
        return "no_thinking_support"

    # OpenAI GPT-5 / o-series：reasoning_effort
    if "openai/gpt-5" in mid or "openai/o1" in mid or "openai/o3" in mid or "openai/o4" in mid:
        return "effort_default"
    if "openai/gpt-4" in mid or "openai/gpt-3" in mid:
        return "no_thinking_support"

    # Flops Resource Node（Ollama）：reasoning_effort，由代理层翻译为 think:bool
    if mid.startswith("flops/"):
        return "effort_default"

    return "effort_default"


_EFFORT_LEVELS = ("low", "medium", "high")
# 各家"档位 → token budget"映射（仅对原生支持 budget 控制的供应商有意义）
_GEMINI_BUDGET = {"low": 2048, "medium": 8192, "high": 24576}
_DASHSCOPE_BUDGET = {"low": 2048, "medium": 8192, "high": 16384}


def _thinking_kwargs(model_id: str, intent: str) -> Dict[str, Any]:
    """
    主对话路径与管理端能力测试路径共用——按供应商把统一的"思考意图"翻译为该家的原生 kwargs。

    ``intent`` 取值：
      - ``"adaptive"``：纯自适应（不暗示档位，让模型完全自决）。能力测试 adaptive 列用。
      - ``"effort:low"`` / ``"effort:medium"`` / ``"effort:high"``：偏向某一档（自适应模型仍可自决，
        非自适应模型按档下发预算）。主对话按 config 走 ``effort:<config 档位>``；能力测试 effort 列
        固定走 ``effort:high``。
      - ``"off"``：强制关思考。能力测试 disabled 列用。

    映射规则：
      - ``openrouter/*``：用 OR 的 ``reasoning`` schema（{enabled, effort}），OR 会把上游 thinking 分
        流到 ``reasoning_content`` ——不能用 Anthropic-native 的 ``thinking`` 块（会被吞）。
      - ``aiprimetech/*`` 等直连 Anthropic：用 Anthropic-native ``thinking`` 块。
      - DashScope / DeepSeek / GLM / Gemini-direct：用各家原生 schema。
      - ``effort_default``（OpenAI o-/GPT-5、Mistral Small、Grok 4.3、Ollama 等）：``reasoning_effort``。
    """
    if intent in (None, "", "skip"):
        return {}

    profile = _detect_thinking_profile(model_id)
    mid = str(model_id or "").strip().lower()

    # ---- OpenRouter：用 OR 的 reasoning schema，让 reasoning_content 正确分流 ----
    if mid.startswith("openrouter/"):
        if profile in ("no_thinking_support", "always_on_no_knob"):
            return {}
        if intent == "off":
            return {"extra_body": {"reasoning": {"enabled": False}}}
        if intent == "adaptive":
            return {"extra_body": {"reasoning": {"enabled": True}}}
        # effort:LEVEL
        level = intent.split(":", 1)[1] if ":" in intent else "medium"
        if level not in _EFFORT_LEVELS:
            level = "medium"
        return {"extra_body": {"reasoning": {"effort": level}}}

    # ---- aiprimetech 等直连 Anthropic：用原生 thinking 块 ----
    if profile == "claude_adaptive":
        if intent == "off":
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        if intent == "adaptive":
            return {"extra_body": {"thinking": {"type": "adaptive"}}}
        level = intent.split(":", 1)[1] if ":" in intent else "medium"
        return {
            "extra_body": {"thinking": {"type": "adaptive"}, "output_config": {"effort": level}}
        }

    # ---- Gemini 直连（非 OR）：thinkingConfig ----
    if profile == "gemini_dynamic":
        if intent == "off":
            return {"extra_body": {"thinkingConfig": {"thinkingBudget": 0}}}
        if intent == "adaptive":
            return {"extra_body": {"thinkingConfig": {"thinkingBudget": -1}}}
        level = intent.split(":", 1)[1] if ":" in intent else "medium"
        return {
            "extra_body": {"thinkingConfig": {"thinkingBudget": _GEMINI_BUDGET.get(level, 8192)}}
        }

    # ---- DashScope 直连 Qwen3：enable_thinking ----
    if profile == "dashscope_qwen3_on":
        if intent == "off":
            return {"extra_body": {"enable_thinking": False}}
        if intent == "adaptive":
            return {"extra_body": {"enable_thinking": True}}
        level = intent.split(":", 1)[1] if ":" in intent else "medium"
        return {
            "extra_body": {
                "enable_thinking": True,
                "thinking_budget": _DASHSCOPE_BUDGET.get(level, 8192),
            }
        }

    # ---- DeepSeek / GLM 等：thinking.type=enabled，无 budget 粒度 ----
    if profile == "thinking_enabled_block":
        if intent == "off":
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        # adaptive / effort:* 都映射到 enabled（这些家不支持 budget 调整）
        return {"extra_body": {"thinking": {"type": "enabled"}}}

    # ---- 永远思考的模型（MiniMax M2 / Kimi K2.6 / Magistral 等） ----
    if profile == "always_on_no_knob":
        if intent == "off":
            # 探测：给一个 disabled 信号，上游接受则成立；不接受 4xx → 测试失败（符合"关不掉"）
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        return {}

    if profile == "no_thinking_support":
        return {}

    # ---- effort_default：OpenAI o-/GPT-5 / Mistral Small / Grok 4.3 / 老 Claude / Ollama 等 ----
    if intent == "off":
        return {"reasoning_effort": "none"}
    if intent == "adaptive":
        # 这些家没有"自决"开关，用 medium 当折中
        return {"reasoning_effort": "medium", "drop_params": True}
    level = intent.split(":", 1)[1] if ":" in intent else "medium"
    return {"reasoning_effort": level, "drop_params": True}


def thinking_kwargs_for_model(model_id: str) -> Dict[str, Any]:
    """主对话路径：按 config 的 effort 档位走 ``effort:<eff>``。"""
    eff = effort_for_model(model_id)
    if eff == "none":
        return {}
    return _thinking_kwargs(model_id, f"effort:{eff}")


def thinking_kwargs_force(model_id: str, mode: str) -> Dict[str, Any]:
    """管理端能力测试路径：把 3 个测试 mode 映射到共享 helper 的 intent。"""
    if mode == "adaptive":
        return _thinking_kwargs(model_id, "adaptive")
    if mode == "effort":
        return _thinking_kwargs(model_id, "effort:high")
    if mode == "disabled":
        return _thinking_kwargs(model_id, "off")
    return {}
