"""
思考 / Reasoning 配置：把统一的 ``reasoning_effort`` 档位翻译为下发给 litellm 的 kwargs。

设计目标：**让模型自己决定每轮思考多少**（adaptive / dynamic / 「开关 on，无 budget」），
而不是手设固定 token 预算。各家命名不一：

- Anthropic Claude 4.6+ / 4.7 / Mythos：``extra_body={"thinking": {"type": "adaptive"}}``（原生 adaptive）
- Google Gemini 2.5+：``extra_body={"thinkingConfig": {"thinkingBudget": -1}}``（dynamic thinking）
- DashScope Qwen3：``extra_body={"enable_thinking": True}``（开 thinking、不指定 budget = 模型自决）
- DeepSeek thinking 系列：``extra_body={"thinking": {"type": "enabled"}}``
- Z.AI GLM 4.5+ / 智谱 BigModel 直连 GLM（``zhipu/``）：``extra_body={"thinking": {"type": "enabled"}}``
  （例外：``zhipu/glm-5.3-flash`` 只接受 enabled，关不掉 → 按「永远思考」处理）
- MiniMax M2 / Kimi K2.6 / Qwen3-Thinking / Magistral：模型永远思考，不传任何参数
- OpenAI GPT-5 / o-series / Mistral Small/Medium / Grok 4.3+ / 老 Claude 4.5：无真 adaptive，
  发 ``reasoning_effort`` 让 litellm 翻译，配 ``drop_params=True`` 兜底
- 完全不支持思考的（gpt-4 系、mistral large、grok 4.1-fast、gemini 1.5/2.0）：返回 {}，避免 422
- Ollama (`flops/...`)：``reasoning_effort`` 经 Resource Node 代理层翻译为 Ollama 的 ``think: bool``

注意：``extra_body`` 在 litellm 的 OpenAI-compat 链路（openrouter/openai/dashscope/deepseek/glm 等）
会被原样展开到请求体顶层；但 **Anthropic provider 不会展开 extra_body**——它把 extra_body 整个当
一个字面字段塞进请求体，上游收到不认的 key 就丢，等价于参数没生效。所以 Anthropic-native 路径
（claude_adaptive / 直连 anthropic/）必须把 ``thinking`` / ``output_config`` 作为
**顶层 litellm kwarg** 下发，让 litellm Anthropic 把它们放到 Messages API 请求体顶层。
模型不支持时 Anthropic API 返回 4xx，因此 adaptive 仅在确定支持的模型 id 上开启，其他走
reasoning_effort + drop_params 兜底。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, cast

try:
    import config as _config
except Exception:  # pragma: no cover
    _config = None

_VALID_EFFORTS = ("low", "medium", "high", "none")


def _global_default_effort() -> str:
    v = getattr(_config, "FLOPS_THINKING_DEFAULT_EFFORT", "medium") if _config else "medium"
    v = str(v or "").strip().lower()
    return v if v in _VALID_EFFORTS else "medium"


def _per_model_override(model_id: str) -> Optional[str]:
    if not _config or not model_id:
        return None
    table = getattr(_config, "FLOPS_THINKING_PER_MODEL", None)
    if not isinstance(table, dict):
        return None
    table = cast(Dict[str, Any], table)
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
      - ``unverified_no_knob``：网关行为待实测，不发送参数、不提供档位
      - ``no_thinking_support``：模型不支持思考，传任何相关参数会 4xx，返回 {}
      - ``effort_default``：发 reasoning_effort + drop_params，让 litellm 自处理
    """
    from agent.llm_system.model_identity import market_id_of

    # 先剥 owner（<user_id>: / flops_official:），thinking 能力只看市面模型本身
    mid = market_id_of(str(model_id or "").strip()).lower()
    if not mid:
        return "effort_default"
    if mid.startswith("siwc/"):
        return "siwc_catalog"
    if mid.startswith("codex/"):
        return "codex_catalog"
    if mid.startswith("xingchiapi/"):
        return "xingchiapi_catalog"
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

    # 优云智算 Coding Plan：转发多家底模，按内部模型名判断（同 boundlessai 风格）。
    # 实测（2026-09-15，真实 key，thinking.type=xxx 直接探测）：
    #   - deepseek 系（v4.1-flash / v4-flash-vision-exp / v4-flash-0731）：enabled/disabled 均生效
    #   - glm-5.1 / glm-5.2（非 flash）：enabled/disabled 均生效
    #   - glm-5.3-flash：仅接受 enabled，disabled/low/max 均 400"该模型始终思考，不支持关闭思考"
    #     （错误文案本身把 low/high/max 也列成"可用值"但实测均被拒——按现象归类，不采信文案）
    #   - kimi-k2.6：enabled/disabled 均生效（与 openrouter 路由的 kimi-k2.6 不同——那边永远思考，
    #     这里 compshare 转发的实测确认可关，profile 按实测而非按同名模型在别处的档案）
    #   - MiniMax-M2.7：传 disabled 不报错但仍照常思考（reasoning_content 非空）——按"关不掉"处理
    #   - Qwen3.8-27B：传 disabled 不报错但仍照常思考（reasoning 非空，vLLM 原生服务）——同上按"关不掉"处理
    if mid.startswith("compshare-coding/"):
        inner = mid.split("compshare-coding/", 1)[1]
        if "deepseek" in inner:
            return "thinking_enabled_block"
        if "glm" in inner and "flash" in inner:
            return "always_on_no_knob"
        if "glm" in inner:
            return "thinking_enabled_block"
        if "kimi" in inner:
            return "thinking_enabled_block"
        if "minimax" in inner:
            return "always_on_no_knob"
        if "qwen" in inner:
            return "always_on_no_knob"
        return "effort_default"

    # 共绩专属保守档案：网关行为待实测，不发送任何 thinking 参数。
    # 未知不等于不支持或永远开启；也不沿用其他供应商的同族档案。
    if mid.startswith(("suanli/", "suanli-guochan/")):
        return "unverified_no_knob"

    # 优云智算 ModelVerse：同样转发多家底模，但与上面 Coding Plan **不是同一网关**，实测
    # 行为不完全一致，按各自实测结果分别归档，不假设两个产品线共享档案。
    # 实测（2026-09-23，真实 key，thinking.type=xxx 直接探测）：
    #   - deepseek 系（v4.1-flash 等 4 个变体）：enabled/disabled 均生效
    #   - glm-5.2 / glm-5.3（非 flash）：disabled 不报错但仍照常思考（与 Coding Plan 的
    #     glm-5.1/5.2 不同——那边 disabled 真生效；ModelVerse 这边静默忽略）——按"关不掉"处理
    #   - glm-5.3-flash：同 Coding Plan，仅接受 enabled，disabled 400"该模型始终思考"
    #   - qwen 系（3.8-max / 3.7-plus 实测；3.7-max / max-preview 同族推定）：disabled 生效
    #   - kimi-k3：disabled 会触发"invalid temperature: only 1 is allowed"（网关给 disabled
    #     配了非 1 的隐式温度，与 k3 强制 temperature=1 冲突）——不能对它发 disabled。
    #     k3 双重限制：(a) 不能发 thinking.type=disabled，(b) temperature 只能不传或传 1，
    #     显式非 1 值配合 disabled 才炸——单独显式 temperature=0（不带 disabled）实测不报错，
    #     但 _TEMPERATURE_LOCKED（auxiliary_model.py）已把它当"能不传就不传"处理，两处防线
    #     叠加更保险。按"关不掉"处理，同 kimicode 的 k3 档案先例。
    #   - kimi-k2.7-code / kimi-k2.7-code-highspeed：**不与 k2.6 同族**（2026-09-23 admin
    #     vision-test 实测证伪了旧注释"同族推定"）——这两个模型 (a) 发 disabled 直接 400
    #     "invalid thinking: only type=enabled is allowed" / MaaS 组件拒绝，(b) 且比 k3 更严格：
    #     任何显式非 1 温度（哪怕只是单独显式传 0，不涉及 thinking）单独就 400，必须让
    #     temperature 字段完全不传。两处限制均已在 auxiliary_model.py 的
    #     _TEMPERATURE_LOCKED 里覆盖（正则同时匹配 kimi-k3 与 kimi-k2.7-code(-highspeed)）。
    #   - kimi-k2.6：disabled 生效、任意温度都能显式传，两种探测都不受影响，是这四个 kimi
    #     变体里唯一真正"可控"的——像是走的不同的服务后端/校验层，不能按名字家族类推别的档案。
    #   - MiniMax-M3：disabled 生效（未见 error，reasoning_tokens 消失）
    #   - doubao-seed-2-1-turbo：disabled 生效（reasoning_tokens=0）
    #   - mimo-v2.5-pro：disabled 生效（reasoning_tokens=0）
    if mid.startswith("compshare/"):
        inner = mid.split("compshare/", 1)[1]
        if "deepseek" in inner:
            return "thinking_enabled_block"
        if "glm" in inner:
            return "always_on_no_knob"
        if "kimi-k3" in inner:
            return "always_on_no_knob"
        if "kimi-k2.7-code" in inner:
            return "always_on_no_knob"
        if "kimi" in inner:
            return "thinking_enabled_block"
        if "qwen" in inner:
            return "thinking_enabled_block"
        if "minimax" in inner:
            return "thinking_enabled_block"
        if "doubao" in inner:
            return "thinking_enabled_block"
        if "mimo" in inner:
            return "thinking_enabled_block"
        return "effort_default"

    # Claude（含直连 anthropic 官方 API / openrouter 路由）
    is_claude = (
        "anthropic/" in mid
        or "claude-" in mid
    )
    if is_claude:
        # Claude 5.5 直连：Haiku 5.5 支持 disabled（effort <= high），Opus/Sonnet 5.5 强制自适应思考
        if mid.startswith("anthropic/") and "haiku.5" in norm:
            return "claude_adaptive_xhigh"
        if mid.startswith("anthropic/") and any(
            p in norm for p in ("opus.5", "sonnet.5", "fable.5")
        ):
            return "claude_5_adaptive"
        # Claude Opus 4.8 直连支持 adaptive + low/medium/high/xhigh/max + disabled
        if mid.startswith("anthropic/") and "opus.4.8" in norm:
            return "claude_adaptive_xhigh"
        # 4.6+ 才有原生 adaptive；4.5 / 3.7 走 effort / budget_tokens
        if any(p in norm for p in (
            "opus.4.6", "opus.4.7", "opus.4.8", "opus.5",
            "sonnet.4.6", "sonnet.4.7", "sonnet.4.8", "sonnet.5",
            "haiku.4.6", "haiku.4.7", "haiku.5",
            "mythos",
        )):
            return "claude_adaptive"
        if mid.startswith("anthropic/"):
            return "claude_45_budget"
        return "effort_default"

    # Gemini
    if mid.startswith("gemini/"):
        if "gemini.4" in norm or "gemini.3" in norm:
            return "gemini_direct_level"
        if "gemini.2.5" in norm:
            return "gemini_dynamic"
        return "no_thinking_support"
    if "google/gemini" in mid:
        if "gemini.2.5" in norm or "gemini.3" in norm or "gemini.4" in norm:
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

    # Kimi Code API：全部模型永远思考，不支持任何 thinking 控制参数
    # kimi-k3 仅支持 reasoning_effort=max；k2.7-code 系列永远思考且 thinking 只能 enabled
    if mid.startswith("kimicode/"):
        return "always_on_no_knob"

    # Moonshot Kimi K2.6 / K2 Thinking：默认开
    if "moonshotai/kimi-k2.6" in mid or "moonshotai/kimi-k2-thinking" in mid:
        return "always_on_no_knob"
    if "moonshotai/" in mid:
        return "no_thinking_support"

    # 智谱 BigModel 直连 GLM：thinking.type = enabled / disabled，无 budget 粒度（同 DeepSeek）。
    # 例外 glm-5.3-flash：官方文档写明「thinking.type 仅支持 enabled，不支持关闭思考」，
    # 按「永远思考」处理，免得用户在 picker 里选 disabled 被上游 4xx。
    if mid.startswith("zhipu-coding/"):
        from agent.llm_system.zhipu_responses import responses_api_enabled
        if responses_api_enabled():
            return "always_on_no_knob"
    if mid.startswith("zhipu/") or mid.startswith("zhipu-coding/"):
        if "flash" in mid:
            return "always_on_no_knob"
        return "thinking_enabled_block"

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

    # DeepSeek via OpenRouter：r1 / reasoner / v3.x thinking 都是 always-on
    if "openrouter/deepseek/" in mid:
        if "r1" in mid or "reasoner" in mid or "v3.2" in mid or "v3.1" in mid:
            return "always_on_no_knob"
        return "no_thinking_support"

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

    # OpenAI 官方 API 直连（market 以 openai/ 开头，区别于 openrouter/openai/*）：
    # 按官方文档区分支持关闭（none）与不支持关闭的推理模型。
    if mid.startswith("openai/"):
        inner = mid[len("openai/"):]
        if inner.startswith(("gpt-4", "gpt-3")):
            return "no_thinking_support"
        if inner.startswith(("gpt-6", "gpt-5", "o1", "o3", "o4")):
            return "openai_direct_effort"
        return "effort_default"

    # OpenAI GPT-5 / o-series（经 OpenRouter 等）：reasoning_effort
    if "openai/gpt-6" in mid or "openai/gpt-5" in mid or "openai/o1" in mid or "openai/o3" in mid or "openai/o4" in mid:
        return "effort_default"
    if "openai/gpt-4" in mid or "openai/gpt-3" in mid:
        return "no_thinking_support"

    # Flops Resource Node（Ollama）：reasoning_effort，由代理层翻译为 think:bool
    if mid.startswith("flops/"):
        return "effort_default"

    return "effort_default"


