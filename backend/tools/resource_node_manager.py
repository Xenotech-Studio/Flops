"""
Resource Node WebSocket 连接管理与经节点到本地 Ollama 的 HTTP 代理（服务端侧）。

Electron 端主动连 /api/ws/resource-node；HTTP /api/llm/v1/* 由 LiteLLM 以 OpenAI 兼容方式调用，
再通过 PROXY_REQUEST 下发到已注册的节点。多节点时按请求中的 Ollama 模型名路由到持有该模型的节点。
支持 chat completions 真流式：PROXY_STREAM_DELTA / PROXY_STREAM_END，由请求体 stream 决定。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import WebSocket

logger = logging.getLogger(__name__)


def canonical_ollama_model_name(model: Optional[str]) -> str:
    """统一 openai/、flops/ 前缀与空白，便于与 REGISTER 上报的 Ollama tag 比对。"""
    x = str(model or "").strip()
    for p in ("openai/", "flops/"):
        if x.startswith(p):
            x = x[len(p) :].strip()
    return x


class ResourceNodeConnection:
    def __init__(self, websocket: WebSocket) -> None:
        self.ws = websocket
        self.node_id: str = ""
        self.models: List[str] = []
        self.added_to_hub: bool = False
        self._send_lock = asyncio.Lock()

    async def send_json(self, data: Dict[str, Any]) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(data, ensure_ascii=False))


class ProxyStreamSession:
    """单路 PROXY 流式响应：字节块经队列送达 HTTP StreamingResponse。"""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue()
        self.terminal_payload: Optional[Dict[str, Any]] = None


class ResourceNodeHub:
    """维护已 REGISTER 的节点与 PROXY 请求的 Future / 流式会话表。"""

    def __init__(self) -> None:
        self._connections: List[ResourceNodeConnection] = []
        self._conn_lock = threading.RLock()
        self._pending: Dict[str, asyncio.Future] = {}
        self._stream_sessions: Dict[str, ProxyStreamSession] = {}

    async def add(self, conn: ResourceNodeConnection) -> None:
        with self._conn_lock:
            self._connections.append(conn)

    async def remove(self, conn: ResourceNodeConnection) -> None:
        with self._conn_lock:
            if conn in self._connections:
                self._connections.remove(conn)

    def list_connections(self) -> List[ResourceNodeConnection]:
        with self._conn_lock:
            return list(self._connections)

    def first_connection(self) -> Optional[ResourceNodeConnection]:
        with self._conn_lock:
            return self._connections[0] if self._connections else None

    async def pick_connection(self) -> Optional[ResourceNodeConnection]:
        return self.first_connection()

    def pick_connection_for_ollama_model(
        self, model: Optional[str], node_id: Optional[str] = None
    ) -> Optional[ResourceNodeConnection]:
        """
        按 Ollama 模型名选择节点：在任一 conn.models 的规范名与 target 一致时返回该连接。
        model 为空时返回第一个连接（与旧行为一致）。
        若传入 node_id（非空），则必须在**该** REGISTER 连接上也能匹配 model，否则返回 None。
        """
        target = canonical_ollama_model_name(model)
        want_node = (node_id or "").strip()
        with self._conn_lock:
            conns = list(self._connections)
        if not conns:
            return None

        def _conn_has_model(c: ResourceNodeConnection) -> bool:
            if not target:
                return True
            for raw in c.models or []:
                if canonical_ollama_model_name(raw) == target:
                    return True
            return False

        if want_node:
            for c in conns:
                nid = (c.node_id or "").strip() or "unknown"
                if nid != want_node:
                    continue
                if _conn_has_model(c):
                    return c
            return None

        if not target:
            return conns[0]
        for c in conns:
            if _conn_has_model(c):
                return c
        return None

    def snapshot_connected_nodes(self) -> List[Dict[str, Any]]:
        """
        管理端只读快照：当前仍挂在 hub 上的 Resource Node（REGISTER 后的 node_id / models）。
        不暴露 WebSocket 对象，仅 JSON 可序列化字段。
        """
        with self._conn_lock:
            conns = list(self._connections)
        rows: List[Dict[str, Any]] = []
        for idx, c in enumerate(conns):
            models_raw = c.models or []
            models = [str(m).strip() for m in models_raw if str(m).strip()]
            rows.append(
                {
                    "index": idx,
                    "node_id": (c.node_id or "").strip() or "unknown",
                    "models": models,
                }
            )
        return rows

    def get_flops_model_union(self) -> List[str]:
        """
        所有已连接节点上报的 Ollama 模型并集，规范为 flops/<name>，去重后排序。
        供同步上下文（如 /api/models/config）读取；与 WS 协程用同一把锁保证可见性。
        """
        with self._conn_lock:
            conns = list(self._connections)
        seen: set[str] = set()
        ordered: List[str] = []
        for c in conns:
            for raw in c.models or []:
                name = str(raw).strip()
                if not name:
                    continue
                mid = name if name.startswith("flops/") else f"flops/{name}"
                if mid not in seen:
                    seen.add(mid)
                    ordered.append(mid)
        ordered.sort()
        return ordered

    def register_pending(self, req_id: str, fut: asyncio.Future) -> None:
        self._pending[req_id] = fut

    def resolve_proxy_response(self, req_id: str, payload: Dict[str, Any]) -> None:
        if req_id in self._stream_sessions:
            sess = self._stream_sessions.get(req_id)
            if sess is not None:
                sess.terminal_payload = dict(payload) if isinstance(payload, dict) else {"error": str(payload)}
                try:
                    sess.queue.put_nowait(None)
                except Exception:
                    pass
            return
        fut = self._pending.pop(req_id, None)
        if fut is None:
            logger.warning("[resource-node] PROXY_RESPONSE for unknown id=%s", req_id)
            return
        if not fut.done():
            fut.set_result(payload)

    def abandon_pending(self, req_id: str) -> None:
        self._pending.pop(req_id, None)

    def register_stream_session(self, req_id: str) -> ProxyStreamSession:
        sess = ProxyStreamSession()
        self._stream_sessions[req_id] = sess
        return sess

    def has_stream_session(self, req_id: str) -> bool:
        return req_id in self._stream_sessions

    async def stream_feed_delta(self, req_id: str, chunk: bytes) -> None:
        sess = self._stream_sessions.get(req_id)
        if sess is None:
            return
        await sess.queue.put(chunk)

    async def stream_end(self, req_id: str) -> None:
        sess = self._stream_sessions.pop(req_id, None)
        if sess is None:
            return
        await sess.queue.put(None)

    def abandon_stream_session(self, req_id: str) -> None:
        self._stream_sessions.pop(req_id, None)


resource_node_hub = ResourceNodeHub()


async def proxy_http_via_connection(
    conn: ResourceNodeConnection,
    *,
    method: str,
    url_path: str,
    headers: Optional[Dict[str, Any]],
    body: Any,
    timeout_sec: float = 300.0,
) -> Dict[str, Any]:
    """向指定 Resource Node 发 PROXY_REQUEST（非流式），等待 PROXY_RESPONSE。"""
    req_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    resource_node_hub.register_pending(req_id, fut)

    try:
        await conn.send_json(
            {
                "type": "PROXY_REQUEST",
                "id": req_id,
                "payload": {
                    "method": method.upper(),
                    "url": url_path,
                    "headers": headers or {},
                    "body": body,
                    "stream": False,
                },
            }
        )
        return await asyncio.wait_for(fut, timeout=timeout_sec)
    except asyncio.TimeoutError:
        resource_node_hub.abandon_pending(req_id)
        return {"error": "timeout", "message": "Resource Node 响应超时"}
    finally:
        resource_node_hub.abandon_pending(req_id)


def _pick_conn_for_proxy(
    route_by_ollama_model: Optional[str],
    route_node_id: Optional[str] = None,
) -> tuple[Optional[ResourceNodeConnection], Optional[Dict[str, Any]]]:
    want_node = (route_node_id or "").strip()
    if route_by_ollama_model and str(route_by_ollama_model).strip():
        conn = resource_node_hub.pick_connection_for_ollama_model(route_by_ollama_model, want_node or None)
        if conn is None:
            if not resource_node_hub.list_connections():
                return None, {"error": "no_resource_node", "message": "没有已连接的 Resource Node"}
            if want_node:
                return None, {
                    "error": "no_resource_node_for_model_and_node",
                    "message": (
                        f"未找到 node_id={want_node} 且持有该模型的 Resource Node；"
                        "请确认该节点已连接并上报此模型 tag"
                    ),
                    "model": canonical_ollama_model_name(route_by_ollama_model) or route_by_ollama_model,
                    "node_id": want_node,
                }
            return None, {
                "error": "no_resource_node_for_model",
                "message": "没有持有该模型的 Resource Node（请确认节点已上报 /api/tags 中的同名模型）",
                "model": canonical_ollama_model_name(route_by_ollama_model) or route_by_ollama_model,
            }
        return conn, None
    conn = resource_node_hub.first_connection()
    if conn is None:
        return None, {"error": "no_resource_node", "message": "没有已连接的 Resource Node"}
    return conn, None


async def proxy_http_via_resource_node(
    *,
    method: str,
    url_path: str,
    headers: Optional[Dict[str, Any]],
    body: Any,
    timeout_sec: float = 300.0,
    route_by_ollama_model: Optional[str] = None,
    route_node_id: Optional[str] = None,
) -> Dict[str, Any]:
    conn, err = _pick_conn_for_proxy(route_by_ollama_model, route_node_id)
    if err is not None:
        return err
    assert conn is not None
    return await proxy_http_via_connection(
        conn,
        method=method,
        url_path=url_path,
        headers=headers,
        body=body,
        timeout_sec=timeout_sec,
    )


async def iter_chat_completion_sse_via_resource_node(
    *,
    method: str,
    url_path: str,
    headers: Optional[Dict[str, Any]],
    body: Any,
    timeout_sec: float,
    route_by_ollama_model: Optional[str],
    route_node_id: Optional[str] = None,
) -> AsyncIterator[bytes]:
    """
    向 Resource Node 发流式 PROXY_REQUEST（payload.stream=true），将节点上送的 SSE 字节原样迭代给调用方。
    须在 FastAPI 收到首个 yield 前通过首包判断错误（以便返回非 200）。
    """
    conn, err = _pick_conn_for_proxy(route_by_ollama_model, route_node_id)
    if err is not None:
        from fastapi import HTTPException

        code = 503 if err.get("error") in (
            "no_resource_node",
            "no_resource_node_for_model",
            "no_resource_node_for_model_and_node",
        ) else 502
        raise HTTPException(status_code=code, detail=str(err.get("message") or err.get("error")))
    assert conn is not None

    req_id = str(uuid.uuid4())
    sess = resource_node_hub.register_stream_session(req_id)
    try:
        await conn.send_json(
            {
                "type": "PROXY_REQUEST",
                "id": req_id,
                "payload": {
                    "method": method.upper(),
                    "url": url_path,
                    "headers": headers or {},
                    "body": body,
                    "stream": True,
                },
            }
        )
        while True:
            try:
                item = await asyncio.wait_for(sess.queue.get(), timeout=timeout_sec)
            except asyncio.TimeoutError:
                from fastapi import HTTPException

                raise HTTPException(status_code=504, detail="Resource Node 流式响应超时") from None
            if item is None:
                tp = sess.terminal_payload
                if tp is not None:
                    errm = tp.get("error")
                    if errm is not None and "status" not in tp:
                        from fastapi import HTTPException

                        logger.error(
                            "[resource-node] 流式结束且仅有 error（无 status），通常为本机 Ollama 不可达或流中断: %s",
                            errm,
                        )
                        raise HTTPException(status_code=502, detail=str(errm))
                    # 仅当显式带 status 时才按 HTTP 错误处理；勿用 (status or 502)，否则缺字段会误变成 502
                    if "status" in tp and tp.get("status") is not None:
                        st = int(tp["status"])
                        if st >= 400:
                            from fastapi import HTTPException

                            data = tp.get("data")
                            raise HTTPException(
                                status_code=st,
                                detail=data if isinstance(data, (dict, str)) else str(data),
                            )
                break
            yield item
    finally:
        resource_node_hub.abandon_stream_session(req_id)


def decode_stream_delta_b64(payload: Dict[str, Any]) -> bytes:
    b64 = payload.get("b64")
    if not isinstance(b64, str) or not b64.strip():
        return b""
    try:
        return base64.standard_b64decode(b64.encode("ascii"))
    except Exception:
        return b""
