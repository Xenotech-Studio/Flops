"""TTS 音频落库：把每个 burst 合成的 PCM 编码成 mp3、上传 COS、挂到对应 assistant 消息。

与 audio_broker 的调度隔离：编码(ffmpeg)/上传(COS)/落库(SQLite) 都是阻塞操作，一律经
``asyncio.to_thread`` 放线程池跑，绝不占事件循环、也不持说话档锁。整段容错，失败只记日志——
音频落库属增值功能，任何异常都不得影响 TTS 播放或 LLM 生成。

存储形态：mp3(96kbps 单声道，体积 ≈ raw PCM 的 1/8) → COS ``CHAT_FILES/{user}/tts/`` →
公网 URL → 写进消息 ``metadata['audio'] = {"format":"mp3","sample_rate":N,"segments":[url...]}``。
一个 run 可能多 burst（工具调用前后各一段），segments 逐段累积。

加密对话跳过（消息为 ciphertext，音频是明文本文的还原，落 COS 会泄露内容）——见 should_persist。
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
import uuid
from typing import Optional

logger = logging.getLogger(__name__)

# 功能开关：默认开，可用 env 关（不改代码停用）
_PERSIST_ENABLED = str(os.getenv("TTS_PERSIST_AUDIO", "1")).strip().lower() not in ("0", "false", "no", "")

_MP3_BITRATE = "96k"
_ENCODE_TIMEOUT = 60.0
_ATTACH_ATTEMPTS = 6        # 消息落库可能比上传慢：重试覆盖时序竞态
_ATTACH_DELAY = 2.0        # 秒/次（在线程里 sleep，不占事件循环）


def should_persist(conv_id: str) -> bool:
    """本对话是否落库 TTS 音频：功能开 + 会话存在 + 非加密对话。同步（放线程里调）。"""
    if not _PERSIST_ENABLED:
        return False
    try:
        from database import hybrid_store
        conv = hybrid_store.get_conversation(conv_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("should_persist lookup failed for %s: %s", conv_id, e)
        return False
    if conv is None:
        return False
    if conv.get("encrypted"):
        return False  # 加密对话先跳过（明文音频不落 COS）
    return True


def _encode_pcm_to_mp3(pcm: bytes, sample_rate: int) -> Optional[bytes]:
    """raw s16le mono PCM → mp3(96kbps mono)。ffmpeg 管道，失败返回 None。"""
    if not pcm:
        return None
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "s16le", "-ar", str(int(sample_rate)), "-ac", "1", "-i", "pipe:0",
                "-b:a", _MP3_BITRATE, "-ac", "1", "-f", "mp3", "pipe:1",
            ],
            input=pcm, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_ENCODE_TIMEOUT,
        )
        if proc.returncode != 0 or not proc.stdout:
            logger.warning("ffmpeg pcm->mp3 failed rc=%s: %s", proc.returncode, proc.stderr[:200])
            return None
        return proc.stdout
    except Exception as e:  # noqa: BLE001
        logger.warning("ffmpeg encode error: %s", e)
        return None


def _upload_mp3(mp3: bytes, user_id: str, conv_id: str, run_id: str) -> Optional[str]:
    """mp3 字节 → COS，返回公网 URL。失败返回 None。"""
    try:
        from flow_upload.cos_upload import bytes_to_cos_url
        object_name = f"{conv_id}_{run_id}_{uuid.uuid4().hex[:8]}.mp3"
        return bytes_to_cos_url(
            mp3,
            folder_name=f"CHAT_FILES/{user_id}/tts",
            object_name=object_name,
            content_type="audio/mpeg",
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("tts mp3 COS upload failed conv=%s run=%s: %s", conv_id, run_id, e)
        return None


def _attach_with_retry(conv_id: str, run_id: str, audio_meta: dict) -> bool:
    """把 audio_meta 挂到本 run 的 assistant 消息；消息可能还没落库，重试几次。"""
    from database import hybrid_store
    for i in range(_ATTACH_ATTEMPTS):
        try:
            if hybrid_store.attach_message_audio(conv_id, run_id, audio_meta):
                return True
        except Exception as e:  # noqa: BLE001
            logger.warning("attach_message_audio error (try %d) conv=%s run=%s: %s", i + 1, conv_id, run_id, e)
        time.sleep(_ATTACH_DELAY)
    logger.warning("tts audio attach gave up (assistant msg not found) conv=%s run=%s", conv_id, run_id)
    return False


async def persist_burst_audio(
    user_id: str,
    conv_id: str,
    run_id: str,
    pcm: bytes,
    sample_rate: int,
    segments_so_far: list[str],
) -> Optional[str]:
    """编码→上传→落库一段 burst 音频。返回新 URL（成功）或 None。全程 to_thread，绝不阻塞事件循环。

    segments_so_far 为本 run 之前 burst 已得的 URL 列表；本段追加后整体写回 metadata（幂等覆盖，
    最后一次成功的写入即含全部 segment）。"""
    mp3 = await asyncio.to_thread(_encode_pcm_to_mp3, pcm, sample_rate)
    if not mp3:
        return None
    url = await asyncio.to_thread(_upload_mp3, mp3, user_id, conv_id, run_id)
    if not url:
        return None
    segments = list(segments_so_far) + [url]
    audio_meta = {"format": "mp3", "sample_rate": int(sample_rate), "segments": segments}
    await asyncio.to_thread(_attach_with_retry, conv_id, run_id, audio_meta)
    return url
