"""跨设备语音输入（「电脑主导邀请」模型）—— 控制面。

REST /api/remote_mic/*：
    GET  /phones                     电脑列出本账号可收音的手机（SCAN presence key 逐个 GET）
    POST /invite                     电脑发起邀请：写 Redis 邀请 + 双通道下发（手机后台→APNs
                                     kind=remote_mic_invite；前台→inbox SSE type=remote_mic_invite）
    GET  /invite/{invite_id}         查邀请/连接状态。手机进页后每次按住前也来查一次 ——
                                     status=disconnected 即电脑已断开，录音页就地结束
    POST /invite/{invite_id}/accept  手机进录音页：pending→accepted、TTL 升到会话级，
                                     SSE(event=accepted) 电脑清 60s 邀请定时器、chip 变已连接
    POST /invite/{invite_id}/send    手机点「发送」：SSE(event=send) 电脑把 composer 内容发出去。
                                     不改状态、连接继续；非 accepted 回 ok=False，兼一次探活
    POST /invite/{invite_id}/navigate 手机录音页左侧手柄的一步：SSE(event=navigate, axis, delta)
                                     x=切换上/下一个已打开对话（等同 Cmd+←/→）、y=滚动消息区。
                                     不改状态、连接继续；手柄每走一格发一条
    POST /invite/{invite_id}/bye     手机关闭录音页：accepted→closed，SSE(event=bye) 电脑清 chip
    POST /invite/{invite_id}/disconnect  电脑断开连接：accepted→disconnected，SSE(event=bye)
                                     手机录音页就地结束（按住前轮询仍在，兜底 SSE 断线）
    POST /invite/{invite_id}/cancel  电脑取消等待中的邀请（pending 专用）
    POST /session/{session_id}/stop  电脑打断在录的那一次按住：向手机的 ASR WS 下发 remote_stop

per-press 数据面（routers/asr.py）：手机每次按住新开一条 ASR WS（只带 forward_to，不带
invite_id 的免邀请直转模式）——一次按住 = 一条 WS = 一个火山会话，识别结果 tee 成
remote_dictation SSE 帧（begin/result/done 终态）经 emitters.remote_dictation_emitter
流向电脑的 inbox SSE；done 后电脑 commit 灰字、chip 回已连接态。「连接」的生命周期完全由
本控制面的 invite 记录承载：pending → accepted（手机进页）→ closed（手机关闭）/
disconnected（电脑断开）/ 自然过期。

注册表：WS 连接对象只能存进程内（_WS_BY_SESSION），Redis 只存会话元数据
remote_mic:session:{id}。与 inbox SSE 同为单实例假设 —— 多副本部署时 stop 需接
Redis pubsub 转发（server.py _inbox_sse_subscribers 的备注是同一议题）。
"""
import asyncio
import hashlib
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, cast

from fastapi import APIRouter, Body, Depends, HTTPException

from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id
from subsystems.inbox_system import emitters
from subsystems.push_system.apns import (
    _list_user_tokens,  # pyright: ignore[reportPrivateUsage]
    push_event,
)
from subsystems.presence_system import api as beacon

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

logger = logging.getLogger(__name__)

router = APIRouter()

_INVITE_KEY_PREFIX = "remote_mic:invite:"
_SESSION_KEY_PREFIX = "remote_mic:session:"
INVITE_TTL_SECONDS = 120
# closed/disconnected/cancelled 终态保留一段时间供双方轮询查看，之后自然过期
_INVITE_FINAL_TTL_SECONDS = 600
# accept 之后邀请记录即「连接」本体（手机每次按住前轮询它），TTL 撑起整段 PTT 会话
_CONNECTED_TTL_SECONDS = 2 * 3600
_SESSION_TTL_SECONDS = 2 * 3600
# 手机录音页每 ~5s POST /ping 刷 hb_ts；进程被从任务中心强杀 → 心跳停 → death sweeper 判掉线。
# 4 拍容差：超过这个阈值没心跳即视为手机已走。宁可慢一点也别误杀——强杀的手机已经走了，晚
# 几秒清没差别，但活手机遇网络抖动（电梯/隧道）误判会中断在用会话。只对上报过心跳（hb 标记）
# 的新客户端生效；老客户端无 /ping，保持旧行为（仅靠 2h TTL 自然过期），不被本机制误判。
_HEARTBEAT_STALE_MS = 20 * 1000


