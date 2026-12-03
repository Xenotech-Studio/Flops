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
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, List, Optional, cast

from fastapi import WebSocket

logger = logging.getLogger(__name__)


def canonical_ollama_model_name(model: Optional[str]) -> str:
    """统一 openai/、flops/ 前缀与空白，便于与 REGISTER 上报的 Ollama tag 比对。"""
    x = str(model or "").strip()
    for p in ("openai/", "flops/"):
        if x.startswith(p):
            x = x[len(p) :].strip()
    return x


def registered_model_name(raw: Any) -> str:
    """从 REGISTER 的 models 单项取模型名，**两种形态都认**（协议 §2.4）：

    - 老形态 v1：``"qwen3:8b"``（裸字符串）
    - 新形态 v1.1：``{"name": "qwen3:8b", "context_length": 20480, "size": 1234}``

    取不到名字返回空串。所有消费 conn.models 的地方都必须过这个函数——直接 str(raw) 会把
    dict 变成 ``"{'name': ...}"``，模型路由静默失配（= 本地模型整体不可用）。
    """
    if isinstance(raw, dict):
        raw = cast(Dict[str, Any], raw)
        return str(raw.get("name") or raw.get("model") or "").strip()
    return str(raw or "").strip()


def registered_model_context_length(raw: Any) -> Optional[int]:
    """从 REGISTER 的 models 单项取上报窗口（token）；老形态 / 缺字段 / 非正数一律 None。"""
    if not isinstance(raw, dict):
        return None
    raw = cast(Dict[str, Any], raw)
    v = raw.get("context_length")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return int(v) if v > 0 else None


