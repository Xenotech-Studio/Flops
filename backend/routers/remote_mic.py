"""跨设备语音输入（「电脑主导邀请」模型）—— 控制面。

REST /api/remote_mic/*：
    GET  /phones                     电脑列出本账号可收音的手机（APNs token 注册表 + presence）
    POST /invite                     电脑发起邀请：写 Redis 邀请 + 双通道下发（手机后台→APNs
                                     kind=remote_mic_invite；前台→inbox SSE type=remote_mic_invite）
    GET  /invite/{invite_id}         手机点开通知后查邀请状态（pending/accepted/cancelled/expired）
    POST /invite/{invite_id}/cancel  电脑取消等待中的邀请
    POST /session/{session_id}/stop  电脑结束远程收音：向手机的 ASR WS 下发 {type:'remote_stop'}

数据面在 routers/asr.py：手机 ASR WS 建连带 invite_id → 校验并标 accepted → 识别结果
tee 成 remote_dictation SSE 帧（begin/result/done）经 app_state.remote_dictation_emitter
流向电脑的 inbox SSE。

注册表：WS 连接对象只能存进程内（_WS_BY_SESSION），Redis 只存会话元数据
remote_mic:session:{id}。与 inbox SSE 同为单实例假设 —— 多副本部署时 stop 需接
Redis pubsub 转发（server.py _inbox_sse_subscribers 的备注是同一议题）。
"""
import hashlib
import json
import logging
import time
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException

import app_state
from common.push_apns import _list_user_tokens, _read_presence, push_event

logger = logging.getLogger(__name__)

router = APIRouter()
get_current_user_id = app_state.get_current_user_id

_INVITE_KEY_PREFIX = "remote_mic:invite:"
_SESSION_KEY_PREFIX = "remote_mic:session:"
INVITE_TTL_SECONDS = 120
# accepted/cancelled 终态保留一段时间供双方轮询查看，之后自然过期
_INVITE_FINAL_TTL_SECONDS = 600
_SESSION_TTL_SECONDS = 2 * 3600
# token 注册时间早于此视为「离线」候选（手机端每次启动会重新 register，长期未刷新说明久未打开）
_TOKEN_STALE_MS = 30 * 24 * 3600 * 1000


def _redis():
    r = app_state.redis_client_user
    if r is None:
        raise HTTPException(status_code=503, detail="Redis not ready")
    return r


def token_hash(device_token: str) -> str:
    """APNs 原始 token 不下发给电脑端，选设备用 sha256 前 16 位指代。"""
    return hashlib.sha256(device_token.encode("utf-8")).hexdigest()[:16]


def _invite_key(invite_id: str) -> str:
    return f"{_INVITE_KEY_PREFIX}{invite_id}"


def _session_key(session_id: str) -> str:
    return f"{_SESSION_KEY_PREFIX}{session_id}"


def load_invite(r, invite_id: str) -> Optional[Dict[str, Any]]:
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
        return rec if isinstance(rec, dict) else None
    except Exception:
        return None


def _save_invite(r, rec: Dict[str, Any], ttl: int) -> None:
    r.set(_invite_key(rec["invite_id"]), json.dumps(rec, ensure_ascii=False), ex=ttl)


def mark_invite_accepted(r, rec: Dict[str, Any], *, session_id: str) -> None:
    """routers/asr.py 在手机 WS 建连校验通过后调用；session_id 一并落进记录，
    电脑若错过 SSE begin 帧还能靠轮询 GET /invite/{id} 拿到它来 stop。"""
    rec["status"] = "accepted"
    rec["session_id"] = session_id
    rec["accepted_ts"] = int(time.time() * 1000)
    try:
        _save_invite(r, rec, _INVITE_FINAL_TTL_SECONDS)
    except Exception as e:
        logger.warning("[remote_mic] mark accepted failed invite=%s: %s", rec.get("invite_id"), e)


# ── ASR WS 会话注册表（进程内） ──────────────────────────────────────────────

# session_id -> {"user_id", "ws"}；WS 对象只存在于建连的这台实例进程内
_WS_BY_SESSION: Dict[str, Dict[str, Any]] = {}


