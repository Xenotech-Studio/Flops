"""
Model catalog, pricing reference, and user model preference helpers.

Extracted from server.py to break the 15k-line monolith.  All functions
that reference Redis use ``redis_clients.redis_client_user`` (set at startup).
"""
import json
from pathlib import Path
from typing import Iterable, Optional, Dict, List, Set, Tuple, Any, Union, cast

from fastapi import HTTPException


try:
    from subsystems.resource_node_system.manager import resource_node_hub as _resource_node_hub
except Exception:
    _resource_node_hub = None  # type: ignore


from infra import redis_clients
from agent.llm_system.model_identity import (
    OFFICIAL_OWNER,
    make_model_id,
    market_id_of,
    split_owner,
)
from agent.llm_system import official_subscription, siwc_tokens, codex_catalog, user_provider_keys, xingchiapi_responses
from agent.llm_system import realtime_config, x_research
from agent.llm_system.vision_caps import DECLARED_VISION_MARKET_IDS, normalize_vision_caps_stored
from agent.llm_system.context_window import (
    ContextWindowInfo,
    default_context_window_info,
    model_context_window_info,
    model_context_window_info as _default_model_context_window_info,
    window_info,
)

try:
    from agent.llm_system.thinking_config import (
        supported_strengths_for_model as _supported_thinking_strengths,
    )
except Exception:
    _supported_thinking_strengths = lambda m: []  # type: ignore


