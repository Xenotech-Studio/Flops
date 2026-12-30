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

import asyncio
import concurrent.futures
import contextvars
import logging
import os
import re
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import replace
from typing import Any, Dict, Literal, NamedTuple, Tuple

from agent.llm_system.model_identity import OFFICIAL_OWNER, market_id_of, split_owner, with_same_owner
from agent.llm_system import (
    anthropic_messages,
    codex_catalog,
    codex_stream,
    deepseek_responses,
    gemini_native,
    openai_responses,
    responses_backend,
    siwc_stream,
    siwc_tokens,
    user_provider_keys,
    xingchiapi_responses,
    zhipu_responses,
)

_logger = logging.getLogger(__name__)

try:
    import config as _config

    _LITELLM_OPENROUTER_API_KEY = getattr(
        _config, "LITELLM_OPENROUTER_API_KEY", os.getenv("LITELLM_OPENROUTER_API_KEY", "")
    )
    _MINIMAX_API_KEY = getattr(_config, "MINIMAX_API_KEY", os.getenv("MINIMAX_API_KEY", ""))
    _DASHSCOPE_API_KEY = getattr(_config, "DASHSCOPE_API_KEY", os.getenv("DASHSCOPE_API_KEY", ""))
    _BOUNDLESSAI_API_KEY = getattr(_config, "BOUNDLESSAI_API_KEY", os.getenv("BOUNDLESSAI_API_KEY", ""))
    _DEEPSEEK_API_KEY = getattr(_config, "DEEPSEEK_API_KEY", os.getenv("DEEPSEEK_API_KEY", ""))
    _BAILIANPLAN_API_KEY = getattr(_config, "BAILIANPLAN_API_KEY", os.getenv("BAILIANPLAN_API_KEY", ""))
    _KIMICODE_API_KEY = getattr(_config, "KIMICODE_API_KEY", os.getenv("KIMICODE_API_KEY", ""))
    _ZHIPU_API_KEY = getattr(_config, "ZHIPU_API_KEY", os.getenv("ZHIPU_API_KEY", ""))
    _COMPSHARE_CODING_API_KEY = getattr(
        _config, "COMPSHARE_CODING_API_KEY", os.getenv("COMPSHARE_CODING_API_KEY", "")
    )
    _SUANLI_API_KEY = getattr(_config, "SUANLI_API_KEY", os.getenv("SUANLI_API_KEY", ""))
    _SUANLI_GUOCHAN_API_KEY = getattr(_config, "SUANLI_GUOCHAN_API_KEY", os.getenv("SUANLI_GUOCHAN_API_KEY", ""))
    _COMPSHARE_API_KEY = getattr(_config, "COMPSHARE_API_KEY", os.getenv("COMPSHARE_API_KEY", ""))
