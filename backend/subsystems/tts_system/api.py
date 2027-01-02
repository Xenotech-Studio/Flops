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
import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any, AsyncIterator, Dict, List, Optional, Set, cast
from urllib.parse import unquote

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from infra import redis_clients
from subsystems.tts_system import on_demand as tts_on_demand
from subsystems.tts_system.voices import (
    VOICE_PREVIEW_TEXT,
    build_voices_payload,
    get_conversation_speech_rate_payload,
    normalize_speaker,
    normalize_speech_rate,
    resolve_user_tts_settings,
    write_conversation_speech_rate,
)
from subsystems.tts_system.volc_client import VolcTTSError, VolcTTSSession, VolcTTSSettings
from subsystems.user_system import get_user_id_from_token
from subsystems.auth_system.current_user import get_current_user_id, ws_access_token

if TYPE_CHECKING:
    from subsystems.tts_system.audio_broker import AudioFrame, Channel, Interest

logger = logging.getLogger(__name__)

router = APIRouter()

# 服务端心跳：纯下行订阅端点（/api/ws/audio[/global]）没有其他固定写操作，若客户端半死（进程被杀、
# 掉网、无 TCP FIN）则 receive() 会永久阻塞、后端察觉不到断开 → 渠道滞留 → 别的端（如 Desktop）被
# 一直误标"被压制"。故 pump 空闲超过此值就发一个应用层 ping：send 抛错即判定 socket 已死，收网 →
# unregister → _sync_status 通知其他端。客户端忽略 {"type":"ping"}（Desktop/Mobile/Web 均已确认）。
_WS_PING_INTERVAL = 20.0


def _query_param(websocket: WebSocket, name: str) -> str:
    query_string = (websocket.scope.get("query_string") or b"").decode("utf-8")
    prefix = f"{name}="
    for part in query_string.split("&"):
        if part.startswith(prefix):
            return unquote(part.split("=", 1)[1])
    return ""


def _parse_preview_speech_rate(raw: str) -> Optional[int]:
    if re.fullmatch(r"-?[0-9]{1,3}", raw) is None:
        return None
    return normalize_speech_rate(int(raw))


def _token_from_query(websocket: WebSocket) -> str:
    # query ?access_token= 优先；cookie 模式（浏览器无 JS token）回退 SSO Cookie estore_access_token。
    return ws_access_token(websocket) or ""


def _resolve_preview_user_id(
    authorization: Optional[str],
    estore_access_token: Optional[str],
    access_token: Optional[str],
) -> str:
    """解析用户试听请求身份（Bearer / query access_token / SSO Cookie），与 /api/ws/tts 鉴权一致。"""
    candidates: List[str] = []
    if authorization and authorization.strip().lower().startswith("bearer "):
        candidates.append(authorization.strip()[7:].strip())
    if access_token and access_token.strip():
        candidates.append(access_token.strip())
    if estore_access_token and estore_access_token.strip():
        candidates.append(estore_access_token.strip())

    r = redis_clients.redis_client_user
    if r is None:
        raise HTTPException(status_code=503, detail="Auth service not ready")
    for tok in candidates:
        try:
            uid = get_user_id_from_token(tok, r)  # pyright: ignore[reportArgumentType] —— user_system 标的是 redis.Redis；同一份 redis-py 实例满足两边
            if uid:
                return uid
        except Exception:
            continue
    raise HTTPException(status_code=401, detail="Not authenticated")