AVAILABLE_LITELLM_MODEL_MAP: Dict[str, str] = {
    # --- OpenRouter 文本（需 LITELLM_OPENROUTER_API_KEY；id 以 OpenRouter 模型清单为准）---
    "Qwen Plus": "openrouter/qwen/qwen-plus",
    "Qwen3 Max": "openrouter/qwen/qwen3-max",
    "Qwen Max Thinking": "openrouter/qwen/qwen3-max-thinking",
    "Qwen3 Coder Flash": "openrouter/qwen/qwen3-coder-flash",
    "Claude Opus 4.8": "openrouter/anthropic/claude-opus-4.8",
    "Claude Opus 4.7": "openrouter/anthropic/claude-opus-4.7",
    "Claude Opus 4.6": "openrouter/anthropic/claude-opus-4.6",
    "Claude Opus 4.6 Fast": "openrouter/anthropic/claude-opus-4.6-fast",
    "Claude Sonnet 4.6": "openrouter/anthropic/claude-sonnet-4.6",
    "Claude Haiku 4.5": "openrouter/anthropic/claude-haiku-4.5",
    "Claude Opus 4.5": "openrouter/anthropic/claude-opus-4.5",
    "GPT-5.3 Chat": "openrouter/openai/gpt-5.3-chat",
    "GPT-5.3 Codex": "openrouter/openai/gpt-5.3-codex",
    "GPT-5.4": "openrouter/openai/gpt-5.4",
    "GPT-5.4 Mini": "openrouter/openai/gpt-5.4-mini",
    "GPT-4o Mini": "openrouter/openai/gpt-4o-mini",
    "Kimi K2.6": "openrouter/moonshotai/kimi-k2.6",
    "GLM 5.1": "openrouter/z-ai/glm-5.1",
    "GLM 4.7": "openrouter/z-ai/glm-4.7",
    "DeepSeek V3.2": "openrouter/deepseek/deepseek-v3.2",
    "DeepSeek R1 0528": "openrouter/deepseek/deepseek-r1-0528",
    "Gemini 2.5 Flash": "openrouter/google/gemini-2.5-flash",
    "Gemini 2.5 Pro": "openrouter/google/gemini-2.5-pro",
    "Gemini 3.1 Pro Preview": "openrouter/google/gemini-3.1-pro-preview",
    "Grok 4.1 Fast": "openrouter/x-ai/grok-4.1-fast",
    "Mistral Large 3": "openrouter/mistralai/mistral-large-2512",
    "Mistral Small 3.2": "openrouter/mistralai/mistral-small-3.2-24b-instruct",
    # --- OpenAI 官方 API（纯 BYOK：用户自配 platform.openai.com API Key，后台默认不设共享 key）---
    # 官方文档（developers.openai.com，2026-12 核对）：现行 4 款通用对话模型均支持文本/图片输入、
    # 工具调用与 Responses API；不收入已废弃或已停服的旧代模型（如 GPT-5.4 / GPT-4.1 / GPT-4o / o3-mini / o4-mini）。
    "OpenAI · GPT-6.3 Astra": "openai/gpt-6.3-astra",
    "OpenAI · GPT-6.2 Sol": "openai/gpt-6.2-sol",
    "OpenAI · GPT-6.1 Terra": "openai/gpt-6.1-terra",
    "OpenAI · GPT-6 Luna": "openai/gpt-6-luna",
    # --- 星驰 API（第三方中转，非 OpenAI 官方；纯 BYOK：用户自配 api.xingchiapi.com API Key，无后台共享 key）---
    # 未鉴权 GET /v1/models 返回 401 API_KEY_REQUIRED，无法获取公开目录；静态仅保底用户明确指定的 gpt-6.1-sol。
    # 用户配置个人 key 后自动尝试按 /v1/models 发现该 key 可见目录；价格、视觉与上下文未知均如实处理，不预填。
    "星驰 API · GPT-6.1 Sol": "xingchiapi/gpt-6.1-sol",
    # --- Google Gemini 官方 API（纯 BYOK：用户自配 Google AI Studio Gemini Developer API Key，后台默认不设共享 key）---
    # 官方文档（ai.google.dev/gemini-api/docs/models，2026-12 核对）：均支持文本/图片多模态输入、
    # 原生 function calling 与 thinkingConfig.thinkingLevel；独立于 OpenRouter 及 Vertex AI。
    # 不收入自 2026-12-01 起已下架并自动改路由至 gemini-3.8-flash 的 gemini-2.5-pro。
    "Gemini · Gemini 4 Carbon": "gemini/gemini-4-carbon",
    "Gemini · Gemini 4 Neon": "gemini/gemini-4-neon",
    "Gemini · Gemini 4 Hydrogen": "gemini/gemini-4-hydrogen",
    "Gemini · Gemini 3.8 Flash": "gemini/gemini-3.8-flash",
    "Gemini · Gemini 3.5 Flash-Lite": "gemini/gemini-3.5-flash-lite",
    # --- Anthropic Claude 官方 API（纯 BYOK：用户自配 Anthropic Console API Key，后台默认不设共享 key）---
    # 官方文档（platform.claude.com / docs.anthropic.com，2026-12 核对）：直连原生 /v1/messages，
    # 支持多模态图片输入、原生工具调用、自适应思考与提示词缓存；独立于 OpenRouter。
    "Claude · Claude Opus 5.5": "anthropic/claude-opus-5-5",
    "Claude · Claude Sonnet 5.5": "anthropic/claude-sonnet-5-5",
    "Claude · Claude Haiku 5.5": "anthropic/claude-haiku-5-5",
    "Claude · Claude Opus 4.8": "anthropic/claude-opus-4-8",
    "Claude · Claude Sonnet 4.6": "anthropic/claude-sonnet-4-6",
    "Claude · Claude Haiku 4.5": "anthropic/claude-haiku-4-5",
    # --- MiniMax 文本模型（需配置 MINIMAX_API_KEY）---
    "MiniMax M2.5": "minimax/MiniMax-M2.5",
    "MiniMax M2.5 极速": "minimax/MiniMax-M2.5-highspeed",
    "MiniMax M2.1": "minimax/MiniMax-M2.1",
    "MiniMax M2.1 极速": "minimax/MiniMax-M2.1-highspeed",
    "MiniMax M2": "minimax/MiniMax-M2",
    # --- Qwen 直连 DashScope（需配置 DASHSCOPE_API_KEY）；模型 id 见上方「阿里云百炼模型名称」链接 ---
    "Qwen Plus 直连": "dashscope/qwen-plus",
    "Qwen 3.6 Plus 直连": "dashscope/qwen3.6-plus",
    "Qwen 3.7 Max 直连": "dashscope/qwen3.7-max",
    "Qwen Turbo 直连": "dashscope/qwen-turbo",
    "Qwen Max 直连": "dashscope/qwen-max",
    "Qwen3.5 27B 直连": "dashscope/qwen3.5-27b",
    # --- DeepSeek 官方 API（需配置 DEEPSEEK_API_KEY；模型 id 以官网 GET /v1/models 或文档为准）---
    "DeepSeek V4 Pro 直连": "deepseek/deepseek-v4-pro",
    "DeepSeek Flash (V4.1) 直连": "deepseek/deepseek-flash",
    "DeepSeek Chat 直连": "deepseek/deepseek-chat",
    "DeepSeek Reasoner 直连": "deepseek/deepseek-reasoner",
    # --- 智谱 GLM 直连 BigModel（BYOK：用户自配 open.bigmodel.cn API Key，也可配 ZHIPU_API_KEY 做后台兜底）---
    # OpenAI 兼容口 https://open.bigmodel.cn/api/paas/v4，plain Bearer 鉴权（无需 JWT 交换）；
    # 模型 id 见 https://docs.bigmodel.cn/cn/guide/develop/openai/introduction
    "GLM-5.3 直连": "zhipu/glm-5.3",
    "GLM-5.3 Flash 直连": "zhipu/glm-5.3-flash",
    "GLM-5.2 直连": "zhipu/glm-5.2",
    "GLM-4.6 直连": "zhipu/glm-4.6",
    # --- 智谱 GLM Coding Plan（订阅套餐，积分制；BYOK 用户自配 open.bigmodel.cn key，须已订阅 Coding Plan）---
    # 专属 coding 口 https://open.bigmodel.cn/api/coding/paas/v4，伪装 Claude Code CLI 调用；套餐内仅这两个模型。
    "GLM-5.3 套餐": "zhipu-coding/glm-5.3",
    "GLM-5.3 Flash 套餐": "zhipu-coding/glm-5.3-flash",
    # --- 优云智算（compshare）Coding Plan（订阅套餐，按「调用次数」计费；BYOK 用户自配
    # cp.compshare.cn 专属 key，须已订阅 Coding Plan）---
    # 官方 OpenAI 兼容口 https://cp.compshare.cn/v1；网关同时原生暴露 Anthropic /v1/messages
    # （官方 Claude Code 配置用 ANTHROPIC_BASE_URL 直连，不需 UA 伪装）。9 个模型 id 精确对应
    # GET /v1/models 实测返回（2026-09-15），与同名底模的官方直连供应商互不相通（不同 key/端点）。
    "优云 Coding · MiniMax M2.7": "compshare-coding/MiniMax-M2.7",
    "优云 Coding · DeepSeek V4 Flash 0731": "compshare-coding/deepseek-v4-flash-0731",
    "优云 Coding · Kimi K2.6": "compshare-coding/kimi-k2.6",
    "优云 Coding · GLM-5.1": "compshare-coding/glm-5.1",
    "优云 Coding · DeepSeek V4.1 Flash": "compshare-coding/deepseek-v4.1-flash",
    "优云 Coding · GLM-5.2": "compshare-coding/glm-5.2",
    "优云 Coding · DeepSeek V4 Flash Vision Exp": "compshare-coding/deepseek-v4-flash-vision-exp",
    "优云 Coding · Qwen3.8 27B": "compshare-coding/Qwen3.8-27B",
    "优云 Coding · GLM-5.3 Flash": "compshare-coding/glm-5.3-flash",
    # 免费区：2026-10-28 用户实测可达；多模态/OCR 输入能力待专项验证。
    "共绩·免费区 · DeepSeek V4 Flash 0731 Free": "suanli-guochan/deepseek/deepseek-v4-flash-0731-free",
    "共绩·免费区 · Qwen3.8 27B": "suanli-guochan/qwen/qwen3.8-27b",
    "共绩·免费区 · MiniMax M2.5 AWQ": "suanli-guochan/minimax/minimax-m2.5-awq",
    "共绩·免费区 · MinerU 2.5 Pro（OCR）": "suanli-guochan/mineru/mineru2.5-pro-2604-1.2b",
    # 共绩纯 BYOK：2026-10-28 default 分组用户精选 7 款。
    # 分组互斥；/v1/models 列出不等于可调用，已移除无渠道的 V4 Pro 和授权失败的 HY3 Preview。
    # 视觉/thinking 能力仍待专项实测。
    "共绩 API · GLM 5.2": "suanli/z-ai/glm-5.2",  # 2026-10-28 双 key 交叉实测可达
    "共绩 API · GLM 5.3": "suanli/z-ai/glm-5.3",  # 2026-10-28 双 key 交叉实测可达
    "共绩 API · GLM 5.3 Flash": "suanli/z-ai/glm-5.3-flash",  # 2026-10-28 双 key 交叉实测可达
    "共绩 API · DeepSeek V4 Flash": "suanli/deepseek/deepseek-v4-flash",  # 2026-10-28 双 key 交叉实测可达
    "共绩 API · DeepSeek V4.1 Flash 1017": "suanli/deepseek/deepseek-v4.1-flash-1017",  # 2026-10-28 双 key 交叉实测可达
    "共绩 API · Kimi K3": "suanli/moonshotai/kimi-k3",  # 2026-10-28 双 key 交叉实测可达
    "共绩 API · Qwen3.7 Max": "suanli/qwen/qwen3.7-max",  # 2026-10-28 双 key 交叉实测可达
    # --- 优云智算（compshare）ModelVerse（按 token 计费，需配置 COMPSHARE_API_KEY；与上面
    # Coding Plan 是并行产品线：不同域名/不同 key 体系）---
    # 官方 OpenAI 兼容口 https://api.modelverse.cn/v1；20 个模型 id 对齐控制台「模型广场」
    # 页面 + GET /v1/models 实测返回（2026-09-23，真实 key）。
    "优云 API · DeepSeek V4.1 Flash": "compshare/deepseek-v4.1-flash",
    "优云 API · DeepSeek V4 Flash Vision Exp": "compshare/deepseek-v4-flash-vision-exp",
    "优云 API · DeepSeek V4 Pro 0813": "compshare/deepseek-v4-pro-0813",
    "优云 API · DeepSeek V4 Flash 0731": "compshare/deepseek-v4-flash-0731",
    "优云 API · GLM-5.3 Flash": "compshare/glm-5.3-flash",
    "优云 API · GLM-5.3": "compshare/glm-5.3",
    "优云 API · GLM-5.2": "compshare/glm-5.2",
    "优云 API · Qwen3.8 Max": "compshare/qwen3.8-max",
    "优云 API · Qwen3.7 Max": "compshare/qwen3.7-max",
    "优云 API · Qwen3.7 Plus": "compshare/qwen3.7-plus",
    "优云 API · Qwen3 Max Preview": "compshare/qwen3-max-preview",
    "优云 API · Kimi K3": "compshare/kimi-k3",
    "优云 API · Kimi K2.7 Code 极速": "compshare/kimi-k2.7-code-highspeed",
    "优云 API · Kimi K2.7 Code": "compshare/kimi-k2.7-code",
    "优云 API · Kimi K2.6": "compshare/kimi-k2.6",
    "优云 API · 豆包 Seed Evolving": "compshare/doubao-seed-evolving",
    "优云 API · 豆包 Seed 2.1 Turbo": "compshare/doubao-seed-2-1-turbo-260628",
    "优云 API · 豆包 Seed 2.1 Pro": "compshare/doubao-seed-2-1-pro-260628",
    "优云 API · MiniMax M3": "compshare/MiniMax-M3",
    "优云 API · Mimo V2.5 Pro": "compshare/mimo-v2.5-pro",
    # --- Kimi Code API（需配置 KIMICODE_API_KEY；https://www.kimi.com/code/docs/models）---
    "Kimi K3 (Code)": "kimicode/k3",
    "Kimi K2.7 Code": "kimicode/kimi-for-coding",
    "Kimi K2.7 Code 极速": "kimicode/kimi-for-coding-highspeed",
    # --- 百炼订阅 Token Plan 团队版（已停用，改用 Qwen 直连 DashScope）---
    # 专属 OpenAI 兼容口 token-plan.cn-beijing.maas.aliyuncs.com；仅文本生成类（图像生成模型走独立接口，不在此列）。
    # 模型 id 为精确字符串白名单，逐字符匹配，版本号差一个字符即不支持。
    # "百炼订阅 Qwen3.7 Max": "bailianplan/qwen3.7-max",
    # "百炼订阅 Qwen3.6 Plus": "bailianplan/qwen3.6-plus",
    # "百炼订阅 Qwen3.6 Flash": "bailianplan/qwen3.6-flash",
    # "百炼订阅 DeepSeek V4 Pro": "bailianplan/deepseek-v4-pro",
    # "百炼订阅 DeepSeek V4 Flash": "bailianplan/deepseek-v4-flash",
    # "百炼订阅 DeepSeek V3.2": "bailianplan/deepseek-v3.2",
    # "百炼订阅 Kimi K2.6": "bailianplan/kimi-k2.6",
    # "百炼订阅 Kimi K2.5": "bailianplan/kimi-k2.5",
    # "百炼订阅 GLM-5.1": "bailianplan/glm-5.1",
    # "百炼订阅 GLM-5": "bailianplan/glm-5",
    # "百炼订阅 MiniMax-M2.5": "bailianplan/MiniMax-M2.5",
    # --- BoundlessAI 政府公益（需配置 BOUNDLESSAI_API_KEY，见 docs/devdoc/boundlessai-api.md）---
    "BoundlessAI MiniMax M2.5": "boundlessai/Pro/MiniMaxAI/MiniMax-M2.5",
    "BoundlessAI GLM-5": "boundlessai/Pro/zai-org/GLM-5",
    "BoundlessAI Kimi K2.5": "boundlessai/Pro/moonshotai/Kimi-K2.5",
    "BoundlessAI GLM-4.7": "boundlessai/Pro/zai-org/GLM-4.7",
    "BoundlessAI DeepSeek V3.2": "boundlessai/deepseek-ai/DeepSeek-V3.2",
    "BoundlessAI DeepSeek V3.2 Pro": "boundlessai/Pro/deepseek-ai/DeepSeek-V3.2",
    "BoundlessAI DeepSeek V3.1 Terminus": "boundlessai/deepseek-ai/DeepSeek-V3.1-Terminus",
    "BoundlessAI DeepSeek V3.1 Terminus Pro": "boundlessai/Pro/deepseek-ai/DeepSeek-V3.1-Terminus",
    "BoundlessAI Qwen3.5 397B": "boundlessai/Qwen/Qwen3.5-397B-A17B",
    "BoundlessAI Qwen3.5 122B": "boundlessai/Qwen/Qwen3.5-122B-A10B",
    "BoundlessAI Qwen3.5 35B": "boundlessai/Qwen/Qwen3.5-35B-A3B",
    "BoundlessAI Qwen3.5 27B": "boundlessai/Qwen/Qwen3.5-27B",
    "BoundlessAI Qwen3.5 9B": "boundlessai/Qwen/Qwen3.5-9B",
    "BoundlessAI Qwen3.5 4B": "boundlessai/Qwen/Qwen3.5-4B",
    "BoundlessAI DeepSeek R1": "boundlessai/deepseek-ai/DeepSeek-R1",
    "BoundlessAI DeepSeek R1 Pro": "boundlessai/Pro/deepseek-ai/DeepSeek-R1",
    "BoundlessAI DeepSeek V3": "boundlessai/deepseek-ai/DeepSeek-V3",
    "BoundlessAI DeepSeek V3 Pro": "boundlessai/Pro/deepseek-ai/DeepSeek-V3",
    "BoundlessAI MiniMax M2.1": "boundlessai/Pro/MiniMaxAI/MiniMax-M2.1",
    "BoundlessAI Step 3.5 Flash": "boundlessai/stepfun-ai/Step-3.5-Flash",
    "BoundlessAI Kimi K2 Thinking": "boundlessai/moonshotai/Kimi-K2-Thinking",
    "BoundlessAI Kimi K2 Thinking Pro": "boundlessai/Pro/moonshotai/Kimi-K2-Thinking",
    "BoundlessAI GLM-4.6": "boundlessai/zai-org/GLM-4.6",
    "BoundlessAI KAT-Dev": "boundlessai/Kwaipilot/KAT-Dev",
    "BoundlessAI Kimi K2 Instruct": "boundlessai/moonshotai/Kimi-K2-Instruct-0905",
    "BoundlessAI Kimi K2 Instruct Pro": "boundlessai/Pro/moonshotai/Kimi-K2-Instruct-0905",
    "BoundlessAI Qwen Next 80B Instruct": "boundlessai/Qwen/Qwen3-Next-80B-A3B-Instruct",
    "BoundlessAI Qwen Next 80B Thinking": "boundlessai/Qwen/Qwen3-Next-80B-A3B-Thinking",
    "BoundlessAI Ring-flash 2.0": "boundlessai/inclusionAI/Ring-flash-2.0",
    "BoundlessAI Ling-flash 2.0": "boundlessai/inclusionAI/Ling-flash-2.0",
    "BoundlessAI Ling-mini 2.0": "boundlessai/inclusionAI/Ling-mini-2.0",
    "BoundlessAI 腾讯混元 MT 7B": "boundlessai/tencent/Hunyuan-MT-7B",
    "BoundlessAI 字节 Seed 36B": "boundlessai/ByteDance-Seed/Seed-OSS-36B-Instruct",
    "BoundlessAI GLM-4.5V": "boundlessai/zai-org/GLM-4.5V",
    "BoundlessAI GLM-4.5 Air": "boundlessai/zai-org/GLM-4.5-Air",
    "BoundlessAI Qwen3 Coder 30B": "boundlessai/Qwen/Qwen3-Coder-30B-A3B-Instruct",
    "BoundlessAI Qwen3 Coder 480B": "boundlessai/Qwen/Qwen3-Coder-480B-A35B-Instruct",
    "BoundlessAI Qwen3 30B Thinking": "boundlessai/Qwen/Qwen3-30B-A3B-Thinking-2507",
    "BoundlessAI Qwen3 30B Instruct": "boundlessai/Qwen/Qwen3-30B-A3B-Instruct-2507",
    "BoundlessAI Qwen3 235B Thinking": "boundlessai/Qwen/Qwen3-235B-A22B-Thinking-2507",
    "BoundlessAI Qwen3 235B Instruct": "boundlessai/Qwen/Qwen3-235B-A22B-Instruct-2507",
    "BoundlessAI 百度文心 4.5": "boundlessai/baidu/ERNIE-4.5-300B-A47B",
    "BoundlessAI 腾讯混元 A13B": "boundlessai/tencent/Hunyuan-A13B-Instruct",
    "BoundlessAI DeepSeek R1 蒸馏 Qwen 8B": "boundlessai/deepseek-ai/DeepSeek-R1-0528-Qwen3-8B",
    "BoundlessAI Qwen3 32B": "boundlessai/Qwen/Qwen3-32B",
    "BoundlessAI Qwen3 14B": "boundlessai/Qwen/Qwen3-14B",
    "BoundlessAI Qwen3 8B": "boundlessai/Qwen/Qwen3-8B",
    "BoundlessAI GLM-Z1 32B": "boundlessai/THUDM/GLM-Z1-32B-0414",
    "BoundlessAI GLM-4 32B": "boundlessai/THUDM/GLM-4-32B-0414",
    "BoundlessAI GLM-Z1 9B": "boundlessai/THUDM/GLM-Z1-9B-0414",
    "BoundlessAI GLM-4 9B": "boundlessai/THUDM/GLM-4-9B-0414",
    "BoundlessAI QwQ 32B": "boundlessai/Qwen/QwQ-32B",
    "BoundlessAI R1 蒸馏 Qwen 32B": "boundlessai/deepseek-ai/DeepSeek-R1-Distill-Qwen-32B",
    "BoundlessAI R1 蒸馏 Qwen 14B": "boundlessai/deepseek-ai/DeepSeek-R1-Distill-Qwen-14B",
    "BoundlessAI R1 蒸馏 Qwen 7B": "boundlessai/deepseek-ai/DeepSeek-R1-Distill-Qwen-7B",
    "BoundlessAI DeepSeek V2.5": "boundlessai/deepseek-ai/DeepSeek-V2.5",
    "BoundlessAI Qwen2.5 Coder 32B": "boundlessai/Qwen/Qwen2.5-Coder-32B-Instruct",
    "BoundlessAI Qwen2.5 72B 128K": "boundlessai/Qwen/Qwen2.5-72B-Instruct-128K",
    "BoundlessAI Qwen2.5 72B": "boundlessai/Qwen/Qwen2.5-72B-Instruct",
    "BoundlessAI Qwen2.5 32B": "boundlessai/Qwen/Qwen2.5-32B-Instruct",
    "BoundlessAI Qwen2.5 14B": "boundlessai/Qwen/Qwen2.5-14B-Instruct",
    "BoundlessAI Qwen2.5 7B": "boundlessai/Qwen/Qwen2.5-7B-Instruct",
    "BoundlessAI Qwen2.5 Coder 7B": "boundlessai/Qwen/Qwen2.5-Coder-7B-Instruct",
    "BoundlessAI InternLM2.5 7B": "boundlessai/internlm/internlm2_5-7b-chat",
    "BoundlessAI Qwen2 7B": "boundlessai/Qwen/Qwen2-7B-Instruct",
    "BoundlessAI GLM-4 9B Chat": "boundlessai/THUDM/glm-4-9b-chat",
    "BoundlessAI LoRA Qwen2.5 32B": "boundlessai/LoRA/Qwen/Qwen2.5-32B-Instruct",
    "BoundlessAI LoRA Qwen2.5 14B": "boundlessai/LoRA/Qwen/Qwen2.5-14B-Instruct",
    "BoundlessAI Pro Qwen2.5 Coder 7B": "boundlessai/Pro/Qwen/Qwen2.5-Coder-7B-Instruct",
    "BoundlessAI Pro Qwen2.5 7B": "boundlessai/Pro/Qwen/Qwen2.5-7B-Instruct",
    "BoundlessAI LoRA Qwen2.5 72B": "boundlessai/LoRA/Qwen/Qwen2.5-72B-Instruct",
    "BoundlessAI Pro Qwen2 7B": "boundlessai/Pro/Qwen/Qwen2-7B-Instruct",
    "BoundlessAI LoRA Qwen2.5 7B": "boundlessai/LoRA/Qwen/Qwen2.5-7B-Instruct",
    "BoundlessAI Pro GLM-4 9B Chat": "boundlessai/Pro/THUDM/glm-4-9b-chat",
    # --- OpenRouter 免费档（报价以 OpenRouter 为准；以下 id 带 :free 多为 $0/M）---
    "OpenRouter Free": "openrouter/free",
    "Gemma 3 27B Free": "openrouter/google/gemma-3-27b-it:free",
    "Llama 3.3 70B Free": "openrouter/meta-llama/llama-3.3-70b-instruct:free",
    "GLM 4.5 Air Free": "openrouter/z-ai/glm-4.5-air:free",
    # --- 本地 flops/<ollama> 由 Resource Node 上报并集动态注入 catalog，不在此写死 ---
}

