"""
按「用户当前主模型」的供应商，选用对应的小快辅助模型，并给出 LiteLLm.completion 所需的 model / api_key / api_base。

统一场景（purpose）：
- web_read：页面总结、搜索引擎结果 top_n 筛选等
- title：对话标题 mini-agent
- sensitive：本地命令安全审核
- recall：memory_recall 工具从问句抽检索关键词（小快模型）；节选 vs 全文由工具 schema 说明（query 节选 / url 全文），勿在工具返回值里向终端用户塞说明文案

新增类似需求时：在 MINIMAX/QWEN/BOUNDLESS/DEEPSEEK 常量或 OpenRouter 分支中扩展即可，避免在 server / 各工具里复制分支。
"""
from __future__ import annotations

import os
from typing import Literal, NamedTuple

try:
    import config as _config  # type: ignore

    _LITELLM_OPENROUTER_API_KEY = getattr(
        _config, "LITELLM_OPENROUTER_API_KEY", os.getenv("LITELLM_OPENROUTER_API_KEY", "")
    )
    _MINIMAX_API_KEY = getattr(_config, "MINIMAX_API_KEY", os.getenv("MINIMAX_API_KEY", ""))
    _DASHSCOPE_API_KEY = getattr(_config, "DASHSCOPE_API_KEY", os.getenv("DASHSCOPE_API_KEY", ""))
    _BOUNDLESSAI_API_KEY = getattr(_config, "BOUNDLESSAI_API_KEY", os.getenv("BOUNDLESSAI_API_KEY", ""))
    _AIPRIMETECH_API_KEY = getattr(_config, "AIPRIMETECH_API_KEY", os.getenv("AIPRIMETECH_API_KEY", ""))
    _DEEPSEEK_API_KEY = getattr(_config, "DEEPSEEK_API_KEY", os.getenv("DEEPSEEK_API_KEY", ""))
    _BAILIANPLAN_API_KEY = getattr(_config, "BAILIANPLAN_API_KEY", os.getenv("BAILIANPLAN_API_KEY", ""))
except ImportError:
    _LITELLM_OPENROUTER_API_KEY = os.getenv("LITELLM_OPENROUTER_API_KEY", "")
    _MINIMAX_API_KEY = os.getenv("MINIMAX_API_KEY", "")
    _DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY", "")
    _BOUNDLESSAI_API_KEY = os.getenv("BOUNDLESSAI_API_KEY", "")
    _AIPRIMETECH_API_KEY = os.getenv("AIPRIMETECH_API_KEY", "")
    _DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
    _BAILIANPLAN_API_KEY = os.getenv("BAILIANPLAN_API_KEY", "")

BOUNDLESSAI_API_BASE = "http://tokenapi.boundlessai.tech/v1"
AIPRIMETECH_API_BASE = "https://aiprimetech.io"
# 百炼订阅（Token Plan 团队版）：专属 OpenAI 兼容口（cn-beijing maas，区别于普通 DashScope）；
# key 为 sk-sp-* 席位密钥，按 Credits 计费。可用 BAILIANPLAN_API_BASE 环境变量覆盖。
BAILIANPLAN_API_BASE = (os.getenv("BAILIANPLAN_API_BASE") or "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1").strip().rstrip("/")

# 与主模型同供应商时的「小快」模型（title / sensitive / web_read 共用 minimax、qwen、boundless、deepseek 等）
MINIMAX_AUXILIARY_MODEL = "minimax/MiniMax-M2.1-highspeed"
QWEN_AUXILIARY_MODEL = "dashscope/qwen-turbo"
BOUNDLESSAI_AUXILIARY_MODEL = "boundlessai/Qwen/Qwen2.5-7B-Instruct"
# DeepSeek 官方：V4-Flash 适合低延迟辅助（与主模型同 key）
DEEPSEEK_AUXILIARY_MODEL = "deepseek/deepseek-v4-flash"
# 百炼订阅：用白名单里的 flash 档做小快辅助
BAILIANPLAN_AUXILIARY_MODEL = "bailianplan/qwen3.6-flash"

_SENSITIVE_REVIEW_MODEL = os.getenv("LITELLM_SAFETY_REVIEW_MODEL", "openrouter/qwen/qwen-plus")
_TITLE_AGENT_MODEL = os.getenv("LITELLM_TITLE_AGENT_MODEL", _SENSITIVE_REVIEW_MODEL)
_WEB_READ_OPENROUTER_MODEL = os.getenv("LITELLM_WEB_READ_MODEL", "openrouter/google/gemini-2.0-flash-001")