except ImportError:
    # 与 try 分支同名重赋值：二选一的模块加载期一次性初始化，非运行时可变状态
    _LITELLM_OPENROUTER_API_KEY = os.getenv("LITELLM_OPENROUTER_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _MINIMAX_API_KEY = os.getenv("MINIMAX_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _BOUNDLESSAI_API_KEY = os.getenv("BOUNDLESSAI_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _BAILIANPLAN_API_KEY = os.getenv("BAILIANPLAN_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _KIMICODE_API_KEY = os.getenv("KIMICODE_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _ZHIPU_API_KEY = os.getenv("ZHIPU_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _COMPSHARE_CODING_API_KEY = os.getenv("COMPSHARE_CODING_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _SUANLI_API_KEY = os.getenv("SUANLI_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _SUANLI_GUOCHAN_API_KEY = os.getenv("SUANLI_GUOCHAN_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]
    _COMPSHARE_API_KEY = os.getenv("COMPSHARE_API_KEY", "")  # pyright: ignore[reportConstantRedefinition]

BOUNDLESSAI_API_BASE = "http://tokenapi.boundlessai.tech/v1"
# 百炼订阅（Token Plan 团队版）：专属 OpenAI 兼容口（cn-beijing maas，区别于普通 DashScope）；
# key 为 sk-sp-* 席位密钥，按 Credits 计费。可用 BAILIANPLAN_API_BASE 环境变量覆盖。
BAILIANPLAN_API_BASE = (os.getenv("BAILIANPLAN_API_BASE") or "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1").strip().rstrip("/")
KIMICODE_API_BASE = (os.getenv("KIMICODE_API_BASE") or "https://api.kimi.com/coding/v1").strip().rstrip("/")
# 智谱 BigModel 开放平台：OpenAI 兼容口，plain ``Authorization: Bearer <API_KEY>``（无需 JWT 交换）。
# 走 openai/<model> + api_base 改写（同 kimicode / bailianplan）：litellm 静态表未覆盖 glm/ 前缀下的
# glm-4.6 / glm-5.x，直接发 zhipu/glm-5.3 会被判成未知 provider。可用 ZHIPU_API_BASE 覆盖。
ZHIPU_API_BASE = (os.getenv("ZHIPU_API_BASE") or "https://open.bigmodel.cn/api/paas/v4").strip().rstrip("/")
# 智谱 GLM Coding Plan（订阅制积分套餐）：专属 coding 端点，与后付费口 paas/v4 隔离——套餐额度只在
# coding 口生效。OpenAI 兼容 + plain Bearer 鉴权，但服务端限定「白名单工具」（含 Claude Code CLI）才放行，
# 故走 openai/<model> + api_base 改写并伪装 User-Agent=claude-code（同 kimicode 先例）。仅 glm-5.3 / glm-5.3-flash
# 两个模型在套餐内可用。可用 ZHIPU_CODING_API_BASE 覆盖。
ZHIPU_CODING_API_BASE = (os.getenv("ZHIPU_CODING_API_BASE") or "https://open.bigmodel.cn/api/coding/paas/v4").strip().rstrip("/")
# 优云智算（compshare）Coding Plan：按「调用次数」计费的订阅套餐（区别于其按 token 计费的
# ModelVerse 产品 api.modelverse.cn）。OpenAI 兼容 + plain Bearer 鉴权，网关同时原生暴露
# Anthropic /v1/messages（官方 Claude Code 配置直接用 ANTHROPIC_BASE_URL 指过去，不靠 UA 嗅探）。
# 实测（2026-09-15，真实 key）：GET /v1/models 无 context_length / 能力字段；9 个模型全部
# 走本 openai 兼容口即可，无需伪装 UA。可用 COMPSHARE_CODING_API_BASE 覆盖。
COMPSHARE_CODING_API_BASE = (os.getenv("COMPSHARE_CODING_API_BASE") or "https://cp.compshare.cn/v1").strip().rstrip("/")
# 优云智算（compshare）ModelVerse：按 token 计费的通用模型 API（与上面 Coding Plan 套餐是并行的
# 两条产品线，域名/计费/鉴权互相独立）。OpenAI 兼容 + plain Bearer 鉴权（key 为无 sk- 前缀的 UUID
# 形态，与 Coding Plan 的 sk-cp-* 不同体系）。实测（2026-09-23，真实 key）GET /v1/models 275 个模型，
# 同样无 context_length / 能力字段；无需伪装 UA。可用 COMPSHARE_API_BASE 覆盖。
COMPSHARE_API_BASE = (os.getenv("COMPSHARE_API_BASE") or "https://api.modelverse.cn/v1").strip().rstrip("/")

SUANLI_API_BASE = "https://api.suanli.cn/v1"
SUANLI_GUOCHAN_API_BASE = "https://api.suanli.cn/v1"
# 暂不设置共绩辅助模型：官网测评报告 GLM/DeepSeek 在 max_tokens=300 时正文为空，
# 标题等短输出任务需单独验证。连接探活只检查请求成功，不要求生成非空正文。

# 与主模型同供应商时的「小快」模型（title / sensitive / web_read 共用 minimax、qwen、boundless、deepseek 等）
MINIMAX_AUXILIARY_MODEL = "minimax/MiniMax-M2.1-highspeed"
QWEN_AUXILIARY_MODEL = "dashscope/qwen-turbo"
BOUNDLESSAI_AUXILIARY_MODEL = "boundlessai/Qwen/Qwen2.5-7B-Instruct"
# DeepSeek 官方：V4.1-Flash 适合低延迟辅助（与主模型同 key）
DEEPSEEK_AUXILIARY_MODEL = "deepseek/deepseek-flash"
# OpenAI 官方 API（纯 BYOK）：web_read 等走 auxiliary_completion（带 Responses + 代理）的轻量辅助，
# 选用同供应商最低价档 GPT-6 Luna（$0.10/$0.50 per M），避免消耗旗舰额度；不用于直调 litellm 的无代理辅助路径。
OPENAI_AUXILIARY_MODEL = "openai/gpt-6-luna"
# Google Gemini 官方 API（纯 BYOK）：轻量辅助任务选用 Flash-Lite（$0.30/$2.50，支持 thinkingLevel=minimal），
# 复用用户自己的 Gemini API Key，不消耗旗舰 Carbon/Neon 额度，且不回落后台其他渠道。
GEMINI_AUXILIARY_MODEL = "gemini/gemini-3.5-flash-lite"
# Anthropic Claude 官方 API（纯 BYOK）：轻量辅助任务选用 Haiku 5.5（$0.10/$0.50 ≤100K），
# 复用用户自己的 Anthropic API Key，不回落后台其他渠道。
ANTHROPIC_AUXILIARY_MODEL = "anthropic/claude-haiku-5-5"
# 百炼订阅：用白名单里的 flash 档做小快辅助
BAILIANPLAN_AUXILIARY_MODEL = "bailianplan/qwen3.6-flash"
# 智谱 BigModel：GLM-5.3-Flash 为该家最便宜的低延迟档（约旗舰十分之一价），与主模型同 key
ZHIPU_AUXILIARY_MODEL = "zhipu/glm-5.3-flash"
# 智谱 Coding Plan：辅助任务同样走套餐口，用 5.3-flash（套餐内两模型之一），避免辅助任务落到别家
# 供应商上要另配 key（BYOK 用户往往只配了 zhipu-coding 一把 key）。
ZHIPU_CODING_AUXILIARY_MODEL = "zhipu-coding/glm-5.3-flash"
# 优云智算 Coding Plan：辅助任务用套餐内单次减扣最低档（Qwen3.8-27B，0.5 次/调用，且实测支持
# 工具调用），避免辅助任务（标题/安全审核/读页）挤占大模型档位的次数配额。
COMPSHARE_CODING_AUXILIARY_MODEL = "compshare-coding/Qwen3.8-27B"
# 优云智算 ModelVerse：按 token 计费，取全套餐最便宜档（glm-5.3-flash，0.8/2.8 元每 M）做辅助任务
COMPSHARE_AUXILIARY_MODEL = "compshare/glm-5.3-flash"
# read_image 工具的视觉旁路模型：非视觉主模型看不到图时，让它调这个视觉模型「代看」。
# 恒定走 DashScope qwen-vl（后台 DASHSCOPE_API_KEY，与主模型供应商 / BYOK 无关），
# 因为并非所有供应商都有可靠的视觉档；可用 FLOPS_READ_IMAGE_VISION_MODEL 覆盖。
QWEN_VISION_MODEL = (os.getenv("FLOPS_READ_IMAGE_VISION_MODEL") or "dashscope/qwen-vl-max").strip()

# title / sensitive 兜底不再走 OpenRouter：主模型供应商无专属分支时（如 kimicode），OpenRouter 断供/欠费
# 会让安全审核/标题/读页整族静默失败（2026-07-23：402 Insufficient credits 全挂过）。
# DashScope 直连 + 后台 key（与 vision 旁路同款恒定可用）。
_SENSITIVE_REVIEW_MODEL = os.getenv("LITELLM_SAFETY_REVIEW_MODEL", "dashscope/qwen-turbo")
_TITLE_AGENT_MODEL = os.getenv("LITELLM_TITLE_AGENT_MODEL", _SENSITIVE_REVIEW_MODEL)
_WEB_READ_MODEL_OVERRIDE = os.getenv("LITELLM_WEB_READ_MODEL", "").strip()

AuxiliaryPurpose = Literal["web_read", "title", "sensitive", "recall", "vision"]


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


def _route_segment(market_id: str) -> str:
    """market_id 的路由首段（``deepseek/x`` → ``deepseek``）；与 allowlist provider key 口径一致。"""
    m = (market_id or "").strip()
    if not m:
        return ""
    return m.split("/", 1)[0]


# 同族 BYOK key 回落：仅智谱 BigModel 特有——同一账号的一把 key 在后付费口(``zhipu`` → /api/paas/v4)
# 与 Coding Plan 套餐口(``zhipu-coding`` → /api/coding/paas/v4)两端点通用。用户只需配一把，兜底查询时
# 在同族路由段内互相回落。这是「同一账号 key 双端点通用」的供应商特例，勿泛化成通用机制。
_BYOK_SAME_FAMILY_FALLBACK: dict[str, tuple[str, ...]] = {
    "zhipu": ("zhipu-coding",),
    "zhipu-coding": ("zhipu",),
}


def _get_byok_key_with_family_fallback(user_id: str, route_seg: str) -> str:
    """取用户在 ``route_seg`` 下自配的 BYOK key；未命中则按同族映射回落到别名路由段再查。"""
    key = user_provider_keys.get_user_provider_key(user_id, route_seg) or ""
    if key:
        return key
    for alt in _BYOK_SAME_FAMILY_FALLBACK.get(route_seg, ()):
        alt_key = user_provider_keys.get_user_provider_key(user_id, alt) or ""
        if alt_key:
            return alt_key
    return ""


def _server_config_key_for_market(market_id: str) -> str:
    """后台服务器配置的供应商 key（官方套餐 / 旧 bare id / flops 资源节点走这里）。"""
    mid = (market_id or "").strip()
    if _is_flops_resource_model(mid):
        return _flops_resource_llm_api_key()
    if mid.startswith("minimax/"):
        return _MINIMAX_API_KEY or ""
    if mid.startswith("dashscope/"):
        return _DASHSCOPE_API_KEY or ""
    if mid.startswith("boundlessai/"):
        return _BOUNDLESSAI_API_KEY or ""
    if mid.startswith("deepseek/"):
        return _DEEPSEEK_API_KEY or ""
    if mid.startswith("bailianplan/"):
        return _BAILIANPLAN_API_KEY or ""
    if mid.startswith("kimicode/"):
        return _KIMICODE_API_KEY or ""
    if mid.startswith("zhipu-coding/"):
        # 套餐口与后付费口用的是同一个 BigModel 账号 key，后台兜底复用 _ZHIPU_API_KEY（须该账号已订阅 Coding Plan）
        return _ZHIPU_API_KEY or ""
    if mid.startswith("zhipu/"):
        return _ZHIPU_API_KEY or ""
    if mid.startswith("compshare-coding/"):
        return _COMPSHARE_CODING_API_KEY or ""
    if mid.startswith("suanli-guochan/"):
        return _SUANLI_GUOCHAN_API_KEY or ""
    if mid.startswith("suanli/"):
        return _SUANLI_API_KEY or ""
    if mid.startswith("compshare/"):
        return _COMPSHARE_API_KEY or ""
    if mid.startswith(("openai/", "gemini/", "anthropic/", "xingchiapi/")):
        # 纯 BYOK：默认不设后台共享 key，且严禁回落到 _LITELLM_OPENROUTER_API_KEY。
        return ""
    return _LITELLM_OPENROUTER_API_KEY or ""


def get_litellm_api_key(model_id: str, *, byok_fallback_user_id: str = "") -> str:
    """按 owner 解析 API Key：``flops_official`` / 旧 bare id → 后台配置 key；``<user_id>`` → 该用户自配 BYOK key。

    ``byok_fallback_user_id``（仅 admin 能力测试等「带调用者身份」的场景传，主对话/辅助任务不传）：
    当一个 **bare id**（无 owner）落到后台配置 key 却拿不到时——典型是纯 BYOK 供应商（如 zhipu-coding），
    后台本就不配、也不该配它的 key——改用「该用户自配的 BYOK key」。
    这样把「官方订阅目录 / 后台服务器 key」与「系统能否路由此供应商」两个概念解耦：纯 BYOK 供应商既不必
    混进官方订阅列表，也不必在后台 config 兜底一把 key，就能被 admin 用自己的 key 在能力测试页测。
    注意仅对 bare id 生效——显式 ``flops_official:`` 前缀照旧走后台 key（拿不到即拿不到，不 BYOK 兜底），
    保持官方套餐测试路径不变。"""
    from agent.llm_system.x_research import reject_chat_use
    reject_chat_use(model_id)
    if not model_id or not str(model_id).strip():
        return _LITELLM_OPENROUTER_API_KEY or ""
    owner, market = split_owner(str(model_id).strip())
    # flops 资源节点始终走服务器资源 key（不属于 BYOK 范畴）
    if _is_flops_resource_model(market):
        return _flops_resource_llm_api_key()
    if codex_catalog.is_codex_market_id(market):
        if not owner or owner == OFFICIAL_OWNER or not codex_catalog.model_metadata(model_id):
            return ""
        from agent.llm_system.codex_tokens import CodexError
        try:
            return str(codex_catalog.credential(owner)["access_token"])
        except CodexError as exc:
            if exc.code == "operation_in_progress":
                raise RuntimeError("Codex 授权正在刷新，请稍后重试。") from None
            return ""
    if siwc_tokens.is_siwc_market_id(market):
        # SIWC：凭据不是 API key 而是 OAuth access_token（owner 即令牌主人）。
        # 它作为 Bearer 透传给本机 siwc 代理，再由代理原样转给 OpenAI。
        return siwc_access_token_for_owner(owner)
    if owner and owner != OFFICIAL_OWNER:
        # BYOK：用户自配 key（按路由首段取）
        return user_provider_keys.get_user_provider_key(owner, _route_segment(market)) or ""
    # flops_official 或旧 bare id → 后台配置 key
    server_key = _server_config_key_for_market(market)
    if server_key:
        return server_key
    # 后台无此供应商 key：仅当是 bare id（owner is None）且调用方给了 BYOK 兜底身份时，
    # 用该用户自配 key（纯 BYOK 供应商的 admin 测试路径）。显式 flops_official 不在此兜底。
    if owner is None and (byok_fallback_user_id or "").strip():
        # 同族回落：智谱后付费口(zhipu)未配 key 时复用同账号的 zhipu-coding key（反之亦然）
        byok = _get_byok_key_with_family_fallback(byok_fallback_user_id.strip(), _route_segment(market))
        if byok:
            return byok
    return server_key


#: SIWC 令牌取不到时的门槛文案：与 BYOK 的「去设置填 API Key」区分开——这边要重新走 OAuth。
SIWC_AUTH_EXPIRED_MESSAGE = "ChatGPT 订阅授权已失效，请到「设置 → 模型」重新登录 ChatGPT。"


def siwc_access_token_for_owner(owner: str | None) -> str:
    """SIWC 模型的凭据：令牌主人（owner = user_id）当前可用的 access_token，必要时自动刷新。

    取不到（从未连接 / refresh_token 作废 / 上游不可达）一律返回空串——与 BYOK 未配 key 同
    形态，由调用方（门槛）翻成 :data:`SIWC_AUTH_EXPIRED_MESSAGE`。注意刷新是同步网络调用，
    异步路径上调用方应自行丢线程池（见 flops_runner 的门槛）。
    """
    uid = (owner or "").strip()
    if not uid or uid == OFFICIAL_OWNER:
        # SIWC 额度属于用户本人，不存在官方 owner 形态。
        return ""
    try:
        return siwc_tokens.get_valid_access_token(uid)
    except siwc_tokens.SiwcError as exc:
        # 这里不能抛：get_litellm_api_key 的全部调用方都按「空串 = 没凭据」处理。
        _logger.warning("[siwc] 取 access_token 失败（user=%s）：%s", uid, exc)
        return ""


def missing_api_key_message(model_id: str) -> str:
    """门槛文案：当前模型拿不到凭据时该跟用户说什么（BYOK / 官方订阅 vs SIWC 授权失效）。"""
    if codex_catalog.is_codex_market_id(market_id_of(str(model_id or "").strip())):
        return "Codex 订阅授权不可用，请到设置重新连接 Codex。"
    if siwc_tokens.is_siwc_market_id(market_id_of(str(model_id or "").strip())):
        return SIWC_AUTH_EXPIRED_MESSAGE
    return (
        "当前模型所需 API Key 未配置。若是你自己的供应商，请到「设置 → 模型」填入该供应商的 "
        "API Key；若是股东订阅，请联系管理员。"
    )


def get_provider_from_model(model_id: str) -> str:
    """openrouter / minimax / qwen(dashscope) / boundlessai / flops / other（先剥 owner 再看 market）。"""
    if not model_id or not str(model_id).strip():
        return "openrouter"
    _, mid = split_owner(str(model_id).strip())
    if mid.startswith("openrouter/"):
        return "openrouter"
    if mid.startswith("openai/"):
        return "openai"
    if mid.startswith("gemini/"):
        return "gemini"
    if mid.startswith("anthropic/"):
        return "anthropic"
    if mid.startswith("xingchiapi/"):
        return "xingchiapi"
    if mid.startswith("minimax/"):
        return "minimax"
    if mid.startswith("dashscope/"):
        return "qwen"
    if mid.startswith("boundlessai/"):
        return "boundlessai"
    if mid.startswith("deepseek/"):
        return "deepseek"
    if mid.startswith("bailianplan/"):
        return "bailianplan"
    if mid.startswith("kimicode/"):
        return "kimicode"
    if mid.startswith("zhipu-coding/"):
        return "zhipu-coding"
    if mid.startswith("zhipu/"):
        return "zhipu"
    if mid.startswith("compshare-coding/"):
        return "compshare-coding"
    if mid.startswith("suanli-guochan/"):
        return "suanli-guochan"
    if mid.startswith("suanli/"):
        return "suanli"
    if mid.startswith("compshare/"):
        return "compshare"
    if codex_catalog.is_codex_market_id(mid):
        return "codex"
    if siwc_tokens.is_siwc_market_id(mid):
        return "siwc"
    if _is_flops_resource_model(mid):
        return "flops"
    return "other"


def get_litellm_model_and_kwargs(model_id: str, *, byok_fallback_user_id: str = "") -> Tuple[str, Dict[str, Any]]:
    """(model_string, kwargs) 供 litellm.completion。先剥 owner 取 market 做 provider 改写，
    api_key 由 owner 决定（官方/旧 → 后台 key；用户 → BYOK）。部分供应商需 api_base。
    ``byok_fallback_user_id`` 透传给 :func:`get_litellm_api_key`（bare id 无后台 key 时的 BYOK 兜底身份，
    仅 admin 能力测试传）。"""
    if not model_id or not str(model_id).strip():
        return (model_id or "", {"api_key": _LITELLM_OPENROUTER_API_KEY or ""})
    _, mid = split_owner(str(model_id).strip())
    api_key = get_litellm_api_key(str(model_id).strip(), byok_fallback_user_id=byok_fallback_user_id)
    if mid.startswith("boundlessai/"):
        litellm_model = "openai/" + mid[len("boundlessai/") :]
        return (litellm_model, {"api_key": api_key, "api_base": BOUNDLESSAI_API_BASE})
    if mid.startswith("bailianplan/"):
        litellm_model = "openai/" + mid[len("bailianplan/") :]
        return (litellm_model, {"api_key": api_key, "api_base": BAILIANPLAN_API_BASE})
    if mid.startswith("kimicode/"):
        litellm_model = "openai/" + mid[len("kimicode/") :]
        return (litellm_model, {
            "api_key": api_key,
            "api_base": KIMICODE_API_BASE,
            "extra_headers": {"User-Agent": "claude-code/2.1.175"},
        })
    if mid.startswith("zhipu-coding/") and zhipu_responses.responses_api_enabled():
        return ("openai/" + mid[len("zhipu-coding/"):], {
            "api_key": api_key,
            "api_base": zhipu_responses.ZHIPU_RESPONSES_API_BASE,
            responses_backend.FLOPS_BACKEND_KWARG: zhipu_responses.ZHIPU_BACKEND,
        })
    if mid.startswith("zhipu-coding/"):
        # 套餐 coding 口 + 伪装 Claude Code CLI（同 kimicode）：白名单工具才放行 Coding Plan 额度
        litellm_model = "openai/" + mid[len("zhipu-coding/") :]
        return (litellm_model, {
            "api_key": api_key,
            "api_base": ZHIPU_CODING_API_BASE,
            "extra_headers": {"User-Agent": "claude-code/2.1.175"},
        })
    if mid.startswith("zhipu/"):
        litellm_model = "openai/" + mid[len("zhipu/") :]
        return (litellm_model, {"api_key": api_key, "api_base": ZHIPU_API_BASE})
    if mid.startswith("compshare-coding/"):
        # 官方原生 OpenAI 兼容口，无需 UA 伪装（与 kimicode/zhipu-coding 不同——那两家靠 UA
        # 白名单识别套餐调用，compshare 靠域名/路径区分，见 COMPSHARE_CODING_API_BASE 注释）。
        litellm_model = "openai/" + mid[len("compshare-coding/") :]
        return (litellm_model, {"api_key": api_key, "api_base": COMPSHARE_CODING_API_BASE})
    # 同 base、不同分组 key；仅剥外层 provider，保留上游斜杠及大小写。
    if mid.startswith("suanli-guochan/"):
        return ("openai/" + mid[len("suanli-guochan/"):],
                {"api_key": api_key, "api_base": SUANLI_GUOCHAN_API_BASE})
    if mid.startswith("suanli/"):
        # 仅剥最外层 market 前缀，保留 deepseek/deepseek-v4-flash 等完整上游 ID。
        litellm_model = "openai/" + mid[len("suanli/") :]
        return (litellm_model, {"api_key": api_key, "api_base": SUANLI_API_BASE})
    if mid.startswith("compshare/"):
        litellm_model = "openai/" + mid[len("compshare/") :]
        return (litellm_model, {"api_key": api_key, "api_base": COMPSHARE_API_BASE})
    if codex_catalog.is_codex_market_id(mid):
        return ("openai/" + mid[len(codex_catalog.MARKET_PREFIX):], {
            "api_key": api_key, responses_backend.FLOPS_BACKEND_KWARG: codex_stream.CODEX_BACKEND_CONFIG.name,
        })
    if siwc_tokens.is_siwc_market_id(mid):
        # ChatGPT 订阅（SIWC）：令牌只开放 OpenAI 的 Responses API，这条请求根本不走 litellm——
        # 产品层 LLM seam（server._FlopsLLMStreamClient）按 flops_backend sentinel 分流到
        # agent.llm_system.siwc_stream.open_siwc_stream，在进程内翻成 Responses 再出网。
        # 故这里不给 api_base（历史上曾指向本机 8791 转换代理，已退役为离线调试工具）；
        # api_key 即 access_token（原样当 Bearer 用）。model 保持 openai/<slug> 不变——
        # 请求日志 / 诊断字段的形状不动，裸 slug 由 siwc_stream 自己剥。
        litellm_model = "openai/" + mid[len(siwc_tokens.SIWC_MARKET_PREFIX) :]
        return (litellm_model, {
            "api_key": api_key,
            siwc_stream.FLOPS_BACKEND_KWARG: siwc_stream.SIWC_BACKEND,
            "siwc_output_limit": siwc_tokens.model_metadata(model_id).get("max_output_tokens"),
        })
    if _is_flops_resource_model(mid):
        rest = _flops_resource_ollama_name(mid)
        return (
            f"openai/{rest}",
            {"api_key": _flops_resource_llm_api_key(), "api_base": _flops_resource_llm_api_base()},
        )
    if deepseek_responses.is_deepseek_market_id(mid) and deepseek_responses.responses_api_enabled():
        return (
            "openai/" + mid[len(deepseek_responses.DEEPSEEK_MARKET_PREFIX):],
            {
                "api_key": api_key,
                "api_base": deepseek_responses.DEEPSEEK_API_BASE,
                responses_backend.FLOPS_BACKEND_KWARG: deepseek_responses.DEEPSEEK_BACKEND,
            },
        )
    if mid in (
        "deepseek/deepseek-flash",
        # 退役但兼容：保留旧会话 / 旧 allowlist 的视觉请求可用。
        "deepseek/deepseek-v4-flash-vision-exp",
    ):
        # litellm 原生 deepseek provider 写死剥离 content list（DeepSeek transformation:
        # "DeepSeek does not support content in list format"），任何图片都会在 _transform_messages
        # 被转字符串丢弃 → 模型永远答「没看到图」。V4.1-Flash（及兼容旧 id）是视觉模型，
        # 必须走 openai/ provider + 显式 api_base 才能保留 image_url content（与
        # boundless/kimi/zhipu 同款接法）。
        return (
            "openai/" + mid[len("deepseek/") :],
            {"api_key": api_key, "api_base": "https://api.deepseek.com"},
        )
    if openai_responses.is_openai_market_id(mid):
        return (mid, {
            "api_key": api_key,
            "api_base": openai_responses.OPENAI_API_BASE,
            responses_backend.FLOPS_BACKEND_KWARG: openai_responses.OPENAI_BACKEND,
        })
    if gemini_native.is_gemini_market_id(mid):
        return (mid, {
            "api_key": api_key,
            "api_base": gemini_native.GEMINI_API_BASE,
            responses_backend.FLOPS_BACKEND_KWARG: gemini_native.GEMINI_BACKEND,
        })
    if anthropic_messages.is_anthropic_market_id(mid):
        return (mid, {
            "api_key": api_key,
            "api_base": anthropic_messages.ANTHROPIC_API_BASE,
            responses_backend.FLOPS_BACKEND_KWARG: anthropic_messages.ANTHROPIC_BACKEND,
        })
    if xingchiapi_responses.is_xingchiapi_market_id(mid):
        return (mid, {
            "api_key": api_key,
            "api_base": xingchiapi_responses.XINGCHIAPI_API_BASE,
            responses_backend.FLOPS_BACKEND_KWARG: xingchiapi_responses.XINGCHIAPI_BACKEND,
        })
    return (mid, {"api_key": api_key})


def uses_custom_backend_for_auxiliary(model_id: str) -> bool:
    """该逻辑模型是否必须经 :func:`auxiliary_completion` 走自定义原生后端（而非裸调 litellm）。"""
    return (
        openai_responses.is_openai_market_id(model_id)
        or gemini_native.is_gemini_market_id(model_id)
        or anthropic_messages.is_anthropic_market_id(model_id)
        or xingchiapi_responses.is_xingchiapi_market_id(model_id)
    )


def get_auxiliary_model_id(main_model_id: str, purpose: AuxiliaryPurpose) -> str:
    """
    根据用户主模型供应商，返回该场景应使用的逻辑模型 id（非 Boundless 下的 openai/ 改写形式）。
    flops 供应商：读页 / 标题 / 安全审核等均与主模型相同。
    """
    # vision：与主模型供应商无关，恒定走 DashScope 视觉模型（read_image 工具用）。
    # 放在 flops 分支之前——即便主模型是 flops 资源节点，也要用真正的视觉模型代看。
    if purpose == "vision":
        return QWEN_VISION_MODEL
    mid = str(main_model_id or "").strip()
    if mid and get_provider_from_model(mid) == "flops":
        return mid
    provider = get_provider_from_model(main_model_id)
    if purpose == "web_read":
        if not mid:
            return ""
        # 兼容旧显式覆盖，但不同渠道的同名模型不等价，也不能切换凭据 owner。
        override_owner, override_market = split_owner(_WEB_READ_MODEL_OVERRIDE)
        main_owner, main_market = split_owner(mid)
        if (override_market and _route_segment(override_market) == _route_segment(main_market)
                and (override_owner is None or override_owner == main_owner)):
            return override_market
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
        if provider == "zhipu":
            return ZHIPU_AUXILIARY_MODEL
        if provider == "zhipu-coding":
            return ZHIPU_CODING_AUXILIARY_MODEL
        if provider == "compshare-coding":
            return COMPSHARE_CODING_AUXILIARY_MODEL
        if provider == "compshare":
            return COMPSHARE_AUXILIARY_MODEL
        if provider == "openai":
            return OPENAI_AUXILIARY_MODEL
        if provider == "gemini":
            return GEMINI_AUXILIARY_MODEL
        if provider == "anthropic":
            return ANTHROPIC_AUXILIARY_MODEL
        if provider == "xingchiapi":
            return mid
        return mid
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
        if provider == "zhipu":
            return ZHIPU_AUXILIARY_MODEL
        if provider == "zhipu-coding":
            return ZHIPU_CODING_AUXILIARY_MODEL
        if provider == "compshare-coding":
            return COMPSHARE_CODING_AUXILIARY_MODEL
        if provider == "compshare":
            return COMPSHARE_AUXILIARY_MODEL
        if provider == "openai":
            return OPENAI_AUXILIARY_MODEL
        if provider == "gemini":
            return GEMINI_AUXILIARY_MODEL
        if provider == "anthropic":
            return ANTHROPIC_AUXILIARY_MODEL
        if provider == "xingchiapi":
            return mid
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
    if provider == "zhipu":
        return ZHIPU_AUXILIARY_MODEL
    if provider == "zhipu-coding":
        return ZHIPU_CODING_AUXILIARY_MODEL
    if provider == "compshare-coding":
        return COMPSHARE_CODING_AUXILIARY_MODEL
    if provider == "compshare":
        return COMPSHARE_AUXILIARY_MODEL
    if provider == "openai":
        return OPENAI_AUXILIARY_MODEL
    if provider == "gemini":
        return GEMINI_AUXILIARY_MODEL
    if provider == "anthropic":
        return ANTHROPIC_AUXILIARY_MODEL
    if provider == "xingchiapi":
        return mid
    if provider == "openrouter":
        return _TITLE_AGENT_MODEL if purpose == "title" else _SENSITIVE_REVIEW_MODEL
    return _TITLE_AGENT_MODEL if purpose == "title" else _SENSITIVE_REVIEW_MODEL


def auxiliary_task_model_id(main_model_id: str, purpose: AuxiliaryPurpose) -> str:
    """仅选模型并继承 owner；不取凭据、不刷新 OAuth，供不一定需要 LLM 的工具使用。"""
    aux = get_auxiliary_model_id(main_model_id, purpose)
    if purpose == "web_read" and not aux:
        return ""
    return with_same_owner(main_model_id, market_id_of(aux))


def _run_coro_sync(coro_factory: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    """在同步入口安全执行协程：无运行中事件循环时直接 asyncio.run，
    若调用方身处运行中的事件循环（如直接同步调辅助工具），则在独立 worker 线程中执行并保留 contextvars，
    不抛 RuntimeError 也不产生未 await 协程泄漏。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, lambda: asyncio.run(coro_factory())).result()


def auxiliary_completion(logical_model_id: str | None, **kwargs: Any) -> Any:
    """worker 线程中的一次辅助补全，共用主对话渠道解析与 Responses 后端。

    产品注入逻辑 ID 后，凭据/端点/后端只由该 ID 决定；不接受调用参数的跨渠道兜底。
    流式结果保留 LiteLLM chunk 形状，便于工具沿用正文/usage 处理。
    """
    import litellm
    from agent.llm_system.proxy_config import llm_proxy_env_for_model

    if logical_model_id is None:
        return litellm.completion(**kwargs)  # pyright: ignore[reportUnknownMemberType]
    if not logical_model_id.strip():
        raise ValueError("未配置当前会话模型，无法执行辅助任务")
    model, route = get_litellm_model_and_kwargs(logical_model_id)
    # 此解析器已处理 OAuth token 与资源节点自己的鉴权约定，不检查用户是否有 BYOK key。
    if not str(route.get("api_key") or "").strip():
        raise ValueError(missing_api_key_message(logical_model_id))
    request = dict(kwargs)
    for field in ("model", "api_key", "api_base", "extra_headers", responses_backend.FLOPS_BACKEND_KWARG):
        request.pop(field, None)
    request.update(route)
    request["model"] = model
    if openai_responses.is_openai_market_id(logical_model_id) and "reasoning_effort" not in request:
        # 辅助任务（读页 / 起名 / 摘要 / 召回 / 安全审核 / 记忆整理等）默认用该模型支持的最低推理档：
        # 支持关闭推理（gpt-6-luna / gpt-6.1-terra）则置 none（省 token 且允许 temperature=0），
        # 不支持 none（如主模型 gpt-6.2-sol / gpt-6.3-astra 直接跑 dream）则降到 low，避免 400。
        from agent.llm_system.thinking_config import supported_strengths_for_model
        strengths = supported_strengths_for_model(logical_model_id)
        request["reasoning_effort"] = "none" if "disabled" in strengths else "low"
    elif (
        gemini_native.is_gemini_market_id(logical_model_id)
        and "reasoning_effort" not in request
        and "thinkingConfig" not in request
        and "thinkingConfig" not in (request.get("extra_body") or {})
    ):
        from agent.llm_system.thinking_config import supported_strengths_for_model
        strengths = supported_strengths_for_model(logical_model_id)
        request["reasoning_effort"] = (
            "minimal" if "minimal" in strengths
            else "none" if "disabled" in strengths
            else "low"
        )
    elif (
        anthropic_messages.is_anthropic_market_id(logical_model_id)
        and "thinking" not in request
        and "reasoning_effort" not in request
        and "output_config" not in request
    ):
        from agent.llm_system.thinking_config import supported_strengths_for_model
        strengths = supported_strengths_for_model(logical_model_id)
        if "disabled" in strengths:
            request["thinking"] = {"type": "disabled"}
        else:
            request["thinking"] = {"type": "adaptive", "display": "summarized"}
            request["output_config"] = {"effort": "low"}
    backend = responses_backend.backend_for_completion_kwargs(request)
    request.pop(responses_backend.FLOPS_BACKEND_KWARG, None)
    if backend is None:
        if request.get("stream"):
            def chat_chunks() -> Iterator[Any]:
                with llm_proxy_env_for_model(logical_model_id):
                    yield from litellm.completion(**request)  # pyright: ignore[reportUnknownMemberType]
            return chat_chunks()
        with llm_proxy_env_for_model(logical_model_id):
            return litellm.completion(**request)  # pyright: ignore[reportUnknownMemberType]
    timeout_raw = request.pop("timeout", None)
    request_timeout_raw = request.pop("request_timeout", None)
    timeout_val = timeout_raw if timeout_raw is not None else request_timeout_raw
    effective_backend = backend
    if isinstance(timeout_val, (int, float)) and not isinstance(timeout_val, bool) and timeout_val > 0:
        effective_backend = replace(backend, read_timeout=float(timeout_val))
    body, token = responses_backend.chat_body_from_completion_kwargs(request, effective_backend)
    if not request.get("stream"):
        with llm_proxy_env_for_model(logical_model_id):
            result = _run_coro_sync(
                lambda: responses_backend.collect_chat_completion(body, token, effective_backend)
            )
        return litellm.ModelResponse(**result)

    def chunks() -> Iterator[Any]:
        # 工具已有同步 worker；逐块拉取异步后端，不另起 agent 或聚合整篇后才显示。
        loop = asyncio.new_event_loop()
        source = responses_backend.iter_chat_chunks(body, token, effective_backend)
        try:
            with llm_proxy_env_for_model(logical_model_id):
                while True:
                    try:
                        chunk = loop.run_until_complete(anext(source))
                    except StopAsyncIteration:
                        break
                    yield litellm.ModelResponse(**chunk, stream=True)
        finally:
            loop.run_until_complete(source.aclose())
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
    return chunks()


def auxiliary_task_litellm_bundle(
    main_model_id: str, purpose: AuxiliaryPurpose
) -> AuxiliaryTaskLitellmBundle:
    """读页 / 标题 / 安全审核等：一次拿到 litellm 参数 + 逻辑模型名。
    辅助模型继承主模型的 owner（用同一把 key：BYOK 用户用自己的、官方套餐用后台的）。"""
    logical = auxiliary_task_model_id(main_model_id, purpose)
    if purpose == "web_read" and not logical:
        raise ValueError("未配置当前会话模型，无法执行辅助任务")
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


# 各 BYOK 供应商的探活模型（便宜/小）：用用户提供的 key 跑一次最小 completion 验证连通性
_PROVIDER_TEST_MODEL = {
    "openrouter": "openrouter/qwen/qwen-plus",
    "openai": "openai/gpt-6-luna",
    "gemini": "gemini/gemini-3.5-flash-lite",
    "anthropic": "anthropic/claude-haiku-5-5",
    "minimax": "minimax/MiniMax-M2.1-highspeed",
    "dashscope": "dashscope/qwen-turbo",
    "deepseek": "deepseek/deepseek-flash",
    "bailianplan": "bailianplan/qwen3.6-flash",
    "kimicode": "kimicode/kimi-for-coding",
    "zhipu": "zhipu/glm-5.3-flash",
    "zhipu-coding": "zhipu-coding/glm-5.3-flash",
    "compshare-coding": "compshare-coding/Qwen3.8-27B",
    "compshare": "compshare/glm-5.3-flash",
    "suanli-guochan": "suanli-guochan/deepseek/deepseek-v4-flash-0731-free",
    "suanli": "suanli/z-ai/glm-5.3-flash",  # default 广场价 0.8/2.8 元/M，低成本探活
    "xingchiapi": xingchiapi_responses.XINGCHIAPI_DEFAULT_MARKET_ID,
}


def test_provider_api_key(provider: str, api_key: str, timeout: int = 20) -> tuple[bool, str]:
    """用「用户提供的 key」对该供应商做一次最小 completion 探活（不落库）。返回 (ok, message)。
    同步阻塞——调用方须在线程池里跑（勿直接 await 进事件循环）。"""
    p = (provider or "").strip()
    key = (api_key or "").strip()
    if p not in _PROVIDER_TEST_MODEL:
        return (False, f"不支持的供应商: {p}")
    if not key:
        return (False, "API Key 为空")
    if p == "xingchiapi":
        return xingchiapi_responses.probe_api_key(key, timeout=float(timeout))
    market = _PROVIDER_TEST_MODEL[p]
    litellm_model, kwargs = get_litellm_model_and_kwargs(market)  # bare → 含 api_base / 模型改写
    kwargs = dict(kwargs)
    kwargs["api_key"] = key  # 用用户提供的 key 覆盖后台 key
    if p in ("openai", "gemini", "anthropic"):
        backend = responses_backend.backend_for_completion_kwargs(kwargs)
        if backend is None:
            return (False, f"{p} 原生后端未注册")
        try:
            probe_request: Dict[str, Any] = {
                "model": litellm_model,
                "messages": [{"role": "user", "content": "hi"}],
                "max_output_tokens": 32 if p == "anthropic" else 16,
                **kwargs,
            }
            if p == "openai":
                probe_request["reasoning_effort"] = "none"
            elif p == "gemini":
                # gemini-3.5-flash-lite 使用 thinkingLevel=minimal（已弃用 thinkingBudget: 0）
                probe_request["reasoning_effort"] = "minimal"
            else:
                # claude-haiku-5-5 官方支持 thinking.type=disabled，避免探活被思考消耗完 max_tokens
                probe_request["thinking"] = {"type": "disabled"}
            body, token = responses_backend.chat_body_from_completion_kwargs(probe_request, backend)
            probe_cfg = replace(backend, read_timeout=float(timeout))
            asyncio.run(responses_backend.collect_chat_completion(body, token, probe_cfg))
            return (True, "连接成功")
        except Exception as e:
            return (False, str(e)[:300])
    kwargs.pop(responses_backend.FLOPS_BACKEND_KWARG, None)  # 其余供应商探活仍直接走 litellm
    try:
        import litellm  # 延迟导入，避免模块级依赖
        from agent.llm_system.proxy_config import llm_proxy_env_for_model

        with llm_proxy_env_for_model(market):
            litellm.completion(  # pyright: ignore[reportUnknownMemberType]
                model=litellm_model,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=8,
                timeout=timeout,
                **kwargs,
            )
        return (True, "连接成功")
    except Exception as e:
        return (False, str(e)[:300])


__all__ = [
    "ANTHROPIC_AUXILIARY_MODEL",
    "AuxiliaryPurpose",
    "AuxiliaryTaskLitellmBundle",
    "BAILIANPLAN_API_BASE",
    "BAILIANPLAN_AUXILIARY_MODEL",
    "BOUNDLESSAI_API_BASE",
    "BOUNDLESSAI_AUXILIARY_MODEL",
    "SUANLI_API_BASE",
    "SUANLI_GUOCHAN_API_BASE",
    "COMPSHARE_API_BASE",
    "COMPSHARE_AUXILIARY_MODEL",
    "COMPSHARE_CODING_API_BASE",
    "COMPSHARE_CODING_AUXILIARY_MODEL",
    "DEEPSEEK_AUXILIARY_MODEL",
    "GEMINI_AUXILIARY_MODEL",
    "MINIMAX_AUXILIARY_MODEL",
    "OPENAI_AUXILIARY_MODEL",
    "QWEN_AUXILIARY_MODEL",
    "QWEN_VISION_MODEL",
    "ZHIPU_API_BASE",
    "ZHIPU_AUXILIARY_MODEL",
    "ZHIPU_CODING_API_BASE",
    "ZHIPU_CODING_AUXILIARY_MODEL",
    "auxiliary_task_litellm_bundle",
    "auxiliary_task_model_id",
    "auxiliary_completion",
    "get_auxiliary_model_id",
    "get_litellm_api_key",
    "get_litellm_model_and_kwargs",
    "get_provider_from_model",
    "test_provider_api_key",
    "uses_custom_backend_for_auxiliary",
]


# gpt-5*/o 系 + kimi k3 系（coding API 同样 "only 1 is allowed"）温度锁死。
# 正则按 litellm_model 剥 owner/provider 后的**裸模型名**匹配（如 "kimicode/k3" → "k3"，
# "compshare/kimi-k2.7-code" → "kimi-k2.7-code"）——kimicode 与 compshare 两个供应商托管
# 同一家族模型时命名不同，必须都覆盖，否则同一颗地雷在新供应商前缀下会再炸一次。
# 实测（2026-09-23，真实 key，compshare/ModelVerse 网关）：
#   - kimi-k3：显式 temperature=0 单独不报错，但只要请求里带 thinking.type=disabled
#     （不论温度是否显式给了 1）就 400 "invalid temperature: only 1 is allowed"——
#     上游给「关思考」隐式套了非 1 的温度默认值，与 k3 强制 temperature=1 冲突。
#   - kimi-k2.7-code / kimi-k2.7-code-highspeed：比 k3 更严格——**任何**显式非 1 温度
#     （哪怕只是显式传 0，且与 thinking/tools 无关）单独就 400；不传 temperature 字段
#     （让上游用自己的默认值）才正常。
#   - kimi-k2.6：以上两种探测都不受影响，未归入本锁（保留可控温度 + 可控 thinking）。
# 共绩网关同款限制（官网测评实锤），待实测复核：temperature_kwargs 取 ID 末段，
# openai/moonshotai/kimi-k3（或 suanli/kimi/kimi-k3）自然命中 kimi-k3；
# deepseek/deepseek-v4-flash 末段不命中锁温度规则。
_TEMPERATURE_LOCKED = re.compile(
    r"^(gpt-[56]|o\d($|[-.])|k3($|[-.])|kimi-k3($|[-.])|kimi-k2\.7-code(-highspeed)?($|[-.])|claude-(opus|sonnet|haiku|fable)-5($|[-.])|claude-(opus|sonnet)-4[-.](7|8)($|[-.]))"
)
# GLM 系：智谱 BigModel 的 temperature 取值区间是**开区间** (0, 1)，0 不可取
# （官方 OpenAI 兼容文档："do_sample = False（temperature = 0）在 OpenAI 调用中不适用"）。
# 辅助任务大多裸传 0 求确定性，落到 zhipu/glm-* 上会踩边界，统一抬到 _MIN_POSITIVE_TEMPERATURE。
# 注意此处只拿得到改写后的 litellm model（``openai/glm-5.3-flash``），前缀已被剥掉，
# 所以按模型名匹配；顺带命中 openrouter/boundless 上的 GLM——它们接受 0，抬到 0.01 行为等价。
_TEMPERATURE_ZERO_REJECTED = re.compile(r"^glm[-.]")
_MIN_POSITIVE_TEMPERATURE = 0.01


def temperature_kwargs(litellm_model: str, temperature: float) -> Dict[str, Any]:
    """辅助调用的温度参数统一出口。

    OpenAI reasoning 系（gpt-5* / o1 / o3 / o4…）温度锁 1，显式传 temperature 会
    400（"only 1 is allowed"）——这类模型返回空 dict，其余返回 {"temperature": t}。
    GLM 系不接受 temperature=0（区间开），抬到 0.01。
    主对话路径从不传温度所以无此雷；所有裸传 temperature 的辅助 completion 一律
    经此出口（2026-07-23 生产 400 后全量清扫）。"""
    name = str(litellm_model or "").split("/")[-1].lower()
    if _TEMPERATURE_LOCKED.match(name):
        return {}
    t = temperature
    try:
        if float(t) <= 0 and _TEMPERATURE_ZERO_REJECTED.match(name):
            t = _MIN_POSITIVE_TEMPERATURE
    except (TypeError, ValueError):
        pass  # 非数值：保持原样透传，交由 litellm / 上游报错，行为与改动前一致
    return {"temperature": t}