# 模型价格参考（仅供参考，实际价格以供应商实时为准）。
# value: 0 = 免费；dict = 按量计费，input/output 为美元/百万 tokens（$/M）
MODEL_PRICE_REFERENCE: Dict[str, Any] = {
    "suanli/deepseek/deepseek-v4-pro": {"input": 1.2500, "output": 3.7500},  # 已下架，保留供历史账单；原 default 广场快照 9/27 元/M，1 USD = 7.2 CNY
    "suanli/tencent/hy3-preview": {"input": 0.1667, "output": 0.5556},  # 已下架，保留供历史账单；官网价格页 1.2/4 元/M，1 USD = 7.2 CNY
    # 免费区：2026-10-28 /maas/api/pricing 返回 model_ratio=0、guochan 倍率=1。
    "suanli-guochan/deepseek/deepseek-v4-flash-0731-free": 0,  # 免费区，免费渠道（用户实测确认 + 模型广场标价 0）
    "suanli-guochan/qwen/qwen3.8-27b": 0,  # 免费区，免费渠道（用户实测确认 + 模型广场标价 0）
    "suanli-guochan/minimax/minimax-m2.5-awq": 0,  # 免费区，免费渠道（用户实测确认 + 模型广场标价 0）
    "suanli-guochan/mineru/mineru2.5-pro-2604-1.2b": 0,  # 免费区，免费渠道（用户实测确认 + 模型广场标价 0）
    # 共绩 default：2026-10-28 模型广场 /maas/api/pricing，1 USD = 7.2 CNY。
    # 页面公式：输入元/M=model_ratio*2，输出=输入*completion_ratio，default group_ratio=1。
    # V4 Flash 当前广场 2/8 与官网静态页 1/2 不同，采用广场当前计价。
    # 0 仅为未知价格占位，不表示免费；不将同族版本价格相互套用。
    "suanli/z-ai/glm-5.2": {"input": 1.1111, "output": 3.8889},  # 人民币 8/28 元/M
    "suanli/z-ai/glm-5.3": {"input": 1.1111, "output": 3.8889},  # 人民币 8/28 元/M
    "suanli/z-ai/glm-5.3-flash": {"input": 0.1111, "output": 0.3889},  # 人民币 0.8/2.8 元/M
    "suanli/deepseek/deepseek-v4-flash": {"input": 0.2778, "output": 1.1111},  # 人民币 2/8 元/M
    "suanli/deepseek/deepseek-v4.1-flash-1017": {"input": 0.2778, "output": 1.1111},  # 人民币 2/8 元/M
    "suanli/moonshotai/kimi-k3": {"input": 2.7778, "output": 13.8889},  # 人民币 20/100 元/M
    "suanli/qwen/qwen3.7-max": {"input": 1.6667, "output": 5.0000},  # 人民币 12/36 元/M

    # 免费 / 名义免费（0 = 免费；:free 模型）
    "openrouter/free": 0,
    "openrouter/google/gemma-3-27b-it:free": 0,
    "openrouter/meta-llama/llama-3.3-70b-instruct:free": 0,
    "openrouter/z-ai/glm-4.5-air:free": 0,
    # flops/*、flopslocal/* 本地穿透：未单独列出的键在计价时按 0 处理（见 estimate_reference_cost_usd）
    "flopslocal/llama3.2": 0,
    # 按量计费（$/M input, $/M output，来自 OpenRouter 公开报价，仅供参考）
    "openrouter/qwen/qwen-plus": {"input": 0.40, "output": 1.20},
    "openrouter/qwen/qwen3-max": {"input": 0.78, "output": 3.90},
    "openrouter/qwen/qwen3-max-thinking": {"input": 1.00, "output": 4.00},
    "openrouter/qwen/qwen3-coder-flash": {"input": 0.20, "output": 0.98},
    "openrouter/anthropic/claude-sonnet-4.6": {"input": 3.00, "output": 15.00},
    "openrouter/anthropic/claude-haiku-4.5": {"input": 1.00, "output": 5.00},
    "openrouter/anthropic/claude-opus-4.5": {"input": 5.00, "output": 25.00},
    "openrouter/openai/gpt-5.3-chat": {"input": 1.75, "output": 14.00},
    "openrouter/openai/gpt-5.3-codex": {"input": 1.75, "output": 14.00},
    "openrouter/openai/gpt-5.4": {"input": 2.50, "output": 15.00},
    "openrouter/openai/gpt-5.4-mini": {"input": 0.75, "output": 4.50},
    "openrouter/openai/gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "openrouter/moonshotai/kimi-k2.6": {"input": 0.80, "output": 3.50},
    "openrouter/z-ai/glm-5.1": {"input": 1.05, "output": 3.50},
    "openrouter/z-ai/glm-4.7": {"input": 0.38, "output": 1.74},
    "openrouter/deepseek/deepseek-v3.2": {"input": 0.26, "output": 0.38},
    "openrouter/deepseek/deepseek-r1-0528": {"input": 0.50, "output": 2.15},
    "openrouter/google/gemini-2.5-flash": {"input": 0.30, "output": 2.50},
    "openrouter/google/gemini-2.5-pro": {"input": 1.25, "output": 10.00},
    "openrouter/google/gemini-3.1-pro-preview": {"input": 2.00, "output": 12.00},
    "openrouter/x-ai/grok-4.1-fast": {"input": 0.20, "output": 0.50},
    "openrouter/mistralai/mistral-large-2512": {"input": 0.50, "output": 1.50},
    "openrouter/mistralai/mistral-small-3.2-24b-instruct": {"input": 0.08, "output": 0.20},
    # OpenAI 官方 API（$/M，Standard 档 ≤272K 输入，developers.openai.com/api/docs/pricing 2026-12 核对；
    # >272K 长上下文倍率、Fast Mode、Batch 折扣与缓存命中另计，此处仅作本地估算，以官方账单为准）
    "openai/gpt-6.3-astra": {"input": 8.00, "output": 40.00},
    "openai/gpt-6.2-sol": {"input": 2.00, "output": 10.00},
    "openai/gpt-6.1-terra": {"input": 1.00, "output": 5.00},
    "openai/gpt-6-luna": {"input": 0.10, "output": 0.50},
    # Google Gemini 官方 API（$/M，Paid 档标准报价，ai.google.dev/gemini-api/docs/pricing 2026-12 核对；
    # 思考 token 计入输出计费，gemini-3.8-flash $0.75/$3.75 为截至 2026-12-31 的推广价、2027-01-01 起 $1.50/$7.50，
    # 长上下文分档/缓存/Batch 折扣另计，以官方账单为准）
    "gemini/gemini-4-carbon": {"input": 4.00, "output": 20.00},
    "gemini/gemini-4-neon": {"input": 3.00, "output": 15.00},
    "gemini/gemini-4-hydrogen": {"input": 1.50, "output": 7.50},
    "gemini/gemini-3.8-flash": {"input": 0.75, "output": 3.75},
    "gemini/gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
    # Anthropic Claude 官方 API（$/M，标准首档报价，platform.claude.com 2026-12 核对；
    # Haiku 5.5 超过 100K 输入为 $0.50/$2.50，Prompt Caching / Batch 折扣另计，以官方账单为准）
    "anthropic/claude-opus-5-5": {"input": 4.00, "output": 20.00},
    "anthropic/claude-sonnet-5-5": {"input": 2.00, "output": 10.00},
    "anthropic/claude-haiku-5-5": {"input": 0.10, "output": 0.50},
    "anthropic/claude-opus-4-8": {"input": 5.00, "output": 25.00},
    "anthropic/claude-sonnet-4-6": {"input": 3.00, "output": 15.00},
    "anthropic/claude-haiku-4-5": {"input": 1.00, "output": 5.00},
    # MiniMax 按量计费（$/M input, $/M output；来自官方/第三方公开报价，仅供参考，以 platform.minimaxi.com 为准）
    "minimax/MiniMax-M2.5": {"input": 0.30, "output": 1.20},
    "minimax/MiniMax-M2.5-highspeed": {"input": 0.30, "output": 2.40},
    "minimax/MiniMax-M2.1": {"input": 0.27, "output": 0.95},
    "minimax/MiniMax-M2.1-highspeed": {"input": 0.27, "output": 1.90},
    "minimax/MiniMax-M2": {"input": 0.26, "output": 1.00},
    # DashScope 直连（元/百万 token 换算为 $ 约数，以阿里云为准）
    "dashscope/qwen-plus": {"input": 0.20, "output": 0.60},
    # qwen3.6-plus：与 qwen-plus / qwen3.5-plus 等同档阶梯计价（元/百万 token），此处沿用 qwen-plus 的 $/M 粗算占位
    "dashscope/qwen3.6-plus": {"input": 0.20, "output": 0.60},
    "dashscope/qwen-turbo": {"input": 0.08, "output": 0.20},
    "dashscope/qwen-max": {"input": 0.80, "output": 2.40},
    # qwen3.7-max：2026-05-21 上线，旗舰（万亿参数 MoE / 1M 输入 + 64K 输出 / thinking 默认开 / function calling）。
    # 标牌价 $2.50/$7.50 per 1M（国际口径），国内挂牌后付费现行 5 折促销约 6/18 元/M ≈ $0.85/$2.55；以账单为准。
    "dashscope/qwen3.7-max": {"input": 2.50, "output": 7.50},
    # qwen3.5-27b：官方为阶梯计价且分地域；下列 $/M 非账单依据，仅为 Flops 用量估算占位。
    # 未从控制台逐档抄表；曾按网传约 0.8/4.8 元每百万 Token、≈7 人民币/美元粗算。国际线路常见口径约 0.30/2.40 $/M，请以模型列表为准自行改数：
    # https://help.aliyun.com/zh/model-studio/getting-started/models
    "dashscope/qwen3.5-27b": {"input": 0.11, "output": 0.69},
    # DeepSeek 官方（$/M，cache-miss 输入 / 输出；缓存阶价仍以实际账单为准）。
    # V4.1-Flash 合并了 vision-exp；两个退役兼容 id 亦由 V4.1-Flash 服务，
    # 仅保留价格记录供历史账单展示，不能再从模型目录新选。
    "deepseek/deepseek-flash": {"input": 0.15, "output": 0.60},
    "deepseek/deepseek-v4-flash": {"input": 0.15, "output": 0.60},
    "deepseek/deepseek-v4-flash-vision-exp": {"input": 0.15, "output": 0.60},
    "deepseek/deepseek-v4-pro": {"input": 0.66, "output": 1.98},
    "deepseek/deepseek-chat": {"input": 0.14, "output": 0.28},
    "deepseek/deepseek-reasoner": {"input": 0.14, "output": 0.28},
    # 智谱 BigModel 官方直连（$/M；官方美元口径，人民币挂牌另算，促销期更低，以账单为准）
    # glm-5.3 / 5.2：$1.40 in / $4.40 out（缓存命中 $0.26）；flash 为 5.3 的十分之一档
    "zhipu/glm-5.3": {"input": 1.40, "output": 4.40},
    "zhipu/glm-5.2": {"input": 1.40, "output": 4.40},
    "zhipu/glm-5.3-flash": {"input": 0.15, "output": 0.50},
    "zhipu/glm-4.6": {"input": 0.60, "output": 2.20},
    # 智谱 Coding Plan：积分制套餐，按 token $ 计价无意义（会算出假成本）→ 置 0，成本统计不计入
    "zhipu-coding/glm-5.3": 0,
    "zhipu-coding/glm-5.3-flash": 0,
    # 优云智算 Coding Plan：按「调用次数」计费的套餐（每次消耗几点次数由模型倍率决定，与
    # token 量无关），$/M 语义完全不适用 → 置 0，成本统计不计入（同 zhipu-coding 处理方式）。
    "compshare-coding/MiniMax-M2.7": 0,
    "compshare-coding/deepseek-v4-flash-0731": 0,
    "compshare-coding/kimi-k2.6": 0,
    "compshare-coding/glm-5.1": 0,
    "compshare-coding/deepseek-v4.1-flash": 0,
    "compshare-coding/glm-5.2": 0,
    "compshare-coding/deepseek-v4-flash-vision-exp": 0,
    "compshare-coding/Qwen3.8-27B": 0,
    "compshare-coding/glm-5.3-flash": 0,
    # 优云智算 ModelVerse：按 token 计费，控制台「模型广场」报人民币价（元/百万 token）；
    # 按 1 USD = 7.2 CNY 折算成 $/M 入库（与 MODEL_PRICE_REFERENCE 全表美元口径统一）。
    # 实际计价含峰谷分时（DeepSeek 系）/ 上下文分档（MiniMax-M3）等更细规则，此处取控制台
    # 展示的标牌价（DeepSeek 取峰时价、MiniMax-M3 取 ≤512K 档），实测（2026-09-23）确认与
    # GET /v1/models pricing[] 里的 "峰时"/"输入长度(0, 512K]" 首档一致。
    "compshare/deepseek-v4.1-flash": {"input": 0.2778, "output": 1.1111},  # 优云人民币价 2/8 元/M
    "compshare/deepseek-v4-flash-vision-exp": {"input": 0.4167, "output": 1.25},  # 优云人民币价 3/9 元/M
    "compshare/deepseek-v4-pro-0813": {"input": 1.25, "output": 3.75},  # 优云人民币价 9/27 元/M
    "compshare/deepseek-v4-flash-0731": {"input": 0.4167, "output": 1.25},  # 优云人民币价 3/9 元/M
    "compshare/glm-5.3-flash": {"input": 0.1111, "output": 0.3889},  # 优云人民币价 0.8/2.8 元/M
    "compshare/glm-5.3": {"input": 1.1111, "output": 3.8889},  # 优云人民币价 8/28 元/M
    "compshare/glm-5.2": {"input": 1.1111, "output": 3.8889},  # 优云人民币价 8/28 元/M
    "compshare/qwen3.8-max": {"input": 1.6667, "output": 5.0},  # 优云人民币价 12/36 元/M
    "compshare/qwen3.7-max": {"input": 1.6667, "output": 5.0},  # 优云人民币价 12/36 元/M
    "compshare/qwen3.7-plus": {"input": 0.2778, "output": 1.1111},  # 优云人民币价 2/8 元/M
    "compshare/qwen3-max-preview": {"input": 0.8333, "output": 3.3333},  # 优云人民币价 6/24 元/M
    "compshare/kimi-k3": {"input": 2.7778, "output": 13.8889},  # 优云人民币价 20/100 元/M
    "compshare/kimi-k2.7-code-highspeed": {"input": 1.8056, "output": 7.5},  # 优云人民币价 13/54 元/M
    "compshare/kimi-k2.7-code": {"input": 0.9028, "output": 3.75},  # 优云人民币价 6.5/27 元/M
    "compshare/kimi-k2.6": {"input": 0.9028, "output": 3.75},  # 优云人民币价 6.5/27 元/M
    "compshare/doubao-seed-evolving": {"input": 0.8333, "output": 4.1667},  # 优云人民币价 6/30 元/M
    "compshare/doubao-seed-2-1-turbo-260628": {"input": 0.4167, "output": 2.0833},  # 优云人民币价 3/15 元/M
    "compshare/doubao-seed-2-1-pro-260628": {"input": 0.8333, "output": 4.1667},  # 优云人民币价 6/30 元/M
    "compshare/MiniMax-M3": {"input": 0.5833, "output": 2.3333},  # 优云人民币价 4.2/16.8 元/M
    "compshare/mimo-v2.5-pro": {"input": 0.9722, "output": 2.9167},  # 优云人民币价 7/21 元/M
    # 百炼订阅 Token Plan：实际按 Credits 从套餐额度抵扣（非按 token $ 计费），
    # 下列 $/M 仅借各模型公开口径做用量估算占位，账单以阿里云 Credits 为准。
    "bailianplan/qwen3.7-max": {"input": 2.50, "output": 7.50},
    "bailianplan/qwen3.6-plus": {"input": 0.20, "output": 0.60},
    "bailianplan/qwen3.6-flash": {"input": 0.08, "output": 0.20},
    "bailianplan/deepseek-v4-pro": {"input": 1.74, "output": 3.48},
    "bailianplan/deepseek-v4-flash": {"input": 0.14, "output": 0.28},
    "bailianplan/deepseek-v3.2": {"input": 0.26, "output": 0.38},
    "bailianplan/kimi-k2.6": {"input": 0.80, "output": 3.50},
    "bailianplan/kimi-k2.5": {"input": 0.60, "output": 2.50},
    "bailianplan/glm-5.1": {"input": 1.05, "output": 3.50},
    "bailianplan/glm-5": {"input": 0.60, "output": 2.20},
    "bailianplan/MiniMax-M2.5": {"input": 0.30, "output": 1.20},
    # BoundlessAI 政府公益项目，所有模型免费
    "boundlessai/Pro/MiniMaxAI/MiniMax-M2.5": 0,
    "boundlessai/Pro/zai-org/GLM-5": 0,
    "boundlessai/Pro/moonshotai/Kimi-K2.5": 0,
    "boundlessai/Pro/zai-org/GLM-4.7": 0,
    "boundlessai/deepseek-ai/DeepSeek-V3.2": 0,
    "boundlessai/Pro/deepseek-ai/DeepSeek-V3.2": 0,
    "boundlessai/deepseek-ai/DeepSeek-V3.1-Terminus": 0,
    "boundlessai/Pro/deepseek-ai/DeepSeek-V3.1-Terminus": 0,
    "boundlessai/Qwen/Qwen3.5-397B-A17B": 0,
    "boundlessai/Qwen/Qwen3.5-122B-A10B": 0,
    "boundlessai/Qwen/Qwen3.5-35B-A3B": 0,
    "boundlessai/Qwen/Qwen3.5-27B": 0,
    "boundlessai/Qwen/Qwen3.5-9B": 0,
    "boundlessai/Qwen/Qwen3.5-4B": 0,
    "boundlessai/deepseek-ai/DeepSeek-R1": 0,
    "boundlessai/Pro/deepseek-ai/DeepSeek-R1": 0,
    "boundlessai/deepseek-ai/DeepSeek-V3": 0,
    "boundlessai/Pro/deepseek-ai/DeepSeek-V3": 0,
    "boundlessai/Pro/MiniMaxAI/MiniMax-M2.1": 0,
    "boundlessai/stepfun-ai/Step-3.5-Flash": 0,
    "boundlessai/moonshotai/Kimi-K2-Thinking": 0,
    "boundlessai/Pro/moonshotai/Kimi-K2-Thinking": 0,
    "boundlessai/zai-org/GLM-4.6": 0,
    "boundlessai/Kwaipilot/KAT-Dev": 0,
    "boundlessai/moonshotai/Kimi-K2-Instruct-0905": 0,
    "boundlessai/Pro/moonshotai/Kimi-K2-Instruct-0905": 0,
    "boundlessai/Qwen/Qwen3-Next-80B-A3B-Instruct": 0,
    "boundlessai/Qwen/Qwen3-Next-80B-A3B-Thinking": 0,
    "boundlessai/inclusionAI/Ring-flash-2.0": 0,
    "boundlessai/inclusionAI/Ling-flash-2.0": 0,
    "boundlessai/inclusionAI/Ling-mini-2.0": 0,
    "boundlessai/tencent/Hunyuan-MT-7B": 0,
    "boundlessai/ByteDance-Seed/Seed-OSS-36B-Instruct": 0,
    "boundlessai/zai-org/GLM-4.5V": 0,
    "boundlessai/zai-org/GLM-4.5-Air": 0,
    "boundlessai/Qwen/Qwen3-Coder-30B-A3B-Instruct": 0,
    "boundlessai/Qwen/Qwen3-Coder-480B-A35B-Instruct": 0,
    "boundlessai/Qwen/Qwen3-30B-A3B-Thinking-2507": 0,
    "boundlessai/Qwen/Qwen3-30B-A3B-Instruct-2507": 0,
    "boundlessai/Qwen/Qwen3-235B-A22B-Thinking-2507": 0,
    "boundlessai/Qwen/Qwen3-235B-A22B-Instruct-2507": 0,
    "boundlessai/baidu/ERNIE-4.5-300B-A47B": 0,
    "boundlessai/tencent/Hunyuan-A13B-Instruct": 0,
    "boundlessai/deepseek-ai/DeepSeek-R1-0528-Qwen3-8B": 0,
    "boundlessai/Qwen/Qwen3-32B": 0,
    "boundlessai/Qwen/Qwen3-14B": 0,
    "boundlessai/Qwen/Qwen3-8B": 0,
    "boundlessai/THUDM/GLM-Z1-32B-0414": 0,
    "boundlessai/THUDM/GLM-4-32B-0414": 0,
    "boundlessai/THUDM/GLM-Z1-9B-0414": 0,
    "boundlessai/THUDM/GLM-4-9B-0414": 0,
    "boundlessai/Qwen/QwQ-32B": 0,
    "boundlessai/deepseek-ai/DeepSeek-R1-Distill-Qwen-32B": 0,
    "boundlessai/deepseek-ai/DeepSeek-R1-Distill-Qwen-14B": 0,
    "boundlessai/deepseek-ai/DeepSeek-R1-Distill-Qwen-7B": 0,
    "boundlessai/deepseek-ai/DeepSeek-V2.5": 0,
    "boundlessai/Qwen/Qwen2.5-Coder-32B-Instruct": 0,
    "boundlessai/Qwen/Qwen2.5-72B-Instruct-128K": 0,
    "boundlessai/Qwen/Qwen2.5-72B-Instruct": 0,
    "boundlessai/Qwen/Qwen2.5-32B-Instruct": 0,
    "boundlessai/Qwen/Qwen2.5-14B-Instruct": 0,
    "boundlessai/Qwen/Qwen2.5-7B-Instruct": 0,
    "boundlessai/Qwen/Qwen2.5-Coder-7B-Instruct": 0,
    "boundlessai/internlm/internlm2_5-7b-chat": 0,
    "boundlessai/Qwen/Qwen2-7B-Instruct": 0,
    "boundlessai/THUDM/glm-4-9b-chat": 0,
    "boundlessai/LoRA/Qwen/Qwen2.5-32B-Instruct": 0,
    "boundlessai/LoRA/Qwen/Qwen2.5-14B-Instruct": 0,
    "boundlessai/Pro/Qwen/Qwen2.5-Coder-7B-Instruct": 0,
    "boundlessai/Pro/Qwen/Qwen2.5-7B-Instruct": 0,
    "boundlessai/LoRA/Qwen/Qwen2.5-72B-Instruct": 0,
    "boundlessai/Pro/Qwen/Qwen2-7B-Instruct": 0,
    "boundlessai/LoRA/Qwen/Qwen2.5-7B-Instruct": 0,
    "boundlessai/Pro/THUDM/glm-4-9b-chat": 0,
}