AuxiliaryPurpose = Literal["web_read", "title", "sensitive", "recall"]


class AuxiliaryTaskLitellmBundle(NamedTuple):
    """logical_model_id：配置意义上的模型 id（展示、日志）；litellm_model：实际传给 litellm 的 model 字符串。"""

    litellm_model: str
    api_key: str
    api_base: str | None
    logical_model_id: str


def _flops_resource_llm_api_key() -> str:
    return (os.getenv("FLOPS_RESOURCE_LLM_API_KEY") or "flops-resource-node").strip()


# LiteLLM（flops 供应商）访问 OpenAI 兼容网关的默认公网入口（与 Nginx 对外域名一致）；本地或其它部署请设 FLOPS_RESOURCE_LLM_API_BASE 覆盖。
_DEFAULT_FLOPS_RESOURCE_LLM_API_BASE = "https://flops.xenotech.studio/api/llm/v1"


def _flops_resource_llm_api_base() -> str:
    return (os.getenv("FLOPS_RESOURCE_LLM_API_BASE") or _DEFAULT_FLOPS_RESOURCE_LLM_API_BASE).strip().rstrip("/")


_FLOPS_RESOURCE_PREFIX = "flops/"
_FLOPS_RESOURCE_LEGACY_PREFIX = "flopslocal/"


def _is_flops_resource_model(mid: str) -> bool:
    return mid.startswith(_FLOPS_RESOURCE_PREFIX) or mid.startswith(_FLOPS_RESOURCE_LEGACY_PREFIX)


def _flops_resource_ollama_name(mid: str) -> str:
    if mid.startswith(_FLOPS_RESOURCE_PREFIX):
        rest = mid[len(_FLOPS_RESOURCE_PREFIX) :].strip()
    elif mid.startswith(_FLOPS_RESOURCE_LEGACY_PREFIX):
        rest = mid[len(_FLOPS_RESOURCE_LEGACY_PREFIX) :].strip()
    else:
        rest = ""
    return rest or "llama3.2"


def get_litellm_api_key(model_id: str) -> str:
    """按模型 ID 返回对应供应商 API Key；其余走 OpenRouter。"""
    if not model_id or not str(model_id).strip():
        return _LITELLM_OPENROUTER_API_KEY or ""
    mid = str(model_id).strip()
    if _is_flops_resource_model(mid):
        return _flops_resource_llm_api_key()
    if mid.startswith("minimax/"):
        return _MINIMAX_API_KEY or ""
    if mid.startswith("dashscope/"):
        return _DASHSCOPE_API_KEY or ""
    if mid.startswith("boundlessai/"):
        return _BOUNDLESSAI_API_KEY or ""
    if mid.startswith("aiprimetech/"):
        return _AIPRIMETECH_API_KEY or ""
    if mid.startswith("deepseek/"):
        return _DEEPSEEK_API_KEY or ""
    if mid.startswith("bailianplan/"):
        return _BAILIANPLAN_API_KEY or ""
    return _LITELLM_OPENROUTER_API_KEY or ""


def get_provider_from_model(model_id: str) -> str:
    """openrouter / minimax / qwen(dashscope) / boundlessai / flops / other。"""
    if not model_id or not str(model_id).strip():
        return "openrouter"
    mid = str(model_id).strip()
    if mid.startswith("openrouter/"):
        return "openrouter"
    if mid.startswith("minimax/"):
        return "minimax"
    if mid.startswith("dashscope/"):
        return "qwen"
    if mid.startswith("boundlessai/"):
        return "boundlessai"
    if mid.startswith("aiprimetech/"):
        return "aiprimetech"
    if mid.startswith("deepseek/"):
        return "deepseek"
    if mid.startswith("bailianplan/"):
        return "bailianplan"
    if _is_flops_resource_model(mid):
        return "flops"
    return "other"


def get_litellm_model_and_kwargs(model_id: str) -> tuple[str, dict]:
    """(model_string, kwargs) 供 litellm.completion；BoundlessAI 需 api_base。"""
    if not model_id or not str(model_id).strip():
        return (model_id or "", {"api_key": _LITELLM_OPENROUTER_API_KEY or ""})
    mid = str(model_id).strip()
    if mid.startswith("boundlessai/"):
        litellm_model = "openai/" + mid[len("boundlessai/") :]
        return (
            litellm_model,
            {"api_key": _BOUNDLESSAI_API_KEY or "", "api_base": BOUNDLESSAI_API_BASE},
        )
    if mid.startswith("aiprimetech/"):
        litellm_model = "anthropic/" + mid[len("aiprimetech/") :]
        return (
            litellm_model,
            {"api_key": _AIPRIMETECH_API_KEY or "", "api_base": AIPRIMETECH_API_BASE},
        )
    if mid.startswith("bailianplan/"):
        litellm_model = "openai/" + mid[len("bailianplan/") :]
        return (
            litellm_model,
            {"api_key": _BAILIANPLAN_API_KEY or "", "api_base": BAILIANPLAN_API_BASE},
        )
    if _is_flops_resource_model(mid):
        rest = _flops_resource_ollama_name(mid)
        return (
            f"openai/{rest}",
            {"api_key": _flops_resource_llm_api_key(), "api_base": _flops_resource_llm_api_base()},
        )
    return (mid, {"api_key": get_litellm_api_key(mid)})


