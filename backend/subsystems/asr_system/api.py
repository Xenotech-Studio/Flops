"""实时语音识别中转。

WS /api/ws/asr?access_token=...[&invite_id=...][&forward_to=...]

客户端 → 服务端:
    二进制帧            raw PCM(16kHz/16bit/mono/pcm_s16le),建议 200ms ≈ 6400 字节一片
    {"type":"audio","data":"<base64>"}   不便发二进制时的等价形式
    {"type":"finish"}   说完了:转发结束标记给火山,等最终结果
    {"type":"cancel"}   放弃本次识别,直接关闭

服务端 → 客户端(均为 JSON 文本):
    {"type":"ready","session_id"?}                          火山会话已建立,可以开始发音频(远程模式带 session_id)
    {"type":"result","text":...,"utterances":[{"text","definite","start_time","end_time"}],"last":bool}
                       text 为当前全量识别文本;utterance.definite=true 的分句不会再变
    {"type":"done"}                                         最终结果已发完
    {"type":"remote_stop"}                                  远程听写:电脑要求结束,请等同用户点停止(回 finish)
    {"type":"error","code":...,"message":...}

一次 WS 连接 = 一次听写会话(按下说话→松开/确认结束)。鉴权与 /api/flowdoc/ws 一致:
query 传 Flops access_token。

远程听写(跨设备语音输入,电脑主导邀请模型;控制面见 routers/remote_mic.py):
    query 带 invite_id —— 手机点邀请通知进来。校验 Redis 邀请 status=pending 后标 accepted,
    识别结果 tee 成 remote_dictation 帧经 emitters.remote_dictation_emitter 广播到电脑的
    inbox SSE:
        {type:'remote_dictation', event:'begin'|'result'|'done'|'cancelled'|'error',
         session_id, forward_device_id, conversation_id?, ...}
    result 帧带 text(全量)/final;begin 之后必有恰好一个终态帧(done/cancelled/error),
    异常断线在 finally 兜底补 done,电脑据此 commit 已收灰字。
    query 只带 forward_to(目标设备 id)不带 invite_id —— 免邀请直转模式(预留,如扫码直连)。
"""
import asyncio
import base64
import binascii
import json
import logging
import uuid
from typing import Any, Dict
from urllib.parse import unquote

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from infra import redis_clients
from subsystems.inbox_system import emitters
from subsystems.asr_system.volc_client import VolcASRError, VolcASRSession, VolcASRSettings
from subsystems.asr_system import remote_mic
from subsystems.user_system import get_user_id_from_token
from subsystems.auth_system.current_user import ws_access_token

logger = logging.getLogger(__name__)

router = APIRouter()


def _query_params(websocket: WebSocket) -> Dict[str, str]:
    query_string = (websocket.scope.get("query_string") or b"").decode("utf-8")
    out: Dict[str, str] = {}
    for part in query_string.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = unquote(v)
    return out


async def _safe_close(websocket: WebSocket) -> None:
    try:
        await websocket.close()
    except Exception:
        pass


