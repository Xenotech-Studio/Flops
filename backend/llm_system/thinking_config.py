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


def thinking_kwargs_force(model_id: str, mode: str) -> Dict[str, Any]:
    """
    管理端能力测试用：**强制**按指定 mode 构造 thinking 参数（无视 effort_default fallback）。

    OpenRouter 走它自己的 ``reasoning`` schema（{enabled, effort, max_tokens, exclude}）—— OR 把
    各上游（Anthropic / Google / OpenAI 等）的思考语义统一到这一套。不能直接把 Anthropic-native
    的 ``thinking.adaptive`` 等通过 ``extra_body`` 发给 OR，会出现「被接受但 reasoning 不分流」的
    假阴性（content 里写满推理、但 reasoning_content 为空）。

    aiprimetech 直连 Anthropic API → 用 Anthropic-native ``thinking`` 块。
    其他直连家（DashScope / DeepSeek / GLM / 等）也用各家原生写法。
    """
    mid = str(model_id or "").strip().lower()
    norm = mid.replace("_", ".").replace("-", ".")
    if not mid:
        return {}

    profile = _detect_thinking_profile(model_id)
    # ------------ OpenRouter 路由：统一用 OR 的 reasoning schema ------------
    if mid.startswith("openrouter/"):
        if profile == "no_thinking_support":
            return {}
        if profile == "always_on_no_knob":
            # 永远思考，且不接受 reasoning 显式开关；不传任何参数
            return {}
        if mode == "adaptive":
            return {"extra_body": {"reasoning": {"enabled": True}}}
        if mode == "effort":
            return {"extra_body": {"reasoning": {"effort": "high"}}}
        if mode == "disabled":
            return {"extra_body": {"reasoning": {"enabled": False}}}
        return {}

    if mode == "effort":
        # 按供应商挑「强制高强度思考」的原生写法——不能一刀切 reasoning_effort，因为：
        #   - Claude 4.6+：OR / litellm 已不接受 reasoning_effort，需用 output_config.effort=high
        #   - Gemini 2.5+：用 thinkingConfig.thinkingBudget 调高（24k）
        #   - DashScope Qwen3：enable_thinking + 高 thinking_budget
        #   - DeepSeek / GLM：thinking.type=enabled（无 budget 控制粒度）
        #   - always_on / no_thinking_support：发空（前者本就过，后者本就失败）
        #   - 其余 effort_default（OpenAI GPT-5 / o-系、Mistral Small、Grok 4.3、Ollama）才发 reasoning_effort
        # **不加 drop_params**：让不识别原生写法的供应商直接返回 4xx，保留二元信号属性。
        profile = _detect_thinking_profile(model_id)
        if profile == "claude_adaptive":
            return {"extra_body": {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}}
        if profile == "gemini_dynamic":
            return {"extra_body": {"thinkingConfig": {"thinkingBudget": 24576}}}
        if profile == "dashscope_qwen3_on":
            return {"extra_body": {"enable_thinking": True, "thinking_budget": 16384}}
        if profile == "thinking_enabled_block":
            return {"extra_body": {"thinking": {"type": "enabled"}}}
        if profile == "always_on_no_knob":
            # 永远思考，没有"强制更高"的概念；发空即可，测试自然过（thinking 非空）
            return {}
        if profile == "no_thinking_support":
            # 不支持思考，发啥都过不了；发空避免无意义的 4xx
            return {}
        # OpenAI o-系 / GPT-5、Mistral Small/Medium、Grok 4.3+、Ollama
        return {"reasoning_effort": "high"}

    if mode == "disabled":
        # 强制下发该供应商的"关思考"信号
        profile = _detect_thinking_profile(model_id)
        if profile == "claude_adaptive":
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        if profile == "gemini_dynamic":
            return {"extra_body": {"thinkingConfig": {"thinkingBudget": 0}}}
        if profile == "dashscope_qwen3_on":
            return {"extra_body": {"enable_thinking": False}}
        if profile == "thinking_enabled_block":
            # DeepSeek / GLM 等也用 thinking.type=disabled
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        if profile == "always_on_no_knob":
            # 永远思考的模型：故意送 disabled 试探——上游接受就关了；不接受 4xx → 测试失败（符合预期）
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        if profile == "no_thinking_support":
            # 本就不思考，不发参数；测试自然 pass（reasoning_content 天然为空）
            return {}
        # effort_default：OpenAI / Mistral / 老 Claude / Grok 4.3 / Ollama
        return {"reasoning_effort": "none"}

    if mode != "adaptive":
        return {}

    # adaptive：按供应商挑出最贴近"模型自决"的开关
    profile = _detect_thinking_profile(model_id)

    if profile == "claude_adaptive":
        return {"extra_body": {"thinking": {"type": "adaptive"}}, "drop_params": True}
    if profile == "gemini_dynamic":
        return {"extra_body": {"thinkingConfig": {"thinkingBudget": -1}}, "drop_params": True}
    if profile == "dashscope_qwen3_on":
        # 不设 budget = 默认上限 = 模型自决
        return {"extra_body": {"enable_thinking": True}}
    if profile == "thinking_enabled_block":
        # 开 thinking、不设 budget = 模型自决（DeepSeek / GLM 等）
        return {"extra_body": {"thinking": {"type": "enabled"}}, "drop_params": True}
    if profile == "always_on_no_knob":
        # 模型本就永远思考，等同于"自决"
        return {}
    # 其余（effort_default / no_thinking_support）：没有"自决"信号可发
    return {}


def thinking_kwargs_for_model(model_id: str) -> Dict[str, Any]:
    """
    返回应合并进 ``litellm.acompletion(**kw)`` 的思考参数。

    ``drop_params=True`` 让 litellm 在目标供应商不识别 OpenAI 风格 ``reasoning_effort`` 时静默丢弃，
    避免 dashscope / deepseek 等原生 API 报 ``UnsupportedParamsError``。
    """
    eff = effort_for_model(model_id)
    if eff == "none":
        return {}

    profile = _detect_thinking_profile(model_id)

    if profile == "claude_adaptive":
        # Claude 4.6+ 原生 adaptive；不传 budget，让模型按 turn 难度自决
        return {
            "extra_body": {"thinking": {"type": "adaptive"}},
            "drop_params": True,
        }

    if profile == "gemini_dynamic":
        # Gemini 2.5+ dynamic thinking
        return {
            "extra_body": {"thinkingConfig": {"thinkingBudget": -1}},
            "drop_params": True,
        }

    if profile == "dashscope_qwen3_on":
        # 开 thinking、不指定 thinking_budget = 模型自决
        return {"extra_body": {"enable_thinking": True}}

    if profile == "thinking_enabled_block":
        # DeepSeek / GLM 等：原生 thinking.type=enabled，无 budget
        return {
            "extra_body": {"thinking": {"type": "enabled"}},
            "drop_params": True,
        }

    if profile == "always_on_no_knob":
        # 模型永远思考；任何 thinking 参数都可能被供应商拒；干脆不传
        return {}

    if profile == "no_thinking_support":
        # 模型完全不支持思考；传 reasoning_effort 会 422 / 400
        return {}

    # effort_default：OpenAI o-系 / Mistral Small / Grok 4.3 / 老 Claude / Ollama 等
    return {"reasoning_effort": eff, "drop_params": True}