# 各模型真实输入上下文窗口（max_input_tokens）——人工维护的权威表。
# 为什么存在：litellm.get_model_info 是社区维护的静态表，对本站在售的这批 market id 要么查不到
# （回退 200K 默认），要么查到但值是错的（实测 minimax/MiniMax-M2.1 被 litellm 标 1,000,000、
# 真实仅 204,800 → 直连会 token 超限）。压缩触发线 / 硬闸以此表为准，防止超限报错，
# 见 conversation_system.compress.model_max_input_tokens_for（优先查此表，再回退 litellm→默认）。
#
# 数据来源（2026-08 实测各家 /models API + 官方文档）：
#   DashScope  GET /api/v1/models → model_info.max_input_tokens（权威）
#   DeepSeek   官方文档（/models 只返回 id 无窗口）：V4=1M；V3 系 chat/reasoner=128K
#   MiniMax    官方文档（/models 只返回 id 无窗口）：M3=1M；M2 / M2.1 / M2.5 / M2.7=204,800
#   Kimi       GET /coding/v1/models → context_length（权威）：k3=1,048,576；kimi-for-coding=262,144
#   Anthropic  官方文档：4.6 / 4.7 / 4.8 / Sonnet-4.6 标称 1M，但 1M 需 context-1m beta 头；
#              本站代码未发送该头 → 直连 Anthropic 网关按保守 200K；
#              openrouter 路由的 1M 由 OpenRouter 协商，按 OR /models 报告值采信。
#   OpenRouter GET /api/v1/models → top_provider.context_length（按路由权威）
#
# 键为 market_id（不含 owner）。查不到时按「家族前缀」最长匹配（见 manual_context_window），
# 仍无则回退 litellm→默认。前缀兜底只会低估不会高估（取家族保守窗口），因此不会引入超限风险。
MODEL_CONTEXT_WINDOW: Dict[str, int] = {
    # 免费区四款网关窗口未公布，留空走默认 200k；不套用底模窗口。
    # 共绩：仅采用 2026-10-28 模型广场对应 ID 描述明确给出的 1M 窗口，未做边界实测。
    # 其余 default 模型窗口待确认，不填家族前缀，沿用现有默认兜底。
    "suanli/z-ai/glm-5.2": 1_000_000,
    "suanli/deepseek/deepseek-v4-flash": 1_000_000,
    "suanli/moonshotai/kimi-k3": 1_000_000,
    # --- DeepSeek 官方直连（docs：V4 / V4.1 Flash=1M，V3 系=128K）---
    "deepseek/deepseek-v4-pro": 1_000_000,
    "deepseek/deepseek-flash": 1_000_000,
    "deepseek/deepseek-v4-flash-vision-exp": 1_000_000,
    "deepseek/deepseek-chat": 131_072,
    "deepseek/deepseek-reasoner": 131_072,
    # --- OpenAI 官方 API（developers.openai.com 2026-12：总上下文 1,050,000 = 最大输入 922,000 + 最大输出 128,000）---
    "openai/gpt-6.3-astra": 922_000,
    "openai/gpt-6.2-sol": 922_000,
    "openai/gpt-6.1-terra": 922_000,
    "openai/gpt-6-luna": 922_000,
    # --- Google Gemini 官方 API（ai.google.dev 2026-12：Gemini 4 为统一 1,048,576 窗口共享输入/思考/输出，
    # 扣留 65,536 默认输出余量取 983,040；Gemini 3.x 输入与输出预算分离，最大输入 1,048,576）---
    "gemini/gemini-4-carbon": 983_040,
    "gemini/gemini-4-neon": 983_040,
    "gemini/gemini-4-hydrogen": 983_040,
    "gemini/gemini-3.8-flash": 1_048_576,
    "gemini/gemini-3.5-flash-lite": 1_048_576,
    # --- Anthropic Claude 官方 API（platform.claude.com 2026-12：5.5 / 4.8 / Sonnet 4.6 原生 1M 窗口；Haiku 4.5 为 200K）---
    "anthropic/claude-opus-5-5": 1_000_000,
    "anthropic/claude-sonnet-5-5": 1_000_000,
    "anthropic/claude-haiku-5-5": 1_000_000,
    "anthropic/claude-opus-4-8": 1_000_000,
    "anthropic/claude-sonnet-4-6": 1_000_000,
    "anthropic/claude-haiku-4-5": 200_000,
    # --- DashScope 直连（model_info.max_input_tokens，权威）---
    "dashscope/qwen-plus": 997_952,
    "dashscope/qwen3.6-plus": 991_808,
    "dashscope/qwen3.7-max": 991_808,
    "dashscope/qwen-turbo": 98_304,
    "dashscope/qwen-max": 30_720,          # 小窗！litellm 值正确但会被旧 100K 地板丢弃换更大兜底 → 超限，见 compress
    "dashscope/qwen3.5-27b": 260_096,
    # --- MiniMax 直连（docs context window；litellm 对 M2.1 错标 1M）---
    "minimax/MiniMax-M3": 1_000_000,
    "minimax/MiniMax-M2.7": 204_800,
    "minimax/MiniMax-M2.7-highspeed": 204_800,
    "minimax/MiniMax-M2.5": 204_800,
    "minimax/MiniMax-M2.5-highspeed": 204_800,
    "minimax/MiniMax-M2.1": 204_800,
    "minimax/MiniMax-M2.1-highspeed": 204_800,
    "minimax/MiniMax-M2": 204_800,
    # --- 智谱 BigModel 直连（官方模型文档标称上下文；5.x 系 1M、4.6 为 200K）---
    "zhipu/glm-5.3": 1_000_000,
    "zhipu/glm-5.3-flash": 1_000_000,
    "zhipu/glm-5.2": 1_000_000,
    "zhipu/glm-4.6": 200_000,
    # 智谱 Coding Plan：同底模，窗口沿用后付费口
    "zhipu-coding/glm-5.3": 1_000_000,
    "zhipu-coding/glm-5.3-flash": 1_000_000,
    # --- 优云智算 Coding Plan（第三方转发，非底模官方直连；GET /v1/models 不返回窗口字段，
    # 以下按同名底模官方标称窗口填，未逐一实测验证，偏保守取值——只会低估不会高估）---
    "compshare-coding/MiniMax-M2.7": 204_800,
    "compshare-coding/deepseek-v4-flash-0731": 1_000_000,
    "compshare-coding/kimi-k2.6": 262_144,
    "compshare-coding/glm-5.1": 202_752,
    "compshare-coding/deepseek-v4.1-flash": 1_000_000,
    "compshare-coding/glm-5.2": 1_000_000,
    "compshare-coding/deepseek-v4-flash-vision-exp": 1_000_000,
    # Qwen3.8-27B：27B 档位参考同尺寸 qwen3.5-27b 的窗口（版本号对不上尺寸更重要，按参数量估）
    "compshare-coding/Qwen3.8-27B": 260_096,
    "compshare-coding/glm-5.3-flash": 1_000_000,
    # --- 优云智算 ModelVerse（按控制台「模型广场」标注窗口；GET /v1/models 不返回该字段）---
    # 1000K/1M → 1_000_000；256K → 262_144（本站统一二进制换算口径，同 kimicode 262_144 先例）
    "compshare/deepseek-v4.1-flash": 1_000_000,
    "compshare/deepseek-v4-flash-vision-exp": 1_000_000,
    "compshare/deepseek-v4-pro-0813": 1_000_000,
    "compshare/deepseek-v4-flash-0731": 1_000_000,
    "compshare/glm-5.3-flash": 1_000_000,
    "compshare/glm-5.3": 1_000_000,
    "compshare/glm-5.2": 1_000_000,
    "compshare/qwen3.8-max": 1_000_000,
    "compshare/qwen3.7-max": 1_000_000,
    "compshare/qwen3.7-plus": 1_000_000,
    "compshare/qwen3-max-preview": 262_144,
    "compshare/kimi-k3": 1_000_000,
    "compshare/kimi-k2.7-code-highspeed": 262_144,
    "compshare/kimi-k2.7-code": 262_144,
    "compshare/kimi-k2.6": 262_144,
    "compshare/doubao-seed-evolving": 1_000_000,
    "compshare/doubao-seed-2-1-turbo-260628": 262_144,
    "compshare/doubao-seed-2-1-pro-260628": 262_144,
    "compshare/MiniMax-M3": 1_000_000,
    "compshare/mimo-v2.5-pro": 1_000_000,
    # --- Kimi Code 直连（GET /coding/v1/models → context_length，权威）---
    "kimicode/k3": 1_048_576,
    "kimicode/kimi-for-coding": 262_144,
    "kimicode/kimi-for-coding-highspeed": 262_144,
    # --- OpenRouter（GET /api/v1/models → top_provider.context_length）---
    # Anthropic 经 OR：4.6/4.7/4.8/Sonnet-4.6 由 OR 协商 1M；Haiku 4.5 与 Opus 4.5 为 200K
    "openrouter/anthropic/claude-opus-4.8": 1_000_000,
    "openrouter/anthropic/claude-opus-4.7": 1_000_000,
    "openrouter/anthropic/claude-opus-4.6": 1_000_000,
    "openrouter/anthropic/claude-opus-4.6-fast": 1_000_000,
    "openrouter/anthropic/claude-sonnet-4.6": 1_000_000,
    "openrouter/anthropic/claude-haiku-4.5": 200_000,
    "openrouter/anthropic/claude-opus-4.5": 200_000,
    "openrouter/qwen/qwen-plus": 1_000_000,
    "openrouter/qwen/qwen3-max": 262_144,
    "openrouter/qwen/qwen3-max-thinking": 262_144,
    "openrouter/qwen/qwen3-coder-flash": 1_000_000,
    "openrouter/openai/gpt-5.4": 1_050_000,
    "openrouter/openai/gpt-5.4-mini": 400_000,
    "openrouter/openai/gpt-5.3-chat": 400_000,
    "openrouter/openai/gpt-5.3-codex": 400_000,
    "openrouter/openai/gpt-4o-mini": 128_000,
    "openrouter/moonshotai/kimi-k2.6": 262_144,
    "openrouter/z-ai/glm-5.1": 202_752,
    "openrouter/z-ai/glm-4.7": 202_752,
    "openrouter/deepseek/deepseek-v3.2": 163_840,
    "openrouter/deepseek/deepseek-r1-0528": 163_840,
    "openrouter/google/gemini-2.5-flash": 1_048_576,
    "openrouter/google/gemini-2.5-pro": 1_048_576,
    "openrouter/google/gemini-3.1-pro-preview": 1_048_576,
    "openrouter/mistralai/mistral-large-2512": 262_144,
    "openrouter/mistralai/mistral-small-3.2-24b-instruct": 256_000,
    # --- BoundlessAI（UI 隐藏、历史遗留；映射到已知开源模型窗口，长尾未逐一列）---
    "boundlessai/Pro/zai-org/GLM-5": 202_752,
    "boundlessai/Pro/zai-org/GLM-4.7": 202_752,
    "boundlessai/zai-org/GLM-4.6": 202_752,
    "boundlessai/Pro/MiniMaxAI/MiniMax-M2.5": 204_800,
    "boundlessai/Pro/MiniMaxAI/MiniMax-M2.1": 204_800,
    "boundlessai/Pro/moonshotai/Kimi-K2.5": 262_144,
    "boundlessai/deepseek-ai/DeepSeek-V3.2": 163_840,
    "boundlessai/Pro/deepseek-ai/DeepSeek-V3.2": 163_840,
    # --- Flops 资源节点本地 Ollama（flops/<tag>）---
    # 本地模型的真实窗口由**节点上报**（REGISTER 的 models[].context_length）为准，见
    # node_reported_context_window；本表只是**上报缺失时的兜底**（老版本节点 / 没探到 /api/show）。
    # 20480 = FlopsResourceNode 默认注入的 OLLAMA_CONTEXT_LENGTH（frn_kernel/storage.py
    # FEATURE_DEFAULTS.ollama_context_length），两处必须同步改；Ollama 自身默认仅 4096，
    # 不注入环境变量时模型实际窗口远小于此表——所以「补表」只是止血，真开窗靠节点侧环境变量。
    # 为什么是 20480 而不是 16384/20000：compress.small_window_floor() = 20_000，低于它会退回
    # **绝对兜底**（soft 64K / hard 80K），远超真实窗口 → 必超限。20480 ≥ 20_000 才走百分比方案：
    # 软触发 20480×0.66 ≈ 13,516、硬闸 20480×0.95 = 19,456，都落在真实窗口内。
    "flops/qwen3.5:27b": 20_480,
    "flops/qwen3.8:27b": 20_480,
    # --- 家族前缀兜底（新版本号未单列时命中；只低估不高估，安全）---
    "deepseek/deepseek-v4": 1_000_000,
    "dashscope/qwen3.7": 991_808,
    "dashscope/qwen3.8": 991_808,
    "minimax/MiniMax-M3": 1_000_000,
    "gemini/gemini-4": 983_040,
    "gemini/gemini-3": 1_048_576,
    "gemini/gemini-2.5": 1_048_576,
    "anthropic/claude-": 200_000,
    # flops/ 全族兜底：任何未单列的本地 tag（含量化后缀变体 qwen3.5:27b-instruct-q4_K_M 等）
    # 都按节点默认窗口算，而不是回退 litellm→200K（本地模型绝无 200K，那是**高估 → 必超限**）。
    # 优先级在节点上报之后，节点报了真值就用真值。
    "flops/": 20_480,
    # 说明：以下项 /models 未返回窗口或非当前重点，暂缺 → 回退 litellm→默认（保守 200K）：
    #   openrouter/x-ai/grok-4.1-fast、openrouter/free、*:free（gemma-3-27b / llama-3.3-70b / glm-4.5-air）、
    #   boundlessai 小模型长尾（多为 32K~128K，回退默认 200K 可能高估，后续按需补 TODO）。
}