def _redis() -> "SyncRedisLike":
    r = redis_clients.redis_client_user
    if r is None:
        raise HTTPException(status_code=503, detail="Redis not ready")
    return r


def token_hash(device_token: str) -> str:
    """APNs 原始 token 不下发给电脑端，选设备用 sha256 前 16 位指代。"""
    return hashlib.sha256(device_token.encode("utf-8")).hexdigest()[:16]


def _resolve_token_for_device_id(r: "Optional[SyncRedisLike]", user_id: str, device_id: str) -> Optional[str]:
    """给一个 device_id，从该设备的 presence key 里取它的 apns_token（供后台 iOS 唤醒）。一条 key 一台
    设备，apns_token 就在该记录里，直接 GET 即得。Android（无 token）/ 未注册 → None。"""
    if not device_id:
        return None
    rec = beacon.load_record(r, user_id, device_id)
    if not rec:
        return None
    return (rec.get("apns_token") or "").strip() or None


def _invite_key(invite_id: str) -> str:
    return f"{_INVITE_KEY_PREFIX}{invite_id}"


def _session_key(session_id: str) -> str:
    return f"{_SESSION_KEY_PREFIX}{session_id}"


def load_invite(r: "Optional[SyncRedisLike]", invite_id: str) -> Optional[Dict[str, Any]]:
    if not invite_id or r is None:
        return None
    try:
        raw = r.get(_invite_key(invite_id))
    except Exception:
        return None
    if not raw:
        return None
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        rec = json.loads(raw)
        return cast(Dict[str, Any], rec) if isinstance(rec, dict) else None
    except Exception:
        return None


def _save_invite(r: "SyncRedisLike", rec: Dict[str, Any], ttl: int) -> None:
    r.set(_invite_key(rec["invite_id"]), json.dumps(rec, ensure_ascii=False), ex=ttl)


def mark_invite_accepted(r: "Optional[SyncRedisLike]", rec: Dict[str, Any], *, session_id: str) -> None:
    """旧数据面路径（asr.py 手机 WS 建连带 invite_id）用；per-press 模型手机改走
    POST /invite/{id}/accept，这里仅为旧客户端兼容保留。"""
    rec["status"] = "accepted"
    rec["session_id"] = session_id
    rec["accepted_ts"] = int(time.time() * 1000)
    try:
        _save_invite(cast("SyncRedisLike", r), rec, _INVITE_FINAL_TTL_SECONDS)
    except Exception as e:
        logger.warning("[remote_mic] mark accepted failed invite=%s: %s", rec.get("invite_id"), e)


async def _emit_connection_event(
    user_id: str, rec: Dict[str, Any], event: str, **extra: Any
) -> None:
    """连接级 SSE（accepted/send/navigate/bye）：与 asr.py 的识别帧同走 remote_dictation 通道。
    用户级广播两端各取所需：电脑端 index.js 按 forward_device_id 过滤后派发给发起邀请的
    composer pill；手机端 ConversationContext 把 bye 按 invite_id 发到 remoteMicInviteBus
    （电脑主动 disconnect 时录音页就地结束）。
    extra 供带参事件补字段（navigate 的 axis/delta），电脑端按需读取。"""
    emitter = emitters.remote_dictation_emitter
    if emitter is None:
        return
    payload: Dict[str, Any] = {
        "event": event,
        "invite_id": rec.get("invite_id") or "",
        "forward_device_id": rec.get("desktop_device_id") or "",
    }
    conversation_id = (rec.get("conversation_id") or "").strip()
    if conversation_id:
        payload["conversation_id"] = conversation_id
    payload.update(extra)
    try:
        await emitter(user_id, payload)
    except Exception as e:
        logger.warning("[remote_mic] SSE %s emit failed invite=%s: %s", event, rec.get("invite_id"), e)


# ── 掉线对账（death sweeper） ────────────────────────────────────────────────
# 手机从任务中心被强杀时录音页卸载 effect 来不及跑、bye 发不出去，accepted 邀请会挂死，
# 电脑端 mic chip 一直亮着。手机端 AppState→background 是第一层（绝大多数场景即时 sendBye）；
# 这里是兜底：server.py 的周期 sweeper 调下面两个函数，把心跳超时的 accepted 邀请判掉线。

