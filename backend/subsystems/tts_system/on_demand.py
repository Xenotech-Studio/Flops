"""On-demand TTS synthesis for historical AI replies and partial text selections.

Design guarantees:
- Strict ownership check (`conv.user_id == current_user_id`).
- Single-flight deduplication per `(user_id, conv_id, target_key, speaker, speech_rate)`
  so concurrent clicks never double-charge Volcengine TTS.
- Per-user concurrency cap & text-length caps.
- Full-message synthesis checks existing `metadata.audio` cache first; only synthesizes
  on cache miss (or explicit `force=True`) and persists MP3 + alignment manifest for reuse.
- Encrypted conversations: requires `k_conv_wire`, decrypts in memory ONLY for the request
  (never logs plaintext), AES-GCM encrypts both `.mp3.enc` and `.align.json.enc` with K_conv,
  and never returns plaintext alignment over the wire.
- Selection-only synthesis: ephemeral in-memory MP3 + alignment (never persisted to COS/SQLite,
  never overwrites full-message `metadata.audio`).
- Layer 2 subsystem: does NOT import `agent.*`; receives conversation/message helpers via `configure()`.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional, Tuple, cast
from urllib.parse import urlparse

from fastapi import HTTPException
from flops_agent.crypto import aes_gcm_encrypt

from subsystems.tts_system import audio_persist
from subsystems.tts_system.text_alignment import (
    AlignmentUnit,
    SessionAlignmentTracker,
    SpeakableSegment,
    build_alignment_manifest,
    extract_speakable_segments,
    extract_turn_speakable_segments,
    merge_precisions,
)
from subsystems.tts_system.voices import resolve_user_tts_settings
from subsystems.tts_system.volc_client import VolcTTSError, VolcTTSSession, VolcTTSSettings

logger = logging.getLogger(__name__)

MAX_MESSAGE_TTS_CHARS = 20_000
MAX_SELECTION_TTS_CHARS = 4_000
_MAX_SESSION_SPOKEN_CHARS = 1_600
_MAX_CONCURRENT_PER_USER = 3
_CONNECT_TIMEOUT = 12.0
_RECV_TIMEOUT = 60.0

# ── Dependency injection from server.py (Layer 4 → Layer 2) ──────────────────
_get_conversation: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
_get_assistant_turn_messages: Optional[Callable[..., List[Dict[str, Any]]]] = None
_decrypt_message: Optional[Callable[[Dict[str, Any], bytes], Dict[str, Any]]] = None
_unwrap_k_conv_wire: Optional[Callable[[str], bytes]] = None


def configure(
    *,
    get_conversation: Callable[[str], Optional[Dict[str, Any]]],
    get_assistant_turn_messages: Callable[..., List[Dict[str, Any]]],
    decrypt_message: Callable[[Dict[str, Any], bytes], Dict[str, Any]],
    unwrap_k_conv_wire: Optional[Callable[[str], bytes]] = None,
) -> None:
    globals()["_get_conversation"] = get_conversation
    globals()["_get_assistant_turn_messages"] = get_assistant_turn_messages
    globals()["_decrypt_message"] = decrypt_message
    if unwrap_k_conv_wire is not None:
        globals()["_unwrap_k_conv_wire"] = unwrap_k_conv_wire


def _default_unwrap_k_conv_wire(wire_b64: str) -> bytes:
    from infra.transport_key import TRANSPORT_KEY

    text = (wire_b64 or "").strip()
    if not text:
        raise ValueError("missing k_conv_wire")
    raw = TRANSPORT_KEY.decrypt(base64.b64decode(text))
    if len(raw) != 32:
        raise ValueError(f"invalid K_conv length: {len(raw)}")
    return raw


# ── Concurrency guards & single-flight dedup ─────────────────────────────────
_user_semaphores: Dict[str, asyncio.Semaphore] = {}
_inflight_messages: Dict[Tuple[str, str, str, str, int], "asyncio.Task[Dict[str, Any]]"] = {}


def _user_sem(user_id: str) -> asyncio.Semaphore:
    sem = _user_semaphores.get(user_id)
    if sem is None:
        sem = asyncio.Semaphore(_MAX_CONCURRENT_PER_USER)
        _user_semaphores[user_id] = sem
    return sem


def _extract_plain_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for raw_item in cast(List[Any], content):
            if isinstance(raw_item, dict):
                item = cast(Dict[str, Any], raw_item)
                txt = item.get("text")
                if item.get("type") == "text" and isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _partition_segments_for_sessions(
    segments: List[SpeakableSegment],
) -> List[List[SpeakableSegment]]:
    """Split long segment lists into Volcengine sessions of <= _MAX_SESSION_SPOKEN_CHARS."""
    if not segments:
        return []
    batches: List[List[SpeakableSegment]] = []
    cur: List[SpeakableSegment] = []
    cur_chars = 0
    for seg in segments:
        seg_len = len(seg.spoken_text)
        if cur and cur_chars + seg_len > _MAX_SESSION_SPOKEN_CHARS:
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(seg)
        cur_chars += seg_len
    if cur:
        batches.append(cur)
    return batches


async def _synthesize_session_pcm(
    settings: VolcTTSSettings,
    uid: str,
    seg_idx: int,
    segments: List[SpeakableSegment],
) -> Tuple[bytes, List[AlignmentUnit], str]:
    """Run one Volcengine TTS 2.0 session for a batch of SpeakableSegments."""
    use_subtitle = "2.0" in (settings.resource_id or "").lower()
    session_settings = replace(settings, audio_format="pcm", enable_subtitle=use_subtitle)
    session = VolcTTSSession(session_settings, uid=uid, connect_timeout=_CONNECT_TIMEOUT)
    tracker = SessionAlignmentTracker(seg_idx=seg_idx, sample_rate=int(session_settings.sample_rate))
    pcm_chunks: List[bytes] = []
    try:
        await asyncio.wait_for(session.connect(), timeout=_CONNECT_TIMEOUT)

        async def _sender() -> None:
            for seg in segments:
                tracker.record_fed(seg)
                await session.send_text(seg.spoken_text)
            await session.finish()

        async def _receiver() -> None:
            events_iter = session.events()
            while True:
                try:
                    ev = await asyncio.wait_for(events_iter.__anext__(), timeout=_RECV_TIMEOUT)
                except StopAsyncIteration:
                    break
                if ev.kind == "audio" and ev.audio:
                    pcm_chunks.append(ev.audio)
                    tracker.on_audio_bytes(len(ev.audio))
                elif ev.kind == "sentence_start":
                    tracker.on_sentence_start()
                elif ev.kind == "sentence_end":
                    tracker.on_sentence_end(ev.text)
                elif ev.kind == "subtitle":
                    tracker.on_subtitle(ev.text, ev.payload)

        sender_task = asyncio.create_task(_sender())
        receiver_task = asyncio.create_task(_receiver())
        try:
            await asyncio.gather(sender_task, receiver_task)
        finally:
            for t in (sender_task, receiver_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(sender_task, receiver_task, return_exceptions=True)
    finally:
        await session.close()

    pcm = b"".join(pcm_chunks)
    units, precision = tracker.finalize()
    return pcm, units, precision


def _resolve_existing_audio(turn_msgs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for m in reversed(turn_msgs):
        raw_meta = m.get("metadata")
        if isinstance(raw_meta, dict):
            meta = cast(Dict[str, Any], raw_meta)
            raw_audio = meta.get("audio")
            if isinstance(raw_audio, dict):
                audio = cast(Dict[str, Any], raw_audio)
                raw_segs = audio.get("segments")
                if isinstance(raw_segs, list) and len(cast(List[Any], raw_segs)) > 0:
                    return dict(audio)
    return None


def _verify_conversation_owner(user_id: str, conv_id: str) -> Dict[str, Any]:
    if _get_conversation is None:
        raise HTTPException(status_code=503, detail="TTS conversation store not configured")
    conv = _get_conversation(conv_id)
    if conv is None or str(conv.get("user_id") or "") != str(user_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


async def synthesize_message_audio(
    user_id: str,
    *,
    conversation_id: str,
    msg_id: Optional[str] = None,
    run_id: Optional[str] = None,
    k_conv_wire: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Check cache for a historical AI reply; on miss, synthesize, persist, and return audio meta."""
    cid = (conversation_id or "").strip()
    mid = (msg_id or "").strip() or None
    rid = (run_id or "").strip() or None
    if not cid or (not mid and not rid):
        raise HTTPException(status_code=400, detail="conversation_id and (msg_id or run_id) are required")
    get_turn_msgs_fn = _get_assistant_turn_messages
    decrypt_msg_fn = _decrypt_message
    if get_turn_msgs_fn is None or decrypt_msg_fn is None:
        raise HTTPException(status_code=503, detail="TTS message storage not configured")

    conv = await asyncio.to_thread(_verify_conversation_owner, user_id, cid)
    is_encrypted = bool(conv.get("encrypted"))

    turn_msgs = await asyncio.to_thread(get_turn_msgs_fn, cid, msg_id=mid, run_id=rid)
    if not turn_msgs:
        raise HTTPException(status_code=404, detail="Assistant message not found")

    if not force:
        existing = _resolve_existing_audio(turn_msgs)
        if existing is not None:
            return {"cached": True, "audio": existing}

    k_conv: Optional[bytes] = None
    if is_encrypted:
        if not k_conv_wire or not k_conv_wire.strip():
            raise HTTPException(status_code=400, detail="加密对话按需合成需要提供对话密钥（k_conv_wire）")
        unwrap = _unwrap_k_conv_wire or _default_unwrap_k_conv_wire
        try:
            k_conv = unwrap(k_conv_wire)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"对话密钥解包失败：{exc}") from exc

    settings = await asyncio.to_thread(resolve_user_tts_settings, user_id)
    if not settings.configured:
        raise HTTPException(status_code=503, detail="当前服务端尚未配置语音合成凭据")

    target_msg = turn_msgs[-1]
    target_msg_id = str(target_msg.get("_msg_id") or mid or "").strip() or None
    target_run_id = str(target_msg.get("run_id") or rid or "").strip()
    dedup_target = target_msg_id or target_run_id
    sf_key = (user_id, cid, dedup_target, settings.speaker, int(settings.speech_rate))

    existing_task = _inflight_messages.get(sf_key)
    if existing_task is not None and not existing_task.done() and not force:
        return await asyncio.shield(existing_task)

    async def _run_once() -> Dict[str, Any]:
        # Re-check cache once inside single-flight in case another caller just persisted it.
        active_msgs: List[Dict[str, Any]]
        if not force:
            fresh_msgs: List[Dict[str, Any]] = await asyncio.to_thread(get_turn_msgs_fn, cid, msg_id=mid, run_id=rid)
            cached = _resolve_existing_audio(fresh_msgs)
            if cached is not None:
                return {"cached": True, "audio": cached}
            active_msgs = fresh_msgs or turn_msgs
        else:
            active_msgs = turn_msgs

        # Decrypt and collect text blocks in canonical order matching UI coalesced text blocks.
        blocks: List[str] = []
        for m in active_msgs:
            view: Dict[str, Any] = decrypt_msg_fn(m, k_conv) if (is_encrypted and k_conv is not None) else m
            txt = _extract_plain_text(view.get("content"))
            if txt and txt.strip():
                blocks.append(txt)

        total_raw_chars = sum(len(b) for b in blocks)
        if total_raw_chars > MAX_MESSAGE_TTS_CHARS:
            raise HTTPException(
                status_code=413,
                detail=f"该消息正文过长（超过 {MAX_MESSAGE_TTS_CHARS} 字上限），请选中局部片段朗读",
            )

        speakable = extract_turn_speakable_segments(blocks)
        if not speakable:
            raise HTTPException(status_code=422, detail="该回复不包含可朗读的正文内容")

        batches = _partition_segments_for_sessions(speakable)
        sr = int(settings.sample_rate)

        sem = _user_sem(user_id)
        async with sem:
            segment_pcms: List[bytes] = []
            segment_durations_ms: List[int] = []
            all_units: List[AlignmentUnit] = []
            precisions: List[str] = []

            for seg_idx, batch in enumerate(batches):
                try:
                    pcm, units, prec = await _synthesize_session_pcm(
                        settings, uid=user_id, seg_idx=seg_idx, segments=batch,
                    )
                except VolcTTSError as exc:
                    raise HTTPException(status_code=502, detail=f"语音合成服务异常：{exc.message or exc}") from exc
                except asyncio.TimeoutError as exc:
                    raise HTTPException(status_code=504, detail="语音合成超时，请稍后重试") from exc
                if not pcm:
                    continue
                unit_offset = len(all_units)
                for i, u in enumerate(units):
                    all_units.append(
                        AlignmentUnit(
                            unit_idx=unit_offset + i,
                            seg_idx=len(segment_pcms),
                            block_idx=u.block_idx,
                            para_idx=u.para_idx,
                            raw_start=u.raw_start,
                            raw_end=u.raw_end,
                            start_ms=u.start_ms,
                            end_ms=u.end_ms,
                            precision=u.precision,
                        )
                    )
                segment_pcms.append(pcm)
                segment_durations_ms.append(int(round(len(pcm) / (sr * 2) * 1000.0)))
                precisions.append(prec)

        if not segment_pcms:
            raise HTTPException(status_code=502, detail="语音合成未返回有效音频")

        manifest = build_alignment_manifest(
            blocks=blocks,
            speaker=settings.speaker,
            speech_rate=int(settings.speech_rate),
            segment_durations_ms=segment_durations_ms,
            units=all_units,
            precision=merge_precisions(precisions),
        )

        # Persist all segments & alignment manifest.
        urls: List[str] = []
        audio_meta: Optional[Dict[str, Any]] = None
        for idx, pcm in enumerate(segment_pcms):
            is_last = idx == len(segment_pcms) - 1
            meta = await audio_persist.persist_burst_audio(
                user_id,
                cid,
                target_run_id,
                pcm,
                sr,
                urls,
                k_conv,
                alignment_manifest=manifest if is_last else None,
                durations_ms=segment_durations_ms[: idx + 1],
                speaker=settings.speaker,
                speech_rate=int(settings.speech_rate),
                msg_id=target_msg_id if is_last else None,
            )
            if not meta:
                raise HTTPException(status_code=502, detail="语音缓存上传或加密失败，请重试")
            urls = list(meta.get("segments") or [])
            audio_meta = meta

        if audio_meta is None:
            raise HTTPException(status_code=502, detail="语音缓存写入失败")

        resp: Dict[str, Any] = {"cached": False, "audio": audio_meta}
        if is_encrypted and k_conv is not None:
            # Never return plaintext alignment over wire for encrypted conversations.
            raw_align = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            enc_align = aes_gcm_encrypt(raw_align, k_conv)
            resp["alignment_ciphertext_b64"] = base64.b64encode(enc_align).decode("ascii")
        else:
            resp["alignment"] = manifest
        return resp

    task = asyncio.create_task(_run_once())
    _inflight_messages[sf_key] = task
    try:
        return await asyncio.shield(task)
    finally:
        if _inflight_messages.get(sf_key) is task:
            _inflight_messages.pop(sf_key, None)