def node_reported_context_window(model_id: Any) -> Optional[int]:
    """Flops 资源节点 REGISTER 上报的实际服务窗口（tokens）；非 flops 模型 / 无上报返回 None。

    只有本地 Ollama 模型有这个来源：窗口取决于**那台机器**怎么起的 `ollama serve`
    （OLLAMA_CONTEXT_LENGTH），服务端无从静态知道，只能由节点自报。多节点同名 tag 取最小值，
    见 ResourceNodeHub.get_flops_model_context_length。"""
    market = market_id_of(str(model_id or "").strip())
    if not market.startswith("flops/") or _resource_node_hub is None:
        return None
    try:
        v = _resource_node_hub.get_flops_model_context_length(market)
    except Exception:
        return None
    return v if isinstance(v, int) and v > 0 else None


def manual_context_window_info(
    model_id: str,
    *,
    runtime_params_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[ContextWindowInfo]:
    """该模型的输入窗口与来源；查不到返回 None（调用方再回退 litellm→默认）。

    优先级：**节点上报 > 人工表精确 > 人工表家族前缀**。
    节点上报最优先，因为本地模型的真实窗口只有节点自己知道（见 node_reported_context_window），
    人工表里的 flops/ 条目只是节点没上报时的兜底。

    人工表内部：先剥 owner 取 market_id，精确匹配 MODEL_CONTEXT_WINDOW，再取最长「家族前缀」
    匹配（如 ``deepseek/deepseek-v4`` 命中 ``deepseek/deepseek-v4-pro/-flash`` 的新变体）。
    前缀匹配只会低估不会高估，故不会引入超限风险。"""
    market_stripped = market_id_of(str(model_id or "").strip())
    market_raw = market_id_of(model_id)
    if codex_catalog.is_codex_market_id(market_raw):
        if runtime_params_map is not None:
            raw_admin = (runtime_params_map.get(market_stripped) or {}).get("num_ctx")
            admin = raw_admin if isinstance(raw_admin, int) and not isinstance(raw_admin, bool) and raw_admin > 0 else None
        else:
            from agent.llm_system.model_runtime_params import get_model_num_ctx
            admin = get_model_num_ctx(model_id)
        return window_info(admin, "admin") if admin else codex_catalog.model_window_info(model_id)
    if siwc_tokens.is_siwc_market_id(market_raw):
        if runtime_params_map is not None:
            raw_admin = (runtime_params_map.get(market_stripped) or {}).get("num_ctx")
            admin = raw_admin if isinstance(raw_admin, int) and not isinstance(raw_admin, bool) and raw_admin > 0 else None
        else:
            from agent.llm_system.model_runtime_params import get_model_num_ctx
            admin = get_model_num_ctx(model_id)
        return window_info(admin, "admin") if admin else siwc_tokens.model_input_window_info(model_id)
    if xingchiapi_responses.is_xingchiapi_market_id(market_raw):
        if runtime_params_map is not None:
            raw_admin = (runtime_params_map.get(market_stripped) or {}).get("num_ctx")
            admin = raw_admin if isinstance(raw_admin, int) and not isinstance(raw_admin, bool) and raw_admin > 0 else None
        else:
            from agent.llm_system.model_runtime_params import get_model_num_ctx
            admin = get_model_num_ctx(model_id)
        return window_info(admin, "admin") if admin else xingchiapi_responses.model_window_info(model_id)
    reported = node_reported_context_window(model_id)
    if reported:
        return window_info(reported, "node")
    market = market_stripped
    if not market:
        return None
    v = MODEL_CONTEXT_WINDOW.get(market)
    if isinstance(v, int) and v > 0:
        return window_info(v, "manual")
    # 共绩按网关精确 ID 确认窗口；未确认的日期版本不得继承基础版窗口。
    if market.startswith(("suanli/", "suanli-guochan/")):
        return None
    best_key = ""
    for k in MODEL_CONTEXT_WINDOW:
        if market.startswith(k) and len(k) > len(best_key):
            best_key = k
    if best_key:
        val = MODEL_CONTEXT_WINDOW[best_key]
        if val > 0:
            return window_info(val, "manual")
    return None


def manual_context_window(model_id: str) -> Optional[int]:
    """Legacy numeric API; keep node/SIWC/manual precedence and return shape."""
    info = manual_context_window_info(model_id)
    return info["tokens"] if info else None


DEFAULT_MODEL_ALLOWLIST_IDS: List[str] = [
    "openrouter/qwen/qwen-plus",
    "openrouter/openai/gpt-4o-mini",
    "openrouter/anthropic/claude-haiku-4.5",
    "openrouter/google/gemini-2.5-flash",
    "openrouter/free",
    "openrouter/deepseek/deepseek-r1-0528",
    "openrouter/google/gemma-3-27b-it:free",
    "deepseek/deepseek-v4-pro",
    "deepseek/deepseek-flash",
    "deepseek/deepseek-chat",
    "deepseek/deepseek-reasoner",
]

# 服务端默认模型（用户未选择时、API 的 default_model 等），与默认 allowlist 首项一致
LITELLM_MODEL = DEFAULT_MODEL_ALLOWLIST_IDS[0]

_allowlist_ids = DEFAULT_MODEL_ALLOWLIST_IDS.copy()


def _normalize_available_models(
    raw_models: Optional[Union[str, Iterable[object]]], fallback_model: str
) -> List[str]:
    normalized: List[str] = []

    raw_items: List[str]
    if isinstance(raw_models, str):
        raw_items = [item.strip() for item in raw_models.split(",")]
    elif isinstance(raw_models, (list, tuple, set)):
        raw_items = [str(item).strip() for item in raw_models]
    else:
        raw_items = []

    for item in raw_items:
        if item and item not in normalized:
            normalized.append(item)

    if fallback_model and fallback_model not in normalized:
        normalized.append(fallback_model)

    return normalized if normalized else [fallback_model]


AVAILABLE_LITELLM_MODELS = _normalize_available_models(list(AVAILABLE_LITELLM_MODEL_MAP.values()), LITELLM_MODEL)
MODEL_ID_TO_LABEL = {model_id: label for label, model_id in AVAILABLE_LITELLM_MODEL_MAP.items()}
STATIC_CATALOG_MODEL_IDS = set(AVAILABLE_LITELLM_MODEL_MAP.values())


def get_flops_online_model_ids() -> List[str]:
    """当前已连接 Resource Node 上报的 flops/<ollama> 并集（排序）。"""
    return (_resource_node_hub.get_flops_model_union() if _resource_node_hub else [])


def static_catalog_source_locations() -> Dict[str, Any]:
    """静态模型表（AVAILABLE_LITELLM_MODEL_MAP）在**本文件**里的位置，给管理后台「查看源码」用：
    返回 { file: 本文件绝对路径, line: 该 dict 定义所在行, model_lines: { model_id: 该条目所在行 } }，行号 1 基。

    直接扫源码文本而不是 inspect：这是个 dict 字面量，不是函数，inspect 拿不到它的行；按字面量匹配
    ``"<model_id>"`` 也刚好只命中表里那一行（同一 id 出现两次时取第一次）。读不到源码（打包成字节码等）
    就只返回 file，line 缺省 —— 前端仍能打开文件，只是不定位。
    """
    file_path = str(Path(__file__).resolve())
    out: Dict[str, Any] = {"file": file_path, "line": None, "model_lines": {}}
    try:
        lines = Path(file_path).read_text(encoding="utf-8").splitlines()
    except Exception:
        return out
    wanted = {f'"{mid}"' for mid in STATIC_CATALOG_MODEL_IDS}
    model_lines: Dict[str, int] = {}
    for idx, text in enumerate(lines, start=1):
        if out["line"] is None and text.startswith("AVAILABLE_LITELLM_MODEL_MAP"):
            out["line"] = idx
            continue
        if out["line"] is None:
            continue
        stripped = text.strip()
        if stripped.startswith("}"):
            break  # dict 字面量结束，后面同名字符串不算
        # 每行形如 "Label": "model_id",  —— 取冒号后的那个字符串
        colon = stripped.find(":")
        if colon < 0:
            continue
        rhs = stripped[colon + 1 :].strip().rstrip(",").strip()
        if rhs in wanted:
            mid = rhs[1:-1]
            model_lines.setdefault(mid, idx)
    out["model_lines"] = model_lines
    return out


def build_all_models_catalog_map() -> Dict[str, str]:
    """
    打勾用全量 catalog：静态云端 + 在线 Resource Node 的 flops 并集。
    flops 可用模型不在 AVAILABLE_LITELLM_MODEL_MAP 中写死。
    """
    out: Dict[str, str] = dict(AVAILABLE_LITELLM_MODEL_MAP)
    for mid in get_flops_online_model_ids():
        short = mid[len("flops/") :] if mid.startswith("flops/") else mid
        label = f"Flops · {short}"
        base_label = label
        n = 2
        while label in out:
            label = f"{base_label} ({n})"
            n += 1
        out[label] = mid
    return out


def _official_package_label(market_id: str) -> str:
    # 模型名统一前缀「订阅」，不分档位（档位区分留给组标题 / admin）
    base = MODEL_ID_TO_LABEL.get(market_id, market_id)
    return f"订阅 · {base}"


def build_user_catalog_map(user_id: str) -> Dict[str, str]:
    """该用户视角的全量可配置 catalog（label -> owner 限定 id）。

    三部分并集：
    1. BYOK：所有市面静态模型，owner = user_id（需该用户自配对应供应商 key 才可用）；
    2. 官方精选套餐：owner = flops_official，仅订阅组成员可见；
    3. Flops 资源节点：在线 flops/<ollama>，owner = flops_official（走服务器资源 key，不按订阅门控）；
    4. ChatGPT 订阅（SIWC）：owner = user_id，仅该用户登录过 ChatGPT 后可见。
    """
    out: Dict[str, str] = {}
    # 1) BYOK 市面模型
    for label, market in AVAILABLE_LITELLM_MODEL_MAP.items():
        out[label] = make_model_id(user_id, market)
    # 2) 官方精选套餐（订阅可见）：模型名统一「订阅 · xxx」
    for market in official_subscription.get_user_package_market_ids(user_id):
        out[_official_package_label(market)] = make_model_id(OFFICIAL_OWNER, market)
    # 3) 在线资源节点（服务器 key）
    for mid in get_flops_online_model_ids():
        short = mid[len("flops/") :] if mid.startswith("flops/") else mid
        label = f"Flops · {short}"
        base_label = label
        n = 2
        while label in out:
            label = f"{base_label} ({n})"
            n += 1
        out[label] = make_model_id(OFFICIAL_OWNER, mid)
    # 4) 用户自己登录的 ChatGPT 订阅（SIWC）：owner = user_id（额度属于用户本人），
    #    清单是该用户连接时从 /v1/models 拉回来缓存的，未登录的用户这里天然为空。
    for entry in siwc_tokens.get_user_siwc_models(user_id):
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            continue
        display = str(entry.get("display_name") or slug).strip() or slug
        label = f"ChatGPT · {display}"
        base_label = label
        n = 2
        while label in out:
            label = f"{base_label} ({n})"
            n += 1
        out[label] = make_model_id(user_id, siwc_tokens.SIWC_MARKET_PREFIX + slug)
    for entry in codex_catalog.cached_models(user_id):
        slug = str(entry.get("slug") or "").strip()
        if slug:
            label = f"Codex · {entry.get('display_name') or slug}"
            while label in out:
                label += " · Codex"
            out[label] = make_model_id(user_id, codex_catalog.MARKET_PREFIX + slug)
    # 5) 星驰 API 按用户 key 发现的动态目录（仅该用户配置过 xingchiapi key 后有值，跳过已在静态表中的重复 id）
    existing_ids = set(out.values())
    for entry in xingchiapi_responses.cached_models(user_id):
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            continue
        full_id = make_model_id(user_id, xingchiapi_responses.XINGCHIAPI_MARKET_PREFIX + slug)
        if full_id in existing_ids:
            continue
        display = str(entry.get("display_name") or slug).strip() or slug
        label = f"星驰 API · {display}"
        base_label = label
        n = 2
        while label in out:
            label = f"{base_label} ({n})"
            n += 1
        out[label] = full_id
        existing_ids.add(full_id)
    return out


def _is_model_usable_for_user(
    full_id: str,
    *,
    online_flops: Set[str],
    subscribed: bool,
    configured_providers: Set[str],
    package_markets: Set[str],
) -> bool:
    """owner 限定 id 对该用户是否「真的能用」（持有 key / 订阅 / 资源在线）。"""
    owner, market = split_owner(full_id)
    # 资源节点：在线即可用（不按订阅门控）
    if market.startswith("flops/"):
        return market in online_flops
    if owner == OFFICIAL_OWNER:
        # 官方套餐：须订阅且在套餐清单内
        return subscribed and market in package_markets
    if owner:
        # BYOK：须该用户为对应供应商配过 key
        seg = market.split("/", 1)[0] if market else ""
        return seg in configured_providers
    # bare/legacy / 他人 owner：不可用
    return False


# UI 上隐藏的供应商前缀（不在用户 allowlist 页 / 能力测试页等列表中显示）；
# 后端仍能路由——已经被存在 Redis 里 / API 直传的 model_id 不会被砍掉，
# 只是「列表不再列出，新选择不了」。
_UI_HIDDEN_MODEL_PREFIXES: tuple[str, ...] = ("boundlessai/",)


def filter_ui_hidden_models(catalog: Dict[str, str]) -> Dict[str, str]:
    """从 label→id 映射中剔除属于 UI 隐藏供应商的条目（按 market 判断，剥 owner）。"""
    if not _UI_HIDDEN_MODEL_PREFIXES:
        return dict(catalog)
    return {lab: mid for lab, mid in catalog.items() if not is_ui_hidden_model_id(mid)}


def is_ui_hidden_model_id(model_id: str) -> bool:
    market = market_id_of(str(model_id or "").strip())
    return any(market.startswith(p) for p in _UI_HIDDEN_MODEL_PREFIXES)


def _label_for_model_id_in_catalog(model_id: str, catalog: Dict[str, str]) -> str:
    for lab, m in catalog.items():
        if m == model_id:
            return lab
    return model_id


# 仅 allowlist 内的模型参与下拉与选择（Model allowlist）
ENABLED_LITELLM_MODEL_MAP = {
    label: mid for label, mid in AVAILABLE_LITELLM_MODEL_MAP.items() if mid in _allowlist_ids
}
_fallback_enabled = (
    LITELLM_MODEL if LITELLM_MODEL in _allowlist_ids else (_allowlist_ids[0] if _allowlist_ids else LITELLM_MODEL)
)
ENABLED_LITELLM_MODELS = _normalize_available_models(list(ENABLED_LITELLM_MODEL_MAP.values()), _fallback_enabled)

def _get_model_pref_key(user_id: str) -> str:
    return f"user_model_pref:{user_id}"


def _get_user_allowlist_key(user_id: str) -> str:
    return f"user_model_allowlist:{user_id}"


# 供应商 allowlist 单一配置：key 与 model_id 前缀（LiteLLM 路由首段）一致；label 供客户端展示（GET /api/models/config）
_ALLOWLIST_PROVIDER_CATALOG_RAW = (
    ("official", "订阅"),
    ("xai", "Grok / xAI"),
    ("openrouter", "OpenRouter"),
    ("openai", "OpenAI 官方 API"),
    ("gemini", "Google Gemini 官方 API"),
    ("anthropic", "Anthropic Claude 官方 API"),
    ("minimax", "MiniMax"),
    ("dashscope", "DashScope（Qwen 直连）"),
    ("deepseek", "DeepSeek 官方 API"),
    ("boundlessai", "BoundlessAI"),
    ("kimicode", "Kimi Code"),
    ("zhipu", "智谱 GLM（BigModel 直连）"),
    ("zhipu-coding", "智谱 GLM Coding Plan（套餐）"),
    ("compshare-coding", "优云智算 Coding Plan（套餐）"),
    ("compshare", "优云智算 模型 API（按量）"),
    ("suanli", "共绩算力 API（按量）"),
    ("suanli-guochan", "共绩算力 · 免费区"),
    ("xingchiapi", "星驰 API（第三方中转）"),
    ("siwc", "ChatGPT 订阅（Sign in with ChatGPT）"),
    ("codex", "Codex 订阅"),
    # ("bailianplan", "百炼订阅"),  # 已停用 Token Plan，改用 Qwen 直连 DashScope
    ("flops", "Flops Resource Node"),
    ("other", "其他"),
)
KNOWN_ALLOWLIST_PROVIDER_KEYS = tuple(p[0] for p in _ALLOWLIST_PROVIDER_CATALOG_RAW)
PROVIDER_ALLOWLIST_CATALOG: List[Dict[str, Any]] = [
    {"key": k, "label": lbl, **({"auth_type": "api_key", "purposes": ["x_research"],
                                  "test_modes": ["auth_only"]} if k == "xai" else {})}
    for k, lbl in _ALLOWLIST_PROVIDER_CATALOG_RAW
]
_PROVIDER_ALLOWLIST_KEY_SET = frozenset(KNOWN_ALLOWLIST_PROVIDER_KEYS)
_LEGACY_PROVIDER_ALLOWLIST_LABEL_TO_KEY = {lbl: k for k, lbl in _ALLOWLIST_PROVIDER_CATALOG_RAW}


def _normalize_provider_allowlist_token(raw: object) -> str | None:
    """将请求体或 Redis 中的单条供应商项转为 canonical key；无法识别则 None。"""
    s = str(raw or "").strip()
    if not s:
        return None
    if s in _PROVIDER_ALLOWLIST_KEY_SET:
        return s
    low = s.lower()
    if low in _PROVIDER_ALLOWLIST_KEY_SET:
        return low
    legacy = _LEGACY_PROVIDER_ALLOWLIST_LABEL_TO_KEY.get(s)
    if legacy:
        return legacy
    return None


def _specialist_provider_keys() -> Set[str]:
    """从 PROVIDER_ALLOWLIST_CATALOG 动态识别非聊天专项供应商（声明了 purposes，如 xai）。"""
    out: Set[str] = set()
    for entry in PROVIDER_ALLOWLIST_CATALOG:
        key = str(entry.get("key") or "").strip()
        purposes = entry.get("purposes")
        if key and isinstance(purposes, list) and len(cast(List[Any], purposes)) > 0:
            out.add(key)
    return out


def _get_allowlist_provider_key(model_id: str) -> str:
    """从 owner 限定 id 推断供应商 allowlist key（服务端单一真相源），用于 allowlist 求交与客户端分类下发。

    规则：
    1. 资源节点 ``flops/`` → ``"flops"``；
    2. 官方套餐（``flops_official`` owner）→ ``"official"``；
    3. 动态订阅渠道（Codex / SIWC）→ ``"codex"`` / ``"siwc"``；
    4. 其余按 market 路由首段（``<prefix>/...``）命中服务端已注册供应商表（兼容已停用的 ``bailianplan``）→ ``prefix``；
       排除合成键（``official`` / ``flops`` / ``other``）与声明了 ``purposes`` 的非聊天专项供应商（如 ``xai``）；
    5. 兜底 → ``"other"``。
    """
    if not model_id or not isinstance(model_id, str):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：Redis / 请求体来的历史 id
        return "other"
    owner, mid = split_owner(str(model_id).strip())
    if mid.startswith("flops/"):
        return "flops"
    if owner == OFFICIAL_OWNER:
        return "official"
    if codex_catalog.is_codex_market_id(mid):
        return "codex"
    if siwc_tokens.is_siwc_market_id(mid):
        return "siwc"
    slash = mid.find("/")
    if slash > 0:
        prefix = mid[:slash]
        if (
            prefix not in ("official", "flops", "other")
            and prefix not in _specialist_provider_keys()
            and (prefix in _PROVIDER_ALLOWLIST_KEY_SET or prefix == "bailianplan")
        ):
            return prefix
    return "other"


def get_model_provider_key(model_id: str) -> str:
    """公开入口：返回单个模型 ID 的权威供应商分类 key（与 ``_get_allowlist_provider_key`` 一致）。"""
    return _get_allowlist_provider_key(model_id)


def build_model_provider_keys_map(model_ids: Iterable[str]) -> Dict[str, str]:
    """按完整 logical model_id（保留 owner）构建服务端权威 ``{model_id: provider_key}`` 映射表。"""
    out: Dict[str, str] = {}
    for raw_id in model_ids:
        if not isinstance(raw_id, str):  # pyright: ignore[reportUnnecessaryIsInstance] —— 防御性校验
            continue
        mid = raw_id.strip()
        if not mid or mid in out:
            continue
        out[mid] = _get_allowlist_provider_key(mid)
    return out


def _get_user_provider_allowlist_key(user_id: str) -> str:
    return f"user_provider_allowlist:{user_id}"


def get_user_provider_allowlist(user_id: str) -> List[str]:
    """供应商 allowlist（canonical key 列表）；Redis 未设置过则视为全部允许。"""
    full: List[str] = list(KNOWN_ALLOWLIST_PROVIDER_KEYS)
    if not redis_clients.redis_client_user:
        return full
    rkey = _get_user_provider_allowlist_key(user_id)
    if not redis_clients.redis_client_user.exists(rkey):
        return full
    raw = redis_clients.redis_client_user.get(rkey)
    if not raw:
        return full
    try:
        items_raw: Any = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        return full
    if not isinstance(items_raw, list):
        return full
    items = cast(List[Any], items_raw)
    if len(items) == 0:
        return full
    seen: Set[str] = set()
    for x in items:
        k = _normalize_provider_allowlist_token(x)
        if k:
            seen.add(k)
    if not seen:
        return full
    final = [k for k in KNOWN_ALLOWLIST_PROVIDER_KEYS if k in seen]
    had_non_key_token = any(str(x).strip() not in _PROVIDER_ALLOWLIST_KEY_SET for x in items)
    if had_non_key_token:
        try:
            redis_clients.redis_client_user.set(rkey, json.dumps(final).encode("utf-8"))
        except Exception:
            pass
    return final


def set_user_provider_allowlist(user_id: str, providers: List[Any]) -> List[str]:
    if not redis_clients.redis_client_user:
        raise HTTPException(status_code=500, detail="Redis user client not ready")
    seen: Set[str] = set()
    for x in providers or []:
        k = _normalize_provider_allowlist_token(x)
        if k:
            seen.add(k)
    if not seen:
        raise HTTPException(
            status_code=400,
            detail="provider allowlist must contain at least one known provider key "
            "(e.g. openrouter, flops, other)",
        )
    ordered = [k for k in KNOWN_ALLOWLIST_PROVIDER_KEYS if k in seen]
    rkey = _get_user_provider_allowlist_key(user_id)
    redis_clients.redis_client_user.set(rkey, json.dumps(ordered).encode("utf-8"))
    return ordered


def ensure_provider_allowlisted(user_id: str, provider_key: str) -> bool:
    """把某供应商补进用户**已保存**的供应商 allowlist（刚连上的供应商理应当即可用）。

    从未保存过（=默认全部允许）则什么都不做，返回 False；已在列表里同样 False。
    给 SIWC 这类「用户现场连上」的供应商用——否则老用户保存过的清单里没有 siwc，
    登录完 ChatGPT 还得自己去勾一下供应商才看得见模型。
    """
    key = _normalize_provider_allowlist_token(provider_key)
    if not key or not redis_clients.redis_client_user:
        return False
    rkey = _get_user_provider_allowlist_key(user_id)
    if not redis_clients.redis_client_user.exists(rkey):
        return False  # 没保存过 = 全部允许，本来就看得见
    current = get_user_provider_allowlist(user_id)
    if key in current:
        return False
    merged = [k for k in KNOWN_ALLOWLIST_PROVIDER_KEYS if k in set(current) | {key}]
    redis_clients.redis_client_user.set(rkey, json.dumps(merged).encode("utf-8"))
    return True


def ensure_models_allowlisted(user_id: str, model_ids: List[str]) -> List[str]:
    """把新出现的模型补进用户**已保存**的 model allowlist（勾选列表），返回实际补进去的 id。

    从未保存过（=默认勾选 catalog 全部）则什么都不做。与 ensure_provider_allowlisted 配对，
    用于「用户刚连上一个供应商，它带来的模型应当直接出现在切换器里」。
    """
    saved = _get_saved_user_allowlist_ids(user_id)
    if saved is None or not redis_clients.redis_client_user:
        return []
    saved_set = set(saved)
    added = [mid for mid in model_ids if mid and mid not in saved_set and _allowlist_id_valid(mid)]
    if not added:
        return []
    redis_clients.redis_client_user.set(
        _get_user_allowlist_key(user_id), json.dumps(saved + added).encode("utf-8")
    )
    return added


def ensure_byok_provider_allowlisted(user_id: str, provider_key: str) -> None:
    """首次绑定 BYOK 聊天供应商时，将该供应商及其目录模型补进用户已保存的白名单（未保存过则为空操作）。"""
    key = _normalize_provider_allowlist_token(provider_key)
    if not key:
        return
    ensure_provider_allowlisted(user_id, key)
    catalog = build_user_catalog_map(user_id)
    provider_model_ids = [mid for mid in catalog.values() if _get_allowlist_provider_key(mid) == key]
    if provider_model_ids:
        ensure_models_allowlisted(user_id, provider_model_ids)


def _allowlist_id_valid(full_id: str) -> bool:
    """allowlist 内的 owner 限定 id 是否结构有效（market 在静态 catalog 或为 flops/<name>）。"""
    m = market_id_of(str(full_id or "").strip())
    if not m:
        return False
    if m in STATIC_CATALOG_MODEL_IDS:
        return True
    if m.startswith("flops/") and len(m) > len("flops/"):
        return True
    # SIWC / Codex / 星驰 API 均支持按用户发现的动态模型清单，静态表里不一定列出
    return (
        (siwc_tokens.is_siwc_market_id(m) and len(m) > len(siwc_tokens.SIWC_MARKET_PREFIX))
        or (codex_catalog.is_codex_market_id(m) and len(m) > len(codex_catalog.MARKET_PREFIX))
        or (xingchiapi_responses.is_xingchiapi_market_id(m) and len(m) > len(xingchiapi_responses.XINGCHIAPI_MARKET_PREFIX))
    )


def _get_saved_user_allowlist_ids(user_id: str) -> Optional[List[str]]:
    """用户显式保存过的 allowlist（原样，无订阅重注入）；未保存过 / 保存值判定为空则 None，
    调用方应回退到 catalog 全量默认（保证菜单不会被清空/全禁到空）。"""
    if not redis_clients.redis_client_user:
        return None
    key = _get_user_allowlist_key(user_id)
    if not redis_clients.redis_client_user.exists(key):
        return None
    raw = redis_clients.redis_client_user.get(key)
    if not raw:
        return None
    try:
        ids_raw: Any = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        return None
    if not isinstance(ids_raw, list):
        return None
    ids = cast(List[Any], ids_raw)
    if len(ids) == 0:
        return None
    valid: List[str] = [str(x).strip() for x in ids if str(x).strip() and _allowlist_id_valid(str(x).strip())]
    return valid or None


def get_user_allowlist(user_id: str) -> List[str]:
    """该用户的模型 allowlist（owner 限定 id 列表，勾选=想在切换器出现），字面生效——
    用户取消勾选的订阅模型不会被强制重注入。
    未设置过 / 清空则默认勾选其 catalog 全部（最终能否用仍由持有 key / 订阅 / 在线门控）。"""
    saved = _get_saved_user_allowlist_ids(user_id)
    if saved is not None:
        return saved
    return list(build_user_catalog_map(user_id).values())


def get_new_package_models(user_id: str) -> List[str]:
    """订阅套餐新增、但未被用户显式保存的 allowlist 纳入的官方套餐模型（owner 限定 id）。
    用户从未显式保存过 allowlist（走 catalog 全量默认）时视为已自动纳入，返回空——
    仅当用户保存过具体清单、套餐随后新增模型时才有值，供前端后续提示"订阅新增 X，去启用"。"""
    saved = _get_saved_user_allowlist_ids(user_id)
    if saved is None:
        return []
    saved_set = set(saved)
    out: List[str] = []
    for market in official_subscription.get_user_package_market_ids(user_id):
        pid = make_model_id(OFFICIAL_OWNER, market)
        if pid not in saved_set:
            out.append(pid)
    return out


def set_user_allowlist(user_id: str, model_ids: List[Any]) -> List[str]:
    """设置当前用户的 allowlist。model_ids 须为该用户 catalog（owner 限定）中的 ID。返回保存后的列表。"""
    if not redis_clients.redis_client_user:
        raise HTTPException(status_code=500, detail="Redis user client not ready")
    catalog_values = set(build_user_catalog_map(user_id).values())
    ids = [str(x).strip() for x in (model_ids or []) if str(x).strip() in catalog_values]
    if not ids:
        raise HTTPException(status_code=400, detail="allowlist must contain at least one model id from the catalog")
    key = _get_user_allowlist_key(user_id)
    redis_clients.redis_client_user.set(key, json.dumps(ids).encode("utf-8"))
    return ids


def _configured_providers_for_user(user_id: str) -> Set[str]:
    """该用户「持有凭据」的供应商集合：BYOK 已配 key 的 ∪（登录过 ChatGPT 则加 siwc）。
    SIWC 没有 API key，但在可用性门控上与 BYOK 同义——持有自己的凭据即可用。"""
    configured = set(user_provider_keys.get_configured_providers(user_id))
    if siwc_tokens.has_user_siwc(user_id):
        configured.add(siwc_tokens.SIWC_PROVIDER_KEY)
    if codex_catalog.has_connection(user_id):
        configured.add("codex")
    return configured


def _get_enabled_models_for_user(user_id: str) -> Tuple[Dict[str, str], List[str]]:
    """
    返回 (enabled_map, enabled_list)。enabled_map 为 label->owner 限定 id，enabled_list 为 id 列表。
    可切换条件（AND）：在用户 catalog 内；在用户 model allowlist（勾选）内；**真的能用**
    （BYOK 已配对应供应商 key / 官方套餐且订阅 / flops 资源在线）；且供应商在 provider allowlist 内。
    硬切换：不再回退到后台全局 key 模型——没配 key 且非订阅则 enabled 确实为空。
    若 provider allowlist 把可用项过滤空，则放宽 provider 这一层再算一遍（持有/订阅门控不放宽）。
    """
    catalog = build_user_catalog_map(user_id)
    allowset = set(get_user_allowlist(user_id))
    online_flops = set(get_flops_online_model_ids())
    provider_allow = frozenset(get_user_provider_allowlist(user_id))
    subscribed = official_subscription.is_subscribed(user_id)
    configured = _configured_providers_for_user(user_id)
    package_markets = set(official_subscription.get_user_package_market_ids(user_id))

    def fill_enabled(require_provider_gate: bool) -> Dict[str, str]:
        em: Dict[str, str] = {}
        for label, mid in catalog.items():
            if mid not in allowset:
                continue
            if not _is_model_usable_for_user(
                mid,
                online_flops=online_flops,
                subscribed=subscribed,
                configured_providers=configured,
                package_markets=package_markets,
            ):
                continue
            if require_provider_gate and _get_allowlist_provider_key(mid) not in provider_allow:
                continue
            em[label] = mid
        return em

    enabled_map = fill_enabled(True)
    if not enabled_map:
        enabled_map = fill_enabled(False)

    vals = list(enabled_map.values())
    enabled_list = _normalize_available_models(vals, vals[0]) if vals else []
    return enabled_map, enabled_list


def _preferred_default_model(enabled_list: List[str]) -> str:
    """未显式选过模型时的默认：优先官方套餐 DeepSeek V4 Pro（订阅用户），否则列表首项；空则空串。"""
    if not enabled_list:
        return ""
    preferred = make_model_id(OFFICIAL_OWNER, official_subscription.PREFERRED_DEFAULT_MARKET_ID)
    if preferred in enabled_list:
        return preferred
    return enabled_list[0]


def get_user_selected_model(user_id: str) -> str:
    """返回当前用户所选模型（owner 限定 id）；须在「可切换列表」enabled_list 内，
    否则回退到默认（订阅用户优先 DeepSeek V4 Pro）；列表为空则返回空串。"""
    _, enabled_list = _get_enabled_models_for_user(user_id)
    default_model = _preferred_default_model(enabled_list)
    if not redis_clients.redis_client_user:
        return default_model

    key = _get_model_pref_key(user_id)
    if redis_clients.redis_client_user.exists(key):
        value = redis_clients.redis_client_user.get(key)
        value = value.decode("utf-8") if isinstance(value, bytes) else str(value)
        value = value.strip()
        if value in enabled_list:
            return value
    return default_model


def get_model_config_payload(user_id: str) -> Dict[str, Any]:
    """返回模型配置；available_models 为可切换模型（catalog ∩ allowlist ∩ 持有key/订阅 ∩ provider allow）。"""
    catalog = build_user_catalog_map(user_id)
    enabled_map, enabled_list = _get_enabled_models_for_user(user_id)
    allowlist_ids = get_user_allowlist(user_id)
    provider_allowlist = get_user_provider_allowlist(user_id)
    selected = get_user_selected_model(user_id)
    selected_label = _label_for_model_id_in_catalog(selected, catalog)
    # UI 隐藏供应商（BoundlessAI 等）：不在打勾列表 / 下拉里出现；后端仍可路由历史选择。
    catalog = filter_ui_hidden_models(catalog)
    enabled_map = filter_ui_hidden_models(enabled_map)
    allowlist_ids = [mid for mid in allowlist_ids if not is_ui_hidden_model_id(mid)]
    # BYOK / 官方套餐状态：前端据此渲染每供应商的 key 输入框 + 套餐区
    provider_key_status = user_provider_keys.get_provider_key_status(user_id)
    # ChatGPT 订阅（SIWC）：对外安全形态（无令牌），前端据此渲染「登录 / 已连接」那条
    siwc_status = siwc_tokens.get_public_status(user_id)
    _tier = official_subscription.get_user_tier(user_id)
    official_block = {
        "subscribed": _tier != official_subscription.TIER_NONE,
        "tier": _tier,
        "tier_label": official_subscription.tier_label(_tier),
        "package_market_ids": official_subscription.get_user_package_market_ids(user_id),
        "owner": OFFICIAL_OWNER,
    }
    # thinking 强度 / 价格 / 能力均以 **market_id** 为键（剥 owner）；前端查表前先剥 owner。
    thinking_strengths_map: Dict[str, List[str]] = {}
    for _mid in set(catalog.values()):
        _m = market_id_of(_mid)
        if _m in thinking_strengths_map:
            continue
        try:
            thinking_strengths_map[_m] = _supported_thinking_strengths(
                _mid if _m.startswith(("siwc/", "codex/", "xingchiapi/")) else _m
            )
        except Exception:
            thinking_strengths_map[_m] = []
    # 模型能力画像：把 admin 能力测试持久化的 flops:model_image_understanding 整张 hash
    # 暴露给所有用户的 /models/config，前端 ModelPicker / Allowlist 行用同一套 icon 展示
    # "测出来的支持情况"。形态：{ <model_id>: { basic_text:{supports,...}, ... } }。
    capabilities_map: Dict[str, Any] = {}
    try:
        if redis_clients.redis_client_user:
            raw: Dict[Any, Any] = cast(
                Dict[Any, Any],
                redis_clients.redis_client_user.hgetall("flops:model_image_understanding") or {},
            )
            for k, v in raw.items():
                mid = k.decode("utf-8", errors="replace") if isinstance(k, bytes) else str(k)
                text = v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v)
                try:
                    parsed = json.loads(text)
                except Exception:
                    continue
                if isinstance(parsed, dict):
                    capabilities_map[mid] = (
                        normalize_vision_caps_stored(cast(Dict[str, Any], parsed), mid)
                        if (
                            siwc_tokens.is_siwc_market_id(mid)
                            or mid.startswith(("openai/", "gemini/", "anthropic/"))
                        )
                        else parsed
                    )
    except Exception:
        capabilities_map = {}
    # 声明支持视觉但 Redis 尚未落过实测记录的模型（如 OpenAI 官方 GPT-6 系），按同一归一化口补齐，
    # 保证前端 modelSupportsVision / 能力图标与后端 wire_prep 剥图门控一致（零额外 Redis 读取）。
    for _cid in catalog.values():
        _cmid = market_id_of(_cid)
        if _cmid in DECLARED_VISION_MARKET_IDS and _cmid not in capabilities_map:
            capabilities_map[_cmid] = normalize_vision_caps_stored({}, _cmid)
    # provider 目录：official 那条按用户档位显示档位名（创始人订阅 / 股东订阅），
    # 这样组标题在任意前端 bundle 上都按档位显示（后端驱动，不依赖前端 tier 覆盖逻辑）；
    # 模型名仍统一「订阅 · xxx」。未订阅回落「订阅」（其官方组本就为空、不渲染）。
    _official_group_label = official_subscription.tier_label(_tier) or "订阅"
    user_provider_catalog = [
        {**e, "label": (_official_group_label if e["key"] == "official" else e["label"])}
        for e in PROVIDER_ALLOWLIST_CATALOG
    ]
    unique_catalog_mids = list(dict.fromkeys(catalog.values()))
    if model_context_window_info is _default_model_context_window_info:
        from agent.llm_system import model_runtime_params as _mrp
        from agent.llm_system import platform_context_windows as _pcw

        runtime_params_by_market = _mrp.get_model_runtime_params_batch(unique_catalog_mids)
        platform_records_by_market = _pcw.get_platform_context_records_batch(unique_catalog_mids)
        context_windows = {
            mid: model_context_window_info(
                mid,
                runtime_params_map=runtime_params_by_market,
                platform_records_map=platform_records_by_market,
            )
            for mid in unique_catalog_mids
        }
    else:
        context_windows = {mid: model_context_window_info(mid) for mid in unique_catalog_mids}
    # 速度偏好档位按「完整模型 ID（含 owner）」为键：Codex 加速档归属本人账号目录声明，
    # 不剥 owner 以避免跨账号混淆，仅下发本人 Codex 目录中确有声明的模型。
    speed_modes_map: Dict[str, List[str]] = {}
    for _mid in unique_catalog_mids:
        _owner, _m = split_owner(_mid)
        if _owner != user_id or not codex_catalog.is_codex_market_id(_m):
            continue
        try:
            _modes = codex_catalog.model_speed_modes(_mid)
        except Exception:
            _modes = []
        if _modes:
            speed_modes_map[_mid] = _modes
    online_flops_ids = get_flops_online_model_ids()
    new_package_models = get_new_package_models(user_id)
    default_model = _preferred_default_model(enabled_list)
    # 服务端权威「完整 model_id → 供应商分类 key」表：Web / Desktop 优先消费此表，
    # 避免新接入供应商时各端硬编码前缀遗漏导致模型落入「其他」。保留 owner 区分 official vs BYOK。
    provider_map_source_ids: List[str] = [
        *unique_catalog_mids,
        *enabled_map.values(),
        *allowlist_ids,
        *new_package_models,
        *online_flops_ids,
    ]
    if selected:
        provider_map_source_ids.append(selected)
    if default_model:
        provider_map_source_ids.append(default_model)
    model_provider_keys_map = build_model_provider_keys_map(provider_map_source_ids)
    xc_catalog_status = xingchiapi_responses.catalog_status(user_id)
    provider_catalog_status: Dict[str, Any] = (
        {xingchiapi_responses.XINGCHIAPI_PROVIDER_KEY: xc_catalog_status}
        if xc_catalog_status
        else {}
    )
    return {
        "available_models": enabled_map,
        "all_models": catalog,
        "allowlist_ids": allowlist_ids,
        "new_package_models": new_package_models,
        "allowlist_provider_keys": provider_allowlist,
        "allowlist_provider_catalog": user_provider_catalog,
        "provider_key_status": provider_key_status,
        "provider_catalog_status": provider_catalog_status,
        "specialist_configs": {"x_research": x_research.get_config(user_id)},
        "realtime_config": realtime_config.get_realtime_config(user_id, key_status=provider_key_status),
        "siwc": siwc_status,
        "codex": {"connected": codex_catalog.has_connection(user_id)},
        "official_subscription": official_block,
        "flops_online_model_ids": online_flops_ids,
        "model_price_reference": MODEL_PRICE_REFERENCE,
        "model_thinking_strengths": thinking_strengths_map,
        "model_speed_modes": speed_modes_map,
        "model_context_window_info": context_windows,
        "model_context_window_default_info": default_context_window_info(),
        "model_context_windows": {
            market_id_of(mid): context_windows[mid]["tokens"]
            for mid in catalog.values() if siwc_tokens.is_siwc_market_id(market_id_of(mid))
        },
        "model_capabilities": capabilities_map,
        "model_provider_keys": model_provider_keys_map,
        "selected_model": selected,
        "selected_model_label": selected_label,
        "default_model": default_model,
    }