_EFFORT_LEVELS = ("low", "medium", "high")
# OpenAI 官方直连各模型的思考档位（developers.openai.com 2026-12 核对）：
# - gpt-6.3-astra / gpt-6.2-sol：不支持 none（传 none 会 400），支持 low/medium/high/xhigh/max
# - gpt-6.1-terra / gpt-6-luna：支持 none(disabled)/low/medium/high/xhigh/max
# - gpt-5.4* / gpt-5.2*：支持 none(disabled)/low/medium/high/xhigh
# - gpt-5 / gpt-5-mini / gpt-5-nano：支持 minimal/low/medium/high（不支持 none）
# - o1 / o3 / o4：支持 low/medium/high（不支持 none）
def _openai_direct_supported_strengths(market_lower: str) -> list[str]:
    inner = market_lower[len("openai/"):] if market_lower.startswith("openai/") else market_lower
    if (
        inner == "gpt-6.1-terra"
        or inner.startswith("gpt-6.1-terra-")
        or inner == "gpt-6-luna"
        or inner.startswith("gpt-6-luna-")
    ):
        return ["disabled", "low", "medium", "high", "xhigh", "max"]
    if inner.startswith("gpt-6"):
        # gpt-6.3-astra / gpt-6.2-sol 等旗舰与平衡档不支持 none
        return ["low", "medium", "high", "xhigh", "max"]
    if inner.startswith(("gpt-5.4", "gpt-5.2")):
        return ["disabled", "low", "medium", "high", "xhigh"]
    if inner.startswith("gpt-5"):
        return ["minimal", "low", "medium", "high"]
    return ["low", "medium", "high"]
