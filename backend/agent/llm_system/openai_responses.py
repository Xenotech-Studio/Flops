"""OpenAI 官方 API 的 **Responses 后端配置**（纯 BYOK，用户自配 platform.openai.com API Key）。

与 SIWC（ChatGPT OAuth，``siwc_stream.py``）及 Codex（Codex OAuth，``codex_stream.py``）严格隔离：
本后端仅服务 ``openai/*`` 路由，使用用户自配的官方 API Key（``Authorization: Bearer <api_key>``），
不设后台共享 key，不读取服务器环境变量 ``OPENAI_API_KEY``。

为什么仅走 ``POST /v1/responses``（不回退 litellm Chat Completions）：
- OpenAI 现行通用对话模型（GPT-6 系，及 GPT-5.4 等推理模型）在 ``/v1/chat/completions`` 下将
  ``tools`` 与非 ``none`` 的 ``reasoning_effort`` 混用会返回 400，官方要求迁移到 ``/v1/responses``；
- ``/v1/responses`` 原生支持 ``tools`` + ``reasoning.effort`` + ``reasoning.encrypted_content``（无状态
  ``store=false`` 多轮思考与工具连续性）、视觉输入（``input_image``）与完整流式 ``usage``；
- OpenAI 对 ``reasoning.summary`` 要求组织完成身份核验，未认证组织带 ``summary="auto"`` 会直接 400；
  因此默认**不注入** ``reasoning.summary``，仅当调用方显式传 ``reasoning_summary`` 或管理员显式开启
  ``FLOPS_OPENAI_REASONING_SUMMARY``（``auto`` / ``concise`` / ``detailed``）时才附带；
- 现有 ``litellm`` 静态模型表尚未覆盖 GPT-6 slug，且直走 Chat Completions 在空 key 场景有读取
  ``OPENAI_API_KEY`` 环境变量的风险；固定走 Responses 后端可在出网前统一 fail-closed 鉴权与翻译
  ``max_output_tokens``（满足官方 ``>= 16`` 下限）。

出网与代理：``api.openai.com`` 需代理（``use_proxy=True``），``httpx`` 恒 ``trust_env=False``，
走 :func:`agent.llm_system.proxy_config.get_proxy_url`，不污染进程级 ``HTTP(S)_PROXY`` 环境变量。
"""
from __future__ import annotations

import copy
import hashlib
import os
from typing import Any, Dict, cast

from agent.llm_system import responses_backend as _core
from agent.llm_system.model_identity import market_id_of
from agent.llm_system.responses_backend import (
    ResponsesBackendConfig,
    split_instructions_and_input,
)
from agent.llm_system.responses_metadata import NativeHistory

#: 本后端的 sentinel 值（写进 completion kwargs 的 ``flops_backend``）。
OPENAI_BACKEND = "openai"

#: OpenAI 官方 API 直连的 market id 前缀（``openai/<slug>``）。
OPENAI_MARKET_PREFIX = "openai/"

#: OpenAI 官方 API base URL（不含尾斜杠，默认 ``https://api.openai.com/v1``）。
OPENAI_API_BASE = (
    os.getenv("OPENAI_API_BASE")
    or os.getenv("OPENAI_BASE_URL")
    or "https://api.openai.com/v1"
).strip().rstrip("/")

#: OpenAI Responses API 强制 ``max_output_tokens >= 16``。
_MIN_RESPONSES_MAX_OUTPUT_TOKENS = 16

_VALID_REASONING_SUMMARIES = frozenset({"auto", "concise", "detailed"})


def _configured_reasoning_summary() -> str:
    raw = str(os.getenv("FLOPS_OPENAI_REASONING_SUMMARY", "") or "").strip().lower()
    return raw if raw in _VALID_REASONING_SUMMARIES else ""


def _model_allows_sampling_without_effort(bare_model: str) -> bool:
    m = (bare_model or "").strip().lower()
    return m.startswith(("gpt-4", "gpt-3"))