def set_user_selected_model(user_id: str, model_name: str) -> str:
    x_research.reject_chat_use(model_name)
    _, enabled_list = _get_enabled_models_for_user(user_id)
    model = (model_name or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="model is required")
    if model not in enabled_list:
        raise HTTPException(
            status_code=400,
            detail=(
                f"model '{model}' is not in your current switcher list "
                "(model allowlist ∩ provider allowlist ∩ online for flops)"
            ),
        )
    if not redis_clients.redis_client_user:
        raise HTTPException(status_code=500, detail="Redis user client not ready")

    redis_clients.redis_client_user.set(_get_model_pref_key(user_id), model)
    return model


def _conversation_root_key(user_id: str, conversation_id: str) -> str:
    return f"conversation:{user_id}:{conversation_id}"


def get_conversation_model(
    user_id: str,
    conversation: Optional[Dict[str, Any]] = None,
    conversation_id: str | None = None,
) -> str:
    """对话级所选模型：取对话 meta 的 model 字段，只要求「仍然真的能用」——在用户 catalog 内
    且持有 key / 订阅 / 在线，**不**要求仍在当前 allowlist 勾选内。用户事后在设置里取消勾选
    某模型，只应把它从切换器摘除（不能再新选），不该打断正在用它的历史对话。
    缺失 / 真失效（如 key 撤销、订阅到期）则回退用户级默认 get_user_selected_model
    （其再回退全局默认）。conversation 给 dict 则直接读，否则按 conversation_id 轻量 GET 一次。
    """
    model = ""
    if isinstance(conversation, dict):
        model = str(conversation.get("model") or "").strip()
    elif conversation_id and redis_clients.redis_client_user:
        try:
            raw = redis_clients.redis_client_user.get(
                _conversation_root_key(user_id, conversation_id)
            )
            if raw is not None:
                s = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                meta: Any = json.loads(s)
                if isinstance(meta, dict):
                    model = str(cast(Dict[str, Any], meta).get("model") or "").strip()
        except Exception:
            model = ""
    if model:
        x_research.reject_chat_use(model)
        catalog = build_user_catalog_map(user_id)
        if model in catalog.values() and _is_model_usable_for_user(
            model,
            online_flops=set(get_flops_online_model_ids()),
            subscribed=official_subscription.is_subscribed(user_id),
            configured_providers=_configured_providers_for_user(user_id),
            package_markets=set(official_subscription.get_user_package_market_ids(user_id)),
        ):
            return model
    return get_user_selected_model(user_id)


