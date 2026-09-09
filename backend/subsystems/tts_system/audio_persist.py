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
from flops_agent.crypto.aes import aes_gcm_encrypt
import subprocess
import time
import uuid
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

# ── 注入：conversation 存储的两个函数（server.py 装配时塞进来）──────────────────
# tts 是独立子系统，不 import agent 层；落库要碰的会话存储由产品层给。未注入 = 不落库。
get_conversation: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
attach_message_audio: Optional[Callable[[str, str, Dict[str, Any]], bool]] = None


def configure(
    *,
    get_conversation: Callable[[str], Optional[Dict[str, Any]]],
    attach_message_audio: Callable[[str, str, Dict[str, Any]], bool],
) -> None:
    globals()["get_conversation"] = get_conversation
    globals()["attach_message_audio"] = attach_message_audio


# 功能开关：默认开，可用 env 关（不改代码停用）
_PERSIST_ENABLED = str(os.getenv("TTS_PERSIST_AUDIO", "1")).strip().lower() not in ("0", "false", "no", "")

_MP3_BITRATE = "96k"
_ENCODE_TIMEOUT = 60.0
_ATTACH_ATTEMPTS = 6        # 消息落库可能比上传慢：重试覆盖时序竞态
_ATTACH_DELAY = 2.0        # 秒/次（在线程里 sleep，不占事件循环）


def should_persist(conv_id: str, has_kconv: bool = False) -> bool:
    """本对话是否落库 TTS 音频：功能开 + 会话存在。加密对话须有 K_conv（落库时用它加密 mp3 再传 COS，
    密文落盘不泄露明文）；非加密对话直接落明文 mp3。同步（放线程里调）。"""
    if not _PERSIST_ENABLED:
        return False
    if get_conversation is None:
        return False
    try:
        conv = get_conversation(conv_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("should_persist lookup failed for %s: %s", conv_id, e)
        return False
    if conv is None:
        return False
    if conv.get("encrypted"):
        return bool(has_kconv)  # 加密对话：有 K_conv 才落（拿不到密钥就跳过，绝不落明文）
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


def _upload_bytes(
    data: bytes, user_id: str, conv_id: str, run_id: str, *, ext: str, content_type: str,
) -> Optional[str]:
    """字节 → COS，返回公网 URL。失败返回 None。（明文 mp3 或加密后的 .mp3.enc 都走这里）"""
    try:
        from infra.flow_upload.cos_upload import bytes_to_cos_url
        object_name = f"{conv_id}_{run_id}_{uuid.uuid4().hex[:8]}.{ext}"
        return bytes_to_cos_url(
            data,
            folder_name=f"CHAT_FILES/{user_id}/tts",
            object_name=object_name,
            content_type=content_type,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("tts audio COS upload failed conv=%s run=%s: %s", conv_id, run_id, e)
        return None


def _encrypt_blob(data: bytes, k_conv: bytes) -> Optional[bytes]:
    """用 K_conv 对字节做 AES-GCM 加密，返回 nonce||ciphertext||tag（与前端 aesGcmDecrypt 同布局）。"""
    try:
        return aes_gcm_encrypt(data, k_conv)
    except Exception as e:  # noqa: BLE001
        logger.warning("tts mp3 encrypt failed: %s", e)
        return None


def _attach_with_retry(conv_id: str, run_id: str, audio_meta: Dict[str, Any]) -> bool:
    """把 audio_meta 挂到本 run 的 assistant 消息；消息可能还没落库，重试几次。"""
    if attach_message_audio is None:
        return False
    for i in range(_ATTACH_ATTEMPTS):
        try:
            if attach_message_audio(conv_id, run_id, audio_meta):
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
    k_conv: Optional[bytes] = None,
) -> Optional[Dict[str, Any]]:
    """编码→(加密)→上传→落库一段 burst 音频。返回本 run 至今的 audio 元数据 dict（成功）或 None。
    全程 to_thread，绝不阻塞事件循环。返回的 dict 供 audio_broker 通过 WS 推 audio_saved 帧给前端。

    k_conv 非 None（加密对话）时用它 AES-GCM 加密 mp3 再传 COS（密文落盘），metadata 标 encrypted=true，
    前端下载后用本地 K_conv 解密再播；None（非加密对话）则直接传明文 mp3。
    segments_so_far 为本 run 之前 burst 已得的 URL 列表；本段追加后整体写回 metadata（幂等覆盖，
    最后一次成功的写入即含全部 segment）。"""
    mp3 = await asyncio.to_thread(_encode_pcm_to_mp3, pcm, sample_rate)
    if not mp3:
        return None
    encrypted = k_conv is not None
    if encrypted:
        blob = await asyncio.to_thread(_encrypt_blob, mp3, k_conv)
        if not blob:
            return None  # 加密失败 → 绝不退回明文上传
        url = await asyncio.to_thread(
            _upload_bytes, blob, user_id, conv_id, run_id,
            ext="mp3.enc", content_type="application/octet-stream",
        )
    else:
        url = await asyncio.to_thread(
            _upload_bytes, mp3, user_id, conv_id, run_id,
            ext="mp3", content_type="audio/mpeg",
        )
    if not url:
        return None
    segments = list(segments_so_far) + [url]
    audio_meta = {
        "format": "mp3", "sample_rate": int(sample_rate),
        "segments": segments, "encrypted": encrypted,
    }
    await asyncio.to_thread(_attach_with_retry, conv_id, run_id, audio_meta)
    return audio_meta
