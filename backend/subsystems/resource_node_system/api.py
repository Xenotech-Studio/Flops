"""
OpenAI 兼容 HTTP 网关：/api/llm/v1/* → 经 WebSocket 下放到 Resource Node → 本地 Ollama。

供 LiteLLM 使用 api_base=.../api/llm/v1、model=openai/<ollama-model>。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, cast

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id
from subsystems.resource_node_system.manager import (
    ResourceNodeConnection,
    decode_stream_delta_b64,
    iter_chat_completion_sse_via_resource_node,
    list_user_resource_nodes,
    mark_resource_node_offline,
    proxy_http_via_connection,
    proxy_http_via_resource_node,
    register_resource_node_redis,
    resource_node_hub,
)

router = APIRouter(tags=["resource-node-llm"])

# ── 注入：按 market_id 查 Admin 拍板的模型运行时参数（server.py 装配时塞进来）──────
# 资源节点是独立子系统，不 import agent 层；参数表归 agent.llm_system，由产品层给。未注入 = 不加参。
runtime_params_lookup: Optional[Callable[[str], Dict[str, Any]]] = None


def configure(*, runtime_params_lookup: Callable[[str], Dict[str, Any]]) -> None:
    globals()["runtime_params_lookup"] = runtime_params_lookup


from subsystems.resource_node_system.events import handle_event_frame, resync_node_watches

logger = logging.getLogger(__name__)

# Phase 0（路线乙）：资源节点 WS 鉴权。复用主仓依赖，语义见
# FlopsResourceNode/docs/ws-auth-protocol.md @ v1。


def _require_auth_enabled() -> bool:
    """FLOPS_RESOURCE_NODE_REQUIRE_AUTH：1/true/yes/on（大小写不敏感）= 严格模式（拒绝匿名 REGISTER）。
    其它值或未设 = 宽松模式（Phase 0 默认，legacy REGISTER 走匿名全局 Ollama 路径）。"""
    return (os.getenv("FLOPS_RESOURCE_NODE_REQUIRE_AUTH") or "").strip().lower() in ("1", "true", "yes", "on")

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


def _admin_runtime_params_for_body(body: Dict[str, Any]) -> Dict[str, Any]:
    """取该请求所用模型在 Admin 参数表里的配置（无配置 / Redis 未就绪 → 各项 None）。

    body 里的 model 到这一步已被 _normalize_ollama_chat_body 剥成裸 Ollama tag（``qwen3:8b``），
    而参数表按 market_id 存（``flops/qwen3:8b``），故裸名要补回 flops/ 前缀再查。
    """
    tag = str(body.get("model") or "").strip()
    if not tag or runtime_params_lookup is None:
        return {}
    market = tag if tag.startswith("flops/") else f"flops/{tag}"
    try:
        return runtime_params_lookup(market)
    except Exception:
        return {}


def _content_to_text_for_merge(content: Any) -> str:
    """把消息 content 抽成纯文本（str 原样；list 取其中 text block 拼接；其余 str()）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        content = cast(List[Any], content)
        parts: List[str] = []
        for b in content:
            if isinstance(b, dict):
                b = cast(Dict[str, Any], b)
                if b.get("type") == "text" and isinstance(b.get("text"), str):
                    parts.append(b["text"])
        return "\n".join(parts)
    return str(content)


def _prepend_text_to_message(msg: Dict[str, Any], text: str) -> Dict[str, Any]:
    """把 text 前置进 msg.content：list content 插一段 text block（保留图片等其它块），
    str content 拼在前面。返回浅拷贝，不改原对象。"""
    if not text:
        return msg
    out = dict(msg)
    c = out.get("content")
    if isinstance(c, list):
        out["content"] = [{"type": "text", "text": text}] + cast(List[Any], c)
    elif isinstance(c, str):
        out["content"] = text + "\n\n" + c
    elif c is None:
        out["content"] = text
    else:
        out["content"] = text + "\n\n" + str(c)
    return out