def set_conversation_model(user_id: str, conversation_id: str, model_name: str) -> str:
    """把某个对话的所选模型写到它的根 meta key（轻量 patch，不重写 messages，不动加密字段）。
    model 须在该用户当前可切换列表内。"""
    model = (model_name or "").strip()
    x_research.reject_chat_use(model)
    if not model:
        raise HTTPException(status_code=400, detail="model is required")
    cid = (conversation_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="conversation_id is required")
    _, enabled_list = _get_enabled_models_for_user(user_id)
    if model not in enabled_list:
        raise HTTPException(
            status_code=400,
            detail=(
                f"model '{model}' is not in your current switcher list "
                "(model allowlist ∩ provider allowlist ∩ online for flops)"
            ),
        )
    if not redis_clients.redis_client_user:
        raise HTTPException(status_code=500, detail="Redis user client not ready")
    key = _conversation_root_key(user_id, cid)
    raw = redis_clients.redis_client_user.get(key)
    if raw is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    try:
        s = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        meta_raw: Any = json.loads(s)
    except Exception:
        raise HTTPException(status_code=500, detail="conversation meta corrupted")
    if not isinstance(meta_raw, dict):
        raise HTTPException(status_code=500, detail="conversation meta corrupted")
    meta = cast(Dict[str, Any], meta_raw)
    if meta.get("purpose") == "x_research":
        raise HTTPException(403, "X 研究会话不能切换为普通聊天模型。")
    meta["model"] = model
    redis_clients.redis_client_user.set(key, json.dumps(meta, ensure_ascii=False))
    # SQLite dual-write：与 store.py 其他对话写操作同口径，把完整合并后的 meta
    # 落到 hybrid_store（SQLite 是 canonical 真理），否则刷新页面会从 SQLite 读回
    # 旧 model，切换失效。用同一个双写 helper（拆 promoted 列 / 时间戳强转 / 非致命）
    # 而非只写 {id,user_id,model}——save_conversation 是全行 upsert，缺列会被 NULL 覆盖。
    try:
        from agent.conversation_system.store import _hs_double_write_conv  # pyright: ignore[reportPrivateUsage] —— 与 store.py 其他对话写操作同口径的内部双写 helper
        _hs_double_write_conv(user_id, cid, meta)
    except Exception:
        pass  # dual-write failure is non-fatal（下次 read miss 会从 SQLite 回填）
    return model
