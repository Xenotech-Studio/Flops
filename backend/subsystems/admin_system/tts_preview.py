"""Admin 专用豆包朗读音色试听服务。

直接按请求指定的 `speaker` 调用真实 `VolcTTSSession` 合成短句 PCM 并封装为 WAV，
绝不读取或修改任何用户的 `user_layout_preferences:{user_id}`。
"""
from __future__ import annotations

import asyncio
import io
import time
import wave
from dataclasses import dataclass, replace
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from subsystems.tts_system.voices import normalize_speaker
from subsystems.tts_system.volc_client import VolcTTSError, VolcTTSSession, VolcTTSSettings

DEFAULT_ADMIN_TTS_PREVIEW_TEXT = (
    "已经可以试听了。打开 Admin 音色试听，或从管理面板进入统计与监控、音色试听，"
    "点击任意音色旁的试听。也可以自定义试听文本，试听不会改变账号的朗读音色。"
    "音色选择里的跟随服务端默认也已移除，默认音色现在和其他音色一样显示。"
    "Mac 桌面端如果还是旧界面，按一次 Command R 刷新即可。"
    "生产环境已实测生成两种音色的音频，但尚未验证浏览器实际点击和扬声器播放。"
)
MAX_ADMIN_TTS_PREVIEW_CHARS = 500
ADMIN_TTS_PREVIEW_TIMEOUT_SEC = 30.0
_SPLIT_DELIMS = frozenset("。！？!?；;\n")


@dataclass(frozen=True)
class AdminTtsPreviewResult:
    """一次管理员音色试听的合成结果。"""

    wav_bytes: bytes
    speaker: str
    resource_id: str
    sample_rate: int
    pcm_bytes: int
    duration_ms: int
    elapsed_ms: int
    logid: str


class AdminTtsPreviewError(Exception):
    """带结构化状态码与上游细节的试听错误，便于 Admin UI 清晰展示失败原因。"""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        error_code: Optional[int] = None,
        speaker: str = "",
        resource_id: str = "",
        logid: str = "",
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.error_code = error_code
        self.speaker = speaker
        self.resource_id = resource_id
        self.logid = logid

    def to_payload(self) -> Dict[str, Any]:
        return {
            "detail": self.detail,
            "error_code": self.error_code,
            "speaker": self.speaker,
            "resource_id": self.resource_id,
            "logid": self.logid,
        }


