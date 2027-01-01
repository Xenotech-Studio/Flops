"""火山引擎豆包语音合成大模型 · 双向流式 TTS 会话客户端。

用法(中转端点 / 测试脚本共用):

    session = VolcTTSSession(VolcTTSSettings.from_config(), uid="steven")
    await session.connect()                      # 建连 + 起会话,返回即代表可发文本
    await session.send_text("你好,")             # 可多次:边收 LLM 边喂,流式合成
    await session.send_text("很高兴见到你。")
    await session.finish()                        # 文本发完,通知服务端收尾
    async for ev in session.events():             # TTSEvent:audio 分片,直到 is_last
        if ev.kind == "audio":
            play(ev.audio)                         # 原始 s16le PCM,采样率 settings.sample_rate
    await session.close()

发送与接收独立,应并发跑:边 send_text 边消费 events()(与 ASR 对称,方向相反)。
音频输出格式默认 pcm/raw,便于前端 Web Audio 直接排程播放(真流式,低延迟)。
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, Optional

from subsystems.tts_system import volc_protocol as proto


def _empty_payload() -> Dict[str, Any]:
    return {}

logger = logging.getLogger(__name__)

DEFAULT_WS_URL = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
DEFAULT_RESOURCE_ID = "volc.service_type.10029"  # 豆包语音合成大模型(双向流式)
DEFAULT_SPEAKER = "zh_female_wanwanxiaohe_moon_bigtts"  # 需为本账号已开通的音色
DEFAULT_SAMPLE_RATE = 24000
NAMESPACE = "BidirectionalTTS"


def _cfg(name: str, default: Any = None) -> Any:
    """config.py 优先,环境变量回退(与仓库其它模块取配置的惯例一致)。

    返回值可能是 str(环境变量/config 里的字符串值)或原样传回的 default
    (调用方常传 int 默认值,如采样率),按调用处约定各自 str()/int() 转换。
    """
    try:
        import config

        v = getattr(config, name, None)
        if v not in (None, ""):
            return v
    except ImportError:
        pass
    return os.getenv(name, default)


@dataclass
class VolcTTSSettings:
    api_key: str = ""
    app_key: str = ""
    access_key: str = ""
    resource_id: str = DEFAULT_RESOURCE_ID
    ws_url: str = DEFAULT_WS_URL
    speaker: str = DEFAULT_SPEAKER
    audio_format: str = "pcm"          # pcm(raw s16le)/ mp3 / ogg_opus
    sample_rate: int = DEFAULT_SAMPLE_RATE
    speech_rate: int = 0               # 语速 [-50,100],0 为默认
    loudness_rate: int = 0             # 音量 [-50,100],0 为默认
    enable_subtitle: bool = False      # 豆包 TTS 2.0 字幕时间戳开关（event=364 TTSSubtitle）

    @classmethod
    def from_config(cls) -> "VolcTTSSettings":
        # 鉴权优先级（支持单 Key 切换、分阶段平滑迁移与旧凭据紧急回滚）：
        # 1) VOLC_TTS_API_KEY（显式 TTS 新版 API Key）→ X-Api-Key
        # 2) 未设 VOLC_TTS_API_KEY 但显式配置了 VOLC_TTS_APP_KEY + VOLC_TTS_ACCESS_KEY → 保持旧双凭据
        #    （允许 ASR 先切新 Key、TTS 暂留旧账号，不互相误伤）
        # 3) VOLC_ASR_API_KEY（复用同项目新版 API Key）→ X-Api-Key
        # 4) 回退到 VOLC_ASR_APP_KEY / VOLC_ASR_ACCESS_KEY（旧双凭据紧急回滚）
        tts_api_key = str(_cfg("VOLC_TTS_API_KEY", "") or "").strip()
        asr_api_key = str(_cfg("VOLC_ASR_API_KEY", "") or "").strip()
        tts_app_key = str(_cfg("VOLC_TTS_APP_KEY", "") or "").strip()
        tts_access_key = str(_cfg("VOLC_TTS_ACCESS_KEY", "") or "").strip()
        asr_app_key = str(_cfg("VOLC_ASR_APP_KEY", "") or "").strip()
        asr_access_key = str(_cfg("VOLC_ASR_ACCESS_KEY", "") or "").strip()

        has_explicit_tts_legacy = bool(tts_app_key and tts_access_key)
        api_key = tts_api_key or ("" if has_explicit_tts_legacy else asr_api_key)
        app_key = tts_app_key or asr_app_key
        access_key = tts_access_key or asr_access_key
        return cls(
            api_key=api_key,
            app_key=app_key,
            access_key=access_key,
            resource_id=str(_cfg("VOLC_TTS_RESOURCE_ID", DEFAULT_RESOURCE_ID) or DEFAULT_RESOURCE_ID),
            ws_url=str(_cfg("VOLC_TTS_WS_URL", DEFAULT_WS_URL) or DEFAULT_WS_URL),
            speaker=str(_cfg("VOLC_TTS_SPEAKER", DEFAULT_SPEAKER) or DEFAULT_SPEAKER),
            audio_format=str(_cfg("VOLC_TTS_FORMAT", "pcm") or "pcm"),
            sample_rate=int(_cfg("VOLC_TTS_SAMPLE_RATE", DEFAULT_SAMPLE_RATE) or DEFAULT_SAMPLE_RATE),
            speech_rate=int(_cfg("VOLC_TTS_SPEECH_RATE", 0) or 0),
            loudness_rate=int(_cfg("VOLC_TTS_LOUDNESS_RATE", 0) or 0),
        )

    @property
    def auth_mode(self) -> str:
        """当前生效的鉴权方式：api_key（新版单 Key，日常默认）| legacy（旧双凭据，紧急回滚）| none。"""
        if self.api_key:
            return "api_key"
        if self.app_key and self.access_key:
            return "legacy"
        return "none"

    @property
    def configured(self) -> bool:
        return self.auth_mode != "none"


@dataclass
class TTSEvent:
    """一次服务端回包归一化后的事件。"""

    kind: str                 # "audio" | "sentence_start" | "sentence_end" | "subtitle" | "done"
    audio: bytes = b""        # kind=audio 时为原始音频字节(s16le PCM)
    text: str = ""            # kind=sentence_start / sentence_end / subtitle 时的句文本
    is_last: bool = False     # kind=done 时为 True
    payload: Dict[str, Any] = field(default_factory=_empty_payload)


class VolcTTSError(Exception):
    def __init__(self, code: Optional[int], message: str):
        super().__init__(f"volc tts error {code}: {message}")
        self.code = code
        self.message = message


async def _ws_connect(url: str, headers: Dict[str, str]):
    """websockets 新旧 API 兼容:>=14 用 additional_headers,旧版用 extra_headers。"""
    import websockets

    try:
        return await websockets.connect(url, additional_headers=headers, max_size=10 * 1024 * 1024)
    except TypeError:
        return await websockets.connect(url, extra_headers=headers, max_size=10 * 1024 * 1024)


class VolcTTSSession:
    def __init__(self, settings: VolcTTSSettings, *, uid: str = "", connect_timeout: float = 10.0):
        self.settings = settings
        self.uid = uid or "flops"
        self.connect_timeout = connect_timeout
        self.connect_id = str(uuid.uuid4())
        self.session_id = uuid.uuid4().hex
        self.logid: str = ""
        self._ws: Optional[Any] = None
        self._finished = False
        self._closed = False

    def _req_params(self, text: str = "") -> Dict[str, Any]:
        audio_params: Dict[str, Any] = {
            "format": self.settings.audio_format,
            "sample_rate": int(self.settings.sample_rate),
            "speech_rate": int(self.settings.speech_rate),
            "loudness_rate": int(self.settings.loudness_rate),
        }
        if self.settings.enable_subtitle:
            audio_params["enable_subtitle"] = True
        return {
            "text": text,
            "speaker": self.settings.speaker,
            "audio_params": audio_params,
        }

    def _payload(self, event: int, text: str = "") -> Dict[str, Any]:
        return {
            "user": {"uid": self.uid},
            "event": event,
            "namespace": NAMESPACE,
            "req_params": self._req_params(text),
        }

    async def _recv_frame(self) -> Optional[proto.ServerFrame]:
        """收一帧并解析;非二进制帧跳过,连接关闭返回 None。"""
        while True:
            try:
                raw = await self._ws.recv()  # pyright: ignore[reportOptionalMemberAccess] —— self._ws 为 None 时下面的 except Exception 已兜住
            except Exception:
                return None
            if not isinstance(raw, (bytes, bytearray)):
                continue
            return proto.parse_server_frame(bytes(raw))

    def _build_headers(self) -> Dict[str, str]:
        """构造握手鉴权头：配置了 api_key 时只发 X-Api-Key，绝不混发旧版双头。"""
        headers: Dict[str, str] = {
            "X-Api-Resource-Id": self.settings.resource_id,
            "X-Api-Connect-Id": self.connect_id,
        }
        if self.settings.api_key:
            headers["X-Api-Key"] = self.settings.api_key
        else:
            headers["X-Api-App-Key"] = self.settings.app_key
            headers["X-Api-Access-Key"] = self.settings.access_key
        return headers

    async def connect(self) -> None:
        """建连并起会话;返回即代表服务端已 SessionStarted,可以 send_text。"""
        if not self.settings.configured:
            raise VolcTTSError(
                None,
                "VOLC_TTS_API_KEY / VOLC_ASR_API_KEY（或回滚用 VOLC_TTS_APP_KEY / VOLC_TTS_ACCESS_KEY）未配置",
            )
        headers = self._build_headers()
        self._ws = await asyncio.wait_for(
            _ws_connect(self.settings.ws_url, headers), timeout=self.connect_timeout
        )
        try:
            resp_headers = getattr(self._ws, "response_headers", None) or getattr(
                getattr(self._ws, "response", None), "headers", None
            )
            if resp_headers:
                self.logid = resp_headers.get("X-Tt-Logid", "") or ""
        except Exception:
            pass

        # 1) StartConnection → 等 ConnectionStarted
        await self._ws.send(proto.build_client_event(proto.EVENT_START_CONNECTION, {}))
        await self._await_event(proto.EVENT_CONNECTION_STARTED, "建连")

        # 2) StartSession → 等 SessionStarted
        await self._ws.send(
            proto.build_client_event(
                proto.EVENT_START_SESSION,
                self._payload(proto.EVENT_START_SESSION),
                session_id=self.session_id,
            )
        )
        await self._await_event(proto.EVENT_SESSION_STARTED, "起会话")
        logger.info(
            "volc tts connected, auth=%s logid=%s session=%s",
            self.settings.auth_mode,
            self.logid,
            self.session_id,
        )

    async def _await_event(self, expected_event: int, stage: str) -> proto.ServerFrame:
        """握手阶段:一路读到期望事件;错误帧抛 VolcTTSError。"""
        while True:
            frame = await self._recv_frame()
            if frame is None:
                raise VolcTTSError(None, f"{stage}失败:连接被服务端关闭(检查音色/资源是否已开通)")
            if frame.kind == "error":
                raise VolcTTSError(frame.error_code, frame.error_message)
            if frame.event == expected_event:
                return frame
            # 其它事件(如 connection_started 已到但仍在等 session_started)继续读

    async def send_text(self, text: str) -> None:
        """发一段待合成文本(TaskRequest)。可多次调用做流式合成。"""
        if self._ws is None or self._finished or self._closed or not text:
            return
        await self._ws.send(
            proto.build_client_event(
                proto.EVENT_TASK_REQUEST,
                self._payload(proto.EVENT_TASK_REQUEST, text),
                session_id=self.session_id,
            )
        )

    async def finish(self) -> None:
        """文本发完,发 FinishSession,通知服务端把剩余音频出完后结束会话。"""
        if self._ws is None or self._finished or self._closed:
            return
        self._finished = True
        try:
            await self._ws.send(
                proto.build_client_event(
                    proto.EVENT_FINISH_SESSION, {}, session_id=self.session_id
                )
            )
        except Exception:
            pass

    async def events(self) -> AsyncIterator[TTSEvent]:
        """消费服务端回包直到 SessionFinished / 连接关闭。错误帧抛 VolcTTSError。"""
        if self._ws is None:
            return
        while True:
            frame = await self._recv_frame()
            if frame is None:
                return  # 连接关闭
            if frame.kind == "error":
                raise VolcTTSError(frame.error_code, frame.error_message)
            if frame.kind == "audio":
                if frame.audio:
                    yield TTSEvent(kind="audio", audio=frame.audio)
                continue
            if frame.kind == "sentence_start":
                yield TTSEvent(
                    kind="sentence_start",
                    text=str(frame.payload.get("text", "")),
                    payload=frame.payload,
                )
                continue
            if frame.kind == "sentence_end":
                yield TTSEvent(
                    kind="sentence_end",
                    text=str(frame.payload.get("text", "")),
                    payload=frame.payload,
                )
                continue
            if frame.kind == "subtitle":
                yield TTSEvent(
                    kind="subtitle",
                    text=str(frame.payload.get("text", "")),
                    payload=frame.payload,
                )
                continue
            if frame.kind == "session_finished":
                yield TTSEvent(kind="done", is_last=True)
                return
            # connection_*/other:忽略

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._ws is not None:
            try:
                await self._ws.send(proto.build_client_event(proto.EVENT_FINISH_CONNECTION, {}))
            except Exception:
                pass
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