def get_auxiliary_model_id(main_model_id: str, purpose: AuxiliaryPurpose) -> str:
    """
    根据用户主模型供应商，返回该场景应使用的逻辑模型 id（非 Boundless 下的 openai/ 改写形式）。
    flops 供应商：读页 / 标题 / 安全审核等均与主模型相同。
    """
    mid = str(main_model_id or "").strip()
    if mid and get_provider_from_model(mid) == "flops":
        return mid
    provider = get_provider_from_model(main_model_id)
    if purpose == "web_read":
        if provider == "minimax":
            return MINIMAX_AUXILIARY_MODEL
        if provider == "qwen":
            return QWEN_AUXILIARY_MODEL
        if provider == "boundlessai":
            return BOUNDLESSAI_AUXILIARY_MODEL
        if provider == "deepseek":
            return DEEPSEEK_AUXILIARY_MODEL
        if provider == "bailianplan":
            return BAILIANPLAN_AUXILIARY_MODEL
        return _WEB_READ_OPENROUTER_MODEL
    if purpose == "recall":
        # 与 title 一致：轻量补全模型，用于从问句产出 JSON 关键词列表
        if provider == "minimax":
            return MINIMAX_AUXILIARY_MODEL
        if provider == "qwen":
            return QWEN_AUXILIARY_MODEL
        if provider == "boundlessai":
            return BOUNDLESSAI_AUXILIARY_MODEL
        if provider == "deepseek":
            return DEEPSEEK_AUXILIARY_MODEL
        if provider == "bailianplan":
            return BAILIANPLAN_AUXILIARY_MODEL
        if provider == "openrouter":
            return _TITLE_AGENT_MODEL
        return _TITLE_AGENT_MODEL
    if provider == "minimax":
        return MINIMAX_AUXILIARY_MODEL
    if provider == "qwen":
        return QWEN_AUXILIARY_MODEL
    if provider == "boundlessai":
        return BOUNDLESSAI_AUXILIARY_MODEL
    if provider == "deepseek":
        return DEEPSEEK_AUXILIARY_MODEL
    if provider == "bailianplan":
        return BAILIANPLAN_AUXILIARY_MODEL
    if provider == "openrouter":
        return _TITLE_AGENT_MODEL if purpose == "title" else _SENSITIVE_REVIEW_MODEL
    return _TITLE_AGENT_MODEL if purpose == "title" else _SENSITIVE_REVIEW_MODEL


def auxiliary_task_litellm_bundle(
    main_model_id: str, purpose: AuxiliaryPurpose
) -> AuxiliaryTaskLitellmBundle:
    """读页 / 标题 / 安全审核等：一次拿到 litellm 参数 + 逻辑模型名。"""
    logical = get_auxiliary_model_id(main_model_id or "", purpose)
    lm_model, lm_kw = get_litellm_model_and_kwargs(logical)
    key = (lm_kw.get("api_key") or "").strip()
    base = lm_kw.get("api_base")
    base_s = base.strip() if isinstance(base, str) and base.strip() else None
    return AuxiliaryTaskLitellmBundle(
        litellm_model=lm_model,
        api_key=key,
        api_base=base_s,
        logical_model_id=logical,
    )


__all__ = [
    "AuxiliaryPurpose",
    "AuxiliaryTaskLitellmBundle",
    "BAILIANPLAN_API_BASE",
    "BAILIANPLAN_AUXILIARY_MODEL",
    "BOUNDLESSAI_API_BASE",
    "BOUNDLESSAI_AUXILIARY_MODEL",
    "DEEPSEEK_AUXILIARY_MODEL",
    "MINIMAX_AUXILIARY_MODEL",
    "QWEN_AUXILIARY_MODEL",
    "auxiliary_task_litellm_bundle",
    "get_auxiliary_model_id",
    "get_litellm_api_key",
    "get_litellm_model_and_kwargs",
    "get_provider_from_model",
]