def pcm16_to_wav_bytes(pcm: bytes, sample_rate: int, channels: int = 1) -> bytes:
    """将 s16le 原始 PCM 打包为标准 RIFF/WAV 字节流（零外部依赖，浏览器原生可播）。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm)
    return buf.getvalue()


def split_preview_sentences(text: str) -> List[str]:
    """按句末标点切分试听文本，让双向流式 TTS 尽早吐出首段音频。"""
    chunks: List[str] = []
    buf: List[str] = []
    for ch in text:
        buf.append(ch)
        if ch in _SPLIT_DELIMS:
            seg = "".join(buf).strip()
            if seg:
                chunks.append(seg)
            buf = []
    tail = "".join(buf).strip()
    if tail:
        chunks.append(tail)
    return chunks or [text]


def validate_admin_tts_preview_request(
    speaker: Any,
    text: Any = "",
    *,
    base_settings: Optional[VolcTTSSettings] = None,
) -> Tuple[VolcTTSSettings, str]:
    """校验试听请求参数与凭据配置（不读取/修改任何用户偏好），返回 (settings, preview_text)。"""
    base = base_settings or VolcTTSSettings.from_config()
    raw_speaker = str(speaker or "").strip()
    valid_speaker = normalize_speaker(raw_speaker, settings=base)
    if valid_speaker is None:
        raise AdminTtsPreviewError(
            400,
            f"不支持的音色 ID：{raw_speaker or '(空)'}（当前资源 {base.resource_id}）",
            speaker=raw_speaker,
            resource_id=base.resource_id,
        )

    preview_text = str(text or "").strip() or DEFAULT_ADMIN_TTS_PREVIEW_TEXT
    if len(preview_text) > MAX_ADMIN_TTS_PREVIEW_CHARS:
        raise AdminTtsPreviewError(
            400,
            f"试听文本过长（最多 {MAX_ADMIN_TTS_PREVIEW_CHARS} 字，当前 {len(preview_text)} 字）",
            speaker=valid_speaker,
            resource_id=base.resource_id,
        )

    if not base.configured:
        raise AdminTtsPreviewError(
            503,
            "服务端尚未配置火山豆包 TTS 凭据（VOLC_TTS_* / VOLC_ASR_*）",
            speaker=valid_speaker,
            resource_id=base.resource_id,
        )

    return replace(base, speaker=valid_speaker, audio_format="pcm"), preview_text


@dataclass(frozen=True)
class AdminTtsStreamEvent:
    """流式试听事件：ready | audio | done。"""

    kind: str  # "ready" | "audio" | "done"
    audio: bytes = b""
    meta: Optional[Dict[str, Any]] = None


async def iter_admin_tts_preview_stream(
    speaker: Any,
    text: Any = "",
    *,
    uid: str = "admin_tts_preview",
    base_settings: Optional[VolcTTSSettings] = None,
    timeout: float = ADMIN_TTS_PREVIEW_TIMEOUT_SEC,
) -> AsyncIterator[AdminTtsStreamEvent]:
    """真流式合成生成器：建连即发 ready，每收到火山一帧 PCM 立即 yield，绝不等整段合完。"""
    settings, preview_text = validate_admin_tts_preview_request(
        speaker, text, base_settings=base_settings
    )
    session = VolcTTSSession(
        settings,
        uid=uid or "admin_tts_preview",
        connect_timeout=min(10.0, float(timeout)),
    )
    started = time.monotonic()
    deadline = started + float(timeout)
    sender_task: "Optional[asyncio.Task[None]]" = None
    total_pcm_bytes = 0
    chunk_count = 0
    first_chunk_ms: Optional[int] = None

    try:
        await asyncio.wait_for(session.connect(), timeout=max(0.5, deadline - time.monotonic()))
        yield AdminTtsStreamEvent(
            kind="ready",
            meta={
                "speaker": settings.speaker,
                "resource_id": settings.resource_id,
                "sample_rate": int(settings.sample_rate),
                "format": settings.audio_format,
                "channels": 1,
                "logid": session.logid,
            },
        )

        sentences = split_preview_sentences(preview_text)

        async def _send_all() -> None:
            for seg in sentences:
                await session.send_text(seg)
            await session.finish()

        sender_task = asyncio.create_task(_send_all())
        events_iter = session.events()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            try:
                ev = await asyncio.wait_for(events_iter.__anext__(), timeout=remaining)
            except StopAsyncIteration:
                break
            if ev.kind == "audio" and ev.audio:
                chunk_count += 1
                total_pcm_bytes += len(ev.audio)
                if first_chunk_ms is None:
                    first_chunk_ms = int(round((time.monotonic() - started) * 1000))
                yield AdminTtsStreamEvent(kind="audio", audio=ev.audio)

        await sender_task
    except VolcTTSError as exc:
        raise AdminTtsPreviewError(
            502,
            exc.message or str(exc),
            error_code=exc.code,
            speaker=settings.speaker,
            resource_id=settings.resource_id,
            logid=session.logid,
        ) from exc
    except asyncio.TimeoutError as exc:
        raise AdminTtsPreviewError(
            504,
            f"火山 TTS 试听合成超时（>{float(timeout):g}s）",
            speaker=settings.speaker,
            resource_id=settings.resource_id,
            logid=session.logid,
        ) from exc
    except asyncio.CancelledError:
        raise
    except AdminTtsPreviewError:
        raise
    except Exception as exc:
        raise AdminTtsPreviewError(
            502,
            f"火山 TTS 试听连接或合成失败：{exc}",
            speaker=settings.speaker,
            resource_id=settings.resource_id,
            logid=session.logid,
        ) from exc
    finally:
        if sender_task is not None and not sender_task.done():
            sender_task.cancel()
        await session.close()

    if total_pcm_bytes <= 0:
        raise AdminTtsPreviewError(
            502,
            "火山 TTS 未返回有效音频数据",
            speaker=settings.speaker,
            resource_id=settings.resource_id,
            logid=session.logid,
        )

    sr = int(settings.sample_rate)
    duration_ms = int(round((total_pcm_bytes / (sr * 2)) * 1000)) if sr > 0 else 0
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    yield AdminTtsStreamEvent(
        kind="done",
        meta={
            "speaker": settings.speaker,
            "resource_id": settings.resource_id,
            "sample_rate": sr,
            "total_pcm_bytes": total_pcm_bytes,
            "chunk_count": chunk_count,
            "duration_ms": duration_ms,
            "first_chunk_ms": first_chunk_ms if first_chunk_ms is not None else elapsed_ms,
            "elapsed_ms": elapsed_ms,
            "logid": session.logid,
        },
    )


async def synthesize_admin_tts_preview(
    speaker: Any,
    text: Any = "",
    *,
    uid: str = "admin_tts_preview",
    base_settings: Optional[VolcTTSSettings] = None,
    timeout: float = ADMIN_TTS_PREVIEW_TIMEOUT_SEC,
) -> AdminTtsPreviewResult:
    """以指定音色执行一次真实豆包 TTS 试听合成并封装为 WAV，不触碰任何用户偏好。"""
    chunks: List[bytes] = []
    done_meta: Dict[str, Any] = {}
    async for ev in iter_admin_tts_preview_stream(
        speaker,
        text,
        uid=uid,
        base_settings=base_settings,
        timeout=timeout,
    ):
        if ev.kind == "audio" and ev.audio:
            chunks.append(ev.audio)
        elif ev.kind == "done" and ev.meta:
            done_meta = ev.meta

    pcm = b"".join(chunks)
    sr = int(done_meta.get("sample_rate") or 24000)
    wav_bytes = pcm16_to_wav_bytes(pcm, sample_rate=sr, channels=1)
    return AdminTtsPreviewResult(
        wav_bytes=wav_bytes,
        speaker=str(done_meta.get("speaker") or speaker),
        resource_id=str(done_meta.get("resource_id") or ""),
        sample_rate=sr,
        pcm_bytes=len(pcm),
        duration_ms=int(done_meta.get("duration_ms") or 0),
        elapsed_ms=int(done_meta.get("elapsed_ms") or 0),
        logid=str(done_meta.get("logid") or ""),
    )
