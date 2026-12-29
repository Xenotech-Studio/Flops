"""资源节点事件上行（Phase 2.2）与监听委托登记（Phase 2.3）。

契约见 FlopsResourceNode/docs/ws-auth-protocol.md §9；设计见 docs/wechat-resource-design.md。

两件事：

1. **委托登记表（服务端是权威）**。`watch_id` 由这里生成，记录「哪个用户的哪个对话，委托哪台节点
   监听哪个会话」。节点侧的注册表只是缓存，节点重启即清空，靠 `sync_watches` 从这里对账回来。

2. **EVENT 帧落地**。节点上行的事件 → 幂等去重 → 按 watch_id 找到绑定的对话 →
   `push_pending_task_event(kind="wechat_message")` 进**既有**的后台任务通知队列。
   之后就完全复用现成链路：对话忙 → 工具循环边界 drain 成 isMeta 穿插；对话空闲 →
   `background_trigger` 自主 run 唤醒。这里一行新的注入机制都没有发明。

Redis 键（都在 user 命名空间下，与 resource_node:{user_id}:{node_id} 同风格）：
    wechat_watch:{user_id}:{watch_id}        → JSON 委托记录
    wechat_watches:{user_id}                 → SET(watch_id)，按用户列委托
    active_watches:{user_id}:{conversation_id} → SET(watch_id)，按对话列（UI 显示"正在监听"）
    wechat_event_dedup:{event_id}            → SETNX 幂等键（7 天）

加密对话（与 executor 后台任务同一套做法，服务端零持有）：
    注册 watch 时 → server.py `_bg_task_key_blobs` 取 K_user-包裹的 k_conv_blob/k_agent_blob
                  → 随 INVOKE 下发给节点（节点存着也解不开，除非本机有 K_user）
    事件上行时   → 节点用本机 K_user 解出 K_conv，再用 transport.pub 包成一次性 k_conv_wire
                  → 放在 EVENT.payload 里带回来
    这里         → 把 wire 原样交给 `_maybe_spawn_background_run_for_task`（它 await 时会现场解密），
                  wire **不落 Redis、不进 task_event payload**，只在内存里活到那次 spawn 结束。
拿不到 wire（节点没登录过 / 服务端还没有 k_user_blob）时降级：事件照常入队，只是不自主唤醒——
用户下次在该对话发言时随 drain 一起看到。这是既有的安全行为，不是新增的失败模式。
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, cast

logger = logging.getLogger(__name__)

# 自主触发的决策日志（logs/bg_trigger.log）。executor 的 task_finished 在这里留 RECV 行，
# 微信事件也必须留——否则 bg_trigger.log 里只有孤零零的 SKIP，看不出是谁触发的、带没带 wire。
try:
    from infra.bg_trigger_log import bg_trigger_log as _bg_trigger_log
except Exception:  # noqa: BLE001
    _bg_trigger_log = logger

# server.py 注入：async fn(user_id, conversation_id, k_conv_wire=None, k_agent_wire=None) -> None
# （即 _maybe_spawn_background_run_for_task；模块不反向依赖 server）
_background_run_spawner: Any = None
# server.py 注入：fn(redis, user_id, conversation_id, payload) -> None（即 push_pending_task_event）
_task_event_pusher: Any = None
# server.py 注入：fn(user_id, conversation_id) -> (k_conv_blob, k_agent_blob)（即 _bg_task_key_blobs）
_key_blob_provider: Any = None

EVENT_DEDUP_TTL_SEC = 7 * 24 * 3600


def set_background_run_spawner(fn: Any) -> None:
    global _background_run_spawner
    _background_run_spawner = fn


def set_task_event_pusher(fn: Any) -> None:
    global _task_event_pusher
    _task_event_pusher = fn


def set_key_blob_provider(fn: Any) -> None:
    """server.py 注入 _bg_task_key_blobs：重连对账时补发加密对话的 K_user-包裹密钥。"""
    global _key_blob_provider
    _key_blob_provider = fn


# ---------------------------------------------------------------- 键
def watch_key(user_id: str, watch_id: str) -> str:
    return f"wechat_watch:{user_id}:{watch_id}"


def user_watches_key(user_id: str) -> str:
    return f"wechat_watches:{user_id}"


def conv_watches_key(user_id: str, conversation_id: str) -> str:
    """按对话列出活跃监听（供 UI 显示「正在监听 X」，与 running_bg_tasks 同构）。"""
    return f"active_watches:{user_id}:{conversation_id}"


def event_dedup_key(event_id: str) -> str:
    return f"wechat_event_dedup:{event_id}"


def new_watch_id() -> str:
    """watch_id 由**服务端**生成：节点重启后它仍然有效，服务端才能拿着它做对账重注册。"""
    return "w_" + uuid.uuid4().hex[:16]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _decode(raw: Any) -> str:
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", "replace")
    return str(raw or "")


# ---------------------------------------------------------------- 委托 CRUD
def register_watch(
    redis_user: Any,
    *,
    user_id: str,
    conversation_id: str,
    node_id: str,
    resource_id: str,
    target_name: str,
    read_body: bool = True,
    wake: bool = True,
    watch_id: Optional[str] = None,
) -> Dict[str, Any]:
    """登记一条委托并返回记录。调用方负责先在节点上注册成功（失败就别写这里）。"""
    wid = watch_id or new_watch_id()
    rec = {
        "watch_id": wid,
        "user_id": user_id,
        "conversation_id": conversation_id,
        "node_id": node_id,
        "resource_id": resource_id,
        "target_name": target_name,
        "read_body": bool(read_body),
        "wake": bool(wake),
        "created_at": _now_iso(),
    }
    if redis_user is None:
        return rec
    try:
        redis_user.set(watch_key(user_id, wid), json.dumps(rec, ensure_ascii=False))
        redis_user.sadd(user_watches_key(user_id), wid)
        if conversation_id:
            redis_user.sadd(conv_watches_key(user_id, conversation_id), wid)
    except Exception as e:  # noqa: BLE001
        logger.warning("[wechat-watch] register_watch failed watch_id=%s: %s", wid, e)
    return rec


def get_watch(redis_user: Any, user_id: str, watch_id: str) -> Optional[Dict[str, Any]]:
    if redis_user is None or not user_id or not watch_id:
        return None
    try:
        raw = redis_user.get(watch_key(user_id, watch_id))
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        rec = json.loads(_decode(raw))
    except Exception:  # noqa: BLE001
        return None
    return cast(Dict[str, Any], rec) if isinstance(rec, dict) else None


def unregister_watch(redis_user: Any, user_id: str, watch_id: str) -> Optional[Dict[str, Any]]:
    """删除委托记录，返回被删的那条（不存在返回 None）。"""
    rec = get_watch(redis_user, user_id, watch_id)
    if redis_user is None:
        return rec
    try:
        redis_user.delete(watch_key(user_id, watch_id))
        redis_user.srem(user_watches_key(user_id), watch_id)
        conv = str((rec or {}).get("conversation_id") or "") if rec is not None else ""
        if conv:
            redis_user.srem(conv_watches_key(user_id, conv), watch_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("[wechat-watch] unregister_watch failed watch_id=%s: %s", watch_id, e)
    return rec


def list_watches(
    redis_user: Any, user_id: str, *, node_id: Optional[str] = None, conversation_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """列出用户的委托，可按节点 / 对话过滤。顺带清理索引里的孤儿 id。"""
    if redis_user is None or not user_id:
        return []
    try:
        members: List[Any] = redis_user.smembers(user_watches_key(user_id)) or []
    except Exception:  # noqa: BLE001
        return []
    out: List[Dict[str, Any]] = []
    for m in members:
        wid = _decode(m)
        rec = get_watch(redis_user, user_id, wid)
        if rec is None:
            try:
                redis_user.srem(user_watches_key(user_id), wid)  # 主键没了，索引也清掉
            except Exception:  # noqa: BLE001
                pass
            continue
        if node_id and str(rec.get("node_id") or "") != node_id:
            continue
        if conversation_id and str(rec.get("conversation_id") or "") != conversation_id:
            continue
        out.append(rec)
    out.sort(key=lambda r: str(r.get("created_at") or ""))
    return out


# ---------------------------------------------------------------- EVENT 落地
def _ack(status: str, *, ok: bool, reason: str = "", watch_id: str = "") -> Dict[str, Any]:
    payload: Dict[str, Any] = {"ok": ok, "status": status}
    if reason:
        payload["reason"] = reason
    if watch_id:
        payload["watch_id"] = watch_id
    return payload


async def handle_event_frame(conn: Any, msg: Dict[str, Any], redis_user: Any) -> Dict[str, Any]:
    """处理一帧 EVENT，返回 EVENT_ACK 的 payload（契约 §9.2）。

    只受理已鉴权连接；委托必须属于该连接的 user_id 且登记在该 node_id 上——
    别的用户的事件进不了你的对话，别的节点也冒充不了你的委托。
    """
    event_id = str(msg.get("id") or "").strip()
    _payload_raw = msg.get("payload")
    payload: Dict[str, Any] = cast(Dict[str, Any], _payload_raw) if isinstance(_payload_raw, dict) else {}
    watch_id = str(payload.get("watch_id") or "").strip()
    event_type = str(payload.get("event_type") or "").strip()
    _data_raw = payload.get("data")
    data: Dict[str, Any] = cast(Dict[str, Any], _data_raw) if isinstance(_data_raw, dict) else {}

    if not event_id or not watch_id or event_type != "wechat_message":
        return _ack("dropped", ok=False, reason="invalid_payload", watch_id=watch_id)
    if not getattr(conn, "user_id", ""):
        return _ack("dropped", ok=False, reason="owner_mismatch", watch_id=watch_id)
    if redis_user is None:
        return _ack("dropped", ok=False, reason="store_unavailable", watch_id=watch_id)

    user_id = conn.user_id
    rec = get_watch(redis_user, user_id, watch_id)
    if rec is None:
        # 服务端已经没有这个委托了（用户 unwatch 过 / 记录过期）→ 让节点自行注销，别再重试
        return _ack("dropped", ok=False, reason="unknown_watch", watch_id=watch_id)
    if str(rec.get("node_id") or "") != (getattr(conn, "node_id", "") or ""):
        return _ack("dropped", ok=False, reason="owner_mismatch", watch_id=watch_id)

    # 幂等：重连重发同一事件只注入一次（与 executor 的 task_finished_dedup 同款）
    try:
        if not redis_user.set(event_dedup_key(event_id), "1", nx=True, ex=EVENT_DEDUP_TTL_SEC):
            return _ack("duplicate", ok=True, watch_id=watch_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("[wechat-watch] dedup setnx failed event_id=%s: %s", event_id, e)

    conversation_id = str(rec.get("conversation_id") or "")
    if not conversation_id:
        return _ack("dropped", ok=False, reason="invalid_payload", watch_id=watch_id)

    # 自己发的消息绝不注入对话：否则 agent 会把自己刚发出的回复当成新消息再回一轮，无限循环。
    # 节点侧已经拦了一道（wechat_watch.classify_sender），这里是纵深防御——老版本节点、
    # 或将来节点侧判定改成「只标记不过滤」时，服务端这道闸门仍然把它挡住。
    if str(data.get("sender_kind") or "").strip() == "self":
        logger.info(
            "[wechat-watch] EVENT 丢弃（自己发的）watch=%s session=%s",
            watch_id, data.get("session_name"),
        )
        return _ack("dropped", ok=False, reason="self_message", watch_id=watch_id)

    te: Dict[str, Any] = {
        "kind": "wechat_message",
        "event_id": event_id,
        "watch_id": watch_id,
        "resource_id": str(payload.get("resource_id") or rec.get("resource_id") or ""),
        "node_id": rec.get("node_id"),
        "seq": payload.get("seq"),
        "session_name": data.get("session_name") or rec.get("target_name"),
        "sender": data.get("sender") or "",
        "sender_kind": data.get("sender_kind") or "unknown",
        "preview": data.get("preview") or "",
        "text": data.get("text") or "",
        "body_state": data.get("body_state") or "",
        # 链接卡片 / 图片消息自动解析的结构化结果与状态：节点侧已把 URL 并进 text（"Image URL: …"
        # 一行），但那只够 agent 读文字；把 image/image_state 一并带进 te，渲染层才能像正常用户发图
        # 那样给 LLM 一个真正的 image_url 视觉块（见 task_events._format_wechat_message_as_meta_user_content）。
        # link 同理留给后续工具用。缺省态（老节点不带这些字段）退化为 None/""，向后兼容。
        "link": data.get("link"),
        "link_state": data.get("link_state") or "",
        "image": data.get("image"),
        "image_state": data.get("image_state") or "",
        "image_error": data.get("image_error") or "",
        "change_count": data.get("change_count"),
        "observed_at": data.get("observed_at") or "",
    }
    if _task_event_pusher is None:
        return _ack("dropped", ok=False, reason="store_unavailable", watch_id=watch_id)
    try:
        _task_event_pusher(redis_user, user_id, conversation_id, te)
    except Exception as e:  # noqa: BLE001
        logger.warning("[wechat-watch] push_pending_task_event failed event_id=%s: %s", event_id, e)
        return _ack("dropped", ok=False, reason="store_unavailable", watch_id=watch_id)

    logger.info(
        "[wechat-watch] EVENT accepted watch=%s conv=%s session=%s body=%s",
        watch_id, conversation_id, te["session_name"], te["body_state"],
    )
    # 与 executor 的 "RECV task_finished ..." 对齐：进 bg_trigger.log，
    # 让「收到了什么 / 带没带 wire / 要不要唤醒」和随后的 SKIP/SPAWN 判定在同一个文件里连得上。
    _bg_trigger_log.info(
        "RECV wechat_message conv=%s watch=%s session=%s body=%s wake=%s k_conv_wire=%s k_agent_wire=%s",
        conversation_id,
        watch_id,
        te["session_name"],
        te["body_state"],
        bool(rec.get("wake", True)),
        bool(isinstance(payload.get("k_conv_wire"), str) and payload.get("k_conv_wire", "").strip()),
        bool(isinstance(payload.get("k_agent_wire"), str) and payload.get("k_agent_wire", "").strip()),
    )

    # 唤醒：对话空闲就起一个 background_trigger run 立刻处理；有活跃 run 则什么都不做
    # （工具循环边界的 drain 会把它当穿插喂进去）。加密对话缺 k_conv_wire 时 spawner 自己会 SKIP。
    if bool(rec.get("wake", True)) and _background_run_spawner is not None:
        # 加密对话：节点随事件带上来的一次性 wire（RSA-OAEP(K_conv, transport.pub)）。
        # 只往下传给 spawner 用于本次解密，**不写进上面的 te（那个会落 Redis 队列）**。
        k_conv_wire = payload.get("k_conv_wire")
        k_agent_wire = payload.get("k_agent_wire")
        k_conv_wire = k_conv_wire.strip() if isinstance(k_conv_wire, str) else None
        k_agent_wire = k_agent_wire.strip() if isinstance(k_agent_wire, str) else None
        try:
            asyncio.create_task(
                _background_run_spawner(
                    user_id,
                    conversation_id,
                    k_conv_wire=k_conv_wire or None,
                    k_agent_wire=k_agent_wire or None,
                )
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("[wechat-watch] spawn background run failed conv=%s: %s", conversation_id, e)

    return _ack("accepted", ok=True, watch_id=watch_id)


def _load_resync_watches(redis_user: Any, user_id: str, node_id: str) -> List[Dict[str, Any]]:
    rows = list_watches(redis_user, user_id, node_id=node_id)
    # 重连对账要把 blob 一并重下发：节点侧 BlobStore 不落盘，重启后是空的，
    # 不补发就再也算不出 wire，加密对话会静默退化成"不唤醒"。
    blob_provider = _key_blob_provider
    blobs_by_conversation: Dict[str, tuple[Optional[str], Optional[str]]] = {}
    watches: List[Dict[str, Any]] = []
    for r in rows:
        row: Dict[str, Any] = {
            "watch_id": r["watch_id"],
            "target_name": r.get("target_name"),
            "read_body": bool(r.get("read_body", True)),
        }
        if blob_provider is not None:
            try:
                conversation_id = str(r.get("conversation_id") or "")
                if conversation_id not in blobs_by_conversation:
                    blobs_by_conversation[conversation_id] = blob_provider(user_id, conversation_id)
                kcb, kab = blobs_by_conversation[conversation_id]
                if kcb:
                    row["k_conv_blob"] = kcb
                if kab:
                    row["k_agent_blob"] = kab
            except Exception:  # noqa: BLE001
                pass
        watches.append(row)
    return watches


async def resync_node_watches(conn: Any, redis_user: Any) -> None:
    """节点重连后把该节点的全量委托下发过去（契约 §9.4）。

    **必须在 REGISTER 帧处理之外异步跑**：INVOKE 要等 INVOKE_RESULT，而 INVOKE_RESULT 由
    同一个 WS 收帧循环读取——在帧处理里同步 await 会直接死锁。
    """
    from subsystems.resource_node_system.manager import invoke_via_resource_node

    user_id = getattr(conn, "user_id", "") or ""
    node_id = getattr(conn, "node_id", "") or ""
    if not user_id or not node_id or redis_user is None:
        return
    watches = await asyncio.to_thread(_load_resync_watches, redis_user, user_id, node_id)
    if not watches:
        return
    args = {"watches": watches}
    try:
        out = await invoke_via_resource_node(
            conn, capability="resource.wechat", action="sync_watches", args=args, timeout_sec=30.0
        )
        logger.info("[wechat-watch] resync node=%s watches=%d -> %s", node_id, len(watches), out)
    except Exception as e:  # noqa: BLE001
        logger.warning("[wechat-watch] resync failed node=%s: %s", node_id, e)
