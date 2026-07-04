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


def _query_param(websocket: WebSocket, name: str) -> str:
    query_string = (websocket.scope.get("query_string") or b"").decode("utf-8")
    prefix = f"{name}="
    for part in query_string.split("&"):
        if part.startswith(prefix):
            return unquote(part.split("=", 1)[1])
    return ""


def _token_from_query(websocket: WebSocket) -> str:
    return _query_param(websocket, "access_token")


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


@router.websocket("/api/ws/audio")
async def ws_audio(websocket: WebSocket):
    """服务端驱动 TTS 的音频订阅端点（纯下行）。

    WS /api/ws/audio?conversation_id=...&access_token=...

    连上即成为该对话的音频订阅者：后端在该对话的 chat_v2 run 产出 token 时自己切句合成，
    把 PCM 扇给所有订阅者。客户端不参与切句/合成，只收 PCM 播放。

    服务端 → 客户端:
        {"type":"ready","sample_rate":24000,"format":"pcm","channels":1}   订阅就绪
        {"type":"speak_start","run_id":...,"sample_rate":...}              某 run 的一段语音开始
        二进制帧                                                            原始音频分片(s16le PCM)
        {"type":"speak_end","run_id":...}                                  该段语音结束

    run_id 做段级标签：客户端据此在新段开始时清旧排程，避免抢占/改口时叠音。
    鉴权同 /api/ws/tts：query 传 Flops access_token。默认关闭由客户端控制（开=连，关=断）。
    """
    token = _token_from_query(websocket)
    conversation_id = _query_param(websocket, "conversation_id")
    user_id = None
    if token and app_state.redis_client_user is not None:
        try:
            user_id = get_user_id_from_token(token, app_state.redis_client_user)
        except Exception:
            pass
    if not user_id:
        await websocket.close(code=4401, reason="Missing or invalid access_token (query)")
        return
    if not conversation_id:
        await websocket.close(code=4400, reason="Missing conversation_id (query)")
        return

    from tts_system.audio_broker import audio_hub

    settings = VolcTTSSettings.from_config()
    await websocket.accept()
    await websocket.send_json(
        {
            "type": "ready",
            "sample_rate": settings.sample_rate,
            "format": settings.audio_format,
            "channels": 1,
        }
    )

    q = audio_hub.subscribe(user_id, conversation_id)

    async def pump():
        """hub → client：把扇出的帧转成 WS 消息。"""
        while True:
            frame = await q.get()
            if frame.kind == "audio":
                await websocket.send_bytes(frame.audio)
            elif frame.kind == "speak_start":
                await websocket.send_json(
                    {"type": "speak_start", "run_id": frame.run_id, "sample_rate": frame.sample_rate}
                )
            elif frame.kind == "speak_end":
                await websocket.send_json({"type": "speak_end", "run_id": frame.run_id})
            elif frame.kind == "audio_saved":
                # 控制帧：音频已落库，把 audio 元数据（segments/encrypted/…）作为文本 JSON 下发，
                # 前端据 run_id 给对应消息注入 metadata.audio → 播放按钮即刻出现（无需刷新）。
                await websocket.send_json(
                    {"type": "audio_saved", "run_id": frame.run_id, "audio": frame.meta or {}}
                )

    async def reader():
        """纯订阅端点：客户端一般不发内容，仅靠此感知断连（收到 disconnect 即返回）。"""
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                return

    pump_task = asyncio.create_task(pump())
    reader_task = asyncio.create_task(reader())
    try:
        done, pending = await asyncio.wait(
            [pump_task, reader_task], return_when=asyncio.FIRST_COMPLETED
        )
        for t in pending:
            t.cancel()
    except Exception as e:
        logger.warning("ws_audio error user=%s conv=%s: %s", user_id, conversation_id, e)
    finally:
        audio_hub.unsubscribe(user_id, conversation_id, q)
        for t in (pump_task, reader_task):
            if not t.done():
                t.cancel()
        try:
            await websocket.close()
        except Exception:
            pass
