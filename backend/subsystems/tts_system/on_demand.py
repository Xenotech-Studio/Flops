"""On-demand TTS synthesis for historical AI replies and partial text selections.

Design guarantees:
- Strict ownership check (`conv.user_id == current_user_id`).
- Historical reply playback targets ONLY the final assistant text block in the turn
  (delimited by tool calls / multi-step assistant messages, never a single Markdown
  paragraph/sentence), matching the reply-end play button contract.
- Streaming-first delivery: upstream PCM audio chunks are forwarded to the caller
  immediately upon arrival (first sound in ~hundreds of ms regardless of text length)
  without waiting for full synthesis, MP3 encoding, COS upload, or DB persistence.
- Background persistence: once full-block synthesis completes, MP3 + alignment
  manifest are persisted in background (detached from client disconnect) for instant
  cached replay and selection slicing.
- Single-flight deduplication per `(user_id, conv_id, target_key, target_block_idx,
  speaker, speech_rate)` so concurrent clicks never double-charge Volcengine TTS.
- Per-user concurrency cap & text-length caps.
- Encrypted conversations: requires `k_conv_wire`, decrypts in memory ONLY for the
  request (never logs plaintext), AES-GCM encrypts both `.mp3.enc` and `.align.json.enc`
  with K_conv, stores only keyed HMAC tags in plaintext metadata, and never returns
  plaintext alignment over the wire.
- Selection-only synthesis: streams ephemeral PCM + alignment (never persisted to
  COS/SQLite, never overwrites full-message `metadata.audio`, never logs plaintext).
- Layer 2 subsystem: does NOT import `agent.*`; receives conversation/message helpers
  via `configure()`.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import struct
from dataclasses import dataclass, replace
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Set, Tuple, cast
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
    merge_precisions,
)
from subsystems.tts_system.voices import resolve_user_tts_settings
from subsystems.tts_system.volc_client import VolcTTSError, VolcTTSSession, VolcTTSSettings

logger = logging.getLogger(__name__)

MAX_MESSAGE_TTS_CHARS = 20_000
MAX_SELECTION_TTS_CHARS = 4_000
# Streaming selection playback also serves short-selection "read from here to end of block"
# without buffering full MP3s or writing COS/DB, so allow up to the full single-block cap.
MAX_SELECTION_STREAM_TTS_CHARS = MAX_MESSAGE_TTS_CHARS
_MAX_SESSION_SPOKEN_CHARS = 1_600
_MAX_CONCURRENT_PER_USER = 3
_CONNECT_TIMEOUT = 12.0
_RECV_TIMEOUT = 60.0

# Binary stream framing: [1B frame_type][4B big-endian uint32 payload_len][payload]
FRAME_JSON = 1
FRAME_PCM = 2


def encode_json_frame(payload: Dict[str, Any]) -> bytes:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return struct.pack(">BI", FRAME_JSON, len(body)) + body


def encode_pcm_frame(pcm: bytes) -> bytes:
    return struct.pack(">BI", FRAME_PCM, len(pcm)) + pcm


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


# ── Concurrency guards, single-flight dedup & detached persistence ───────────
_user_semaphores: Dict[str, asyncio.Semaphore] = {}
_inflight_messages: Dict[Tuple[str, str, str, int, str, int], "asyncio.Task[Dict[str, Any]]"] = {}
_inflight_stream_jobs: Dict[Tuple[str, str, str, int, str, int], "_StreamingMessageJob"] = {}
_background_persist_tasks: "Set[asyncio.Task[Any]]" = set()


def _user_sem(user_id: str) -> asyncio.Semaphore:
    sem = _user_semaphores.get(user_id)
    if sem is None:
        sem = asyncio.Semaphore(_MAX_CONCURRENT_PER_USER)
        _user_semaphores[user_id] = sem
    return sem


def _track_background_task(task: "asyncio.Task[Any]") -> None:
    _background_persist_tasks.add(task)
    task.add_done_callback(_background_persist_tasks.discard)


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


def _compute_target_text_tag(
    target_text: str,
    *,
    is_encrypted: bool,
    k_conv: Optional[bytes],
) -> str:
    """Version tag for the target final block text.

    Encrypted conversations use HMAC-SHA256 keyed with K_conv so plaintext metadata
    never exposes an unsalted hash of secret text.
    """
    raw = target_text.encode("utf-8")
    if is_encrypted:
        if k_conv is None:
            return ""
        return "hmac:" + hmac.new(k_conv, raw, hashlib.sha256).hexdigest()
    return "sha256:" + hashlib.sha256(raw).hexdigest()


@dataclass
class _ResolvedFinalBlock:
    blocks: List[str]
    target_block_idx: int
    block_count: int
    target_text: str
    speakable: List[SpeakableSegment]
    target_text_tag: str


def _resolve_final_turn_block(
    turn_msgs: List[Dict[str, Any]],
    *,
    is_encrypted: bool,
    k_conv: Optional[bytes],
    decrypt_msg_fn: Callable[[Dict[str, Any], bytes], Dict[str, Any]],
) -> _ResolvedFinalBlock:
    """Collect ordered non-empty assistant text blocks matching UI `coalesceAssistantTurn`
    and isolate ONLY the final text block for reply-end playback."""
    blocks: List[str] = []
    for m in turn_msgs:
        view: Dict[str, Any] = decrypt_msg_fn(m, k_conv) if (is_encrypted and k_conv is not None) else m
        txt = _extract_plain_text(view.get("content"))
        if txt and txt.strip():
            blocks.append(txt)

    if not blocks:
        raise HTTPException(status_code=422, detail="该回复不包含可朗读的正文内容")

    block_count = len(blocks)
    target_block_idx = block_count - 1
    target_text = blocks[target_block_idx]
    if len(target_text) > MAX_MESSAGE_TTS_CHARS:
        raise HTTPException(
            status_code=413,
            detail=f"该消息正文过长（超过 {MAX_MESSAGE_TTS_CHARS} 字上限），请选中局部片段朗读",
        )

    speakable = extract_speakable_segments(target_text, block_idx=target_block_idx)
    if not speakable:
        raise HTTPException(status_code=422, detail="该回复最后一段不包含可朗读的正文内容")

    target_text_tag = _compute_target_text_tag(
        target_text, is_encrypted=is_encrypted, k_conv=k_conv,
    )
    return _ResolvedFinalBlock(
        blocks=blocks,
        target_block_idx=target_block_idx,
        block_count=block_count,
        target_text=target_text,
        speakable=speakable,
        target_text_tag=target_text_tag,
    )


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


def _is_cache_usable_for_final_block(
    existing: Optional[Dict[str, Any]],
    *,
    target_block_idx: int,
    block_count: int,
    target_text_tag: str,
    force: bool,
) -> bool:
    """Decide whether `existing` metadata.audio can safely serve reply-end final-block playback.

    - `force=True` always bypasses cache (e.g. client verified full-turn manifest cannot
      accurately isolate the final block).
    - `scope == "final_block"`: must match `target_block_idx` and `target_text_tag` (when present).
    - Single-block turn (`block_count <= 1`): any existing cache (including legacy v1) covers
      the entire single block.
    - Multi-block turn (`block_count > 1`) without `scope == "final_block"`:
      - Legacy cache without `alignment_url` or with coarse/none precision CANNOT accurately
        isolate the final block and MUST NOT misplay earlier text -> returns False.
      - Full-turn v2 cache with reliable `alignment_url` (`subtitle` / `sentence_pcm`) returns
        True so client can slice/play ONLY the final block with zero TTS cost (or retry with
        `force=True` if the manifest itself turns out unmappable).
    """
    if force or existing is None:
        return False
    raw_segs = existing.get("segments")
    if not isinstance(raw_segs, list) or len(cast(List[Any], raw_segs)) == 0:
        return False

    scope = str(existing.get("scope") or "").strip()
    if scope == "final_block":
        saved_idx = existing.get("target_block_idx")
        if saved_idx is not None and int(saved_idx) != target_block_idx:
            return False
        saved_tag = str(existing.get("target_text_tag") or "").strip()
        if saved_tag and target_text_tag and not hmac.compare_digest(saved_tag, target_text_tag):
            return False
        return True

    if block_count <= 1:
        return True

    # Multi-block turn with non-final_block cache: only accept if reliable alignment exists.
    has_align_url = isinstance(existing.get("alignment_url"), str) and bool(str(existing.get("alignment_url")).strip())
    precision = str(existing.get("precision") or "").strip()
    if has_align_url and precision in ("subtitle", "sentence_pcm"):
        return True
    return False


def _verify_conversation_owner(user_id: str, conv_id: str) -> Dict[str, Any]:
    if _get_conversation is None:
        raise HTTPException(status_code=503, detail="TTS conversation store not configured")
    conv = _get_conversation(conv_id)
    if conv is None or str(conv.get("user_id") or "") != str(user_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


def _build_final_block_manifest(
    *,
    resolved: _ResolvedFinalBlock,
    speaker: str,
    speech_rate: int,
    segment_durations_ms: List[int],
    units: List[AlignmentUnit],
    precision: str,
) -> Dict[str, Any]:
    manifest = build_alignment_manifest(
        blocks=resolved.blocks,
        speaker=speaker,
        speech_rate=speech_rate,
        segment_durations_ms=segment_durations_ms,
        units=units,
        precision=precision,
    )
    manifest["scope"] = "final_block"
    manifest["target_block_idx"] = resolved.target_block_idx
    manifest["block_count"] = resolved.block_count
    manifest["target_text_sha256"] = hashlib.sha256(resolved.target_text.encode("utf-8")).hexdigest()
    return manifest


async def _persist_final_block_segments(
    *,
    user_id: str,
    cid: str,
    target_run_id: str,
    target_msg_id: Optional[str],
    segment_pcms: List[bytes],
    segment_durations_ms: List[int],
    sample_rate: int,
    k_conv: Optional[bytes],
    manifest: Dict[str, Any],
    speaker: str,
    speech_rate: int,
    resolved: _ResolvedFinalBlock,
) -> Optional[Dict[str, Any]]:
    urls: List[str] = []
    audio_meta: Optional[Dict[str, Any]] = None
    for idx, pcm in enumerate(segment_pcms):
        is_last = idx == len(segment_pcms) - 1
        meta = await audio_persist.persist_burst_audio(
            user_id,
            cid,
            target_run_id,
            pcm,
            sample_rate,
            urls,
            k_conv,
            alignment_manifest=manifest if is_last else None,
            durations_ms=segment_durations_ms[: idx + 1],
            speaker=speaker,
            speech_rate=speech_rate,
            msg_id=target_msg_id if is_last else None,
            scope="final_block" if is_last else None,
            target_block_idx=resolved.target_block_idx if is_last else None,
            block_count=resolved.block_count if is_last else None,
            target_text_tag=resolved.target_text_tag if is_last else None,
            attach_to_message=is_last,
        )
        if not meta:
            return None
        urls = list(meta.get("segments") or [])
        audio_meta = meta
    return audio_meta


async def _synthesize_session_pcm(
    settings: VolcTTSSettings,
    uid: str,
    seg_idx: int,
    segments: List[SpeakableSegment],
    *,
    on_audio: Optional[Callable[[bytes], None]] = None,
    on_sync: Optional[Callable[[int, List[AlignmentUnit]], None]] = None,
) -> Tuple[bytes, List[AlignmentUnit], str]:
    """Run one Volcengine TTS 2.0 session for a batch of SpeakableSegments.

    When `on_audio` / `on_sync` callbacks are provided, forwards PCM audio chunks and
    real subtitle timing units immediately upon upstream arrival (streaming-first).
    Never fabricates proportional timing while streaming.
    """
    use_subtitle = "2.0" in (settings.resource_id or "").lower()
    session_settings = replace(settings, audio_format="pcm", enable_subtitle=use_subtitle)
    session = VolcTTSSession(session_settings, uid=uid, connect_timeout=_CONNECT_TIMEOUT)
    tracker = SessionAlignmentTracker(seg_idx=seg_idx, sample_rate=int(session_settings.sample_rate))
    pcm_chunks: List[bytes] = []
    seen_subtitle = False
    seen_sentence_event = False
    try:
        await asyncio.wait_for(session.connect(), timeout=_CONNECT_TIMEOUT)

        async def _sender() -> None:
            for seg in segments:
                tracker.record_fed(seg)
                await session.send_text(seg.spoken_text)
            await session.finish()

        async def _receiver() -> None:
            nonlocal seen_subtitle, seen_sentence_event
            events_iter = session.events()
            while True:
                try:
                    ev = await asyncio.wait_for(events_iter.__anext__(), timeout=_RECV_TIMEOUT)
                except StopAsyncIteration:
                    break
                if ev.kind == "audio" and ev.audio:
                    pcm_chunks.append(ev.audio)
                    tracker.on_audio_bytes(len(ev.audio))
                    if on_audio is not None:
                        on_audio(ev.audio)
                elif ev.kind == "sentence_start":
                    seen_sentence_event = True
                    tracker.on_sentence_start()
                elif ev.kind == "sentence_end":
                    seen_sentence_event = True
                    tracker.on_sentence_end(ev.text)
                elif ev.kind == "subtitle":
                    seen_subtitle = True
                    live_units = tracker.on_subtitle(ev.text, ev.payload)
                    if live_units and on_sync is not None:
                        on_sync(seg_idx, live_units)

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
    # If upstream did not emit subtitle(364) but did emit sentence boundaries (sentence_pcm),
    # emit those measured PCM sentence boundaries now (still well ahead of playback completion).
    # Never emit proportional `burst_approx` as fake streaming sync.
    if on_sync is not None and not seen_subtitle and seen_sentence_event and pcm and precision == "sentence_pcm" and units:
        on_sync(seg_idx, units)
    return pcm, units, precision


# ── Streaming Single-Flight Job for Historical Message Synthesis ─────────────

class _StreamingMessageJob:
    """Single-flight streaming synthesis job for one historical reply's final text block.

    - Streams PCM + real alignment sync frames to all attached subscribers immediately.
    - Replays buffered frames from index 0 to any concurrent subscriber joining mid-flight.
    - Cancels upstream Volcengine synthesis if all subscribers disconnect BEFORE synthesis
      finishes (preventing wasted TTS cost and partial/corrupt cache writes).
    - Once synthesis completes, runs MP3 + alignment persistence in a detached background
      task so caching finishes reliably even if subscribers disconnect after `stream_end`.
    """

    def __init__(
        self,
        *,
        sf_key: Tuple[str, str, str, int, str, int],
        user_id: str,
        cid: str,
        target_run_id: str,
        target_msg_id: Optional[str],
        is_encrypted: bool,
        k_conv: Optional[bytes],
        settings: VolcTTSSettings,
        resolved: _ResolvedFinalBlock,
    ) -> None:
        self.sf_key = sf_key
        self._user_id = user_id
        self._cid = cid
        self._target_run_id = target_run_id
        self._target_msg_id = target_msg_id
        self._is_encrypted = is_encrypted
        self._k_conv = k_conv
        self._settings = settings
        self._resolved = resolved

        self.frames: List[bytes] = []
        self.done = False
        self.synth_complete = False
        self.subscribers = 0
        self._notify = asyncio.Event()
        self.task: "asyncio.Task[None]" = asyncio.create_task(self._run())

    def _push(self, frame: bytes) -> None:
        self.frames.append(frame)
        old = self._notify
        self._notify = asyncio.Event()
        old.set()

    def _mark_done(self) -> None:
        self.done = True
        old = self._notify
        self._notify = asyncio.Event()
        old.set()

    def _release_key(self) -> None:
        if _inflight_stream_jobs.get(self.sf_key) is self:
            _inflight_stream_jobs.pop(self.sf_key, None)

    async def _run(self) -> None:
        sr = int(self._settings.sample_rate)
        batches = _partition_segments_for_sessions(self._resolved.speakable)
        try:
            self._push(
                encode_json_frame(
                    {
                        "type": "ready",
                        "sample_rate": sr,
                        "format": "pcm",
                        "channels": 1,
                        "speaker": self._settings.speaker,
                        "speech_rate": int(self._settings.speech_rate),
                        "scope": "final_block",
                        "target_block_idx": self._resolved.target_block_idx,
                        "block_count": self._resolved.block_count,
                    }
                )
            )

            segment_pcms: List[bytes] = []
            segment_durations_ms: List[int] = []
            all_units: List[AlignmentUnit] = []
            precisions: List[str] = []

            sem = _user_sem(self._user_id)
            async with sem:
                for batch in batches:
                    seg_idx = len(segment_pcms)
                    seg_started = False

                    def _on_audio(chunk: bytes, _sidx: int = seg_idx) -> None:
                        nonlocal seg_started
                        if not seg_started:
                            seg_started = True
                            self._push(encode_json_frame({"type": "seg_start", "seg": _sidx}))
                        self._push(encode_pcm_frame(chunk))

                    def _on_sync(_sidx: int, live_units: List[AlignmentUnit]) -> None:
                        self._push(
                            encode_json_frame(
                                {
                                    "type": "sync",
                                    "seg": _sidx,
                                    "units": [u.to_dict() for u in live_units],
                                }
                            )
                        )

                    try:
                        pcm, units, prec = await _synthesize_session_pcm(
                            self._settings,
                            uid=self._user_id,
                            seg_idx=seg_idx,
                            segments=batch,
                            on_audio=_on_audio,
                            on_sync=_on_sync,
                        )
                    except VolcTTSError as exc:
                        self._push(encode_json_frame({"type": "error", "message": f"语音合成服务异常：{exc.message or exc}"}))
                        return
                    except asyncio.TimeoutError:
                        self._push(encode_json_frame({"type": "error", "message": "语音合成超时，请稍后重试"}))
                        return

                    if not pcm:
                        continue

                    unit_offset = len(all_units)
                    for i, u in enumerate(units):
                        all_units.append(
                            AlignmentUnit(
                                unit_idx=unit_offset + i,
                                seg_idx=seg_idx,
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
                self._push(encode_json_frame({"type": "error", "message": "语音合成未返回有效音频"}))
                return

            # All audio has been streamed to subscribers; mark synthesis complete so
            # persistence always finishes even if clients disconnect after stream_end.
            self.synth_complete = True
            self._push(encode_json_frame({"type": "stream_end"}))

            manifest = _build_final_block_manifest(
                resolved=self._resolved,
                speaker=self._settings.speaker,
                speech_rate=int(self._settings.speech_rate),
                segment_durations_ms=segment_durations_ms,
                units=all_units,
                precision=merge_precisions(precisions),
            )

            k_conv = self._k_conv
            persist_task: "asyncio.Task[Optional[Dict[str, Any]]]" = asyncio.create_task(
                _persist_final_block_segments(
                    user_id=self._user_id,
                    cid=self._cid,
                    target_run_id=self._target_run_id,
                    target_msg_id=self._target_msg_id,
                    segment_pcms=segment_pcms,
                    segment_durations_ms=segment_durations_ms,
                    sample_rate=sr,
                    k_conv=k_conv,
                    manifest=manifest,
                    speaker=self._settings.speaker,
                    speech_rate=int(self._settings.speech_rate),
                    resolved=self._resolved,
                )
            )
            _track_background_task(persist_task)
            audio_meta = await asyncio.shield(persist_task)
            if audio_meta:
                saved_msg: Dict[str, Any] = {"type": "audio_saved", "audio": audio_meta}
                if self._is_encrypted and k_conv is not None:
                    raw_align = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    enc_align = aes_gcm_encrypt(raw_align, k_conv)
                    saved_msg["alignment_ciphertext_b64"] = base64.b64encode(enc_align).decode("ascii")
                else:
                    saved_msg["alignment"] = manifest
                self._push(encode_json_frame(saved_msg))

                # Best-effort notify any connected WS subscribers for this conversation.
                if self._target_run_id:
                    try:
                        from subsystems.tts_system.audio_broker import AudioFrame, audio_hub

                        audio_hub.publish(
                            self._user_id,
                            self._cid,
                            AudioFrame(kind="audio_saved", run_id=self._target_run_id, meta=audio_meta),
                        )
                    except Exception:
                        pass

            self._push(encode_json_frame({"type": "done"}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("on-demand message stream error user=%s conv=%s: %s", self._user_id, self._cid, exc)
            self._push(encode_json_frame({"type": "error", "message": "语音合成异常，请稍后重试"}))
        finally:
            self._k_conv = None
            self._release_key()
            self._mark_done()

    async def subscribe(self) -> AsyncIterator[bytes]:
        self.subscribers += 1
        idx = 0
        try:
            while True:
                while idx < len(self.frames):
                    yield self.frames[idx]
                    idx += 1
                if self.done:
                    break
                waiter = self._notify
                if idx < len(self.frames) or self.done:
                    continue
                await waiter.wait()
        finally:
            self.subscribers -= 1
            if self.subscribers <= 0 and not self.synth_complete and not self.done:
                if not self.task.done():
                    self.task.cancel()


def _resolve_tts_settings_for_conv(user_id: str, conversation_id: Optional[str]) -> VolcTTSSettings:
    try:
        return resolve_user_tts_settings(user_id, conversation_id=conversation_id)
    except TypeError:
        return resolve_user_tts_settings(user_id)


async def _prepare_message_context(
    user_id: str,
    *,
    conversation_id: str,
    msg_id: Optional[str] = None,
    run_id: Optional[str] = None,
    k_conv_wire: Optional[str] = None,
    force: bool = False,
) -> Tuple[
    Optional[Dict[str, Any]],  # cached_audio if hit
    str,                       # cid
    bool,                      # is_encrypted
    Optional[bytes],           # k_conv
    Optional[VolcTTSSettings], # settings
    Optional[str],             # target_msg_id
    str,                       # target_run_id
    Optional[_ResolvedFinalBlock],
]:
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

    existing = _resolve_existing_audio(turn_msgs)

    # Fast cache hit for single-assistant-row encrypted conversations when k_conv_wire isn't supplied.
    if is_encrypted and not force and existing is not None and len(turn_msgs) == 1 and not (k_conv_wire and k_conv_wire.strip()):
        if _is_cache_usable_for_final_block(
            existing,
            target_block_idx=0,
            block_count=1,
            target_text_tag="",
            force=False,
        ):
            return existing, cid, is_encrypted, None, None, None, "", None

    k_conv: Optional[bytes] = None
    if is_encrypted:
        if not k_conv_wire or not k_conv_wire.strip():
            raise HTTPException(status_code=400, detail="加密对话按需合成需要提供对话密钥（k_conv_wire）")
        unwrap = _unwrap_k_conv_wire or _default_unwrap_k_conv_wire
        try:
            k_conv = unwrap(k_conv_wire)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"对话密钥解包失败：{exc}") from exc

    resolved = _resolve_final_turn_block(
        turn_msgs,
        is_encrypted=is_encrypted,
        k_conv=k_conv,
        decrypt_msg_fn=decrypt_msg_fn,
    )

    if _is_cache_usable_for_final_block(
        existing,
        target_block_idx=resolved.target_block_idx,
        block_count=resolved.block_count,
        target_text_tag=resolved.target_text_tag,
        force=force,
    ):
        return existing, cid, is_encrypted, k_conv, None, None, "", resolved

    settings = await asyncio.to_thread(
        _resolve_tts_settings_for_conv, user_id, cid,
    )
    if not settings.configured:
        raise HTTPException(status_code=503, detail="当前服务端尚未配置语音合成凭据")

    target_msg = turn_msgs[-1]
    target_msg_id = str(target_msg.get("_msg_id") or mid or "").strip() or None
    target_run_id = str(target_msg.get("run_id") or rid or "").strip()
    return None, cid, is_encrypted, k_conv, settings, target_msg_id, target_run_id, resolved


async def prepare_message_audio_stream(
    user_id: str,
    *,
    conversation_id: str,
    msg_id: Optional[str] = None,
    run_id: Optional[str] = None,
    k_conv_wire: Optional[str] = None,
    force: bool = False,
) -> AsyncIterator[bytes]:
    """Validate, check cache, and return a binary-framed streaming iterator for a historical reply's final text block.

    Raises HTTPException synchronously (400/404/413/422/503) BEFORE HTTP 200 streaming starts.
    On cache hit: yields `cached` + `done` immediately (zero Volcengine calls).
    On cache miss: joins or launches single-flight `_StreamingMessageJob` to stream PCM immediately
    and persist MP3 + alignment in background.
    """
    cached_audio, cid, is_encrypted, k_conv, settings, target_msg_id, target_run_id, resolved = (
        await _prepare_message_context(
            user_id,
            conversation_id=conversation_id,
            msg_id=msg_id,
            run_id=run_id,
            k_conv_wire=k_conv_wire,
            force=force,
        )
    )
    if cached_audio is not None:
        async def _cached_iter() -> AsyncIterator[bytes]:
            yield encode_json_frame(
                {
                    "type": "cached",
                    "audio": cached_audio,
                    **(
                        {
                            "target_block_idx": resolved.target_block_idx,
                            "block_count": resolved.block_count,
                        }
                        if resolved is not None
                        else {}
                    ),
                }
            )
            yield encode_json_frame({"type": "done"})

        return _cached_iter()

    assert settings is not None and resolved is not None
    dedup_target = target_msg_id or target_run_id
    sf_key = (
        user_id,
        cid,
        dedup_target,
        resolved.target_block_idx,
        settings.speaker,
        int(settings.speech_rate),
    )

    existing_job = _inflight_stream_jobs.get(sf_key)
    if existing_job is not None and not existing_job.done and not force:
        return existing_job.subscribe()

    job = _StreamingMessageJob(
        sf_key=sf_key,
        user_id=user_id,
        cid=cid,
        target_run_id=target_run_id,
        target_msg_id=target_msg_id,
        is_encrypted=is_encrypted,
        k_conv=k_conv,
        settings=settings,
        resolved=resolved,
    )
    _inflight_stream_jobs[sf_key] = job
    return job.subscribe()


async def prepare_selection_audio_stream(
    user_id: str,
    *,
    text: str,
    conversation_id: Optional[str] = None,
) -> AsyncIterator[bytes]:
    """Validate and return an ephemeral binary-framed PCM + sync stream for ONLY the selected text.

    Zero COS uploads, zero DB writes, zero plaintext logging.
    """
    sel_cid = conversation_id.strip() if conversation_id and conversation_id.strip() else None
    if sel_cid:
        await asyncio.to_thread(_verify_conversation_owner, user_id, sel_cid)

    raw_text = str(text or "")
    if not raw_text.strip():
        raise HTTPException(status_code=400, detail="选中内容为空")
    if len(raw_text) > MAX_SELECTION_STREAM_TTS_CHARS:
        raise HTTPException(
            status_code=413,
            detail=f"选中朗读范围过长（最多支持 {MAX_SELECTION_STREAM_TTS_CHARS} 字），请缩小范围后朗读",
        )

    speakable = extract_speakable_segments(raw_text, block_idx=0)
    if not speakable:
        raise HTTPException(status_code=422, detail="选中内容不包含可朗读文本")

    settings = await asyncio.to_thread(
        _resolve_tts_settings_for_conv, user_id, sel_cid,
    )
    if not settings.configured:
        raise HTTPException(status_code=503, detail="当前服务端尚未配置语音合成凭据")

    sr = int(settings.sample_rate)
    batches = _partition_segments_for_sessions(speakable)

    async def _stream() -> AsyncIterator[bytes]:
        queue: "asyncio.Queue[Optional[bytes]]" = asyncio.Queue()
        got_any_audio = False

        async def _produce() -> None:
            nonlocal got_any_audio
            try:
                await queue.put(
                    encode_json_frame(
                        {
                            "type": "ready",
                            "sample_rate": sr,
                            "format": "pcm",
                            "channels": 1,
                            "speaker": settings.speaker,
                            "speech_rate": int(settings.speech_rate),
                        }
                    )
                )
                sem = _user_sem(user_id)
                async with sem:
                    seg_counter = 0
                    for batch in batches:
                        seg_idx = seg_counter
                        seg_started = False

                        def _on_audio(chunk: bytes, _sidx: int = seg_idx) -> None:
                            nonlocal seg_started, got_any_audio
                            got_any_audio = True
                            if not seg_started:
                                seg_started = True
                                queue.put_nowait(encode_json_frame({"type": "seg_start", "seg": _sidx}))
                            queue.put_nowait(encode_pcm_frame(chunk))

                        def _on_sync(_sidx: int, live_units: List[AlignmentUnit]) -> None:
                            queue.put_nowait(
                                encode_json_frame(
                                    {
                                        "type": "sync",
                                        "seg": _sidx,
                                        "units": [u.to_dict() for u in live_units],
                                    }
                                )
                            )

                        try:
                            pcm, _units, _prec = await _synthesize_session_pcm(
                                settings,
                                uid=user_id,
                                seg_idx=seg_idx,
                                segments=batch,
                                on_audio=_on_audio,
                                on_sync=_on_sync,
                            )
                        except VolcTTSError as exc:
                            queue.put_nowait(
                                encode_json_frame({"type": "error", "message": f"选区朗读合成失败：{exc.message or exc}"})
                            )
                            return
                        except asyncio.TimeoutError:
                            queue.put_nowait(
                                encode_json_frame({"type": "error", "message": "选区朗读合成超时，请稍后重试"})
                            )
                            return
                        if pcm:
                            seg_counter += 1

                if not got_any_audio:
                    queue.put_nowait(encode_json_frame({"type": "error", "message": "语音合成未返回有效音频"}))
                    return
                queue.put_nowait(encode_json_frame({"type": "stream_end"}))
                queue.put_nowait(encode_json_frame({"type": "done"}))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("on-demand selection stream error user=%s: %s", user_id, exc)
                queue.put_nowait(encode_json_frame({"type": "error", "message": "选区语音合成异常，请稍后重试"}))
            finally:
                queue.put_nowait(None)

        producer = asyncio.create_task(_produce())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            if not producer.done():
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)

    return _stream()


# ── Backwards-compatible non-streaming JSON endpoints ────────────────────────

async def synthesize_message_audio(
    user_id: str,
    *,
    conversation_id: str,
    msg_id: Optional[str] = None,
    run_id: Optional[str] = None,
    k_conv_wire: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Check cache for a historical AI reply's final block; on miss, synthesize, persist, and return audio meta."""
    cached_audio, cid, is_encrypted, k_conv, settings, target_msg_id, target_run_id, resolved = (
        await _prepare_message_context(
            user_id,
            conversation_id=conversation_id,
            msg_id=msg_id,
            run_id=run_id,
            k_conv_wire=k_conv_wire,
            force=force,
        )
    )
    if cached_audio is not None:
        return {"cached": True, "audio": cached_audio}

    assert settings is not None and resolved is not None
    get_turn_msgs_fn = _get_assistant_turn_messages
    decrypt_msg_fn = _decrypt_message
    assert get_turn_msgs_fn is not None and decrypt_msg_fn is not None

    mid = (msg_id or "").strip() or None
    rid = (run_id or "").strip() or None
    dedup_target = target_msg_id or target_run_id
    sf_key = (
        user_id,
        cid,
        dedup_target,
        resolved.target_block_idx,
        settings.speaker,
        int(settings.speech_rate),
    )

    existing_task = _inflight_messages.get(sf_key)
    if existing_task is not None and not existing_task.done() and not force:
        return await asyncio.shield(existing_task)

    async def _run_once() -> Dict[str, Any]:
        # Re-check cache once inside single-flight in case another caller just persisted it.
        active_resolved = resolved
        if not force:
            fresh_msgs: List[Dict[str, Any]] = await asyncio.to_thread(get_turn_msgs_fn, cid, msg_id=mid, run_id=rid)
            if fresh_msgs:
                active_resolved = _resolve_final_turn_block(
                    fresh_msgs,
                    is_encrypted=is_encrypted,
                    k_conv=k_conv,
                    decrypt_msg_fn=decrypt_msg_fn,
                )
                cached = _resolve_existing_audio(fresh_msgs)
                if _is_cache_usable_for_final_block(
                    cached,
                    target_block_idx=active_resolved.target_block_idx,
                    block_count=active_resolved.block_count,
                    target_text_tag=active_resolved.target_text_tag,
                    force=False,
                ):
                    return {"cached": True, "audio": cached}

        batches = _partition_segments_for_sessions(active_resolved.speakable)
        sr = int(settings.sample_rate)

        sem = _user_sem(user_id)
        async with sem:
            segment_pcms: List[bytes] = []
            segment_durations_ms: List[int] = []
            all_units: List[AlignmentUnit] = []
            precisions: List[str] = []

            for batch in batches:
                seg_idx = len(segment_pcms)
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
                            seg_idx=seg_idx,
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

        manifest = _build_final_block_manifest(
            resolved=active_resolved,
            speaker=settings.speaker,
            speech_rate=int(settings.speech_rate),
            segment_durations_ms=segment_durations_ms,
            units=all_units,
            precision=merge_precisions(precisions),
        )

        audio_meta = await _persist_final_block_segments(
            user_id=user_id,
            cid=cid,
            target_run_id=target_run_id,
            target_msg_id=target_msg_id,
            segment_pcms=segment_pcms,
            segment_durations_ms=segment_durations_ms,
            sample_rate=sr,
            k_conv=k_conv,
            manifest=manifest,
            speaker=settings.speaker,
            speech_rate=int(settings.speech_rate),
            resolved=active_resolved,
        )
        if audio_meta is None:
            raise HTTPException(status_code=502, detail="语音缓存上传或加密失败，请重试")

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
    sel_cid = conversation_id.strip() if conversation_id and conversation_id.strip() else None
    if sel_cid:
        await asyncio.to_thread(_verify_conversation_owner, user_id, sel_cid)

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

    settings = await asyncio.to_thread(
        _resolve_tts_settings_for_conv, user_id, sel_cid,
    )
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