class ResourceNodeConnection:
    def __init__(self, websocket: WebSocket) -> None:
        self.ws = websocket
        self.node_id: str = ""
        #: 上报的模型名（**已归一为 str**，无论节点发的是老 string[] 还是新 object[]）。
        #: 下游路由/并集全部按名字工作，元数据另存 model_context_lengths。
        self.models: List[str] = []
        #: 模型名 → 该节点上报的实际服务窗口（token）。老节点 / 探测失败的模型不在表内。
        self.model_context_lengths: Dict[str, int] = {}
        self.added_to_hub: bool = False
        self._send_lock = asyncio.Lock()
        # Phase 0（路线乙）：鉴权/归属。auth 帧成功后填充 user_id；legacy 匿名节点保持空串。
        # 契约见 FlopsResourceNode/docs/ws-auth-protocol.md @ v1。
        self.user_id: str = ""
        self.node_name: str = ""
        self.capabilities: List[str] = []
        #: 被同 (user_id, node_id) 的新连接顶替时置 True——finally 清理块据此跳过
        #: mark_resource_node_offline，避免旧连接的迟到 disconnect 把刚上线的新连接冲成 offline。
        self.superseded: bool = False

    @property
    def is_authed(self) -> bool:
        return bool(self.user_id)

    def apply_registered_models(self, raw_models: Any) -> None:
        """吃下 REGISTER 的 models 字段，拆成「名字列表 + 窗口表」。协议 §2.4，两种形态兼容。

        整表替换而非合并：models 是节点的**当前**全量快照（用户关掉某模型后它就该消失），
        窗口表跟着一起换，免得留下已下线模型的陈旧窗口。
        """
        items: List[Any] = cast(List[Any], raw_models) if isinstance(raw_models, list) else []
        names: List[str] = []
        ctx: Dict[str, int] = {}
        for raw in items:
            name = registered_model_name(raw)
            if not name:
                continue
            names.append(name)
            cl = registered_model_context_length(raw)
            if cl:
                ctx[name] = cl
        self.models = names
        self.model_context_lengths = ctx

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
        self._pending: Dict[str, "asyncio.Future[Dict[str, Any]]"] = {}
        self._stream_sessions: Dict[str, ProxyStreamSession] = {}

    async def add(self, conn: ResourceNodeConnection) -> None:
        with self._conn_lock:
            self._connections.append(conn)

    async def evict_duplicate_authed_node(self, keep: ResourceNodeConnection) -> None:
        """REGISTER/auth 时顶掉同一 (user_id, node_id) 的旧连接——服务端没能及时发现旧连接已死
        （网络中断/客户端未走正常关闭）时，旧的僵尸连接会一直挂在 hub 上，新连接一来就形成
        「同一 node_id 出现两次」，按能力收集节点时炸出 ambiguous_resource_node。

        只对已鉴权连接生效：匿名 legacy 节点 node_id 可能是共享的 "unknown" 占位符，
        误挂在一起的话会跨用户误杀不相关连接。
        """
        node_id = (keep.node_id or "").strip()
        if not keep.is_authed or not node_id or node_id == "unknown":
            return
        with self._conn_lock:
            stale = [
                c
                for c in self._connections
                if c is not keep and c.user_id == keep.user_id and (c.node_id or "").strip() == node_id
            ]
            for c in stale:
                self._connections.remove(c)
        for c in stale:
            c.superseded = True
            try:
                await c.ws.close(code=4409)
            except Exception:
                pass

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
                if canonical_ollama_model_name(registered_model_name(raw)) == target:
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

    def list_online_nodes_for_user(self, user_id: str) -> List[Dict[str, Any]]:
        """当前用户在线（活连接）的资源节点摘要，供工具可见性/能力并集用。
        以内存活连接为准（真正能发帧的），只取已鉴权连接。"""
        if not user_id:
            return []
        with self._conn_lock:
            conns = list(self._connections)
        rows: List[Dict[str, Any]] = []
        for c in conns:
            if not c.user_id or c.user_id != user_id:
                continue
            rows.append(
                {
                    "node_id": (c.node_id or "").strip() or "unknown",
                    "node_name": c.node_name or "",
                    "capabilities": list(c.capabilities or []),
                }
            )
        return rows

    def pick_connection_for_user_capability(
        self, user_id: str, capability: str, node_id: Optional[str] = None
    ) -> tuple[Optional["ResourceNodeConnection"], Optional[Dict[str, Any]]]:
        """选出「属于 user_id、且 capabilities 含 capability」的活连接。
        - node_id 指定：必须命中该节点且具备该能力，否则错误。
        - 未指定：唯一匹配→用之；多个→歧义拒绝（要求显式 node_id）；无→错误。
        返回 (conn, err)；err 为 None 表示成功。契约 §8。"""
        want_node = (node_id or "").strip()
        with self._conn_lock:
            conns = list(self._connections)
        matched = [
            c
            for c in conns
            if c.user_id == user_id and capability in (c.capabilities or [])
        ]
        if want_node:
            for c in matched:
                if (c.node_id or "").strip() == want_node:
                    return c, None
            return None, {
                "error": "resource_node_not_found_for_capability_and_node",
                "message": f"未找到 node_id={want_node} 且具备能力 {capability} 的在线资源节点",
                "capability": capability,
                "node_id": want_node,
            }
        if not matched:
            return None, {
                "error": "no_resource_node_with_capability",
                "message": f"当前用户没有在线且具备能力 {capability} 的资源节点",
                "capability": capability,
            }
        if len(matched) > 1:
            return None, {
                "error": "ambiguous_resource_node",
                "message": f"多个资源节点具备能力 {capability}，请用 node_id 指定其一",
                "capability": capability,
                "node_ids": [(c.node_id or "").strip() or "unknown" for c in matched],
            }
        return matched[0], None

    def resolve_invoke_result(self, req_id: str, payload: Dict[str, Any]) -> None:
        """节点回 INVOKE_RESULT 时兑现 pending future（契约 §8）。"""
        fut = self._pending.pop(req_id, None)
        if fut is None:
            logger.warning("[resource-node] INVOKE_RESULT for unknown id=%s", req_id)
            return
        if not fut.done():
            # payload 来自节点经 WebSocket 上送的 INVOKE_RESULT 帧，类型标注是契约、非运行时保证——
            # 对端可能发来非法结构，isinstance 是真实防御，非冗余
            fut.set_result(payload if isinstance(payload, dict) else {"ok": False, "error": {"code": "exec_failed", "message": "malformed INVOKE_RESULT"}})  # pyright: ignore[reportUnnecessaryIsInstance]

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
            models = [registered_model_name(m) for m in models_raw]
            models = [m for m in models if m]
            rows.append(
                {
                    "index": idx,
                    "node_id": (c.node_id or "").strip() or "unknown",
                    "models": models,
                    # 该节点上报的实际服务窗口（模型名 → token）；老节点为空 dict
                    "model_context_lengths": dict(c.model_context_lengths or {}),
                }
            )
        return rows

    def get_flops_model_union(self) -> List[str]:
        """
        所有已连接节点上报的 Ollama 模型并集，规范为 flops/<name>，去重后排序。
        供同步上下文（如 /api/models/config）读取；与 WS 协程用同一把锁保证可见性。
        models 单项两种形态都认（string / {name,...}），见 registered_model_name。
        """
        with self._conn_lock:
            conns = list(self._connections)
        seen: set[str] = set()
        ordered: List[str] = []
        for c in conns:
            for raw in c.models or []:
                name = registered_model_name(raw)
                if not name:
                    continue
                mid = name if name.startswith("flops/") else f"flops/{name}"
                if mid not in seen:
                    seen.add(mid)
                    ordered.append(mid)
        ordered.sort()
        return ordered

    def get_flops_model_context_length(self, model: Optional[str]) -> Optional[int]:
        """某个 flops 模型的**节点上报**实际服务窗口（token）；无节点上报则 None。

        多节点持有同名 tag 且窗口不一致时取**最小值**：请求可能被路由到任一节点，按最小的
        算才不会在窗口小的那台上超限（低估只是早点压缩，高估直接截断/报错）。
        供 helpers.model_config.node_reported_context_window 走优先级链时读取。
        """
        target = canonical_ollama_model_name(model)
        if not target:
            return None
        with self._conn_lock:
            conns = list(self._connections)
        best: Optional[int] = None
        for c in conns:
            for name, cl in (c.model_context_lengths or {}).items():
                if canonical_ollama_model_name(name) != target:
                    continue
                if cl > 0 and (best is None or cl < best):
                    best = cl
        return best

    def register_pending(self, req_id: str, fut: "asyncio.Future[Dict[str, Any]]") -> None:
        self._pending[req_id] = fut

    def resolve_proxy_response(self, req_id: str, payload: Dict[str, Any]) -> None:
        if req_id in self._stream_sessions:
            sess = self._stream_sessions.get(req_id)
            if sess is not None:
                # payload 来自节点经 WebSocket 上送的 PROXY_RESPONSE 帧，isinstance 是真实防御
                sess.terminal_payload = dict(payload) if isinstance(payload, dict) else {"error": str(payload)}  # pyright: ignore[reportUnnecessaryIsInstance]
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


