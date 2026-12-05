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
from typing import Any, Dict, Optional

from subsystems.tts_system.voices import normalize_speaker
from subsystems.tts_system.volc_client import VolcTTSError, VolcTTSSession, VolcTTSSettings

DEFAULT_ADMIN_TTS_PREVIEW_TEXT = "你好，我是豆包语音，现在正在试听这个音色。"
MAX_ADMIN_TTS_PREVIEW_CHARS = 200
ADMIN_TTS_PREVIEW_TIMEOUT_SEC = 20.0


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


async def synthesize_admin_tts_preview(
    speaker: Any,
    text: Any = "",
    *,
    uid: str = "admin_tts_preview",
    base_settings: Optional[VolcTTSSettings] = None,
    timeout: float = ADMIN_TTS_PREVIEW_TIMEOUT_SEC,
) -> AdminTtsPreviewResult:
    """以指定音色执行一次真实豆包 TTS 试听合成，不触碰任何用户偏好。"""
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

    settings = replace(base, speaker=valid_speaker, audio_format="pcm")
    session = VolcTTSSession(
        settings,
        uid=uid or "admin_tts_preview",
        connect_timeout=min(10.0, float(timeout)),
    )
    started = time.monotonic()

    async def _run() -> bytes:
        await session.connect()
        await session.send_text(preview_text)
        await session.finish()
        chunks: list[bytes] = []
        async for ev in session.events():
            if ev.kind == "audio" and ev.audio:
                chunks.append(ev.audio)
        return b"".join(chunks)

    try:
        pcm = await asyncio.wait_for(_run(), timeout=float(timeout))
    except VolcTTSError as exc:
        raise AdminTtsPreviewError(
            502,
            exc.message or str(exc),
            error_code=exc.code,
            speaker=valid_speaker,
            resource_id=settings.resource_id,
            logid=session.logid,
        ) from exc
    except asyncio.TimeoutError as exc:
        raise AdminTtsPreviewError(
            504,
            f"火山 TTS 试听合成超时（>{float(timeout):g}s）",
            speaker=valid_speaker,
            resource_id=settings.resource_id,
            logid=session.logid,
        ) from exc
    except Exception as exc:
        raise AdminTtsPreviewError(
            502,
            f"火山 TTS 试听连接或合成失败：{exc}",
            speaker=valid_speaker,
            resource_id=settings.resource_id,
            logid=session.logid,
        ) from exc
    finally:
        await session.close()

    if not pcm:
        raise AdminTtsPreviewError(
            502,
            "火山 TTS 未返回有效音频数据",
            speaker=valid_speaker,
            resource_id=settings.resource_id,
            logid=session.logid,
        )

    sr = int(settings.sample_rate)
    wav_bytes = pcm16_to_wav_bytes(pcm, sample_rate=sr, channels=1)
    duration_ms = int(round((len(pcm) / (sr * 2)) * 1000)) if sr > 0 else 0
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    return AdminTtsPreviewResult(
        wav_bytes=wav_bytes,
        speaker=valid_speaker,
        resource_id=settings.resource_id,
        sample_rate=sr,
        pcm_bytes=len(pcm),
        duration_ms=duration_ms,
        elapsed_ms=elapsed_ms,
        logid=session.logid,
    )