def mark_stale_phone_sessions(r: "Optional[SyncRedisLike]", now_ms: int) -> List[Dict[str, Any]]:
    """同步部分：扫描所有 accepted 邀请，把带心跳标记（hb）却超过 _HEARTBEAT_STALE_MS 没刷新
    的判为掉线（手机进程被强杀，/ping 心跳停）——标记 disconnected 落库，返回这些记录供上层
    发 SSE bye。只清带 hb 的新客户端；老客户端（从不 /ping）不归本机制管，保持旧行为不误杀。"""
    marked: List[Dict[str, Any]] = []
    if r is None:
        return marked
    try:
        for key in r.scan_iter(match=f"{_INVITE_KEY_PREFIX}*", count=200):
            try:
                raw = r.get(key)
            except Exception:
                continue
            if not raw:
                continue
            try:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                rec = json.loads(raw)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            rec = cast(Dict[str, Any], rec)
            if rec.get("status") != "accepted" or not rec.get("hb"):
                continue
            hb_ts = int(rec.get("hb_ts") or 0)
            if hb_ts and now_ms - hb_ts <= _HEARTBEAT_STALE_MS:
                continue
            rec["status"] = "disconnected"
            rec["disconnected_ts"] = now_ms
            rec["disconnect_reason"] = "phone_heartbeat_lost"
            try:
                _save_invite(r, rec, _INVITE_FINAL_TTL_SECONDS)
            except Exception as e:
                logger.warning("[remote_mic] sweep mark failed invite=%s: %s", rec.get("invite_id"), e)
                continue
            marked.append(rec)
    except Exception as e:
        logger.warning("[remote_mic] sweep scan failed: %s", e)
    return marked


async def emit_disconnect_bye(rec: Dict[str, Any]) -> None:
    """异步部分：对被 sweeper 判掉线的邀请发 SSE bye，电脑端 pill 熄灯 / chip 清除。"""
    await _emit_connection_event(rec.get("user_id") or "", rec, "bye")


# ── ASR WS 会话注册表（进程内） ──────────────────────────────────────────────

# session_id -> {"user_id", "ws"}；WS 对象只存在于建连的这台实例进程内
_WS_BY_SESSION: Dict[str, Dict[str, Any]] = {}


def register_ws(session_id: str, user_id: str, websocket: Any) -> None:
    _WS_BY_SESSION[session_id] = {"user_id": user_id, "ws": websocket}


def unregister_ws(session_id: str) -> None:
    _WS_BY_SESSION.pop(session_id, None)


def save_session_record(
    r: "Optional[SyncRedisLike]", session_id: str, *, user_id: str, forward_device_id: str,
    conversation_id: str, invite_id: str,
) -> None:
    rec = {
        "session_id": session_id,
        "user_id": user_id,
        "forward_device_id": forward_device_id,
        "conversation_id": conversation_id,
        "invite_id": invite_id,
        "ts": int(time.time() * 1000),
    }
    try:
        cast("SyncRedisLike", r).set(_session_key(session_id), json.dumps(rec, ensure_ascii=False), ex=_SESSION_TTL_SECONDS)
    except Exception as e:
        logger.warning("[remote_mic] save session failed session=%s: %s", session_id, e)


def delete_session_record(r: "Optional[SyncRedisLike]", session_id: str) -> None:
    try:
        cast("SyncRedisLike", r).delete(_session_key(session_id))
    except Exception:
        pass


# ── 路由 ─────────────────────────────────────────────────────────────────────

_AVAILABILITY_RANK = {"online": 2, "wakeable": 1, "offline": 0}