def _payload_adapter(chat_body: Dict[str, Any], payload: Dict[str, Any]) -> None:
    """适配 OpenAI Responses 参数约束：output 上限、加密思考多轮回放、可选摘要与采样参数门控。"""
    for field in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
        requested = chat_body.get(field)
        if isinstance(requested, int) and not isinstance(requested, bool) and requested > 0:
            payload["max_output_tokens"] = max(_MIN_RESPONSES_MAX_OUTPUT_TOKENS, requested)
            break

    bare_model = str(payload.get("model") or "").strip().lower()
    reasoning_raw = payload.get("reasoning")
    reasoning: Dict[str, Any] = cast(Dict[str, Any], reasoning_raw) if isinstance(reasoning_raw, dict) else {}
    effort = str(reasoning.get("effort") or "").strip().lower()

    reasoning_active = (effort != "none") and (bool(effort) or not _model_allows_sampling_without_effort(bare_model))
    if reasoning_active:
        include = list(payload.get("include") or [])
        if "reasoning.encrypted_content" not in include:
            include.append("reasoning.encrypted_content")
        payload["include"] = include

        # 未核验组织在 OpenAI API 上带 reasoning.summary 会 400；默认不注入，仅显式传参或 env opt-in 时附带。
        req_summary = str(chat_body.get("reasoning_summary") or "").strip().lower()
        chosen_summary = (
            req_summary
            if req_summary in _VALID_REASONING_SUMMARIES
            else _configured_reasoning_summary()
        )
        if chosen_summary:
            reasoning["summary"] = chosen_summary
            payload["reasoning"] = reasoning

    # OpenAI GPT-6 / GPT-5 / o-series 启用推理时拒绝 temperature / top_p（400 Unsupported parameter）；
    # 仅在显式 reasoning.effort == "none" 或非推理模型（gpt-4* / gpt-3*）时透传。
    allow_sampling = (effort == "none") or (not effort and _model_allows_sampling_without_effort(bare_model))
    if allow_sampling:
        for key in ("temperature", "top_p"):
            val = chat_body.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                payload[key] = val

    # 无状态（store: false）多轮原样回放产品层解密的 NativeHistory（含 encrypted_content / function_call）；
    # 展示用摘要绝不进入此路径。未挂载 NativeHistory 的消息沿用共享转换器。
    raw_messages = chat_body.get("messages")
    if isinstance(raw_messages, list):
        native_input: list[dict[str, Any]] = []
        history_started = False
        for raw_message in cast(list[Any], raw_messages):
            message = cast(dict[str, Any], raw_message) if isinstance(raw_message, dict) else {}
            if str(message.get("role") or "").strip() in ("system", "developer"):
                text, _ = split_instructions_and_input([message])
                if history_started and text:
                    native_input.append({
                        "type": "message",
                        "role": "developer",
                        "content": [{"type": "input_text", "text": text}],
                    })
                continue  # 开头连续指令块已由共享 builder 写入 payload["instructions"]
            history_started = True
            history = message.get("_responses_history")
            if isinstance(history, NativeHistory):
                native_input.extend(copy.deepcopy(history.items))
            else:
                _, converted = split_instructions_and_input([message])
                native_input.extend(converted)
        for item in native_input:
            item.pop("id", None)  # store:false 输入必须传完整条目，不能带已存储条目 id 引用
            if item.get("type") in {"message", "reasoning"}:
                item.pop("status", None)
            call_id = item.get("call_id")
            if isinstance(call_id, str) and len(call_id) > 64:
                item["call_id"] = hashlib.sha256(call_id.encode()).hexdigest()
        payload["input"] = native_input


OPENAI_BACKEND_CONFIG: ResponsesBackendConfig = _core.register(ResponsesBackendConfig(
    name=OPENAI_BACKEND,
    base_url=OPENAI_API_BASE,
    endpoint_path="/responses",
    label="openai",
    upstream_label="OpenAI",
    model_prefix_strip=("openai/",),
    store=False,
    forward_params={"include": "include"},
    consumed_params=frozenset({
        "reasoning_summary",
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
        "temperature",
        "top_p",
        "drop_params",
    }),
    payload_adapter=_payload_adapter,
    emit_reasoning=False,
    emit_reasoning_summary=True,
    preserve_response_items=True,
    preserve_message_order=True,
    use_proxy=True,  # api.openai.com 需代理
    missing_token_message="缺少 OpenAI API Key（请到「设置 → 模型」添加并填写你自己的 OpenAI 官方 API Key）",
    auth_expired_prefix="OpenAI API Key 鉴权失败，请到「设置 → 模型」检查或更换你的 API Key。上游响应：",
    chat_fallback_ok=False,
))


def is_openai_market_id(model_id: str) -> bool:
    """该 model id 是否 OpenAI 官方 API 直连（剥 owner 后看 market 前缀）。"""
    return market_id_of(str(model_id or "").strip()).startswith(OPENAI_MARKET_PREFIX)


__all__ = [
    "OPENAI_API_BASE",
    "OPENAI_BACKEND",
    "OPENAI_BACKEND_CONFIG",
    "OPENAI_MARKET_PREFIX",
    "is_openai_market_id",
]