def register_ws(session_id: str, user_id: str, websocket: Any) -> None:
    _WS_BY_SESSION[session_id] = {"user_id": user_id, "ws": websocket}


def unregister_ws(session_id: str) -> None:
    _WS_BY_SESSION.pop(session_id, None)


def save_session_record(
    r, session_id: str, *, user_id: str, forward_device_id: str,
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
        r.set(_session_key(session_id), json.dumps(rec, ensure_ascii=False), ex=_SESSION_TTL_SECONDS)
    except Exception as e:
        logger.warning("[remote_mic] save session failed session=%s: %s", session_id, e)


def delete_session_record(r, session_id: str) -> None:
    try:
        r.delete(_session_key(session_id))
    except Exception:
        pass


# ── 路由 ─────────────────────────────────────────────────────────────────────

@router.get("/api/remote_mic/phones")
async def remote_mic_phones(user_id: str = Depends(get_current_user_id)):
    """电脑长按 mic 时列出可用手机。presence 是用户级（flops:apns:presence:{user_id}
    只有一份），每台设备返回同一值；availability 按 presence + token 新旧粗分：
    foreground→online（在线）/ 其余且 token 未过期→wakeable（推送可唤醒）/ 旧 token→offline。"""
    r = _redis()
    presence = _read_presence(r, user_id)
    now_ms = int(time.time() * 1000)
    phones = []
    for tok, meta in _list_user_tokens(r, user_id):
        ts = int(meta.get("ts") or 0)
        if presence == "foreground":
            availability = "online"
        elif now_ms - ts <= _TOKEN_STALE_MS:
            availability = "wakeable"
        else:
            availability = "offline"
        phones.append({
            "token_hash": token_hash(tok),
            "device_name": meta.get("device_name") or "",
            "env": meta.get("env") or "",
            "presence": presence,
            "last_seen_ts": ts,
            "availability": availability,
        })
    return {"phones": phones}


@router.post("/api/remote_mic/invite")
async def remote_mic_invite(
    body: dict = Body(...),
    user_id: str = Depends(get_current_user_id),
):
    """电脑发起邀请。同步 await 推送拿送达结果，delivered=false 时电脑直接提示不可达，
    不用干等 120s 超时。

    双通道：手机后台/未知 → APNs 系统通知（点开经 DeepLinkRouter 进录音页）；手机前台 →
    push_event 按 presence 压掉 APNs、返回 foreground=True，邀请改 tee 到 inbox SSE，
    FlopsMobile 弹应用内确认卡片。两条通道按 presence 分流，不会同时生效。"""
    phone_token_hash = (body.get("phone_token_hash") or "").strip()
    desktop_name = (body.get("desktop_name") or "").strip()
    desktop_device_id = (body.get("desktop_device_id") or "").strip()
    conversation_id = (body.get("conversation_id") or "").strip()
    if not phone_token_hash:
        raise HTTPException(status_code=400, detail="phone_token_hash is required")
    if not desktop_device_id:
        # begin/result 帧靠它路由回电脑（inbox SSE 是用户级广播，接收端按此过滤）
        raise HTTPException(status_code=400, detail="desktop_device_id is required")

    r = _redis()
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
        # phone_token_hash 一并带上 —— SSE 是用户级广播，多手机场景客户端可按它过滤（当前不滤）。
        emitter = app_state.remote_mic_invite_emitter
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
        results = result.get("results") or []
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
    """手机点开通知后查邀请详情；过期/不存在/非本人统一回 expired，不区分泄露存在性。"""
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


@router.post("/api/remote_mic/invite/{invite_id}/cancel")
async def remote_mic_invite_cancel(
    invite_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """电脑取消等待中的邀请；手机后点进来轮询会看见 cancelled。
    已 accepted 的不动 —— 那时该走 POST /session/{id}/stop。"""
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
    """电脑断开远程 mic：向手机的 ASR WS 下发 remote_stop，手机等同用户点停止收尾
    （发 finish → 火山出最终结果 → SSE done → 电脑 commit）。"""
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
