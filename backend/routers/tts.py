"""实时语音合成(TTS)中转。

WS /api/ws/tts?access_token=...

客户端 → 服务端(JSON 文本):
    {"type":"text","text":"要合成的一段文本"}   可多次发,做流式合成(边收 LLM 边喂)
    {"type":"finish"}                            文本发完:通知火山收尾,把剩余音频出完
    {"type":"cancel"}                            放弃本次合成,直接关闭

服务端 → 客户端:
    {"type":"ready","sample_rate":24000,"format":"pcm","channels":1}   会话已建立,可以发文本
    二进制帧                                       原始音频分片(默认 s16le PCM,单声道,采样率见 ready)
    {"type":"sentence_start","text":...}          一句合成开始(可用于字幕)
    {"type":"sentence_end"}                        一句合成结束
    {"type":"done"}                                全部音频已发完
    {"type":"error","code":...,"message":...}

一次 WS 连接 = 一次合成会话(与 /api/ws/asr 对称,方向相反)。鉴权同 ASR:
query 传 Flops access_token。
"""
import asyncio
import json
import logging
from urllib.parse import unquote

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

import app_state
from tts_system.volc_client import VolcTTSError, VolcTTSSession, VolcTTSSettings
from user_system import get_user_id_from_token

logger = logging.getLogger(__name__)

router = APIRouter()


def _token_from_query(websocket: WebSocket) -> str:
    query_string = (websocket.scope.get("query_string") or b"").decode("utf-8")
    for part in query_string.split("&"):
        if part.startswith("access_token="):
            return unquote(part.split("=", 1)[1])
    return ""


@router.websocket("/api/ws/tts")
async def ws_tts(websocket: WebSocket):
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

    settings = VolcTTSSettings.from_config()
    if not settings.configured:
        await websocket.close(code=1011, reason="VOLC_TTS_APP_KEY / VOLC_TTS_ACCESS_KEY not configured")
        return

    await websocket.accept()
    session = VolcTTSSession(settings, uid=user_id)
    try:
        await session.connect()
    except Exception as e:
        logger.warning("volc tts connect failed user=%s: %s", user_id, e)
        try:
            await websocket.send_json({"type": "error", "code": None, "message": f"TTS upstream connect failed: {e}"})
        except Exception:
            pass
        await session.close()
        try:
            await websocket.close()
        except Exception:
            pass
        return

    await websocket.send_json(
        {
            "type": "ready",
            "sample_rate": settings.sample_rate,
            "format": settings.audio_format,
            "channels": 1,
        }
    )
    cancelled = False

    async def from_client():
        """客户端文本 → 火山。返回时要么 finish 已发出,要么连接断了。"""
        nonlocal cancelled
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("type") != "websocket.receive":
                    continue
                text = msg.get("text")
                if not text:
                    continue
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    continue
                mtype = data.get("type")
                if mtype == "text":
                    chunk = data.get("text") or ""
                    if chunk:
                        await session.send_text(chunk)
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
            logger.warning("tts relay from_client error user=%s: %s", user_id, e)
        # 客户端没发 finish 就断了:补一个结束标记,让火山把已收文本合成完
        # (音频无人接收也无妨,events 循环会随连接关闭退出)
        try:
            await session.finish()
        except Exception:
            pass

    async def from_volc():
        try:
            async for ev in session.events():
                if cancelled:
                    return
                if ev.kind == "audio":
                    await websocket.send_bytes(ev.audio)
                elif ev.kind == "sentence_start":
                    await websocket.send_json({"type": "sentence_start", "text": ev.text})
                elif ev.kind == "sentence_end":
                    await websocket.send_json({"type": "sentence_end"})
                elif ev.kind == "done":
                    await websocket.send_json({"type": "done"})
        except VolcTTSError as e:
            logger.warning("volc tts error user=%s logid=%s: %s", user_id, session.logid, e)
            try:
                await websocket.send_json({"type": "error", "code": e.code, "message": e.message})
            except Exception:
                pass
        except (WebSocketDisconnect, RuntimeError):
            pass  # 客户端先断开,send_* 失败
        except Exception as e:
            logger.warning("tts relay from_volc error user=%s: %s", user_id, e)

    try:
        await asyncio.gather(from_client(), from_volc())
    finally:
        await session.close()
        try:
            await websocket.close()
        except Exception:
            pass
