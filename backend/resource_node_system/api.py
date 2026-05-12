"""
OpenAI 兼容 HTTP 网关：/api/llm/v1/* → 经 WebSocket 下放到 Resource Node → 本地 Ollama。

供 LiteLLM 使用 api_base=.../api/llm/v1、model=openai/<ollama-model>。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from resource_node_system.manager import (
    ResourceNodeConnection,
    decode_stream_delta_b64,
    iter_chat_completion_sse_via_resource_node,
    proxy_http_via_connection,
    proxy_http_via_resource_node,
    resource_node_hub,
)

router = APIRouter(tags=["resource-node-llm"])

logger = logging.getLogger(__name__)

# 与 server._setup_resource_node_llm_access_file_logging 中使用同一名字
RESOURCE_NODE_LLM_ACCESS_LOGGER = "flops.resource_node_llm_access"
_resource_llm_access = logging.getLogger(RESOURCE_NODE_LLM_ACCESS_LOGGER)

# 管理端 / 内网诊断：在「多节点同名模型」时强制走指定 REGISTER 的 node_id（普通 LiteLLM 调用勿传）
ROUTE_RESOURCE_NODE_ID_HEADER = "X-Flops-Route-Resource-Node-Id"


def _gateway_key() -> str:
    return (os.getenv("FLOPS_RESOURCE_LLM_API_KEY") or "").strip()


async def _require_gateway_auth(request: Request) -> None:
    key = _gateway_key()
    if not key:
        return
    auth = (request.headers.get("Authorization") or "").strip()
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authorization Bearer required for /api/llm")
    token = auth[len("Bearer ") :].strip()
    if token != key:
        raise HTTPException(status_code=403, detail="Invalid gateway API key")


def _normalize_ollama_chat_body(body: Dict[str, Any]) -> Dict[str, Any]:
    """LiteLLM 会传 openai/ 前缀；Ollama OpenAI 兼容层通常期望裸模型名。是否 stream 原样透传。"""
    out = dict(body)
    m = out.get("model")
    if isinstance(m, str) and m.startswith("openai/"):
        out["model"] = m[len("openai/") :].strip() or m
    return out


def _sanitize_body_for_ollama_proxy(body: Any) -> Any:
    """
    Flops 主对话 chat_v2 经 LiteLLM 流式调用时通常带 tools/tool_choice；
    经 Resource Node 打 Ollama 时，部分版本/组合会异常或仅返回 error，表现为网关 502。
    默认去掉 tools 相关字段（可通过 FLOPS_RESOURCE_LLM_STRIP_TOOLS=0 关闭）。

    另：LiteLLM/OpenAI 新参数（max_completion_tokens、stream_options 等）Ollama 兼容层常不支持或行为不一，
    始终在转发前规范化/剥离，与是否保留 tools 无关。

    Thinking 模型（Qwen3 等）：把 OpenAI 风格的 ``reasoning_effort`` 翻译为 Ollama 的 ``think: bool``。
    - ``reasoning_effort`` 为 low/medium/high 时 → ``think: true``
    - ``reasoning_effort == "none"`` 时 → ``think: false``
    - 未传 ``reasoning_effort`` 时不改写，交给 Ollama 默认
    可设 ``FLOPS_RESOURCE_LLM_DISABLE_THINKING=1`` 强制关闭（不论上游传什么）。
    """
    if not isinstance(body, dict):
        return body
    out = dict(body)

    # Ollama OpenAI 兼容：多支持 max_tokens；max_completion_tokens 在部分版本会报错或需映射
    mct = out.get("max_completion_tokens")
    if mct is not None and out.get("max_tokens") is None:
        try:
            out["max_tokens"] = int(mct)
        except (TypeError, ValueError):
            pass
    if "max_completion_tokens" in out:
        del out["max_completion_tokens"]

    # 与 OpenRouter 等无关的 OpenAI 扩展字段，Ollama 侧常不需要且可能触发严格校验
    _always_strip = (
        "stream_options",
        "response_format",
        "metadata",
        "user",
        "service_tier",
        "store",
        "functions",
        "function_call",
        "web_search_options",
        "prediction",
        "logprobs",
        "top_logprobs",
    )
    _stripped_always: List[str] = []
    for k in _always_strip:
        if k in out:
            _stripped_always.append(k)
            del out[k]
    if _stripped_always:
        logger.info("[resource-node-llm] Ollama 代理已剥离字段: %s", _stripped_always)

    raw = (os.getenv("FLOPS_RESOURCE_LLM_STRIP_TOOLS") or "1").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return out
    removed: List[str] = []
    for k in ("tools", "tool_choice", "parallel_tool_calls", "modalities", "audio"):
        if k in out:
            removed.append(k)
            del out[k]
    if removed:
        logger.info("[resource-node-llm] Ollama 代理已剥离字段: %s（设 FLOPS_RESOURCE_LLM_STRIP_TOOLS=0 可保留）", removed)

    # 全局强制关闭（默认不强制）：仅当显式置 1/true 时，强行 think:false
    _force_off = (os.getenv("FLOPS_RESOURCE_LLM_DISABLE_THINKING") or "0").strip().lower()
    if _force_off in ("1", "true", "yes", "on"):
        out["think"] = False
        out.pop("reasoning_effort", None)
        return out

    # 把 OpenAI 风格的 reasoning_effort 翻译为 Ollama 的 think 字段；Ollama 不识别 reasoning_effort，需 pop
    _eff = str(out.get("reasoning_effort") or "").strip().lower()
    if _eff in ("low", "medium", "high"):
        out["think"] = True
        out.pop("reasoning_effort", None)
    elif _eff == "none":
        out["think"] = False
        out.pop("reasoning_effort", None)

    return out


def _payload_to_http_result(payload: Dict[str, Any]) -> tuple[int, Any]:
    err = payload.get("error")
    if err is not None and "status" not in payload:
        raise HTTPException(status_code=502, detail=str(err))
    # 勿用 (status or 502)：缺省 status 不等于上游 502，否则会把异常/空 payload 误标成 502
    if "status" not in payload or payload.get("status") is None:
        logger.error("[resource-node-llm] PROXY_RESPONSE 缺少 status: %s", payload)
        raise HTTPException(status_code=502, detail="Resource Node 返回不完整（无 HTTP status）")
    status = int(payload["status"])
    data = payload.get("data")
    return status, data


@router.websocket("/api/ws/resource-node")
async def resource_node_websocket(websocket: WebSocket) -> None:
    await websocket.accept()
    conn = ResourceNodeConnection(websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_json({"type": "ERROR", "message": "Invalid JSON"})
                continue
            mtype = msg.get("type")
            if mtype == "REGISTER":
                payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
                conn.node_id = str(payload.get("node_id") or "").strip() or "unknown"
                models = payload.get("models")
                conn.models = list(models) if isinstance(models, list) else []
                if not conn.added_to_hub:
                    await resource_node_hub.add(conn)
                    conn.added_to_hub = True
                await websocket.send_json({"type": "ACK", "status": "registered"})
                logger.info("[WS/resource-node] REGISTER node_id=%s models=%s", conn.node_id, conn.models)
            elif mtype == "PROXY_STREAM_DELTA":
                rid = msg.get("id")
                pl = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
                if rid is None:
                    continue
                chunk = decode_stream_delta_b64(pl)
                if chunk:
                    await resource_node_hub.stream_feed_delta(str(rid), chunk)
            elif mtype == "PROXY_STREAM_END":
                rid = msg.get("id")
                if rid is None:
                    continue
                await resource_node_hub.stream_end(str(rid))
            elif mtype == "PROXY_RESPONSE":
                rid = msg.get("id")
                if rid is None:
                    continue
                resource_node_hub.resolve_proxy_response(str(rid), msg.get("payload") if isinstance(msg.get("payload"), dict) else {})
            else:
                await websocket.send_json({"type": "ERROR", "message": f"Unknown type: {mtype}"})
    except WebSocketDisconnect:
        logger.info("[WS/resource-node] disconnected node_id=%s", conn.node_id)
    finally:
        await resource_node_hub.remove(conn)
        conn.added_to_hub = False


@router.post("/api/llm/v1/chat/completions")
async def llm_v1_chat_completions(request: Request) -> Any:
    await _require_gateway_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON body required")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON object required")

    want_stream = bool(body.get("stream"))
    forward_body = _sanitize_body_for_ollama_proxy(_normalize_ollama_chat_body(body))
    route_model = forward_body.get("model")
    _client = request.client.host if request.client else "-"
    _resource_llm_access.info(
        "POST /api/llm/v1/chat/completions stream=%s model=%s client=%s",
        want_stream,
        route_model,
        _client,
    )
    route_by = route_model if isinstance(route_model, str) and route_model.strip() else None
    route_node = (request.headers.get(ROUTE_RESOURCE_NODE_ID_HEADER) or "").strip() or None
    timeout_sec = float(os.getenv("FLOPS_RESOURCE_NODE_PROXY_TIMEOUT_SEC", "300"))

    if want_stream:

        async def _sse_gen():
            async for chunk in iter_chat_completion_sse_via_resource_node(
                method="POST",
                url_path="/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                body=forward_body,
                timeout_sec=timeout_sec,
                route_by_ollama_model=route_by,
                route_node_id=route_node,
            ):
                yield chunk

        return StreamingResponse(
            _sse_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    raw = await proxy_http_via_resource_node(
        method="POST",
        url_path="/v1/chat/completions",
        headers={"Content-Type": "application/json"},
        body=forward_body,
        timeout_sec=timeout_sec,
        route_by_ollama_model=route_by,
        route_node_id=route_node,
    )

    if raw.get("error") == "no_resource_node":
        raise HTTPException(status_code=503, detail=str(raw.get("message") or raw.get("error")))
    if raw.get("error") == "no_resource_node_for_model":
        raise HTTPException(status_code=503, detail=str(raw.get("message") or raw.get("error")))
    if raw.get("error") == "no_resource_node_for_model_and_node":
        raise HTTPException(status_code=503, detail=str(raw.get("message") or raw.get("error")))
    if raw.get("error") == "timeout":
        raise HTTPException(status_code=504, detail=str(raw.get("message") or raw.get("error")))

    status, data = _payload_to_http_result(raw)
    if status >= 400:
        return JSONResponse(status_code=status, content=data if isinstance(data, dict) else {"detail": data})

    return JSONResponse(status_code=status, content=data)


@router.get("/api/llm/v1/models")
async def llm_v1_models(request: Request) -> Any:
    await _require_gateway_auth(request)
    _client = request.client.host if request.client else "-"
    _resource_llm_access.info("GET /api/llm/v1/models client=%s", _client)
    conns = resource_node_hub.list_connections()
    if not conns:
        raise HTTPException(status_code=503, detail="没有已连接的 Resource Node")

    async def _fetch_models(c: ResourceNodeConnection) -> Dict[str, Any]:
        return await proxy_http_via_connection(
            c,
            method="GET",
            url_path="/v1/models",
            headers={},
            body=None,
            timeout_sec=60.0,
        )

    results: List[Any] = await asyncio.gather(*[_fetch_models(c) for c in conns], return_exceptions=True)

    merged_rows: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, r in enumerate(results):
        if isinstance(r, BaseException):
            logger.warning("[resource-node] GET /v1/models node_idx=%s failed: %s", idx, r)
            continue
        if not isinstance(r, dict):
            continue
        if r.get("error") == "timeout":
            logger.warning("[resource-node] GET /v1/models node_idx=%s timeout", idx)
            continue
        err = r.get("error")
        if err is not None and "status" not in r:
            logger.warning("[resource-node] GET /v1/models node_idx=%s error=%s", idx, err)
            continue
        if "status" not in r or r.get("status") is None:
            logger.warning("[resource-node] GET /v1/models node_idx=%s missing status", idx)
            continue
        status = int(r["status"])
        if status >= 400:
            continue
        data = r.get("data")
        if not isinstance(data, dict):
            continue
        for item in data.get("data") or []:
            if not isinstance(item, dict):
                continue
            mid = item.get("id")
            if isinstance(mid, str) and mid.strip() and mid not in seen_ids:
                seen_ids.add(mid)
                merged_rows.append(item)

    if not merged_rows:
        raise HTTPException(status_code=502, detail="所有 Resource Node 均未返回可用模型列表")

    return JSONResponse(status_code=200, content={"object": "list", "data": merged_rows})
