"""实时语音识别中转。

WS /api/ws/asr?access_token=...

客户端 → 服务端:
    二进制帧            raw PCM(16kHz/16bit/mono/pcm_s16le),建议 200ms ≈ 6400 字节一片
    {"type":"audio","data":"<base64>"}   不便发二进制时的等价形式
    {"type":"finish"}   说完了:转发结束标记给火山,等最终结果
    {"type":"cancel"}   放弃本次识别,直接关闭

服务端 → 客户端(均为 JSON 文本):
    {"type":"ready"}                                        火山会话已建立,可以开始发音频
    {"type":"result","text":...,"utterances":[{"text","definite","start_time","end_time"}],"last":bool}
                       text 为当前全量识别文本;utterance.definite=true 的分句不会再变
    {"type":"done"}                                         最终结果已发完
    {"type":"error","code":...,"message":...}

一次 WS 连接 = 一次听写会话(按下说话→松开/确认结束)。鉴权与 /api/flowdoc/ws 一致:
query 传 Flops access_token。
"""
import asyncio
import base64
import binascii
import json
import logging
from urllib.parse import unquote

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

import app_state
from asr_system.volc_client import VolcASRError, VolcASRSession, VolcASRSettings
from user_system import get_user_id_from_token

logger = logging.getLogger(__name__)

router = APIRouter()


def _token_from_query(websocket: WebSocket) -> str:
    query_string = (websocket.scope.get("query_string") or b"").decode("utf-8")
    for part in query_string.split("&"):
        if part.startswith("access_token="):
            return unquote(part.split("=", 1)[1])
    return ""


@router.websocket("/api/ws/asr")
async def ws_asr(websocket: WebSocket):
    token = _token_from_query(websocket)
    user_id = None
    if token and app_state.redis_client_user is not None:
        try:
            user_id = get_user_id_from_token(token, app_state.redis_client_user)
        except Exception:
            pass
    if not user_id:
        await websocket.close(code=4401, reason="Missing or invalid access_token (query)")
        return

    settings = VolcASRSettings.from_config()
    if not settings.configured:
        await websocket.close(code=1011, reason="VOLC_ASR_APP_KEY / VOLC_ASR_ACCESS_KEY not configured")
        return

    await websocket.accept()
    session = VolcASRSession(settings, uid=user_id)
    try:
        await session.connect()
    except Exception as e:
        logger.warning("volc asr connect failed user=%s: %s", user_id, e)
        try:
            await websocket.send_json({"type": "error", "code": None, "message": f"ASR upstream connect failed: {e}"})
        except Exception:
            pass
        await session.close()
        try:
            await websocket.close()
        except Exception:
            pass
        return

    await websocket.send_json({"type": "ready"})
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
        # (结果无人接收也无妨,events 循环会随连接关闭退出)
        try:
            await session.finish()
        except Exception:
            pass

    async def from_volc():
        try:
            async for ev in session.events():
                if cancelled:
                    return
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
            if not cancelled:
                await websocket.send_json({"type": "done"})
        except VolcASRError as e:
            logger.warning("volc asr error user=%s logid=%s: %s", user_id, session.logid, e)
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
        await session.close()
        try:
            await websocket.close()
        except Exception:
            pass