@router.get("/api/tts/voices")
async def list_tts_voices(
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """返回当前服务端支持的豆包朗读音色目录及该账号当前的音色偏好。"""
    return await asyncio.to_thread(build_voices_payload, user_id)


class ConversationSpeechRateRequest(BaseModel):
    speech_rate: Optional[int] = None


@router.get("/api/tts/conversations/{conversation_id}/speech-rate")
async def get_conversation_tts_speech_rate(
    conversation_id: str,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """读取某对话的语速覆盖值与当前最终生效语速（对话级覆盖全局默认）。"""
    return await asyncio.to_thread(get_conversation_speech_rate_payload, user_id, conversation_id)


@router.post("/api/tts/conversations/{conversation_id}/speech-rate")
async def set_conversation_tts_speech_rate(
    conversation_id: str,
    body: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """设置或清除（null）某对话的语速覆盖值（[-50, 100] 整数，不触碰加密正文与消息历史）。"""
    if "speech_rate" not in body:
        raise HTTPException(status_code=422, detail="speech_rate 字段必填（-50 到 100 的整数或 null）")
    return await asyncio.to_thread(
        write_conversation_speech_rate,
        user_id,
        conversation_id,
        body.get("speech_rate"),
    )


class SynthesizeMessageRequest(BaseModel):
    conversation_id: str
    msg_id: Optional[str] = None
    run_id: Optional[str] = None
    k_conv_wire: Optional[str] = None
    force: bool = False


class SynthesizeSelectionRequest(BaseModel):
    text: str
    conversation_id: Optional[str] = None


@router.post("/api/tts/messages/synthesize")
async def synthesize_message_tts(
    body: SynthesizeMessageRequest,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """历史 AI 回复末段按需查缓存 / 即时合成并落库复用（非流式兼容端点）。"""
    return await tts_on_demand.synthesize_message_audio(
        user_id,
        conversation_id=body.conversation_id,
        msg_id=body.msg_id,
        run_id=body.run_id,
        k_conv_wire=body.k_conv_wire,
        force=body.force,
    )


@router.post("/api/tts/messages/synthesize/stream")
async def synthesize_message_tts_stream(
    body: SynthesizeMessageRequest,
    user_id: str = Depends(get_current_user_id),
) -> StreamingResponse:
    """历史 AI 回复末段按需流式合成：首包 PCM 立即下发播放，合成完成后后台落库复用。"""
    stream = await tts_on_demand.prepare_message_audio_stream(
        user_id,
        conversation_id=body.conversation_id,
        msg_id=body.msg_id,
        run_id=body.run_id,
        k_conv_wire=body.k_conv_wire,
        force=body.force,
    )
    return StreamingResponse(
        stream,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/tts/selection/synthesize")
async def synthesize_selection_tts(
    body: SynthesizeSelectionRequest,
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """选中文本片段即时合成（无落盘、无明文日志、不覆盖全文缓存，非流式兼容端点）。"""
    return await tts_on_demand.synthesize_selection_audio(
        user_id,
        text=body.text,
        conversation_id=body.conversation_id,
    )


@router.post("/api/tts/selection/synthesize/stream")
async def synthesize_selection_tts_stream(
    body: SynthesizeSelectionRequest,
    user_id: str = Depends(get_current_user_id),
) -> StreamingResponse:
    """选中文本片段按需流式合成：首包 PCM 立即下发播放（无落盘、无明文日志、不覆盖全文缓存）。"""
    stream = await tts_on_demand.prepare_selection_audio_stream(
        user_id,
        text=body.text,
        conversation_id=body.conversation_id,
    )
    return StreamingResponse(
        stream,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/tts/blob")
async def proxy_user_tts_blob(
    url: str = Query(..., description="该用户自己的 TTS COS 对象 URL"),
    user_id: str = Depends(get_current_user_id),
) -> Response:
    """鉴权代理读取当前用户的 TTS 音频或对齐文件（绕开跨源限制并校验账号路径隔离）。"""
    safe_url, content_type = tts_on_demand.validate_user_tts_blob_url(user_id, url)

    def _fetch() -> bytes:
        import requests

        resp = requests.get(safe_url, timeout=(10, 30), proxies={})
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"TTS blob fetch failed ({resp.status_code})")
        return resp.content

    data = await asyncio.to_thread(_fetch)
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/api/tts/preview.mp3")
async def stream_tts_voice_preview_mp3(
    speaker: str = Query(..., description="仅支持音色 A 或音色 B"),
    speech_rate: Optional[str] = Query(None),
    access_token: Optional[str] = Query(None),
    authorization: Optional[str] = Header(None),
    estore_access_token: Optional[str] = Cookie(None),
) -> StreamingResponse:
    """登录用户流式试听音色 A / B（MP3 分片流式返回，固定短文案，绝不修改账号偏好）。"""
    user_id = await asyncio.to_thread(
        _resolve_preview_user_id, authorization, estore_access_token, access_token
    )
    valid_speaker = normalize_speaker(speaker)
    if valid_speaker is None:
        raise HTTPException(status_code=400, detail="仅支持试听音色 A 或音色 B")

    rate = _parse_preview_speech_rate(speech_rate) if speech_rate is not None else None
    if speech_rate is not None and rate is None:
        raise HTTPException(status_code=422, detail="speech_rate 必须是 -50 到 100 的整数")
    settings = await asyncio.to_thread(
        resolve_user_tts_settings, user_id, override_speaker=valid_speaker,
        override_speech_rate=rate,
    )
    if not settings.configured:
        raise HTTPException(status_code=503, detail="当前服务端尚未配置语音合成凭据")

    mp3_settings = replace(settings, audio_format="mp3")
    session = VolcTTSSession(mp3_settings, uid=f"tts_preview_{user_id}")
    events_iter = session.events()
    first_chunk: Optional[bytes] = None
    try:
        await asyncio.wait_for(session.connect(), timeout=10.0)
        await session.send_text(VOICE_PREVIEW_TEXT)
        await session.finish()
        while True:
            try:
                ev = await asyncio.wait_for(events_iter.__anext__(), timeout=15.0)
            except StopAsyncIteration:
                break
            if ev.kind == "audio" and ev.audio:
                first_chunk = ev.audio
                break
    except VolcTTSError as exc:
        await session.close()
        raise HTTPException(status_code=502, detail=f"语音合成失败：{exc.message or exc}") from exc
    except asyncio.TimeoutError as exc:
        await session.close()
        raise HTTPException(status_code=504, detail="语音试听连接超时") from exc
    except Exception as exc:
        await session.close()
        raise HTTPException(status_code=502, detail=f"语音试听失败：{exc}") from exc

    if not first_chunk:
        await session.close()
        raise HTTPException(status_code=502, detail="语音合成未返回有效音频")

    initial_audio = first_chunk

    async def _stream_mp3() -> AsyncIterator[bytes]:
        try:
            yield initial_audio
            while True:
                try:
                    ev = await asyncio.wait_for(events_iter.__anext__(), timeout=15.0)
                except StopAsyncIteration:
                    break
                if ev.kind == "audio" and ev.audio:
                    yield ev.audio
        except (asyncio.CancelledError, VolcTTSError, asyncio.TimeoutError):
            return
        except Exception as exc:
            logger.warning("tts preview mp3 stream error user=%s: %s", user_id, exc)
        finally:
            await session.close()

    return StreamingResponse(
        _stream_mp3(),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "X-TTS-Speaker": mp3_settings.speaker,
        },
    )


@router.websocket("/api/ws/tts")
async def ws_tts(websocket: WebSocket) -> None:
    token = _token_from_query(websocket)
    requested_speaker = _query_param(websocket, "speaker")
    preview_mode = _query_param(websocket, "preview").lower() in ("1", "true", "yes")
    user_id = None
    if token and redis_clients.redis_client_user is not None:
        try:
            user_id = get_user_id_from_token(token, redis_clients.redis_client_user)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
        except Exception:
            pass
    if not user_id:
        await websocket.close(code=4401, reason="Missing or invalid access_token (query)")
        return

    if preview_mode:
        raw_rate = websocket.query_params.get("speech_rate")
        speech_rate = _parse_preview_speech_rate(raw_rate) if raw_rate is not None else None
        if raw_rate is not None and speech_rate is None:
            await websocket.close(code=4400, reason="speech_rate must be an integer between -50 and 100")
            return
        valid_preview_speaker = normalize_speaker(requested_speaker)
        if valid_preview_speaker is None:
            await websocket.close(code=4400, reason="Only Voice A or Voice B is supported for preview")
            return
        settings = await asyncio.to_thread(
            resolve_user_tts_settings, user_id, override_speaker=valid_preview_speaker,
            override_speech_rate=speech_rate,
        )
        if not settings.configured:
            await websocket.accept()
            try:
                await websocket.send_json(
                    {
                        "type": "error",
                        "code": "not_configured",
                        "message": "当前服务端尚未配置语音合成凭据",
                    }
                )
            except Exception:
                pass
            await websocket.close()
            return
    else:
        conv_id = _query_param(websocket, "conversation_id") or None
        settings = await asyncio.to_thread(
            resolve_user_tts_settings,
            user_id,
            conversation_id=conv_id,
            override_speaker=requested_speaker,
        )
        if not settings.configured:
            await websocket.close(
                code=1011,
                reason="VOLC_TTS_API_KEY / VOLC_ASR_API_KEY (or legacy VOLC_TTS_APP_KEY / VOLC_TTS_ACCESS_KEY) not configured",
            )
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
            "speaker": settings.speaker,
        }
    )
    cancelled = False
    finished_input = False

    async def from_client():
        """客户端文本 → 火山；finish/preview 后继续监听 cancel 与断连。"""
        nonlocal cancelled, finished_input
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
                if mtype == "cancel":
                    cancelled = True
                    await session.close()  # 解除 from_volc 的 recv 阻塞
                    return
                if finished_input:
                    continue
                if mtype == "preview":
                    finished_input = True
                    await session.send_text(VOICE_PREVIEW_TEXT)
                    await session.finish()
                elif mtype == "text":
                    if preview_mode:
                        continue
                    chunk = data.get("text") or ""
                    if chunk:
                        await session.send_text(chunk)
                elif mtype == "finish":
                    finished_input = True
                    await session.finish()
        except WebSocketDisconnect:
            cancelled = True
            await session.close()
            return
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.warning("tts relay from_client error user=%s: %s", user_id, e)
        # 客户端断连:立即终止上游合成
        cancelled = True
        await session.close()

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
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            pass  # 客户端先断开,send_* 失败
        except Exception as e:
            logger.warning("tts relay from_volc error user=%s: %s", user_id, e)

    client_task = asyncio.create_task(from_client())
    volc_task = asyncio.create_task(from_volc())
    try:
        _done, pending = await asyncio.wait(
            [client_task, volc_task], return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        await session.close()
        try:
            await websocket.close()
        except Exception:
            pass


async def _send_audio_frame(websocket: WebSocket, conversation_id: str, frame: "AudioFrame") -> None:
    """把一帧 AudioFrame 发给客户端。控制帧一律带 conversation_id（Web 忽略未知字段；
    global 端点客户端据此归属；裸 PCM 无头，归属"最近 speak_start 的 conversation_id"）。"""
    if frame.kind == "audio":
        await websocket.send_bytes(frame.audio)
    elif frame.kind == "speak_start":
        payload: Dict[str, Any] = {
            "type": "speak_start",
            "conversation_id": conversation_id,
            "run_id": frame.run_id,
            "sample_rate": frame.sample_rate,
        }
        if frame.meta and "seg" in frame.meta:
            payload["seg"] = frame.meta["seg"]
        if frame.meta and "speech_rate" in frame.meta:
            payload["speech_rate"] = frame.meta["speech_rate"]
        await websocket.send_json(payload)
    elif frame.kind == "speak_sync":
        # 实时音文同步帧：供客户端按声卡播放时钟高亮当前朗读句/段。
        await websocket.send_json(
            {
                "type": "speak_sync",
                "conversation_id": conversation_id,
                "run_id": frame.run_id,
                **(frame.meta or {}),
            }
        )
    elif frame.kind == "speak_end":
        await websocket.send_json(
            {"type": "speak_end", "conversation_id": conversation_id, "run_id": frame.run_id}
        )
    elif frame.kind == "audio_saved":
        # 音频已落库：把 audio 元数据下发，前端据 (conversation_id, run_id) 给对应消息注入
        # metadata.audio → 播放按钮即刻出现（无需刷新）。
        await websocket.send_json(
            {"type": "audio_saved", "conversation_id": conversation_id,
             "run_id": frame.run_id, "audio": frame.meta or {}}
        )
    elif frame.kind == "channel_status":
        # 本渠道是否为获胜渠道类型（非 PCM、无 conversation 归属）。被压制时携带 suppressed_by。
        # 前端据此把语音开关按钮标成"被手机压制"（开着但暂不出声）。
        await websocket.send_json({"type": "channel_status", **(frame.meta or {})})


async def _pump_channel(websocket: WebSocket, channel: "Channel") -> None:
    """hub → client：把扇给本渠道的帧发给客户端；空闲 _WS_PING_INTERVAL 秒发一个应用层 ping 探活。

    pump 是本连接对 socket 的唯一写者（reader 只收不发），故心跳并入这里、不另起并发写者（避免与
    音频帧交错破坏 WS 帧流）。send 抛异常（socket 已死/半死）即 return——调用方据此收网（unregister →
    _sync_status 通知其他端解除压制）。被 cancel（正常收尾）时 CancelledError 照常向上传播。"""
    while True:
        try:
            conv, frame = await asyncio.wait_for(channel.queue.get(), timeout=_WS_PING_INTERVAL)
        except asyncio.TimeoutError:
            try:
                await websocket.send_json({"type": "ping"})
            except Exception:
                return  # 心跳 send 失败：socket 已死
            continue
        try:
            await _send_audio_frame(websocket, conv, frame)
        except Exception:
            return  # 投递 send 失败：socket 已死


@router.websocket("/api/ws/audio")
async def ws_audio(websocket: WebSocket) -> None:
    """单对话音频订阅端点（Web 每 tab / Mobile 单对话模式）。

    WS /api/ws/audio?conversation_id=...&access_token=...[&client=mobile]

    连上即成为该对话的音频订阅者（一个渠道）。`client=mobile` → 渠道类型 MOBILE_SINGLE（优先级 P2，
    压制 Desktop/Web）；缺省 / client=web → WEB（P4）。是否真收到语音由 AudioHub 的优先级裁决决定。

    服务端 → 客户端:
        {"type":"ready","sample_rate":24000,"format":"pcm","channels":1}
        {"type":"speak_start","conversation_id":...,"run_id":...,"sample_rate":...}
        二进制帧（s16le PCM）
        {"type":"speak_end","conversation_id":...,"run_id":...}
        {"type":"audio_saved","conversation_id":...,"run_id":...,"audio":{...}}
    普通手机可加 fresh_only=1。服务端在 ready 中回 fresh_only=true 确认按注册截止线过滤旧段。
    鉴权同 /api/ws/tts：query 传 Flops access_token。
    """
    token = _token_from_query(websocket)
    conversation_id = _query_param(websocket, "conversation_id")
    client = (_query_param(websocket, "client") or "web").lower()
    device_id = _query_param(websocket, "device_id")
    user_id = None
    if token and redis_clients.redis_client_user is not None:
        try:
            user_id = get_user_id_from_token(token, redis_clients.redis_client_user)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
        except Exception:
            pass
    if not user_id:
        await websocket.close(code=4401, reason="Missing or invalid access_token (query)")
        return
    if not conversation_id:
        await websocket.close(code=4400, reason="Missing conversation_id (query)")
        return

    from subsystems.tts_system.audio_broker import audio_hub, ChannelType

    settings = VolcTTSSettings.from_config()
    ctype = ChannelType.MOBILE_SINGLE if client == "mobile" else ChannelType.WEB
    fresh_only = ctype == ChannelType.MOBILE_SINGLE and _query_param(websocket, "fresh_only") == "1"
    await websocket.accept()
    ch = audio_hub.register(user_id, ctype, {conversation_id}, device_id=device_id, fresh_only=fresh_only)
    ready: dict[str, Any] = {
        "type": "ready", "sample_rate": settings.sample_rate,
        "format": settings.audio_format, "channels": 1,
    }
    if fresh_only:
        ready["fresh_only"] = True
    try:
        await websocket.send_json(ready)
    except BaseException:
        audio_hub.unregister(user_id, ch)
        raise

    async def reader():
        """接收可选控制帧（activate / stop_playback），并感知断连。旧客户端不发内容时行为不变。"""
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            raw = msg.get("text")
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue
            mtype = data.get("type")
            if mtype == "activate":
                audio_hub.activate(user_id, ch)
            elif mtype == "stop_playback":
                from subsystems.tts_system.audio_broker import abort_playback
                cid = data.get("conversation_id") or conversation_id
                allowed, target = audio_hub.stop_target(user_id, ch, str(cid) if cid else None)
                if allowed:
                    abort_playback(user_id, target)

    # pump 带心跳：socket 死时 _pump_channel 提前返回 → FIRST_COMPLETED 收网。
    pump_task = asyncio.create_task(_pump_channel(websocket, ch))
    reader_task = asyncio.create_task(reader())
    try:
        _done, pending = await asyncio.wait(
            [pump_task, reader_task], return_when=asyncio.FIRST_COMPLETED
        )
        for t in pending:
            t.cancel()
    except Exception as e:
        logger.warning("ws_audio error user=%s conv=%s: %s", user_id, conversation_id, e)
    finally:
        audio_hub.unregister(user_id, ch)
        for t in (pump_task, reader_task):
            if not t.done():
                t.cancel()
        try:
            await websocket.close()
        except Exception:
            pass


@router.websocket("/api/ws/audio/global")
async def ws_audio_global(websocket: WebSocket) -> None:
    """全局音频订阅端点（不绑 conversation_id）：Mobile 播报模式 / Desktop 用。

    WS /api/ws/audio/global?access_token=...

    双向：连上先收 ready，客户端**必须**发一条 register 声明身份，之后可发 interest 更新兴趣集。
        上行 {"type":"register","client":"mobile","mode":"broadcast"}   → MOBILE_BROADCAST(P1), interest=ALL
             {"type":"register","client":"desktop","conversation_ids":[...]} → DESKTOP(P3), interest=openTabIds
             {"type":"interest","conversation_ids":[...]}               → 更新 interest（desktop 随开关 tab）
        下行同 /api/ws/audio（控制帧带 conversation_id；裸 PCM 归属最近 speak_start 的对话）。
    是否真收到语音由 AudioHub 优先级裁决决定（Mobile 播报压制 Desktop；Mobile 不在场 Desktop 才收）。
    """
    token = _token_from_query(websocket)
    query_device_id = _query_param(websocket, "device_id")
    user_id = None
    if token and redis_clients.redis_client_user is not None:
        try:
            user_id = get_user_id_from_token(token, redis_clients.redis_client_user)  # pyright: ignore[reportArgumentType] —— user_system 是独立子模块，其签名标的是 redis.Redis；同一份 redis-py 实例满足两边
        except Exception:
            pass
    if not user_id:
        await websocket.close(code=4401, reason="Missing or invalid access_token (query)")
        return

    from subsystems.tts_system.audio_broker import audio_hub, ChannelType, _ALL  # pyright: ignore[reportPrivateUsage] —— 同包内部工具模块共享的哨兵值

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

    ch = None            # 收到合法 register 前不建渠道
    pump_task = None
    reader_task = None

    async def pump(channel: "Channel") -> None:
        # pump 带心跳：socket 死时 _pump_channel 提前返回 → 取消 reader，让 handler 收网 unregister。
        await _pump_channel(websocket, channel)
        if reader_task is not None and not reader_task.done():
            reader_task.cancel()

    async def reader():
        """收 register / interest 上行；靠 receive() 感知断连。register 后起带心跳的 pump。"""
        nonlocal ch, pump_task
        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            raw = msg.get("text")
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue
            mtype = data.get("type")
            if mtype == "register" and ch is None:
                cli = str(data.get("client") or "").lower()
                mode = str(data.get("mode") or "").lower()
                interest: "Interest"
                if cli == "mobile" and mode == "broadcast":
                    ctype, interest = ChannelType.MOBILE_BROADCAST, _ALL
                elif cli == "desktop":
                    cids = data.get("conversation_ids")
                    if isinstance(cids, list):
                        interest = set(str(c) for c in cast(List[Any], cids))
                    else:
                        interest = cast(Set[str], set())
                    ctype = ChannelType.DESKTOP
                else:
                    continue  # 未知注册：忽略，等合法 register
                dev_id = str(data.get("device_id") or query_device_id or "").strip()
                ch = audio_hub.register(user_id, ctype, interest, device_id=dev_id)
                pump_task = asyncio.create_task(pump(ch))
            elif mtype == "interest" and ch is not None:
                cids = data.get("conversation_ids")
                if isinstance(cids, list):
                    audio_hub.update_interest(user_id, ch, set(str(c) for c in cast(List[Any], cids)))
            elif mtype == "activate" and ch is not None:
                audio_hub.activate(user_id, ch)
            elif mtype == "stop_playback" and ch is not None:
                # 用户点「停止朗读」或当前获胜端开麦：仅当前获胜渠道可 abort 对应合成器 →
                # 立即释放说话档，避免被压制端误伤另一台正在正常播报的设备。
                from subsystems.tts_system.audio_broker import abort_playback
                cid = data.get("conversation_id")
                allowed, target = audio_hub.stop_target(user_id, ch, str(cid) if cid else None)
                if allowed:
                    abort_playback(user_id, target)

    reader_task = asyncio.create_task(reader())
    try:
        await reader_task
    except asyncio.CancelledError:
        pass  # pump 心跳 send 失败取消了 reader（socket 已死）
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning("ws_audio_global error user=%s: %s", user_id, e)
    finally:
        if pump_task is not None and not pump_task.done():
            pump_task.cancel()
        if ch is not None:
            audio_hub.unregister(user_id, ch)
        try:
            await websocket.close()
        except Exception:
            pass