@router.get("/api/remote_mic/phones")
async def remote_mic_phones(user_id: str = Depends(get_current_user_id)):
    """电脑长按 mic 时列出可用手机。**数据源是 presence key**（SCAN 一圈逐 key GET）：

    - **在线**（online）= 记录 state=online 且未超时（前台 / 正握 SSE），能即时经 inbox SSE 送达。
      Android 与 iOS 一视同仁。
    - **可唤醒**（wakeable）= 离线但记录带 apns_token（后台 iOS，可被推送叫醒）。
    - **离线**（offline）= 离线且无 apns_token（Android，或 iOS 未注册推送）。

    离线设备也在列表里 —— presence 记录不随下线删除（leave 只置 state=offline），久未回来的由
    list_known_devices 按 30 天惰性剔除。选择键 **device_id**（{platform}_{uuid}）；iOS 带 token_hash
    兜旧桌面端（老构建仍按 token_hash 选设备与寻址）。同机 dev/prod 两 install 按 identifierForVendor
    去重，只留最近活跃那条（list_known_devices 已按 last_seen 降序，先到者最新）。"""
    r = _redis()
    devices = await asyncio.to_thread(
        beacon.list_known_devices, r, user_id, {"ios", "android"}
    )
    now_ms = int(time.time() * 1000)

    by_key: Dict[str, Dict[str, Any]] = {}
    seen_vendors: Set[str] = set()

    for rec in devices:  # 已按 last_seen 降序
        did = (rec.get("device_id") or "").strip()
        if not did:
            continue
        idfv = (rec.get("identifier_for_vendor") or "").strip()
        if idfv:
            if idfv in seen_vendors:
                continue
            seen_vendors.add(idfv)

        tok = (rec.get("apns_token") or "").strip()
        if beacon.is_online(rec, now_ms):
            availability = "online"
        elif tok:
            availability = "wakeable"  # 后台 iOS：有 token 可 APNs 唤醒
        else:
            availability = "offline"   # Android 无 token / iOS 未注册推送

        by_key[did] = {
            "device_id": did,
            "token_hash": token_hash(tok) if tok else "",  # iOS 带；旧桌面靠它选设备/寻址
            "platform": rec.get("platform") or "",
            "device_name": rec.get("device_name") or "",
            "presence": rec.get("state") or "",
            "last_seen_ts": int(rec.get("last_seen_ts") or 0),
            "availability": availability,
        }

    phones = sorted(
        by_key.values(),
        key=lambda p: (_AVAILABILITY_RANK.get(p["availability"], 0), p["last_seen_ts"]),
        reverse=True,
    )
    return {"phones": phones}


