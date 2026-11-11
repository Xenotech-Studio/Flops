"""SIWC（Sign in with ChatGPT）的 **Responses 后端配置** + 旧名兼容壳。

协议转换核已泛化进 :mod:`agent.llm_system.responses_backend`（多供应商共用）；本文件
只剩两件事：

1. :data:`SIWC_BACKEND_CONFIG` —— SIWC 这一个上游的全部差异（端点 ``api.openai.com/v1``、
   Bearer 用 OAuth access_token、model 剥 ``openai/`` 前缀、强制 ``store:false``、出网走
   代理、授权失效文案）。**配置之外不含任何逻辑**；
2. 旧名兼容的薄封装 —— ``server.py``（生产 seam）与 ``siwc_proxy``（离线调试网关）历史上
   直接引用 ``iter_chat_chunks(body, token)`` 这类两参签名，这里把配置补上即可，调用方不动。

为什么 SIWC 必须走 Responses：OAuth 令牌只开放 ``POST /v1/responses``
（scope ``chatgpt.tokens.use.direct``），没有 chat/completions 可退 —— 故配置里
``chat_fallback_ok=False``。
"""
from __future__ import annotations

from typing import Any, AsyncGenerator, AsyncIterator, Dict, List, Mapping, Tuple

from flops_agent.entities.contracts import StreamChunk

from agent.llm_system import responses_backend as _core
from agent.llm_system import siwc_tokens
from agent.llm_system.responses_backend import (
    FLOPS_BACKEND_KWARG,
    ResponsesBackendConfig,
    ResponsesUpstreamError,
    convert_tool_choice,
    convert_tools,
    convert_usage,
    split_instructions_and_input,
)

#: 本后端的 sentinel 值（写进 completion kwargs 的 ``flops_backend``）。
SIWC_BACKEND = "siwc"

#: 令牌失效时的门槛文案（与 ``auxiliary_model.SIWC_AUTH_EXPIRED_MESSAGE`` 同口径）。
_AUTH_EXPIRED_PREFIX = "ChatGPT 订阅授权已失效，请到「设置 → 模型」重新登录 ChatGPT。上游响应："

SIWC_BACKEND_CONFIG: ResponsesBackendConfig = _core.register(ResponsesBackendConfig(
    name=SIWC_BACKEND,
    base_url=siwc_tokens.API_BASE,
    endpoint_path="/responses",
    label="siwc",
    upstream_label="OpenAI",
    # market id ``siwc/<slug>`` 在 get_litellm_model_and_kwargs 里已改写成 ``openai/<slug>``。
    model_prefix_strip=("openai/",),
    store=False,
    # OpenAI 的 Responses 对未知参数直接 400：一个都不透传（温度 / max_tokens 等全剥）。
    forward_params={},
    # OpenAI 不发 response.reasoning_text.delta（思考只给 summary / encrypted），不开这条分支。
    emit_reasoning=False,
    legacy_stream_errors=True,  # 泛化前的流中失败行为保持不变
    use_proxy=True,  # api.openai.com 需代理
    missing_token_message="缺少 ChatGPT access_token（请到「设置 → 模型」重新登录 ChatGPT）",
    auth_expired_prefix=_AUTH_EXPIRED_PREFIX,
    chat_fallback_ok=False,  # OAuth 令牌没有 chat/completions 可退
))

#: 旧名兼容（``siwc_proxy`` 的 /healthz 回显用）。
RESPONSES_ENDPOINT = SIWC_BACKEND_CONFIG.endpoint

#: 旧名兼容：异常类型已归通用层（``isinstance`` 判定不受影响，是同一个类）。
SiwcUpstreamError = ResponsesUpstreamError


def upstream_error_message(exc: ResponsesUpstreamError) -> str:
    """上游错误 → 给用户看的文案；401/403 额外点明是授权失效（要重走 OAuth，不是填 key）。"""
    return _core.upstream_error_message(exc, SIWC_BACKEND_CONFIG)


def build_responses_payload(body: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Chat Completions 请求体 → ``(Responses 请求体, 被剥掉的参数名)``。"""
    return _core.build_responses_payload(body, SIWC_BACKEND_CONFIG)


def iter_responses_events(
    payload: Dict[str, Any], access_token: str
) -> AsyncGenerator[Dict[str, Any], None]:
    """发一次流式 ``POST /v1/responses``，逐个 yield 解析后的事件对象。"""
    return _core.iter_responses_events(payload, access_token, SIWC_BACKEND_CONFIG)


def iter_chat_chunks(
    body: Dict[str, Any], access_token: str
) -> AsyncGenerator[Dict[str, Any], None]:
    """Chat 请求体 → ``chat.completion.chunk`` 序列（最后一块带 usage，无 ``[DONE]``）。"""
    return _core.iter_chat_chunks(body, access_token, SIWC_BACKEND_CONFIG)


async def collect_chat_completion(body: Dict[str, Any], access_token: str) -> Dict[str, Any]:
    """``stream:false`` 的请求：内部仍走流式，聚合成普通 ``chat.completion`` 响应。"""
    return await _core.collect_chat_completion(body, access_token, SIWC_BACKEND_CONFIG)


def is_siwc_completion_kwargs(kwargs: Mapping[str, Any]) -> bool:
    """这份 completion kwargs 是否该走 SIWC 后端（看 :data:`FLOPS_BACKEND_KWARG` sentinel）。"""
    return str(kwargs.get(FLOPS_BACKEND_KWARG) or "") == SIWC_BACKEND


async def open_siwc_stream(**completion_kwargs: Any) -> AsyncIterator[StreamChunk]:
    """SIWC 后端的流式补全（见 :func:`responses_backend.open_responses_stream`）。"""
    return await _core.open_responses_stream(SIWC_BACKEND_CONFIG, **completion_kwargs)


__all__ = [
    "FLOPS_BACKEND_KWARG",
    "RESPONSES_ENDPOINT",
    "SIWC_BACKEND",
    "SIWC_BACKEND_CONFIG",
    "SiwcUpstreamError",
    "build_responses_payload",
    "collect_chat_completion",
    "convert_tool_choice",
    "convert_tools",
    "convert_usage",
    "is_siwc_completion_kwargs",
    "iter_chat_chunks",
    "iter_responses_events",
    "open_siwc_stream",
    "split_instructions_and_input",
    "upstream_error_message",
]
