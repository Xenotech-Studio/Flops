"""
SIWC 本机 OpenAI 兼容网关 —— **仅供离线调试，生产路径已不再经过它**。

生产形态（2026-11-11 起）：协议转换搬进主进程，产品层 LLM seam 直接调
:func:`agent.llm_system.siwc_stream.open_siwc_stream`（见
``server._FlopsLLMStreamClient._siwc_stream`` 的后端分流）。litellm 不再被指向
``127.0.0.1:8791``，这个进程也不必常驻了。

保留它的理由：手上有个 OpenAI 兼容口，就能用 curl / 任意 SDK 单独验转换层
（``curl -s localhost:8791/v1/chat/completions -H 'Authorization: Bearer <access_token>' -d '{...}'``），
不必起整个 server。转换逻辑与生产**同源**——全在 ``siwc_stream``，本文件只剩 HTTP 外壳。

形态：
- 只绑 ``127.0.0.1``（默认端口 8791，见 :func:`proxy_port`）；它不做鉴权，令牌由调用方
  以 ``Authorization: Bearer <access_token>`` 逐请求携带，原样透传给 OpenAI。
  因此**绝不能对外监听**——任何能连上它的人都能拿自己的令牌借道。
- 出网走 :func:`agent.llm_system.proxy_config.get_proxy_url`（在 ``siwc_stream`` 里）。
- 无状态：不读 Redis、不碰令牌仓库（令牌的刷新/落库仍在 ``siwc_tokens``，由主进程负责）。

起法见 ``siwc_proxy_serve.py``。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, AsyncIterator, Dict, cast

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from agent.llm_system import siwc_tokens
from agent.llm_system.siwc_stream import (
    RESPONSES_ENDPOINT,
    SiwcUpstreamError,
    build_responses_payload,
    collect_chat_completion,
    convert_tool_choice,
    convert_tools,
    convert_usage,
    iter_chat_chunks,
    iter_responses_events,
    split_instructions_and_input,
    upstream_error_message,
)

logger = logging.getLogger(__name__)

#: 只绑本机环回地址。
PROXY_HOST = "127.0.0.1"
DEFAULT_PROXY_PORT = 8791

#: 旧名兼容：转换层异常已归 ``siwc_stream``（生产/调试同源）。
SiwcProxyUpstreamError = SiwcUpstreamError


def proxy_port() -> int:
    """代理端口：``FLOPS_SIWC_PROXY_PORT`` > ``config.SIWC_PROXY_PORT`` > 8791。"""
    raw = (os.getenv("FLOPS_SIWC_PROXY_PORT") or "").strip()
    if not raw:
        try:
            import config as _config

            raw = str(getattr(_config, "SIWC_PROXY_PORT", "") or "").strip()
        except ImportError:
            raw = ""
    if not raw:
        return DEFAULT_PROXY_PORT
    try:
        port = int(raw)
    except ValueError:
        logger.warning("[siwc_proxy] 端口配置非法（%r），回落 %d", raw, DEFAULT_PROXY_PORT)
        return DEFAULT_PROXY_PORT
    return port if 0 < port < 65536 else DEFAULT_PROXY_PORT


def proxy_api_base() -> str:
    """给 OpenAI 兼容客户端的 ``api_base``（带 ``/v1``）。调试用；生产不再指向这里。"""
    return f"http://{PROXY_HOST}:{proxy_port()}/v1"


# ── HTTP 层 ───────────────────────────────────────────────────────────────────
app = FastAPI(title="Flops SIWC Proxy", docs_url=None, redoc_url=None, openapi_url=None)


def _error_response(status_code: int, message: str, *, code: str = "siwc_proxy_error") -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": code, "code": code}},
    )


def _bearer_token(request: Request) -> str:
    raw = (request.headers.get("authorization") or "").strip()
    if raw.lower().startswith("bearer "):
        return raw[len("bearer ") :].strip()
    return ""


def _upstream_error_response(exc: SiwcUpstreamError) -> JSONResponse:
    """上游错误原样回传（状态码 + 响应体摘要）；文案与生产路径同源（401/403 点明授权失效）。"""
    logger.warning("[siwc_proxy] 上游拒绝 HTTP %s: %s", exc.status_code, exc.body)
    return _error_response(
        exc.status_code, upstream_error_message(exc), code="siwc_upstream_error"
    )


@app.get("/healthz")
async def healthz() -> Dict[str, Any]:
    """起没起、是不是本代理（启动脚本据此判断端口占用方是不是自己）。"""
    return {"ok": True, "service": "flops-siwc-proxy", "upstream": RESPONSES_ENDPOINT}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    token = _bearer_token(request)
    if not token:
        return _error_response(401, "缺少 Authorization: Bearer <ChatGPT access_token>")
    try:
        parsed = await request.json()
    except ValueError:
        return _error_response(400, "请求体不是合法 JSON")
    if not isinstance(parsed, dict):
        return _error_response(400, "请求体必须是 JSON 对象")
    body = cast(Dict[str, Any], parsed)
    if not str(body.get("model") or "").strip():
        return _error_response(400, "缺少 model")

    if body.get("stream") is not True:
        try:
            return JSONResponse(content=await collect_chat_completion(body, token))
        except SiwcProxyUpstreamError as exc:
            return _upstream_error_response(exc)
        except httpx.HTTPError as exc:
            return _error_response(502, f"连接 OpenAI 失败：{type(exc).__name__}: {exc}")

    # 流式：先把第一块取出来（上游状态码在首个事件之前就已确定），这样上游 4xx 还能
    # 回成正常的 HTTP 错误；一旦开始 StreamingResponse，状态码就改不了了。
    chunks = iter_chat_chunks(body, token)
    try:
        first = await chunks.__anext__()
    except SiwcProxyUpstreamError as exc:
        await chunks.aclose()
        return _upstream_error_response(exc)
    except httpx.HTTPError as exc:
        await chunks.aclose()
        return _error_response(502, f"连接 OpenAI 失败：{type(exc).__name__}: {exc}")
    except StopAsyncIteration:
        first = None

    async def sse() -> AsyncIterator[bytes]:
        try:
            if first is not None:
                yield _sse(first)
            async for piece in chunks:
                yield _sse(piece)
            yield b"data: [DONE]\n\n"
        finally:
            await chunks.aclose()

    return StreamingResponse(sse(), media_type="text/event-stream")


def _sse(chunk: Dict[str, Any]) -> bytes:
    return ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8")


@app.get("/v1/models")
async def list_models(request: Request) -> Response:
    """OpenAI 兼容的模型清单（直接问上游要，复用 ``siwc_tokens.fetch_models``）。"""
    token = _bearer_token(request)
    if not token:
        return _error_response(401, "缺少 Authorization: Bearer <ChatGPT access_token>")
    try:
        models = await asyncio.to_thread(siwc_tokens.fetch_models, token)
    except siwc_tokens.SiwcAuthExpired as exc:
        return _error_response(401, str(exc), code="siwc_upstream_error")
    except siwc_tokens.SiwcError as exc:
        return _error_response(502, str(exc), code="siwc_upstream_error")
    now = int(time.time())
    return JSONResponse(content={
        "object": "list",
        "data": [
            {"id": str(m.get("slug") or ""), "object": "model", "created": now, "owned_by": "openai"}
            for m in models
            if str(m.get("slug") or "").strip()
        ],
    })


__all__ = [
    "DEFAULT_PROXY_PORT",
    "PROXY_HOST",
    "RESPONSES_ENDPOINT",
    "SiwcProxyUpstreamError",
    "SiwcUpstreamError",
    "app",
    "build_responses_payload",
    "collect_chat_completion",
    "convert_tool_choice",
    "convert_tools",
    "convert_usage",
    "iter_chat_chunks",
    "iter_responses_events",
    "proxy_api_base",
    "proxy_port",
    "split_instructions_and_input",
]