def _collapse_system_messages_for_ollama(messages: Any) -> Any:
    """Ollama/qwen 新模板（qwen3.8 等）要求 system 只能有一条且在开头，出现第二条 system
    （无论紧跟在前还是夹在对话中间）都会直接报 "system message must be at the beginning"。
    而 Flops 规范会给每条 user 前置一条 metadata system（见 compress.expand_canonical_to_llm_messages），
    多轮对话后必然出现非首 system → 被这类模板拒收（历史 qwen3.5 模板宽松故没暴露）。

    这里把**首条之外**的所有 system 合并进其后紧邻的非 system 消息（文本前置；多模态 list
    content 则插一段 text block，保留图片），保证最终至多一条 system 且在 index 0。信息不丢，
    仅位置归并。只作用于 Ollama 代理路径；云模型（OpenAI/Anthropic 等，容忍多/中段 system）不经此处。"""
    if not isinstance(messages, list):
        return messages
    messages = cast(List[Any], messages)
    if len(messages) < 2:
        return messages
    sys_idx = [
        i for i, m in enumerate(messages)
        if isinstance(m, dict) and cast(Dict[str, Any], m).get("role") == "system"
    ]
    if not sys_idx or sys_idx == [0]:
        return messages  # 已满足：0 条或仅首条 system
    out: List[Any] = []
    pending: List[str] = []
    for m in messages:
        m_dict: Optional[Dict[str, Any]] = cast(Dict[str, Any], m) if isinstance(m, dict) else None
        if m_dict is not None and m_dict.get("role") == "system":
            if not out:
                out.append(m_dict)  # 首条 system 保留为唯一 leading system
            else:
                t = _content_to_text_for_merge(m_dict.get("content"))
                if t:
                    pending.append(t)
            continue
        if pending and m_dict is not None:
            out.append(_prepend_text_to_message(m_dict, "\n\n".join(pending)))
            pending = []
            continue
        out.append(m)
    if pending:
        # 尾部还剩未并入的 system（其后没有非 system 消息）：并回首条 system；无首 system 则新起一条
        if out and isinstance(out[0], dict) and cast(Dict[str, Any], out[0]).get("role") == "system":
            first = cast(Dict[str, Any], out[0])
            base = _content_to_text_for_merge(first.get("content"))
            out[0] = {**first, "content": (base + "\n\n" + "\n\n".join(pending)).strip()}
        else:
            out.insert(0, {"role": "system", "content": "\n\n".join(pending)})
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
    - 未传 ``reasoning_effort`` 时看 Admin 参数表的 ``think_default``，再无则交给 Ollama 默认
    可设 ``FLOPS_RESOURCE_LLM_DISABLE_THINKING=1`` 强制关闭（不论上游传什么）。

    Admin 参数表（``flops:model_runtime_params``，见 llm_system/model_runtime_params.py）：
    - ``temperature`` **覆盖**上游值——它就是运维为这个模型定的采样温度，不覆盖等于没配；
    - ``think_default`` 只在上游**没**表态（没传 reasoning_effort）时兜底，不抢显式意图；
    - ``num_ctx`` **不注入**——Ollama 的 OpenAI 兼容口不认它（那是原生 /api/chat 的 options 字段），
      混进去轻则被忽略、重则触发严格校验报错。真开窗只有资源节点的 OLLAMA_CONTEXT_LENGTH 一条路。
    """
    if not isinstance(body, dict):
        return body
    out: Dict[str, Any] = dict(cast(Dict[str, Any], body))

    # --- system 消息归一（放在最前：所有 early return 分支都已生效）---
    # qwen3.8 等新模板只认「单条、开头」的 system；Flops 多轮会产生多条/中段 system → 归并。
    _msgs = out.get("messages")
    if isinstance(_msgs, list):
        _msgs = cast(List[Any], _msgs)
        _collapsed = _collapse_system_messages_for_ollama(_msgs)
        if _collapsed is not _msgs:
            out["messages"] = _collapsed
            logger.info(
                "[resource-node-llm] 归并非首 system 消息以适配 Ollama 模板（%d→%d 条 system）model=%s",
                sum(1 for m in _msgs if isinstance(m, dict) and cast(Dict[str, Any], m).get("role") == "system"),
                sum(1 for m in _collapsed if isinstance(m, dict) and cast(Dict[str, Any], m).get("role") == "system"),
                out.get("model"),
            )

    # --- Admin 参数表注入（放在最前，所有 early return 之后的分支都能看到）---
    admin_params = _admin_runtime_params_for_body(out)
    _admin_temp = admin_params.get("temperature")
    if _admin_temp is not None:
        # 覆盖上游：这就是运维为该模型定的温度，不覆盖等于没配
        out["temperature"] = float(_admin_temp)
        logger.info("[resource-node-llm] Admin 参数表覆盖 temperature=%s model=%s", _admin_temp, out.get("model"))
    _admin_think = admin_params.get("think_default")
    if _admin_think is not None and not str(out.get("reasoning_effort") or "").strip() and "think" not in out:
        # 仅在上游**没**表态时兜底；下面 reasoning_effort → think 的翻译会照常覆盖它
        out["think"] = bool(_admin_think)
        logger.info("[resource-node-llm] Admin 参数表默认 think=%s model=%s", _admin_think, out.get("model"))
    # num_ctx 有意**不注入**：Ollama 的 OpenAI 兼容口不认（见 docstring）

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


def _frame_payload_dict(msg: Any) -> Dict[str, Any]:
    """帧的 payload 字段：非 dict（缺失/畸形）一律降级为空 dict，调用方无需再判空。"""
    p = cast(Dict[str, Any], msg).get("payload") if isinstance(msg, dict) else None
    return cast(Dict[str, Any], p) if isinstance(p, dict) else {}


async def _send_auth_fail(websocket: WebSocket, code: str, error: str) -> None:
    """先发结构化 auth_fail 帧，再 close(4401)。契约 §2.3 / §5。"""
    try:
        await websocket.send_json({"type": "auth_fail", "code": code, "error": error})
    except Exception:
        pass
    try:
        await websocket.close(code=4401)
    except Exception:
        pass


async def _handle_register_frame(
    websocket: WebSocket, conn: ResourceNodeConnection, msg: Dict[str, Any], redis_user: Any
) -> None:
    """处理 REGISTER 帧（鉴权与匿名 legacy 共用）：刷新 models/capabilities、加入 hub、
    已鉴权则写 user 命名空间 Redis，回 ACK。契约 §2.4 / §2.5。"""
    _payload_raw = msg.get("payload")
    payload: Dict[str, Any] = cast(Dict[str, Any], _payload_raw) if isinstance(_payload_raw, dict) else {}
    if conn.is_authed:
        # 已鉴权：node_id 以 auth 帧为准；REGISTER 里若带不一致的 node_id 只告警不覆盖。
        reg_node_id = str(payload.get("node_id") or "").strip()
        if reg_node_id and reg_node_id != conn.node_id:
            logger.warning(
                "[WS/resource-node] REGISTER node_id=%s 与 auth node_id=%s 不一致，以 auth 为准",
                reg_node_id,
                conn.node_id,
            )
    else:
        # 匿名 legacy：node_id 取自 payload（沿用旧行为）。
        conn.node_id = str(payload.get("node_id") or "").strip() or "unknown"

    # models 两种形态兼容：老 string[]、新 object[]（{name, context_length, size}）。协议 §2.4。
    conn.apply_registered_models(payload.get("models"))
    caps = payload.get("capabilities")
    if isinstance(caps, list):
        caps = cast(List[Any], caps)
        # 匿名节点的 capabilities 一律忽略（视为 ollama-only），仅鉴权节点消费。
        conn.capabilities = [str(x) for x in caps] if conn.is_authed else []

    if not conn.added_to_hub:
        # 先顶掉同 (user_id, node_id) 的僵尸旧连接，再挂自己——避免 hub 里同一节点出现两份、
        # 按能力路由时被判定 ambiguous_resource_node。
        await resource_node_hub.evict_duplicate_authed_node(conn)
        await resource_node_hub.add(conn)
        conn.added_to_hub = True

    if conn.is_authed and redis_user is not None:
        register_resource_node_redis(redis_user, conn)

    await websocket.send_json({"type": "ACK", "status": "registered"})
    # 重连对账：把该节点的全量监听委托下发回去（契约 §9.4）。**异步**跑——
    # sync_watches 是 INVOKE，要等 INVOKE_RESULT，而它由同一个收帧循环读取，同步 await 必死锁。
    if conn.is_authed and redis_user is not None:
        try:
            asyncio.create_task(resync_node_watches(conn, redis_user))
        except Exception as e:  # noqa: BLE001
            logger.warning("[WS/resource-node] resync watches spawn failed node_id=%s: %s", conn.node_id, e)
    logger.info(
        "[WS/resource-node] REGISTER node_id=%s user_id=%s models=%s",
        conn.node_id,
        conn.user_id or "-",
        conn.models,
    )


@router.websocket("/api/ws/resource-node")
async def resource_node_websocket(websocket: WebSocket) -> None:
    await websocket.accept()
    conn = ResourceNodeConnection(websocket)
    redis_user = getattr(websocket.app.state, "redis_user", None)
    try:
        # ---- 首帧：必须是 auth（严格模式），或 REGISTER（宽松模式下的匿名 legacy）。契约 §1 / §4 ----
        raw = await websocket.receive_text()
        try:
            first = json.loads(raw)
        except json.JSONDecodeError:
            await websocket.send_json({"type": "ERROR", "message": "Invalid JSON"})
            await websocket.close(code=4400)
            return
        ftype = first.get("type")

        if ftype == "auth":
            token = str(first.get("access_token") or "").strip()
            node_id = str(first.get("node_id") or "").strip()
            if not token or not node_id:
                await _send_auth_fail(websocket, "missing_fields", "access_token 与 node_id 必填")
                return
            # token → user_id（复用主仓鉴权，client 无法自报 user_id）
            from subsystems.user_system import get_user_id_from_token

            user_id = get_user_id_from_token(token, redis_user) if redis_user is not None else None
            if not user_id:
                await _send_auth_fail(websocket, "invalid_token", "access_token 无效或已过期，请在节点上重新登录")
                return
            conn.user_id = user_id
            conn.node_id = node_id
            conn.node_name = str(first.get("node_name") or "").strip()
            caps = first.get("capabilities")
            conn.capabilities = [str(x) for x in cast(List[Any], caps)] if isinstance(caps, list) else []
            await websocket.send_json(
                {
                    "type": "auth_ok",
                    "user_id": user_id,
                    "node_id": node_id,
                    "server_time": datetime.now(timezone.utc).isoformat(),
                }
            )
            logger.info("[WS/resource-node] auth_ok user_id=%s node_id=%s", user_id, node_id)
        elif ftype == "REGISTER":
            if _require_auth_enabled():
                await _send_auth_fail(websocket, "auth_required", "严格模式：首帧必须是 auth")
                return
            # 宽松模式：匿名 legacy 节点，仅供全局 Ollama 路由，不写 user 命名空间。
            await _handle_register_frame(websocket, conn, first, redis_user=None)
        else:
            await websocket.send_json({"type": "ERROR", "message": f"First frame must be auth or REGISTER, got: {ftype}"})
            await websocket.close(code=4400)
            return

        # ---- 主循环：REGISTER 刷新 + 数据面 PROXY_* ----
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_json({"type": "ERROR", "message": "Invalid JSON"})
                continue
            mtype = msg.get("type")
            if mtype == "REGISTER":
                await _handle_register_frame(websocket, conn, msg, redis_user if conn.is_authed else None)
            elif mtype == "PROXY_STREAM_DELTA":
                rid = msg.get("id")
                pl = _frame_payload_dict(msg)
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
                resource_node_hub.resolve_proxy_response(str(rid), _frame_payload_dict(msg))
            elif mtype == "INVOKE_RESULT":
                rid = msg.get("id")
                if rid is None:
                    continue
                resource_node_hub.resolve_invoke_result(str(rid), _frame_payload_dict(msg))
            elif mtype == "EVENT":
                # 节点主动上行的事件（Phase 2.2，契约 §9）。仅已鉴权连接受理；
                # 归属校验 + 幂等去重 + 入 pending_task_events 队列都在 events.handle_event_frame 里。
                if not conn.is_authed:
                    await websocket.send_json({
                        "type": "EVENT_ACK",
                        "id": msg.get("id"),
                        "payload": {"ok": False, "status": "dropped", "reason": "owner_mismatch"},
                    })
                    continue
                ack = await handle_event_frame(conn, msg, redis_user)
                await websocket.send_json({"type": "EVENT_ACK", "id": msg.get("id"), "payload": ack})
            else:
                await websocket.send_json({"type": "ERROR", "message": f"Unknown type: {mtype}"})
    except WebSocketDisconnect:
        logger.info("[WS/resource-node] disconnected node_id=%s user_id=%s", conn.node_id, conn.user_id or "-")
    finally:
        await resource_node_hub.remove(conn)
        conn.added_to_hub = False
        # superseded：本连接是被新连接顶替淘汰的旧僵尸连接，Redis 上的 online 状态已经是
        # 新连接写的，这里不能再把它冲成 offline（否则新连接明明在线却被标掉线）。
        if conn.is_authed and conn.node_id and not conn.superseded:
            mark_resource_node_offline(redis_user, conn.user_id, conn.node_id)


@router.get("/api/resource-node/mine")
async def list_my_resource_nodes(user_id: str = Depends(get_current_user_id)) -> Any:
    """当前用户绑定的资源节点列表（含离线）。归属隔离：只读 resource_nodes:{user_id}，
    别的用户看不到本用户的节点。契约 §4。"""
    redis_user = redis_clients.redis_client_user
    nodes = await asyncio.to_thread(list_user_resource_nodes, redis_user, user_id)
    return JSONResponse(status_code=200, content={"user_id": user_id, "nodes": nodes})


@router.post("/api/llm/v1/chat/completions")
async def llm_v1_chat_completions(request: Request) -> Any:
    await _require_gateway_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON body required")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON object required")
    body = cast(Dict[str, Any], body)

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
        # 错误必须一路传到用户 UI，绝不能"裸断连吞掉根因"（Ollama 报错藏在节点面板、上层看不到，
        # 曾害我们几天定位不到 system-position 这类错）。做法分两种时机：
        #   ① 首包之前的错误（no node / 节点即时错误如 system 位置、上下文超限）——peek 到 generator
        #      抛的 HTTPException 后，返回**正规非-200 JSON**（OpenAI error 形态）。litellm/openai SDK
        #      对 stream=True 的非-200 会抛带原始 message 的状态异常（干净、不触发 mid-stream fallback）。
        #   ② 已发首包后的中途错误——HTTP 状态已定，改发 **OpenAI 兼容 error chunk**（data: {"error":{...}}），
        #      litellm 迭代到它会抛带原始 message 的异常。二者都保证 message 抵达 flops_runner → UI。
        def _openai_error_body(status_code: int, detail: Any) -> Dict[str, Any]:
            if isinstance(detail, dict):
                detail = cast(Dict[str, Any], detail)
                if isinstance(detail.get("error"), dict):
                    return {"error": detail["error"]}
                if "message" in detail:
                    return {"error": {"message": detail.get("message"), "type": detail.get("type") or "api_error", "code": detail.get("code")}}
            return {"error": {"message": str(detail), "type": "api_error", "code": status_code}}

        def _error_message_preview(body: Dict[str, Any]) -> str:
            err = cast(Dict[str, Any], body.get("error") or {})
            return str(err.get("message"))[:160]

        _agen = iter_chat_completion_sse_via_resource_node(
            method="POST",
            url_path="/v1/chat/completions",
            headers={"Content-Type": "application/json"},
            body=forward_body,
            timeout_sec=timeout_sec,
            route_by_ollama_model=route_by,
            route_node_id=route_node,
        )
        # ① peek 首个事件
        _first_chunk: Optional[bytes] = None
        try:
            _first_chunk = await _agen.__anext__()
        except StopAsyncIteration:
            _first_chunk = None
        except HTTPException as _he:
            await _agen.aclose()
            _body = _openai_error_body(_he.status_code, _he.detail)
            logger.warning(
                "[resource-node-llm] 首包前上游错误 → 返回 %s + OpenAI error body: %s",
                _he.status_code, _error_message_preview(_body),
            )
            return JSONResponse(status_code=_he.status_code, content=_body)

        async def _sse_gen():
            if _first_chunk is not None:
                yield _first_chunk
            try:
                async for chunk in _agen:
                    yield chunk
            except HTTPException as _he2:
                # ② 首包后中途错误：状态已定，转 SSE error chunk（litellm 会据此抛出带 message 的异常）
                _body = _openai_error_body(_he2.status_code, _he2.detail)
                logger.warning(
                    "[resource-node-llm] 流中途上游错误 → 转 SSE error chunk: %s",
                    _error_message_preview(_body),
                )
                yield b"data: " + json.dumps(_body, ensure_ascii=False).encode("utf-8") + b"\n\n"
                yield b"data: [DONE]\n\n"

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
        r = cast(Dict[str, Any], r)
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
        data = cast(Dict[str, Any], data)
        for item in cast(List[Any], data.get("data") or []):
            if not isinstance(item, dict):
                continue
            item = cast(Dict[str, Any], item)
            mid = item.get("id")
            if isinstance(mid, str) and mid.strip() and mid not in seen_ids:
                seen_ids.add(mid)
                merged_rows.append(item)

    if not merged_rows:
        raise HTTPException(status_code=502, detail="所有 Resource Node 均未返回可用模型列表")

    return JSONResponse(status_code=200, content={"object": "list", "data": merged_rows})