async def synthesize_selection_audio(
    user_id: str,
    *,
    text: str,
    conversation_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Synthesize ONLY a selected text snippet ephemerally (no COS upload, no DB write, no plaintext log)."""
    if conversation_id and conversation_id.strip():
        await asyncio.to_thread(_verify_conversation_owner, user_id, conversation_id.strip())

    raw_text = str(text or "")
    if not raw_text.strip():
        raise HTTPException(status_code=400, detail="选中内容为空")
    if len(raw_text) > MAX_SELECTION_TTS_CHARS:
        raise HTTPException(
            status_code=413,
            detail=f"选中内容过长（最多支持 {MAX_SELECTION_TTS_CHARS} 字），请缩短选区后朗读",
        )

    speakable = extract_speakable_segments(raw_text, block_idx=0)
    if not speakable:
        raise HTTPException(status_code=422, detail="选中内容不包含可朗读文本")

    settings = await asyncio.to_thread(resolve_user_tts_settings, user_id)
    if not settings.configured:
        raise HTTPException(status_code=503, detail="当前服务端尚未配置语音合成凭据")

    sr = int(settings.sample_rate)
    batches = _partition_segments_for_sessions(speakable)
    sem = _user_sem(user_id)
    async with sem:
        pcm_parts: List[bytes] = []
        all_units: List[AlignmentUnit] = []
        precisions: List[str] = []
        time_offset_ms = 0
        for batch in batches:
            try:
                pcm, units, prec = await _synthesize_session_pcm(
                    settings, uid=user_id, seg_idx=0, segments=batch,
                )
            except VolcTTSError as exc:
                raise HTTPException(status_code=502, detail=f"选区朗读合成失败：{exc.message or exc}") from exc
            except asyncio.TimeoutError as exc:
                raise HTTPException(status_code=504, detail="选区朗读合成超时，请稍后重试") from exc
            if not pcm:
                continue
            unit_offset = len(all_units)
            for i, u in enumerate(units):
                all_units.append(
                    AlignmentUnit(
                        unit_idx=unit_offset + i,
                        seg_idx=0,
                        block_idx=0,
                        para_idx=u.para_idx,
                        raw_start=u.raw_start,
                        raw_end=u.raw_end,
                        start_ms=time_offset_ms + u.start_ms,
                        end_ms=time_offset_ms + u.end_ms,
                        precision=u.precision,
                    )
                )
            pcm_parts.append(pcm)
            time_offset_ms += int(round(len(pcm) / (sr * 2) * 1000.0))
            precisions.append(prec)

    full_pcm = b"".join(pcm_parts)
    if not full_pcm:
        raise HTTPException(status_code=502, detail="语音合成未返回有效音频")

    mp3 = await asyncio.to_thread(audio_persist.encode_pcm_to_mp3, full_pcm, sr)
    if not mp3:
        raise HTTPException(status_code=502, detail="选区音频编码失败")

    duration_ms = int(round(len(full_pcm) / (sr * 2) * 1000.0))
    manifest = build_alignment_manifest(
        blocks=[raw_text],
        speaker=settings.speaker,
        speech_rate=int(settings.speech_rate),
        segment_durations_ms=[duration_ms],
        units=all_units,
        precision=merge_precisions(precisions),
    )
    return {
        "format": "mp3",
        "sample_rate": sr,
        "duration_ms": duration_ms,
        "speaker": settings.speaker,
        "speech_rate": int(settings.speech_rate),
        "audio_b64": base64.b64encode(mp3).decode("ascii"),
        "alignment": manifest,
    }


def validate_user_tts_blob_url(user_id: str, url: str) -> Tuple[str, str]:
    """Validate that `url` points strictly to this user's COS TTS folder (SSRF & isolation guard)."""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid TTS blob URL")
    if not parsed.netloc.endswith(".myqcloud.com"):
        raise HTTPException(status_code=403, detail="Disallowed TTS blob host")
    path = parsed.path.lstrip("/")
    expected_prefix = f"CHAT_FILES/{user_id}/tts/"
    if not path.startswith(expected_prefix) or ".." in path:
        raise HTTPException(status_code=403, detail="Forbidden TTS blob path")
    if not (path.endswith(".mp3") or path.endswith(".mp3.enc") or path.endswith(".align.json") or path.endswith(".align.json.enc")):
        raise HTTPException(status_code=403, detail="Disallowed TTS blob extension")
    content_type = "application/octet-stream"
    if path.endswith(".mp3"):
        content_type = "audio/mpeg"
    elif path.endswith(".align.json"):
        content_type = "application/json"
    return raw, content_type
