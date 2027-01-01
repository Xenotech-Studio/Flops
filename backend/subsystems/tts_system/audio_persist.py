"""TTS 音频落库：把每个 burst 合成的 PCM 编码成 mp3、上传 COS、挂到对应 assistant 消息。

与 audio_broker 的调度隔离：编码(ffmpeg)/上传(COS)/落库(SQLite) 都是阻塞操作，一律经
``asyncio.to_thread`` 放线程池跑，绝不占事件循环、也不持说话档锁。整段容错，失败只记日志——
音频落库属增值功能，任何异常都不得影响 TTS 播放或 LLM 生成。

存储形态：mp3(96kbps 单声道，体积 ≈ raw PCM 的 1/8) → COS ``CHAT_FILES/{user}/tts/`` →
写进消息 ``metadata['audio']``（兼容 v1 字段：``format/sample_rate/segments/encrypted``，
v2 扩展 ``version/durations_ms/speaker/speech_rate/has_alignment/alignment_url/precision``）。

加密对话：mp3 与音文对齐映射均用 K_conv 做 AES-GCM 加密再传 COS（``.mp3.enc`` / ``.align.json.enc``），
metadata_json 不落任何明文文本、偏移或词边界；拿不到 K_conv 时跳过落库，绝不退回明文。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import tempfile
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from flops_agent.crypto import aes_gcm_encrypt

logger = logging.getLogger(__name__)

# ── 注入：conversation 存储的函数（server.py 装配时塞进来）──────────────────
# tts 是独立子系统，不 import agent 层；落库要碰的会话存储由产品层给。未注入 = 不落库。
get_conversation: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
attach_message_audio: Optional[Callable[[str, str, Dict[str, Any]], bool]] = None
attach_message_audio_by_msg_id: Optional[Callable[[str, str, Dict[str, Any]], bool]] = None


def configure(
    *,
    get_conversation: Callable[[str], Optional[Dict[str, Any]]],
    attach_message_audio: Callable[[str, str, Dict[str, Any]], bool],
    attach_message_audio_by_msg_id: Optional[Callable[[str, str, Dict[str, Any]], bool]] = None,
) -> None:
    globals()["get_conversation"] = get_conversation
    globals()["attach_message_audio"] = attach_message_audio
    if attach_message_audio_by_msg_id is not None:
        globals()["attach_message_audio_by_msg_id"] = attach_message_audio_by_msg_id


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


def encode_pcm_to_mp3(pcm: bytes, sample_rate: int) -> Optional[bytes]:
    """raw s16le mono PCM → mp3(96kbps mono) with seekable Xing/LAME gapless delay header.

    Writing to a temporary file (instead of non-seekable `pipe:1`) lets libmp3lame write the
    Xing/Info `enc_delay` tag so browsers/decoders strip the ~46ms LAME priming silence and
    keep cached MP3 `currentTime` sample-accurate against PCM alignment timestamps.
    """
    if not pcm:
        return None
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            tmp_path = tf.name
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "s16le", "-ar", str(int(sample_rate)), "-ac", "1", "-i", "pipe:0",
                "-b:a", _MP3_BITRATE, "-ac", "1", tmp_path,
            ],
            input=pcm, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_ENCODE_TIMEOUT,
        )
        if proc.returncode != 0:
            logger.warning("ffmpeg pcm->mp3 failed rc=%s: %s", proc.returncode, proc.stderr[:200])
            return None
        with open(tmp_path, "rb") as f:
            mp3_bytes = f.read()
        if not mp3_bytes:
            return None
        return mp3_bytes
    except Exception as e:  # noqa: BLE001
        logger.warning("ffmpeg encode error: %s", e)
        return None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# 向后兼容别名
_encode_pcm_to_mp3 = encode_pcm_to_mp3


def _upload_bytes(
    data: bytes, user_id: str, conv_id: str, tag_id: str, *, ext: str, content_type: str,
) -> Optional[str]:
    """字节 → COS，返回 URL。失败返回 None。（明文或加密密文都走这里）"""
    try:
        from infra.flow_upload.cos_upload import bytes_to_cos_url
        safe_tag = (tag_id or "msg").replace("/", "_")[:64]
        object_name = f"{conv_id}_{safe_tag}_{uuid.uuid4().hex[:8]}.{ext}"
        return bytes_to_cos_url(
            data,
            folder_name=f"CHAT_FILES/{user_id}/tts",
            object_name=object_name,
            content_type=content_type,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("tts audio COS upload failed conv=%s tag=%s: %s", conv_id, tag_id, e)
        return None


def _encrypt_blob(data: bytes, k_conv: bytes) -> Optional[bytes]:
    """用 K_conv 对字节做 AES-GCM 加密，返回 nonce||ciphertext||tag（与前端 aesGcmDecrypt 同布局）。"""
    try:
        return aes_gcm_encrypt(data, k_conv)
    except Exception as e:  # noqa: BLE001
        logger.warning("tts blob encrypt failed: %s", e)
        return None


def _attach_with_retry(
    conv_id: str,
    run_id: str,
    audio_meta: Dict[str, Any],
    *,
    msg_id: Optional[str] = None,
) -> bool:
    """把 audio_meta 挂到目标 assistant 消息；实时流下消息可能还没落库，重试几次。"""
    if msg_id and attach_message_audio_by_msg_id is not None:
        try:
            if attach_message_audio_by_msg_id(conv_id, msg_id, audio_meta):
                return True
        except Exception as e:  # noqa: BLE001
            logger.warning("attach_message_audio_by_msg_id error conv=%s msg=%s: %s", conv_id, msg_id, e)
    if not run_id or attach_message_audio is None:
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


async def _upload_alignment_manifest(
    manifest: Dict[str, Any],
    *,
    user_id: str,
    conv_id: str,
    tag_id: str,
    k_conv: Optional[bytes],
) -> Optional[str]:
    """序列化并上传音文对齐 manifest；加密对话必须用 K_conv 加密为 .align.json.enc。"""
    try:
        raw = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except Exception as e:  # noqa: BLE001
        logger.warning("alignment manifest json encode failed: %s", e)
        return None
    if k_conv is not None:
        blob = await asyncio.to_thread(_encrypt_blob, raw, k_conv)
        if not blob:
            return None  # 加密失败绝不退回明文上传
        return await asyncio.to_thread(
            _upload_bytes,
            blob,
            user_id,
            conv_id,
            tag_id,
            ext="align.json.enc",
            content_type="application/octet-stream",
        )
    return await asyncio.to_thread(
        _upload_bytes,
        raw,
        user_id,
        conv_id,
        tag_id,
        ext="align.json",
        content_type="application/json",
    )


async def persist_burst_audio(
    user_id: str,
    conv_id: str,
    run_id: str,
    pcm: bytes,
    sample_rate: int,
    segments_so_far: List[str],
    k_conv: Optional[bytes] = None,
    *,
    alignment_manifest: Optional[Dict[str, Any]] = None,
    durations_ms: Optional[List[int]] = None,
    speaker: str = "",
    speech_rate: int = 0,
    msg_id: Optional[str] = None,
    scope: Optional[str] = None,
    target_block_idx: Optional[int] = None,
    block_count: Optional[int] = None,
    target_text_tag: Optional[str] = None,
    attach_to_message: bool = True,
) -> Optional[Dict[str, Any]]:
    """编码→(加密)→上传→落库一段 burst 音频及可选音文映射。

    返回本 run 至今的 audio 元数据 dict（成功）或 None。全程 to_thread，绝不阻塞事件循环。
    k_conv 非 None（加密对话）时用它 AES-GCM 加密 mp3 与 alignment manifest 再传 COS，
    metadata_json 仅保留密文 URL 与必要播放结构，不泄露明文内容/偏移。
    """
    mp3 = await asyncio.to_thread(encode_pcm_to_mp3, pcm, sample_rate)
    if not mp3:
        return None
    encrypted = k_conv is not None
    tag_id = run_id or msg_id or "msg"
    if encrypted:
        blob = await asyncio.to_thread(_encrypt_blob, mp3, k_conv)
        if not blob:
            return None  # 加密失败 → 绝不退回明文上传
        url = await asyncio.to_thread(
            _upload_bytes, blob, user_id, conv_id, tag_id,
            ext="mp3.enc", content_type="application/octet-stream",
        )
    else:
        url = await asyncio.to_thread(
            _upload_bytes, mp3, user_id, conv_id, tag_id,
            ext="mp3", content_type="audio/mpeg",
        )
    if not url:
        return None

    alignment_url: Optional[str] = None
    precision = "none"
    if alignment_manifest and isinstance(alignment_manifest.get("units"), list) and alignment_manifest["units"]:
        alignment_url = await _upload_alignment_manifest(
            alignment_manifest,
            user_id=user_id,
            conv_id=conv_id,
            tag_id=tag_id,
            k_conv=k_conv,
        )
        if alignment_url:
            precision = str(alignment_manifest.get("precision") or "none")

    segments = list(segments_so_far) + [url]
    seg_dur_ms = int(round(len(pcm) / (max(1, int(sample_rate)) * 2) * 1000.0))
    durs = list(durations_ms) if durations_ms is not None else [seg_dur_ms]
    if len(durs) < len(segments):
        durs.append(seg_dur_ms)

    audio_meta: Dict[str, Any] = {
        "version": 2,
        "format": "mp3",
        "sample_rate": int(sample_rate),
        "segments": segments,
        "encrypted": encrypted,
        "durations_ms": durs,
        "has_alignment": bool(alignment_url),
        "precision": precision,
    }
    if speaker:
        audio_meta["speaker"] = speaker
    if speech_rate:
        audio_meta["speech_rate"] = int(speech_rate)
    if alignment_url:
        audio_meta["alignment_url"] = alignment_url
    if scope:
        audio_meta["scope"] = scope
    if target_block_idx is not None:
        audio_meta["target_block_idx"] = int(target_block_idx)
    if block_count is not None:
        audio_meta["block_count"] = int(block_count)
    if target_text_tag:
        audio_meta["target_text_tag"] = target_text_tag

    if attach_to_message:
        await asyncio.to_thread(_attach_with_retry, conv_id, run_id, audio_meta, msg_id=msg_id)
    return audio_meta