# 各家"档位 → token budget"映射（仅对原生支持 budget 控制的供应商有意义）
_GEMINI_BUDGET = {"low": 2048, "medium": 8192, "high": 24576}
_CLAUDE_LEGACY_BUDGET = {"low": 2048, "medium": 8192, "high": 24576}
_DASHSCOPE_BUDGET = {"low": 2048, "medium": 8192, "high": 16384}
# OR 上 reasoning.max_tokens 通用映射（Claude on OR、Gemini on OR 都吃 max_tokens）
_OR_BUDGET = {"low": 2048, "medium": 8192, "high": 24576}


def _gemini_direct_supported_strengths(market_lower: str) -> list[str]:
    inner = market_lower[len("gemini/"):] if market_lower.startswith("gemini/") else market_lower
    if "flash-lite" in inner:
        # Gemini 3.5 Flash-Lite 使用 thinkingLevel（minimal/low/medium/high，默认 minimal），
        # 官方已弃用 thinkingBudget: 0，不暴露 disabled。
        return ["minimal", "low", "medium", "high"]
    if inner.startswith(("gemini-4-neon", "gemini-4-hydrogen")):
        return ["low", "medium", "high", "xhigh"]
    return ["low", "medium", "high"]


def _gemini_direct_default_strength(market_lower: str) -> str:
    inner = market_lower[len("gemini/"):] if market_lower.startswith("gemini/") else market_lower
    if "flash-lite" in inner:
        return "minimal"
    if inner.startswith(("gemini-4-neon", "gemini-4-hydrogen")):
        return "high"
    return "medium"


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
      - 直连 Anthropic 网关：用 Anthropic-native ``thinking`` 块。
      - DashScope / DeepSeek / GLM / Gemini-direct：用各家原生 schema。
      - ``effort_default``（OpenAI o-/GPT-5、Mistral Small、Grok 4.3、Ollama 等）：``reasoning_effort``。
    """
    if intent in (None, "", "skip"):
        return {}

    from agent.llm_system.model_identity import market_id_of

    profile = _detect_thinking_profile(model_id)
    mid = market_id_of(str(model_id or "").strip()).lower()

    if profile in ("siwc_catalog", "codex_catalog", "xingchiapi_catalog"):
        from agent.llm_system import siwc_tokens, codex_catalog, xingchiapi_responses
        catalog = (
            codex_catalog
            if profile == "codex_catalog"
            else xingchiapi_responses
            if profile == "xingchiapi_catalog"
            else siwc_tokens
        )

        efforts = catalog.model_reasoning_efforts(model_id)
        effort = "none" if intent == "off" else intent.removeprefix("effort:")
        if effort not in efforts:
            return {}
        result: Dict[str, Any] = {"reasoning_effort": effort}
        meta = catalog.model_metadata(model_id)
        if meta.get("supports_reasoning_summaries") is True:
            result["reasoning_summary"] = "auto"
        return result

    # ---- OpenRouter：按上游模型分别用最贴合的 reasoning 字段 ----
    # OR 文档上 reasoning 抽象层有 effort/max_tokens/enabled 三种表达，但实际"哪种被上游 honor"
    # 因家而异：
    #   - Claude 4.6+：effort 被 OR 忽略（要用 max_tokens + verbosity）；adaptive 是原生模式
    #   - 老 Claude（4.5 / 3.7）：max_tokens 映射 budget_tokens
    #   - Gemini 2.5+：max_tokens 映射 thinkingBudget；budget=-1 是 dynamic
    #   - OpenAI o-/GPT-5、Grok 4.3+：effort 是真原生参数
    #   - GLM 4.5+：只有 enabled / disabled
    #   - Qwen 非 thinking variants：上游不真的思考，传啥都被静默忽略——不发就好
    # 未知 / 新模型走 fallback：reasoning.enabled=true（OR 默认 medium effort），最贴近"自适应"
    # 又不偏激，且对各家上游都"能接住、不踩雷"。
    if mid.startswith("openrouter/"):
        inner = mid[len("openrouter/"):]
        if profile in ("no_thinking_support", "always_on_no_knob", "unverified_no_knob"):
            return {}
        if intent == "off":
            return {"extra_body": {"reasoning": {"enabled": False}}}
        # 现代 Claude on OR（4.6+ / Mythos）—— effort 已被忽略，改用 max_tokens
        if profile == "claude_adaptive":
            if intent == "adaptive":
                # 不限上限会被 max_tokens 字段缺省替代；给一个"够 adaptive 自决"的上限
                return {"extra_body": {"reasoning": {"max_tokens": 16384}}}
            level = intent.split(":", 1)[1] if ":" in intent else "medium"
            if level not in _EFFORT_LEVELS:
                level = "medium"
            return {"extra_body": {"reasoning": {"max_tokens": _OR_BUDGET.get(level, 8192)}}}
        # Gemini on OR —— max_tokens 直接映射 thinkingBudget
        if profile == "gemini_dynamic":
            if intent == "adaptive":
                return {"extra_body": {"reasoning": {"max_tokens": 24576}}}
            level = intent.split(":", 1)[1] if ":" in intent else "medium"
            if level not in _EFFORT_LEVELS:
                level = "medium"
            return {"extra_body": {"reasoning": {"max_tokens": _GEMINI_BUDGET.get(level, 8192)}}}
        # GLM 4.5+ on OR —— 只有 enabled / disabled，无 budget 粒度
        if profile == "thinking_enabled_block":
            return {"extra_body": {"reasoning": {"enabled": True}}}
        # effort_default 再细分上游
        if profile == "effort_default":
            # 老 Claude（4.5 / 3.7 等 manual budget 时代）on OR：用 max_tokens
            if "anthropic/" in inner or "claude" in inner:
                if intent == "adaptive":
                    return {"extra_body": {"reasoning": {"max_tokens": 16384}}}
                level = intent.split(":", 1)[1] if ":" in intent else "medium"
                if level not in _EFFORT_LEVELS:
                    level = "medium"
                return {"extra_body": {"reasoning": {"max_tokens": _OR_BUDGET.get(level, 8192)}}}
            # OpenAI o-/GPT-5 / Grok 4.3+ on OR：用 effort（原生）
            if (
                "openai/o" in inner
                or "openai/gpt-5" in inner
                or "x-ai/grok" in inner
                or "mistralai/mistral-small" in inner
                or "mistralai/mistral-medium" in inner
            ):
                if intent == "adaptive":
                    return {"extra_body": {"reasoning": {"effort": "medium"}}}
                level = intent.split(":", 1)[1] if ":" in intent else "medium"
                if level not in _EFFORT_LEVELS:
                    level = "medium"
                return {"extra_body": {"reasoning": {"effort": level}}}
            # Qwen 非 thinking variants：上游不真的思考，不下发任何字段
            if "qwen/" in inner:
                return {}
            # 未知 / 新模型 fallback：reasoning.enabled=true 让 OR 走默认 medium effort，
            # 大概率"接近自适应"——支持思考的家会跑、不支持的家会静默忽略。
            if intent == "adaptive":
                return {"extra_body": {"reasoning": {"enabled": True}}}
            level = intent.split(":", 1)[1] if ":" in intent else "medium"
            if level not in _EFFORT_LEVELS:
                level = "medium"
            return {"extra_body": {"reasoning": {"effort": level}}}
        return {}

    # ---- 直连 Anthropic：用原生 thinking 块 ----
    # 注意：直连 anthropic/* 经 anthropic_messages.py 原生 /v1/messages 发出，同时也兼容顶层 kwarg 约定。
    if profile == "claude_5_adaptive":
        if intent == "off":
            # Claude 5.5 拒绝 thinking.type=disabled，退回最低 effort
            return {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "low"}}
        if intent == "adaptive":
            return {"thinking": {"type": "adaptive", "display": "summarized"}}
        level = intent.split(":", 1)[1] if ":" in intent else "medium"
        return {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": level}}

    if profile in ("claude_adaptive", "claude_adaptive_xhigh"):
        if intent == "off":
            return {"thinking": {"type": "disabled"}}
        if intent == "adaptive":
            return {"thinking": {"type": "adaptive", "display": "summarized"}}
        level = intent.split(":", 1)[1] if ":" in intent else "medium"
        return {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": level}}

    if profile == "claude_45_budget":
        if intent == "off":
            return {"thinking": {"type": "disabled"}}
        level = intent.split(":", 1)[1] if ":" in intent else "medium"
        return {"thinking": {"type": "enabled", "budget_tokens": _CLAUDE_LEGACY_BUDGET.get(level, 8192)}}

    # ---- Gemini 4 / 3.x 直连：原生 thinkingConfig.thinkingLevel（已弃用 thinkingBudget） ----
    if profile == "gemini_direct_level":
        market_lower = mid
        if intent == "off":
            if "flash-lite" in market_lower:
                return {"extra_body": {"thinkingConfig": {"thinkingLevel": "minimal"}}}
            return {"extra_body": {"thinkingConfig": {"thinkingLevel": "low", "includeThoughts": True}}}
        if intent == "adaptive":
            default_lvl = _gemini_direct_default_strength(market_lower)
            if default_lvl == "minimal":
                return {"extra_body": {"thinkingConfig": {"thinkingLevel": "minimal"}}}
            return {"extra_body": {"thinkingConfig": {"thinkingLevel": default_lvl, "includeThoughts": True}}}
        level = intent.split(":", 1)[1] if ":" in intent else _gemini_direct_default_strength(market_lower)
        allowed = set(_gemini_direct_supported_strengths(market_lower))
        if level not in allowed:
            level = _gemini_direct_default_strength(market_lower)
        if level == "minimal":
            return {"extra_body": {"thinkingConfig": {"thinkingLevel": "minimal"}}}
        return {"extra_body": {"thinkingConfig": {"thinkingLevel": level, "includeThoughts": True}}}

    # ---- Gemini 2.5 直连（非 OR）：thinkingConfig.thinkingBudget ----
    if profile == "gemini_dynamic":
        from agent.llm_system.model_identity import market_id_of
        market_lower = market_id_of(str(model_id or "").strip()).lower()
        if intent == "off":
            if "gemini-2.5-pro" in market_lower:
                # Gemini 2.5 Pro 不可完全关闭思考（budget=0 会 400）
                return {"extra_body": {"thinkingConfig": {"thinkingBudget": 1024, "includeThoughts": True}}}
            return {"extra_body": {"thinkingConfig": {"thinkingBudget": 0}}}
        if intent == "adaptive":
            return {"extra_body": {"thinkingConfig": {"thinkingBudget": -1, "includeThoughts": True}}}
        level = intent.split(":", 1)[1] if ":" in intent else "medium"
        return {
            "extra_body": {"thinkingConfig": {"thinkingBudget": _GEMINI_BUDGET.get(level, 8192), "includeThoughts": True}}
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

    if profile in ("no_thinking_support", "unverified_no_knob"):
        return {}

    if profile == "openai_direct_effort":
        if intent == "off":
            return {"reasoning_effort": "none"}
        if intent == "adaptive":
            return {"reasoning_effort": "medium", "drop_params": True}
        level = intent.split(":", 1)[1] if ":" in intent else "medium"
        return {"reasoning_effort": level, "drop_params": True}

    # ---- effort_default：OpenAI o-/GPT-5 / Mistral Small / Grok 4.3 / 老 Claude / Ollama 等 ----
    if intent == "off":
        # Claude 路由（含 anthropic/* / claude-*）走 effort_default 的 4.5 / 3.7：
        # 给 litellm 发 reasoning_effort="none" 会触发 AttributeError —— AnthropicConfig
        # 在 map_openai_params 里把 optional_params["thinking"] 置 None，再被 is_thinking_enabled
        # 用 .get("type") 调用导致崩。改发 Anthropic 原生 thinking.disabled 绕开。
        # 同 claude_adaptive 分支：必须顶层 kwarg 下发，extra_body 在 Anthropic provider 不展开。
        mid_lower = str(model_id or "").strip().lower()
        if (
            "anthropic/" in mid_lower
            or "claude-" in mid_lower
        ):
            return {"thinking": {"type": "disabled"}}
        return {"reasoning_effort": "none"}
    if intent == "adaptive":
        # 这些家没有"自决"开关，用 medium 当折中
        return {"reasoning_effort": "medium", "drop_params": True}
    level = intent.split(":", 1)[1] if ":" in intent else "medium"
    return {"reasoning_effort": level, "drop_params": True}


def default_thinking_strength_for_model(
    model_id: str,
    measured: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """挑该模型最贴近"auto"的默认强度标签（UI 预选用，也是 server 自动决策的依据）。

    返回值是给 UI 用的强度标签：``"adaptive"`` / ``"enabled"`` / ``"low"`` / ``"medium"`` /
    ``"high"`` / ``None``。``None`` 表示"不发任何思考参数"——可能因为模型不会思考、
    供应商总思考无旋钮、或实测确认这模型不具备 thinking 能力。

    ``measured`` 是 Redis hash ``flops:model_image_understanding`` 里该模型的扁平 entry，
    形如 ``{"thinking": {"supports": bool, "last_run_id": str, ...}, ...}``。``None`` 表示
    没读到（未测过）。

    决策树（保守、尊重实测）：
      - profile == no_thinking_support → None
      - profile == always_on_no_knob → None（模型必思考，传任何参数都多余）
      - 实测 thinking.supports == False（last_run_id 非空且 supports=False）→ None
      - profile ∈ {claude_adaptive, gemini_dynamic} → "adaptive"（原生 auto 档）
      - profile ∈ {thinking_enabled_block, dashscope_qwen3_on} → "enabled"（无 effort 粒度，开就完事）
      - profile == effort_default → "medium"（仅有 low/med/high 三档，medium 最像 auto）
      - 未识别 → None
    """
    profile = _detect_thinking_profile(model_id)
    if profile in ("no_thinking_support", "always_on_no_knob", "unverified_no_knob"):
        return None
    if profile == "xingchiapi_catalog":
        from agent.llm_system import xingchiapi_responses
        default = xingchiapi_responses.default_reasoning_effort(model_id)
        if isinstance(default, str):
            return "disabled" if default == "none" else default
        return None
    if profile in ("siwc_catalog", "codex_catalog"):
        from agent.llm_system import siwc_tokens, codex_catalog
        catalog = codex_catalog if profile == "codex_catalog" else siwc_tokens

        default = catalog.model_metadata(model_id).get("default_reasoning_level")
        efforts = catalog.model_reasoning_efforts(model_id)
        if isinstance(default, str) and default in efforts:
            return "disabled" if default == "none" else default
        return None
    if isinstance(measured, dict):
        _th = measured.get("thinking")
        if isinstance(_th, dict):
            _th = cast(Dict[str, Any], _th)
            if _th.get("last_run_id") and not _th.get("supports"):
                return None
    if profile in ("claude_adaptive", "claude_adaptive_xhigh", "claude_5_adaptive", "gemini_dynamic"):
        return "adaptive"
    if profile == "gemini_direct_level":
        from agent.llm_system.model_identity import market_id_of

        return _gemini_direct_default_strength(market_id_of(str(model_id or "").strip()).lower())
    if profile in ("thinking_enabled_block", "dashscope_qwen3_on"):
        return "enabled"
    if profile in ("effort_default", "openai_direct_effort", "claude_45_budget"):
        return "medium"
    return None


def _strength_to_intent(strength: Optional[str]) -> Optional[str]:
    """把 UI 暴露的强度标签翻成 :func:`_thinking_kwargs` 的 intent。``None`` 表示走 auto。"""
    if strength is None:
        return None
    s = str(strength).strip().lower()
    if s in ("", "auto"):
        return None
    if s == "adaptive":
        return "adaptive"
    if s == "enabled":
        # 对只有 enabled/disabled 的供应商（DeepSeek/GLM/Qwen3），"enabled" 与
        # adaptive 在 _thinking_kwargs 里走同一路径
        return "adaptive"
    if s == "disabled":
        return "off"
    if s in ("minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
        return f"effort:{s}"
    return None


def thinking_kwargs_smart(
    model_id: str,
    user_strength: Optional[str] = None,
    measured: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """主对话/通用路径的入口：

    优先级：
      1. ``user_strength`` 由 UI 显式指定且在该模型 supported_strengths 里 → 按它下发
      2. 否则按 :func:`default_thinking_strength_for_model` 选 auto 默认
      3. 默认是 ``None`` → 返回 ``{}``，不发任何思考参数

    旧前端不带 ``thinking_strength`` 字段时走 (2)，行为与"auto"一致。
    """
    strength = user_strength
    if strength is not None and str(strength).strip().lower() not in ("", "auto"):
        # 用户显式选择：要校验，不在 supported_strengths 里就视作 auto
        sup = set(supported_strengths_for_model(model_id))
        if str(strength).strip().lower() not in {s.lower() for s in sup}:
            strength = None
    if strength is None or str(strength).strip().lower() in ("", "auto"):
        strength = default_thinking_strength_for_model(model_id, measured=measured)
    intent = _strength_to_intent(strength)
    if intent is None:
        return {}
    return _thinking_kwargs(model_id, intent)


def thinking_kwargs_for_model(
    model_id: str,
    measured: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """主对话路径：自动选最贴近 auto 的档位。

    保留旧名以兼容现有调用点；行为已升级为 :func:`thinking_kwargs_smart` 的 auto 分支
    （读 ``measured`` 实测数据 + profile 决策）。如调用方想接 UI 显式选择，请直接调
    :func:`thinking_kwargs_smart`。
    """
    return thinking_kwargs_smart(model_id, user_strength=None, measured=measured)


def supported_strengths_for_model(model_id: str) -> list[str]:
    """
    返回此 (供应商, 模型) 在 thinking 维度可以下发的"强度档"集合。展示用，不影响调度。

    映射逻辑与 :func:`_thinking_kwargs` 一致：
      - claude_adaptive / gemini_dynamic / openrouter/* → 支持 adaptive + low/medium/high + disabled
      - dashscope_qwen3_on → enabled + disabled（DashScope 没有 auto 模式；thinking_budget 仅是上限）
      - thinking_enabled_block（DeepSeek / GLM）→ enabled + disabled
      - always_on_no_knob（MiniMax M2 / Kimi K2-thinking / Magistral）→ ["always-on (不可关)"]
      - no_thinking_support → []
      - effort_default（OpenAI o-/GPT-5 / Mistral Small / Grok 4.3 / 老 Claude / Ollama）→ low/medium/high + disabled
    """
    from agent.llm_system.model_identity import market_id_of

    mid = market_id_of(str(model_id or "").strip()).lower()
    profile = _detect_thinking_profile(model_id)
    if profile in ("siwc_catalog", "codex_catalog", "xingchiapi_catalog"):
        from agent.llm_system import siwc_tokens, codex_catalog, xingchiapi_responses
        catalog = (
            codex_catalog
            if profile == "codex_catalog"
            else xingchiapi_responses
            if profile == "xingchiapi_catalog"
            else siwc_tokens
        )

        return ["disabled" if e == "none" else e for e in catalog.model_reasoning_efforts(model_id)]
    if mid.startswith("openrouter/"):
        inner = mid[len("openrouter/"):]
        if profile in ("no_thinking_support", "unverified_no_knob"):
            return []
        if profile == "always_on_no_knob":
            return ["always-on (不可关)"]
        # 现代 Claude / Gemini on OR：有真原生 adaptive
        if profile in ("claude_adaptive", "gemini_dynamic"):
            return ["adaptive", "low", "medium", "high", "disabled"]
        # GLM on OR：只有 enabled / disabled
        if profile == "thinking_enabled_block":
            return ["enabled", "disabled"]
        if profile == "effort_default":
            # 老 Claude：max_tokens 能控 budget，等价 effort 4 档（无 adaptive）
            if "anthropic/" in inner or "claude" in inner:
                return ["low", "medium", "high", "disabled"]
            # OpenAI o-/GPT-5、Grok 4.3+：reasoning model，关不掉，三档
            if (
                "openai/o" in inner
                or "openai/gpt-5" in inner
                or "x-ai/grok" in inner
                or "mistralai/mistral-small" in inner
                or "mistralai/mistral-medium" in inner
            ):
                return ["low", "medium", "high"]
            # Qwen 非 thinking variants：上游不真的思考，picker 不显示
            if "qwen/" in inner:
                return []
            # 未知 / 新模型：默认显示一个 adaptive 档，配合 _thinking_kwargs 的 fallback
            # 走 OR 的 reasoning.enabled=true（medium effort），大概率"接近自适应"。
            return ["adaptive"]
        return []
    if profile == "claude_5_adaptive":
        return ["adaptive", "low", "medium", "high", "xhigh", "max"]
    if profile == "claude_adaptive_xhigh":
        return ["adaptive", "low", "medium", "high", "xhigh", "max", "disabled"]
    if profile == "claude_adaptive":
        return ["adaptive", "low", "medium", "high", "disabled"]
    if profile == "claude_45_budget":
        return ["low", "medium", "high", "disabled"]
    if profile == "gemini_direct_level":
        from agent.llm_system.model_identity import market_id_of

        return _gemini_direct_supported_strengths(market_id_of(str(model_id or "").strip()).lower())
    if profile == "gemini_dynamic":
        from agent.llm_system.model_identity import market_id_of
        market_lower = market_id_of(str(model_id or "").strip()).lower()
        if "gemini-2.5-pro" in market_lower:
            return ["adaptive", "low", "medium", "high"]
        return ["adaptive", "low", "medium", "high", "disabled"]
    if profile == "dashscope_qwen3_on":
        return ["enabled", "disabled"]
    if profile == "thinking_enabled_block":
        return ["enabled", "disabled"]
    if profile == "always_on_no_knob":
        return ["always-on (不可关)"]
    if profile == "openai_direct_effort":
        from agent.llm_system.model_identity import market_id_of

        return _openai_direct_supported_strengths(market_id_of(str(model_id or "").strip()).lower())
    if profile in ("no_thinking_support", "unverified_no_knob"):
        return []
    # effort_default
    return ["low", "medium", "high", "disabled"]


def silent_reply_rescue_plan_for_model(
    model_id: str,
    *,
    has_function_calls: bool = False,
) -> Optional[Dict[str, Any]]:
    """静默救回（只思考不说话的收束步，框架 Runner.arm_reply_rescue）走哪条通道。

    返回 ``None`` = 尾部 system 提示兜底（任何 OpenAI 兼容供应商都吃）；返回
    plan dict = prefill 续写通道（成功率更高：模型被强制进入回答阶段）。

    只给**实测验证过**的供应商开 prefill：DeepSeek 直连支持 chat prefix
    completion（须切 beta 端点，v1 带 prefix 必 400；prefix 步供应商自动跳过
    思考，thinking 参数共存不报错 —— 2026-07-24 用 v4-flash 直连 + litellm
    流式实测均通过）。**prefix 与 function call 全方位互斥**：不但请求不能带
    tools（框架 drop_tools 已保证），wire 历史里出现过 tool_calls/tool 轮同样
    400（"Function call should not be used with prefix"，实测）—— 调用方据此
    传 ``has_function_calls``，含工具痕迹的对话回落 system 兜底。BoundlessAI
    等转发商不透传 beta 端点、dashscope 的 partial 模式未实测，先走 system 兜底。
    """
    from agent.llm_system.model_identity import market_id_of

    mid = market_id_of(str(model_id or "").strip()).lower()
    if has_function_calls:
        # 不能 prefix（互斥）→ system 引导；引导仍失败的兜底（思考提升为正文）
        # 在框架 absorb_reply_rescue，见生产实测记录（2026-07-24 conv 3d6edc01：
        # v4-flash 无视 system 引导、第二步 314 token 继续全写思考通道）。
        return None
    if mid.startswith("deepseek/"):
        return {
            "mode": "content_prefill",
            "flag": {"prefix": True},
            "overrides": {"api_base": "https://api.deepseek.com/beta"},
        }
    return None


def thinking_kwargs_force(model_id: str, mode: str) -> Dict[str, Any]:
    """管理端能力测试路径：把 4 个测试 mode 映射到共享 helper 的 intent。

    ``effort_medium`` 用于"显式 adaptive 模型"的参考调用——用确定的 medium effort
    跑一遍难题，仅供详情对比、不参与 pass/fail 判定。
    """
    if mode == "adaptive":
        return _thinking_kwargs(model_id, "adaptive")
    if mode == "effort":
        return _thinking_kwargs(model_id, "effort:high")
    if mode == "effort_medium":
        return _thinking_kwargs(model_id, "effort:medium")
    if mode == "disabled":
        return _thinking_kwargs(model_id, "off")
    return {}