@router.post("/api/remote_mic/invite")
async def remote_mic_invite(
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """电脑发起邀请。同步 await 送达结果，delivered=false 时电脑直接提示不可达，不用干等 120s。

    **选择键 device_id（新）**：由**目标设备**的 beacon 在线态选通道 ——
      · 在线（beacon 有活记录，正握 inbox SSE）→ inbox SSE 定向下发（帧带 target_device_id，
        四端按各自 beacon device_id 过滤，**Android 通吃**；iOS 同时带 phone_token_hash 兜旧 App）；
      · 不在线但 iOS 有 APNs token → APNs 唤醒（bypass_presence_gate=True，绕开**用户级** foreground
        门，别的设备在前台不再压掉这台后台机的唤醒 —— 修掉多设备互压的老 bug）；
      · 都没有 → 不可达。

    **phone_token_hash（旧）**：老桌面构建的兼容路径，保持原「push_event 按用户级 presence 分流
    APNs / SSE tee」的行为不变。"""
    device_id = (body.get("device_id") or "").strip()
    phone_token_hash = (body.get("phone_token_hash") or "").strip()
    desktop_name = (body.get("desktop_name") or "").strip()
    desktop_device_id = (body.get("desktop_device_id") or "").strip()
    conversation_id = (body.get("conversation_id") or "").strip()
    if not device_id and not phone_token_hash:
        raise HTTPException(status_code=400, detail="device_id or phone_token_hash is required")
    if not desktop_device_id:
        # begin/result 帧靠它路由回电脑（inbox SSE 是用户级广播，接收端按此过滤）
        raise HTTPException(status_code=400, detail="desktop_device_id is required")

    r = _redis()

    # ── 新路径：device_id（beacon 驱动的通道选择）──────────────────────────────
    if device_id:
        if not beacon.owns_device(r, user_id, device_id):
            raise HTTPException(status_code=404, detail="device_id 不属于当前用户")
        live_rec = beacon.load_device(r, user_id, device_id)     # 在线？
        target_token = _resolve_token_for_device_id(r, user_id, device_id)  # iOS 可唤醒？
        tok_hash = token_hash(target_token) if target_token else ""

        invite_id = uuid.uuid4().hex
        rec = {
            "invite_id": invite_id,
            "user_id": user_id,
            "status": "pending",
            "target_device_id": device_id,
            "phone_token_hash": tok_hash,  # iOS 才有；供旧 App 构建 SSE 过滤兜底
            "desktop_name": desktop_name,
            "desktop_device_id": desktop_device_id,
            "conversation_id": conversation_id,
            "created_ts": int(time.time() * 1000),
        }
        _save_invite(r, rec, INVITE_TTL_SECONDS)

        delivered = False
        channel: Optional[str] = None
        reason: Optional[str] = None
        if live_rec is not None:
            # 在线 → inbox SSE 定向。帧带 target_device_id（四端过滤），iOS 附 phone_token_hash 兜旧 App。
            emitter = emitters.remote_mic_invite_emitter
            if emitter is not None:
                payload = {
                    "invite_id": invite_id,
                    "desktop_name": desktop_name,
                    "desktop_device_id": desktop_device_id,
                    "target_device_id": device_id,
                }
                if tok_hash:
                    payload["phone_token_hash"] = tok_hash
                try:
                    await emitter(user_id, payload)
                    delivered, channel = True, "sse"
                except Exception as e:
                    logger.warning("[remote_mic] SSE invite emit failed invite=%s: %s", invite_id, e)
                    reason = "sse_emit_failed"
            else:
                reason = "sse_unavailable"
        elif target_token is not None:
            # 后台 iOS → APNs 唤醒。bypass_presence_gate：按目标设备选的通道，不受用户级 foreground 干扰。
            result = await push_event(
                r, user_id,
                kind="remote_mic_invite",
                title=f"{desktop_name or '电脑'} 想用这台手机收音",
                body="点开进入录音页，说的话会实时出现在电脑上",
                conversation_id=conversation_id or None,
                extra={
                    "invite_id": invite_id,
                    "desktop_name": desktop_name,
                    "desktop_device_id": desktop_device_id,
                },
                dedup_ttl=10,          # 短去重护双击抖动；取消后马上重邀 10s 即放行
                dedup_scope=device_id,  # 按目标设备去重，邀请别的设备互不影响
                only_device_token=target_token,
                bypass_presence_gate=True,
            )
            if int(result.get("sent") or 0) > 0:
                delivered, channel = True, "apns"
            else:
                results: List[Any] = result.get("results") or []
                reason = result.get("skipped") or (results[0].get("reason") if results else None) or "send_failed"
        else:
            reason = "offline"  # 不在线且无可唤醒 token（后台 Android / 未注册）

        return {
            "invite_id": invite_id,
            "status": "pending",
            "delivered": delivered,
            "channel": channel,
            "reason": None if delivered else reason,
            "expires_in": INVITE_TTL_SECONDS,
        }

    # ── 旧路径：phone_token_hash（老桌面构建兼容，行为不变）────────────────────
    target_token = None
    for tok, _meta in _list_user_tokens(r, user_id):
        if token_hash(tok) == phone_token_hash:
            target_token = tok
            break
    if target_token is None:
        raise HTTPException(status_code=404, detail="phone_token_hash 不属于当前用户")

    invite_id = uuid.uuid4().hex
    rec = {
        "invite_id": invite_id,
        "user_id": user_id,
        "status": "pending",
        "phone_token_hash": phone_token_hash,
        "desktop_name": desktop_name,
        "desktop_device_id": desktop_device_id,
        "conversation_id": conversation_id,
        "created_ts": int(time.time() * 1000),
    }
    _save_invite(r, rec, INVITE_TTL_SECONDS)

    result = await push_event(
        r, user_id,
        kind="remote_mic_invite",
        title=f"{desktop_name or '电脑'} 想用这台手机收音",
        body="点开进入录音页，说的话会实时出现在电脑上",
        conversation_id=conversation_id or None,
        extra={
            "invite_id": invite_id,
            "desktop_name": desktop_name,
            "desktop_device_id": desktop_device_id,
        },
        dedup_ttl=10,  # 短去重：护双击抖动；「取消后马上重邀」10s 后即放行
        dedup_scope=phone_token_hash,  # 按目标手机去重，邀请别的手机互不影响
        only_device_token=target_token,
    )
    sse_teed = False
    if result.get("foreground"):
        # 前台通道：APNs 被 presence 压掉，邀请改走 inbox SSE 应用内弹卡片。
        # phone_token_hash 一并带上 —— SSE 是用户级广播，账户下每台设备都会收到这一帧；
        # 客户端（remoteMicInviteBus）按它与本机 APNs token hash 比对，非目标机静默丢弃，
        # 只有电脑选中那台弹卡片（不带 hash 的 APNs 通道已由 only_device_token 定向，无需过滤）。
        emitter = emitters.remote_mic_invite_emitter
        if emitter is not None:
            try:
                await emitter(user_id, {
                    "invite_id": invite_id,
                    "desktop_name": desktop_name,
                    "desktop_device_id": desktop_device_id,
                    "phone_token_hash": phone_token_hash,
                })
                sse_teed = True
            except Exception as e:
                logger.warning("[remote_mic] SSE invite tee failed invite=%s: %s", invite_id, e)

    apns_sent = int(result.get("sent") or 0) > 0
    delivered = apns_sent or sse_teed
    reason = result.get("skipped")
    if not delivered and not reason:
        results: List[Any] = result.get("results") or []
        reason = (results[0].get("reason") if results else None) or "send_failed"
    return {
        "invite_id": invite_id,
        "status": "pending",
        "delivered": delivered,
        "channel": "sse" if sse_teed else ("apns" if apns_sent else None),
        "reason": None if delivered else reason,
        "expires_in": INVITE_TTL_SECONDS,
    }


@router.get("/api/remote_mic/invite/{invite_id}")
async def remote_mic_invite_status(
    invite_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """手机点开通知后查邀请详情；进页后每次按住前也来查一次（status=disconnected 即
    电脑已断开，录音页就地结束）。过期/不存在/非本人统一回 expired，不区分泄露存在性。"""
    r = _redis()
    rec = load_invite(r, invite_id)
    if not rec or rec.get("user_id") != user_id:
        return {"invite_id": invite_id, "status": "expired"}
    out = {
        "invite_id": invite_id,
        "status": rec.get("status") or "expired",
        "desktop_name": rec.get("desktop_name") or "",
        "desktop_device_id": rec.get("desktop_device_id") or "",
        "conversation_id": rec.get("conversation_id") or "",
    }
    if rec.get("session_id"):
        out["session_id"] = rec["session_id"]
    return out


@router.post("/api/remote_mic/invite/{invite_id}/accept")
async def remote_mic_invite_accept(
    invite_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """手机进录音页：pending→accepted（幂等，重复调只刷 TTL），TTL 从邀请级 120s 升到
    会话级 2h —— per-press 模型里 invite 记录就是「连接」本体。SSE accepted 让电脑清
    60s 邀请定时器、chip 变「已连接」。非 pending/accepted（cancelled/disconnected/
    closed/过期）原样返回，手机据此进失效页。"""
    r = _redis()
    rec = load_invite(r, invite_id)
    if not rec or rec.get("user_id") != user_id:
        return {"invite_id": invite_id, "status": "expired"}
    status = rec.get("status") or "expired"
    if status in ("pending", "accepted"):
        rec["status"] = "accepted"
        rec.setdefault("accepted_ts", int(time.time() * 1000))
        try:
            _save_invite(r, rec, _CONNECTED_TTL_SECONDS)
        except Exception as e:
            logger.warning("[remote_mic] accept save failed invite=%s: %s", invite_id, e)
        await _emit_connection_event(user_id, rec, "accepted")
        status = "accepted"
    return {
        "invite_id": invite_id,
        "status": status,
        "desktop_name": rec.get("desktop_name") or "",
        "desktop_device_id": rec.get("desktop_device_id") or "",
        "conversation_id": rec.get("conversation_id") or "",
    }


@router.post("/api/remote_mic/invite/{invite_id}/ping")
async def remote_mic_invite_ping(
    invite_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """手机录音页存活心跳（每 ~5s）：accepted 时打上 hb 标记 + 刷 hb_ts + 续 TTL，让 death
    sweeper 知道手机进程还在。进程被强杀时心跳一停，sweeper ~20s 内判掉线、SSE bye 清电脑
    chip（唯一能覆盖「从前台直接强杀」的信号）。纯保活，不发任何 SSE。非 accepted 原样返回
    （手机据 status 也能在空闲期发现电脑已 disconnect，兜底 SSE/按住前轮询）。"""
    r = _redis()
    rec = load_invite(r, invite_id)
    if not rec or rec.get("user_id") != user_id:
        return {"invite_id": invite_id, "status": "expired"}
    if rec.get("status") == "accepted":
        rec["hb"] = True
        rec["hb_ts"] = int(time.time() * 1000)
        try:
            _save_invite(r, rec, _CONNECTED_TTL_SECONDS)
        except Exception as e:
            logger.warning("[remote_mic] ping save failed invite=%s: %s", invite_id, e)
    return {"invite_id": invite_id, "status": rec.get("status")}


@router.post("/api/remote_mic/invite/{invite_id}/send")
async def remote_mic_invite_send(
    invite_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """手机端点「发送」：让电脑把 composer 里已经落下的听写文字真正发出去（等同用户在电脑上
    点发送按钮）。**纯转发一条 SSE，不改邀请状态** —— 连接继续，用户可以接着说下一条。

    只对 accepted 有效；其余状态（电脑已断开 / 邀请过期）原样返回 ok=False + status，手机据此
    走既有失效路径就地结束录音页 —— 于是这个按钮顺带兼了一次「电脑还在吗」的探活。

    电脑侧真正的发送门槛（composer 是否为空、附件是否传完、agent 在跑时入待发队列）全在
    ChatConversationPanel.handleSendMessage 里，本端不做也做不了判断：手机不知道电脑
    composer 的内容。所以 ok=True 只代表「指令已送达电脑」，不代表「消息已发出」。"""
    r = _redis()
    rec = load_invite(r, invite_id)
    if not rec or rec.get("user_id") != user_id:
        return {"invite_id": invite_id, "status": "expired", "ok": False}
    status = rec.get("status") or "expired"
    if status != "accepted":
        return {"invite_id": invite_id, "status": status, "ok": False}
    await _emit_connection_event(user_id, rec, "send")
    return {"invite_id": invite_id, "status": status, "ok": True}


@router.post("/api/remote_mic/invite/{invite_id}/navigate")
async def remote_mic_invite_navigate(
    invite_id: str,
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """手机把录音页左侧手柄的一步操作转成电脑上的导航动作。**纯转发，不改邀请状态**。

    body: {axis: "x"|"y", delta: -1|+1}
      axis=x  切换上一个/下一个已打开对话（等同电脑 Cmd+←/→，一次一格）
      axis=y  滚动当前对话的消息区，上/下一屏区间（电脑侧一步 = 视口 35%）

    **delta 只表方向，不表幅度**：两个轴的「一步走多远」都由电脑端定义（x 是一格对话、
    y 是视口百分比），手机只说往哪边推。所以这里统一钳到 ±1 —— 幅度信息传过去电脑也不看。

    手柄是「时间驱动匀速步进」：手机侧每走一格发一条，服务端不累积也不节流 ——
    节奏完全由手机端定时器决定（推得越远间隔越短），服务端只当管道。
    与 /send 同构：只对 accepted 有效，非 accepted 回 ok=False 兼一次探活。"""
    axis = str(body.get("axis") or "x").strip().lower()
    if axis not in ("x", "y"):
        axis = "x"
    try:
        delta = int(body.get("delta") or 0)
    except (TypeError, ValueError):
        delta = 0
    delta = max(-1, min(1, delta))
    if delta == 0:
        return {"invite_id": invite_id, "status": "accepted", "ok": False, "reason": "zero_delta"}

    r = _redis()
    rec = load_invite(r, invite_id)
    if not rec or rec.get("user_id") != user_id:
        return {"invite_id": invite_id, "status": "expired", "ok": False}
    status = rec.get("status") or "expired"
    if status != "accepted":
        return {"invite_id": invite_id, "status": status, "ok": False}
    await _emit_connection_event(user_id, rec, "navigate", axis=axis, delta=delta)
    return {"invite_id": invite_id, "status": status, "ok": True}


@router.post("/api/remote_mic/invite/{invite_id}/bye")
async def remote_mic_invite_bye(
    invite_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """手机关闭录音页：accepted→closed + SSE bye 电脑清 chip。幂等；非 accepted
    （电脑已 disconnected / 已 closed / 过期）不动也不发 SSE。"""
    r = _redis()
    rec = load_invite(r, invite_id)
    if not rec or rec.get("user_id") != user_id:
        return {"invite_id": invite_id, "status": "expired"}
    if rec.get("status") == "accepted":
        rec["status"] = "closed"
        rec["closed_ts"] = int(time.time() * 1000)
        _save_invite(r, rec, _INVITE_FINAL_TTL_SECONDS)
        await _emit_connection_event(user_id, rec, "bye")
    return {"invite_id": invite_id, "status": rec.get("status")}


@router.post("/api/remote_mic/invite/{invite_id}/disconnect")
async def remote_mic_invite_disconnect(
    invite_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """电脑断开已建连的会话：accepted→disconnected + SSE bye 手机录音页就地结束
    （手机每次按住前的 GET 轮询仍在，兜底 SSE 断线；在录中的那次按住由电脑另行
    POST /session/{id}/stop 即时打断）。pending 的邀请走 /cancel。发起断开的电脑
    也会收到 bye 回显 —— 彼时 pill 已 stopRemoteDictation 本地清空，no-op。"""
    r = _redis()
    rec = load_invite(r, invite_id)
    if not rec or rec.get("user_id") != user_id:
        return {"invite_id": invite_id, "status": "expired"}
    if rec.get("status") == "accepted":
        rec["status"] = "disconnected"
        rec["disconnected_ts"] = int(time.time() * 1000)
        _save_invite(r, rec, _INVITE_FINAL_TTL_SECONDS)
        await _emit_connection_event(user_id, rec, "bye")
    return {"invite_id": invite_id, "status": rec.get("status")}


@router.post("/api/remote_mic/invite/{invite_id}/cancel")
async def remote_mic_invite_cancel(
    invite_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """电脑取消等待中的邀请；手机后点进来轮询会看见 cancelled。
    已 accepted 的不动 —— 那时该走 POST /invite/{id}/disconnect。"""
    r = _redis()
    rec = load_invite(r, invite_id)
    if not rec or rec.get("user_id") != user_id:
        return {"invite_id": invite_id, "status": "expired"}
    if rec.get("status") == "pending":
        rec["status"] = "cancelled"
        rec["cancelled_ts"] = int(time.time() * 1000)
        _save_invite(r, rec, _INVITE_FINAL_TTL_SECONDS)
    return {"invite_id": invite_id, "status": rec.get("status")}


@router.post("/api/remote_mic/session/{session_id}/stop")
async def remote_mic_session_stop(
    session_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """电脑打断手机在录的那一次按住：向该次 ASR WS 下发 remote_stop，手机等同松手收尾
    （finish → 最终 result → SSE done → 电脑 commit）。per-press 模型里只对在录的按住有
    WS 可打断；连接级断开另走 POST /invite/{id}/disconnect（手机按住前轮询发现）。"""
    r = _redis()
    raw = None
    try:
        raw = r.get(_session_key(session_id))
    except Exception:
        pass
    rec: Optional[Dict[str, Any]] = None
    if raw:
        try:
            rec = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except Exception:
            rec = None
    if not rec or rec.get("user_id") != user_id:
        return {"ok": False, "status": "not_found"}

    entry = _WS_BY_SESSION.get(session_id)
    if entry is None or entry.get("user_id") != user_id:
        # WS 不在本实例（多副本部署需 pubsub 转发，见模块 docstring）或刚好已断开
        return {"ok": False, "status": "ws_not_local"}
    try:
        await entry["ws"].send_json({"type": "remote_stop"})
    except Exception as e:
        logger.warning("[remote_mic] send remote_stop failed session=%s: %s", session_id, e)
        return {"ok": False, "status": "ws_send_failed"}
    return {"ok": True, "status": "stopping"}