# =====================================================================
# Phase 0（路线乙）：资源节点归属注册（user 命名空间，Redis）
# 键结构（对齐 executor 的 local_executor:{user_id}:{device_id}）：
#   resource_node:{user_id}:{node_id}  → JSON（node_id/node_name/user_id/capabilities/
#                                              models/status/ws_connected/last_seen/...）
#   resource_nodes:{user_id}           → SADD node_id（按用户列节点）
# 契约见 FlopsResourceNode/docs/ws-auth-protocol.md @ v1。
# redis_user 以鸭子类型传入（与 app.state.redis_user 同一个 db=7 句柄），本模块不硬依赖 redis。
# =====================================================================


def _rn_key(user_id: str, node_id: str) -> str:
    return f"resource_node:{user_id}:{node_id}"


def _rn_set_key(user_id: str) -> str:
    return f"resource_nodes:{user_id}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def register_resource_node_redis(redis_user: Any, conn: "ResourceNodeConnection") -> None:
    """auth 成功且收到 REGISTER 后，把节点写入 user 命名空间。刷新（每 60s REGISTER）也走这里，
    保留首次 registered_at。仅对已鉴权连接调用。"""
    if redis_user is None or not conn.user_id or not conn.node_id:
        return
    key = _rn_key(conn.user_id, conn.node_id)
    now = _now_iso()
    registered_at = now
    try:
        prev_raw = redis_user.get(key)
        if prev_raw:
            prev = json.loads(prev_raw)
            if isinstance(prev, dict):
                prev = cast(Dict[str, Any], prev)
                if prev.get("registered_at"):
                    registered_at = str(prev.get("registered_at"))
    except Exception:
        pass
    data = {
        "node_id": conn.node_id,
        "node_name": conn.node_name or "",
        "user_id": conn.user_id,
        "capabilities": list(conn.capabilities or []),
        "models": list(conn.models or []),
        # 节点上报的实际服务窗口（模型名 → token）。老节点上报 string[] 时为空 dict。
        "model_context_lengths": dict(conn.model_context_lengths or {}),
        "status": "online",
        "ws_connected": True,
        "last_seen": now,
        "updated_at": now,
        "registered_at": registered_at,
    }
    try:
        redis_user.set(key, json.dumps(data, ensure_ascii=False))
        redis_user.sadd(_rn_set_key(conn.user_id), conn.node_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("[resource-node] register_resource_node_redis failed node_id=%s: %s", conn.node_id, e)


def mark_resource_node_offline(redis_user: Any, user_id: str, node_id: str) -> None:
    """断线时把 ws_connected 置 false（不删键，保留离线记录）。"""
    if redis_user is None or not user_id or not node_id:
        return
    key = _rn_key(user_id, node_id)
    now = _now_iso()
    try:
        raw = redis_user.get(key)
        data: Dict[str, Any] = json.loads(raw) if raw else {}
        # json.loads 静态标注是契约，实际存的 redis 值可能不是合法 dict（脏数据/写坏），运行时防御非冗余
        if not isinstance(data, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
            data = {}
    except Exception:
        data = {}
    data.update(
        {
            "node_id": node_id,
            "user_id": user_id,
            "status": "offline",
            "ws_connected": False,
            "updated_at": now,
        }
    )
    try:
        redis_user.set(key, json.dumps(data, ensure_ascii=False))
    except Exception as e:  # noqa: BLE001
        logger.warning("[resource-node] mark_resource_node_offline failed node_id=%s: %s", node_id, e)


_MGET_CHUNK_SIZE = 500
_READ_ERROR = object()


def _mget_values(redis_user: Any, keys: List[str]) -> List[Any]:
    """批量读取多个键；若 duck-typed redis_user 无 mget 或单批 mget 异常，回退逐键 get 并用哨兵标记读取异常。"""
    if not keys:
        return []
    mget = getattr(redis_user, "mget", None)
    use_mget = callable(mget)
    out: List[Any] = []
    for start in range(0, len(keys), _MGET_CHUNK_SIZE):
        chunk = keys[start : start + _MGET_CHUNK_SIZE]
        if use_mget:
            try:
                vals = cast(List[Any] | tuple[Any, ...] | None, mget(chunk))
                if isinstance(vals, (list, tuple)) and len(vals) == len(chunk):
                    out.extend(vals)
                    continue
            except Exception:
                pass
        for key in chunk:
            try:
                out.append(redis_user.get(key))
            except Exception:
                out.append(_READ_ERROR)
    return out


def list_user_resource_nodes(redis_user: Any, user_id: str) -> List[Dict[str, Any]]:
    """按 user_id 列出该用户注册过的资源节点（含离线）。供 GET /api/resource-node/mine。"""
    if redis_user is None or not user_id:
        return []
    try:
        members: List[Any] = redis_user.smembers(_rn_set_key(user_id)) or []
    except Exception:
        return []
    if not members:
        return []
    node_ids = [m.decode("utf-8") if isinstance(m, (bytes, bytearray)) else str(m) for m in members]
    keys = [_rn_key(user_id, nid) for nid in node_ids]
    raw_values = _mget_values(redis_user, keys)
    rows: List[Dict[str, Any]] = []
    for node_id, raw in zip(node_ids, raw_values):
        if raw is _READ_ERROR:
            continue
        if not raw:
            # 集合里有但主键丢了（TTL/清理）：给一个最小占位，方便前端察觉
            rows.append({"node_id": node_id, "user_id": user_id, "status": "unknown", "ws_connected": False})
            continue
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                rows.append(cast(Dict[str, Any], data))
        except Exception:
            continue
    rows.sort(key=lambda r: str(r.get("node_id") or ""))
    return rows


def list_online_resource_nodes(user_id: str) -> List[Dict[str, Any]]:
    """当前用户在线（活连接、已鉴权）资源节点摘要（含 capabilities）。供工具可见性/路由。"""
    try:
        return resource_node_hub.list_online_nodes_for_user(user_id)
    except Exception:
        return []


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
    fut: "asyncio.Future[Dict[str, Any]]" = loop.create_future()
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


async def invoke_via_resource_node(
    conn: "ResourceNodeConnection",
    *,
    capability: str,
    action: str,
    args: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 30.0,
) -> Dict[str, Any]:
    """向指定资源节点发 INVOKE（非流式），等 INVOKE_RESULT。契约 §8。
    返回节点回传的 payload（{ok,data} 或 {ok:false,error}）；超时返回本地生成的 timeout error。"""
    req_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    fut: "asyncio.Future[Dict[str, Any]]" = loop.create_future()
    resource_node_hub.register_pending(req_id, fut)
    try:
        await conn.send_json(
            {
                "type": "INVOKE",
                "id": req_id,
                "payload": {
                    "capability": capability,
                    "action": action,
                    "args": args or {},
                },
            }
        )
        return await asyncio.wait_for(fut, timeout=timeout_sec)
    except asyncio.TimeoutError:
        resource_node_hub.abandon_pending(req_id)
        return {"ok": False, "error": {"code": "timeout", "message": "资源节点 INVOKE 响应超时"}}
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
) -> AsyncGenerator[bytes, None]:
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