@router.websocket("/api/ws/asr")
async def ws_asr(websocket: WebSocket) -> None:
    params = _query_params(websocket)
    # query ?access_token= 优先；cookie 模式（浏览器无 JS token）回退 SSO Cookie estore_access_token。
    token = ws_access_token(websocket) or ""
    user_id = None
    if token and redis_clients.redis_client_user is not None:
        try:
            user_id = get_user_id_from_token(token, redis_clients.redis_client_user)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
        except Exception:
            pass
    if not user_id:
        await websocket.close(code=4401, reason="Missing or invalid access_token (query)")
        return

    settings = VolcASRSettings.from_config()
    if not settings.configured:
        await websocket.close(
            code=1011,
            reason="VOLC_ASR_API_KEY (or legacy VOLC_ASR_APP_KEY / VOLC_ASR_ACCESS_KEY) not configured",
        )
        return

    await websocket.accept()

    # ── 远程听写会话装配(非远程时 is_remote=False,以下全部旁路,走原有本机听写) ──
    r_user = redis_clients.redis_client_user
    invite_id = (params.get("invite_id") or "").strip()
    forward_to = (params.get("forward_to") or "").strip()
    session_id = ""
    forward_device_id = ""
    remote_conversation_id = ""
    if invite_id:
        rec = remote_mic.load_invite(r_user, invite_id)
        if not rec or rec.get("user_id") != user_id or rec.get("status") != "pending":
            status = (rec.get("status") if rec and rec.get("user_id") == user_id else None) or "expired"
            try:
                await websocket.send_json({
                    "type": "error",
                    "code": f"invite_{status}",
                    "message": "邀请已取消" if status == "cancelled" else "邀请已失效，请在电脑上重新发起",
                })
            except Exception:
                pass
            await _safe_close(websocket)
            return
        session_id = uuid.uuid4().hex
        remote_mic.mark_invite_accepted(r_user, rec, session_id=session_id)
        forward_device_id = (rec.get("desktop_device_id") or forward_to or "").strip()
        remote_conversation_id = (rec.get("conversation_id") or "").strip()
    elif forward_to:
        session_id = uuid.uuid4().hex
        forward_device_id = forward_to
    is_remote = bool(session_id and forward_device_id)

    remote_ended = False  # 终态帧(done/cancelled/error)只发一次,断线兜底在最外层 finally

    async def _remote_emit(event: str, **fields: Any) -> None:
        nonlocal remote_ended
        if not is_remote:
            return
        if event in ("done", "cancelled", "error"):
            if remote_ended:
                return
            remote_ended = True
        emitter = emitters.remote_dictation_emitter
        if emitter is None:
            return
        payload = {"event": event, "session_id": session_id, "forward_device_id": forward_device_id}
        if remote_conversation_id:
            payload["conversation_id"] = remote_conversation_id
        payload.update(fields)
        try:
            await emitter(user_id, payload)
        except Exception as e:
            logger.warning("remote dictation emit failed user=%s session=%s: %s", user_id, session_id, e)

    session = VolcASRSession(settings, uid=user_id)
    try:
        await session.connect()
    except Exception as e:
        logger.warning("volc asr connect failed user=%s: %s", user_id, e)
        await _remote_emit("error", message="语音服务连接失败")
        try:
            await websocket.send_json({"type": "error", "code": None, "message": f"ASR upstream connect failed: {e}"})
        except Exception:
            pass
        await session.close()
        await _safe_close(websocket)
        return

    if is_remote:
        remote_mic.register_ws(session_id, user_id, websocket)
        remote_mic.save_session_record(
            r_user, session_id,
            user_id=user_id, forward_device_id=forward_device_id,
            conversation_id=remote_conversation_id, invite_id=invite_id,
        )

    ready_frame = {"type": "ready"}
    if is_remote:
        ready_frame["session_id"] = session_id
    await websocket.send_json(ready_frame)
    if is_remote:
        await _remote_emit("begin", invite_id=invite_id or None)
    cancelled = False

    async def from_client():
        """客户端音频 → 火山。返回时要么 finish 已发出,要么连接断了。"""
        nonlocal cancelled
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("type") != "websocket.receive":
                    continue
                if msg.get("bytes") is not None:
                    await session.send_audio(msg["bytes"])
                    continue
                text = msg.get("text")
                if not text:
                    continue
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    continue
                mtype = data.get("type")
                if mtype == "audio":
                    try:
                        await session.send_audio(base64.b64decode(data.get("data") or ""))
                    except (binascii.Error, ValueError):
                        pass
                elif mtype == "finish":
                    await session.finish()
                    return
                elif mtype == "cancel":
                    cancelled = True
                    await session.close()  # 解除 from_volc 的 recv 阻塞
                    return
        except WebSocketDisconnect:
            pass
        except Exception as e:
            logger.warning("asr relay from_client error user=%s: %s", user_id, e)
        # 客户端没发 finish 就断了:补一个结束标记,让火山把已收音频出完最终结果
        # (本机模式结果无人接收也无妨;远程模式 from_volc 会继续把尾段结果 tee 给电脑)
        try:
            await session.finish()
        except Exception:
            pass

    async def from_volc():
        phone_gone = False  # 远程模式:手机端断了不中断循环,火山剩余结果继续流向电脑
        try:
            async for ev in session.events():
                if cancelled:
                    return
                await _remote_emit("result", text=ev.text, final=bool(ev.is_last))
                if phone_gone:
                    continue
                try:
                    await websocket.send_json(
                        {
                            "type": "result",
                            "text": ev.text,
                            "utterances": [
                                {
                                    "text": u.text,
                                    "definite": u.definite,
                                    "start_time": u.start_time,
                                    "end_time": u.end_time,
                                }
                                for u in ev.utterances
                            ],
                            "last": ev.is_last,
                        }
                    )
                except (WebSocketDisconnect, RuntimeError):
                    if not is_remote:
                        return
                    phone_gone = True
            if not cancelled:
                await _remote_emit("done")
                if not phone_gone:
                    try:
                        await websocket.send_json({"type": "done"})
                    except (WebSocketDisconnect, RuntimeError):
                        pass
        except VolcASRError as e:
            logger.warning("volc asr error user=%s logid=%s: %s", user_id, session.logid, e)
            await _remote_emit("error", message=e.message)
            try:
                await websocket.send_json({"type": "error", "code": e.code, "message": e.message})
            except Exception:
                pass
        except (WebSocketDisconnect, RuntimeError):
            pass  # 客户端先断开,send_json 失败
        except Exception as e:
            logger.warning("asr relay from_volc error user=%s: %s", user_id, e)

    try:
        await asyncio.gather(from_client(), from_volc())
    finally:
        if is_remote:
            remote_mic.unregister_ws(session_id)
            remote_mic.delete_session_record(r_user, session_id)
            # 终态帧兜底:正常路径 done/error 已发(_remote_emit 内部幂等);
            # 手机 cancel → cancelled(电脑丢弃灰字);其余异常断线 → done(电脑 commit 已收灰字)
            await _remote_emit("cancelled" if cancelled else "done")
        await session.close()
        await _safe_close(websocket)
