"""Product-layer wire protocol, strict payload validation, and serialization
for realtime voice/multimodal calls over the Flops backend WebSocket relay.

Media topology default: backend WebSocket relay (``WS /api/ws/realtime/{conversation_id}``).
Raw audio frames are relayed in memory only and are NOT persisted by default.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Mapping, Optional, Tuple, cast

from flops_agent.crypto.aes import aes_gcm_encrypt
from flops_agent.realtime import (
    AssistantAudioDelta,
    AssistantAudioDone,
    AssistantTextDelta,
    AssistantTextDone,
    AssistantTranscriptDelta,
    AssistantTranscriptDone,
    ConversationItemTruncated,
    HistoryReplayReport,
    HistorySeedApplied,
    InputAudioCommitted,
    InterruptionPolicy,
    OutputModality,
    RealtimeCallSummary,
    RealtimeCapabilities,
    RealtimeErrorEvent,
    RealtimeOutputEvent,
    RealtimeSessionEnded,
    RealtimeToolCallRequested,
    RealtimeToolResultRecorded,
    ResponseDone,
    ResponseInterrupted,
    ResponseStarted,
    SessionWriteBackEvent,
    UserSpeechStarted,
    UserSpeechStopped,
    UserTranscriptDelta,
    UserTranscriptDone,
    UserTranscriptFailed,
)

PROTOCOL_VERSION = "realtime-relay-v1"
MEDIA_TOPOLOGY = "backend_ws_relay"

# Strict WebSocket frame & payload safety bounds
MAX_CONTROL_FRAME_BYTES = 64 * 1024
MAX_AUDIO_CHUNK_BYTES = 256 * 1024
MAX_AUDIO_B64_CHARS = ((MAX_AUDIO_CHUNK_BYTES + 2) // 3) * 4 + 64
MAX_JSON_AUDIO_FRAME_BYTES = MAX_AUDIO_B64_CHARS + 4096
MAX_IMAGE_FRAME_BYTES = 512 * 1024
MAX_IMAGE_B64_CHARS = ((MAX_IMAGE_FRAME_BYTES + 2) // 3) * 4 + 64
MAX_JSON_IMAGE_FRAME_BYTES = MAX_IMAGE_B64_CHARS + 4096
MAX_TEXT_MESSAGE_CHARS = 32_000
MAX_INSTRUCTIONS_CHARS = 16_000
START_HANDSHAKE_TIMEOUT_S = 15.0
WS_HEARTBEAT_INTERVAL_S = 25.0

RealtimeProviderName = Literal["openai", "qwen_omni"]
SUPPORTED_PROVIDERS: Tuple[RealtimeProviderName, ...] = ("openai", "qwen_omni")


class ProtocolValidationError(ValueError):
    """Raised when a client control/media frame violates schema or safety bounds."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _opt_str(raw: Mapping[str, Any], key: str, *, max_len: int = 512) -> Optional[str]:
    val = raw.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ProtocolValidationError("invalid_field", f"{key} must be a string")
    if len(val) > max_len:
        raise ProtocolValidationError("payload_too_large", f"{key} exceeds {max_len} chars")
    s = val.strip()
    return s or None


def _opt_bool(raw: Mapping[str, Any], key: str, default: bool) -> bool:
    val = raw.get(key)
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ProtocolValidationError("invalid_field", f"{key} must be a boolean")
    return val


def _opt_int(
    raw: Mapping[str, Any],
    key: str,
    *,
    default: Optional[int],
    minimum: int,
    maximum: int,
) -> Optional[int]:
    val = raw.get(key)
    if val is None:
        return default
    if not _is_strict_int(val):
        raise ProtocolValidationError("invalid_field", f"{key} must be an integer")
    n = int(val)
    if n < minimum or n > maximum:
        raise ProtocolValidationError(
            "invalid_field",
            f"{key} must be between {minimum} and {maximum}",
        )
    return n


@dataclass(frozen=True)
class StartCallRequest:
    """Validated ``call.start`` handshake payload sent as the first WS frame."""

    provider: RealtimeProviderName
    model: Optional[str] = None
    voice: Optional[str] = None
    instructions: Optional[str] = None
    output_modalities: Tuple[OutputModality, ...] = ("audio", "text")
    k_conv_wire: Optional[str] = None
    k_agent_wire: Optional[str] = None
    recent_message_limit: int = 24
    max_history_chars: int = 24_000
    include_tool_history: bool = True
    enable_tools: bool = True
    tool_allowlist: Optional[Tuple[str, ...]] = None
    binary_audio_out: bool = False
    encrypt_events: bool = False
    interruption_policy: InterruptionPolicy = InterruptionPolicy()
    openai_api_mode: Literal["ga", "beta"] = "ga"


def decode_json_control_frame(raw_text: str, *, max_bytes: Optional[int] = None) -> Dict[str, Any]:
    """Decode and strictly bound a client JSON WebSocket text frame.

    Enforces an outer DoS cap before JSON parsing, then applies per-frame-type
    size limits (64 KiB for control frames, ~353 KiB for JSON ``audio.append``,
    ~704 KiB for JSON ``image.append``) so legitimate base64 media frames are
    never mistakenly rejected by the 64 KiB control-frame cap.
    """
    encoded = raw_text.encode("utf-8", errors="replace")
    outer_limit = max_bytes if max_bytes is not None else MAX_JSON_IMAGE_FRAME_BYTES
    if len(encoded) > outer_limit:
        raise ProtocolValidationError(
            "frame_too_large",
            f"Frame exceeds limit ({len(encoded)} > {outer_limit} bytes)",
        )
    try:
        parsed = json.loads(raw_text)
    except (ValueError, RecursionError) as exc:
        raise ProtocolValidationError("invalid_json", f"Invalid JSON control frame: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ProtocolValidationError("invalid_frame", "Control frame must be a JSON object")
    out = cast(Dict[str, Any], parsed)
    frame_type = out.get("type")
    if not isinstance(frame_type, str) or not frame_type.strip():
        raise ProtocolValidationError("missing_type", "Control frame requires non-empty string 'type'")

    if max_bytes is None:
        if frame_type == "audio.append":
            type_limit = MAX_JSON_AUDIO_FRAME_BYTES
        elif frame_type == "image.append":
            type_limit = MAX_JSON_IMAGE_FRAME_BYTES
        else:
            type_limit = MAX_CONTROL_FRAME_BYTES
        if len(encoded) > type_limit:
            raise ProtocolValidationError(
                "frame_too_large",
                f"Control frame {frame_type!r} exceeds limit ({len(encoded)} > {type_limit} bytes)",
            )
    return out


def parse_start_call_request(frame: Mapping[str, Any]) -> StartCallRequest:
    """Validate and parse the initial ``call.start`` frame."""
    if frame.get("type") != "call.start":
        raise ProtocolValidationError("expected_call_start", "First frame must have type='call.start'")

    raw_provider = str(frame.get("provider") or "openai").strip().lower()
    if raw_provider == "openai":
        provider: RealtimeProviderName = "openai"
    elif raw_provider == "qwen_omni":
        provider = "qwen_omni"
    else:
        raise ProtocolValidationError(
            "unsupported_provider",
            f"Unsupported realtime provider {raw_provider!r}; expected 'openai' or 'qwen_omni'",
        )

    model = _opt_str(frame, "model", max_len=160)
    voice = _opt_str(frame, "voice", max_len=64)
    instructions = _opt_str(frame, "instructions", max_len=MAX_INSTRUCTIONS_CHARS)
    k_conv_wire = _opt_str(frame, "k_conv_wire", max_len=4096)
    k_agent_wire = _opt_str(frame, "k_agent_wire", max_len=4096)

    raw_mods = frame.get("output_modalities")
    if raw_mods is None:
        output_modalities: Tuple[OutputModality, ...] = ("audio", "text")
    else:
        if not isinstance(raw_mods, list) or not raw_mods:
            raise ProtocolValidationError("invalid_field", "output_modalities must be a non-empty list")
        mods_list: List[OutputModality] = []
        for m in cast(List[Any], raw_mods):
            if m == "audio":
                m_lit: OutputModality = "audio"
            elif m == "text":
                m_lit = "text"
            else:
                raise ProtocolValidationError("invalid_field", f"Invalid output modality: {m!r}")
            if m_lit not in mods_list:
                mods_list.append(m_lit)
        output_modalities = tuple(mods_list)

    recent_limit = _opt_int(frame, "recent_message_limit", default=24, minimum=1, maximum=100)
    assert recent_limit is not None
    max_hist = _opt_int(frame, "max_history_chars", default=24_000, minimum=1_000, maximum=120_000)
    assert max_hist is not None

    include_tool_history = _opt_bool(frame, "include_tool_history", True)
    enable_tools = _opt_bool(frame, "enable_tools", True)
    binary_audio_out = _opt_bool(frame, "binary_audio_out", False)
    encrypt_events = _opt_bool(frame, "encrypt_events", False)

    raw_allowlist = frame.get("tool_allowlist")
    tool_allowlist: Optional[Tuple[str, ...]] = None
    if raw_allowlist is not None:
        if not isinstance(raw_allowlist, list):
            raise ProtocolValidationError("invalid_field", "tool_allowlist must be a list of tool names")
        cleaned: List[str] = []
        for item in cast(List[Any], raw_allowlist):
            if not isinstance(item, str) or not item.strip() or len(item.strip()) > 128:
                raise ProtocolValidationError("invalid_field", "tool_allowlist items must be non-empty strings")
            cleaned.append(item.strip())
        if len(cleaned) > 128:
            raise ProtocolValidationError("payload_too_large", "tool_allowlist exceeds 128 entries")
        tool_allowlist = tuple(cleaned)

    raw_api_mode = str(frame.get("openai_api_mode") or "ga").strip().lower()
    if raw_api_mode == "ga":
        openai_api_mode: Literal["ga", "beta"] = "ga"
    elif raw_api_mode == "beta":
        openai_api_mode = "beta"
    else:
        raise ProtocolValidationError("invalid_field", "openai_api_mode must be 'ga' or 'beta'")

    raw_policy = frame.get("interruption_policy")
    if raw_policy is not None:
        if not isinstance(raw_policy, dict):
            raise ProtocolValidationError("invalid_field", "interruption_policy must be an object")
        p_dict = cast(Dict[str, Any], raw_policy)
        policy = InterruptionPolicy(
            cancel_active_response_on_user_speech=_opt_bool(
                p_dict,
                "cancel_active_response_on_user_speech",
                _opt_bool(p_dict, "cancel_active_response_on_speech_start", True),
            ),
            truncate_assistant_audio_on_interrupt=_opt_bool(
                p_dict, "truncate_assistant_audio_on_interrupt", True
            ),
            clear_output_audio_buffer_on_interrupt=_opt_bool(
                p_dict, "clear_output_audio_buffer_on_interrupt", False
            ),
            auto_respond_when_all_tools_done=_opt_bool(
                p_dict, "auto_respond_when_all_tools_done", True
            ),
        )
    else:
        policy = InterruptionPolicy()

    return StartCallRequest(
        provider=provider,
        model=model,
        voice=voice,
        instructions=instructions,
        output_modalities=output_modalities,
        k_conv_wire=k_conv_wire,
        k_agent_wire=k_agent_wire,
        recent_message_limit=recent_limit,
        max_history_chars=max_hist,
        include_tool_history=include_tool_history,
        enable_tools=enable_tools,
        tool_allowlist=tool_allowlist,
        binary_audio_out=binary_audio_out,
        encrypt_events=encrypt_events,
        interruption_policy=policy,
        openai_api_mode=openai_api_mode,
    )


def decode_audio_b64(frame: Mapping[str, Any]) -> bytes:
    raw = frame.get("audio_b64")
    if not isinstance(raw, str) or not raw:
        raise ProtocolValidationError("invalid_field", "audio.append requires non-empty 'audio_b64'")
    if len(raw) > MAX_AUDIO_B64_CHARS:
        raise ProtocolValidationError("payload_too_large", "Audio chunk exceeds maximum allowed size")
    try:
        data = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise ProtocolValidationError("invalid_base64", f"Invalid base64 audio payload: {exc}") from exc
    if not data:
        raise ProtocolValidationError("invalid_field", "Decoded audio chunk is empty")
    if len(data) > MAX_AUDIO_CHUNK_BYTES:
        raise ProtocolValidationError("payload_too_large", "Audio chunk exceeds maximum allowed bytes")
    return data


def decode_image_frame(frame: Mapping[str, Any]) -> Tuple[bytes, str, bool]:
    raw = frame.get("image_b64")
    if not isinstance(raw, str) or not raw:
        raise ProtocolValidationError("invalid_field", "image.append requires non-empty 'image_b64'")
    if len(raw) > MAX_IMAGE_B64_CHARS:
        raise ProtocolValidationError("payload_too_large", "Image frame exceeds maximum allowed size")
    try:
        data = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise ProtocolValidationError("invalid_base64", f"Invalid base64 image payload: {exc}") from exc
    if not data or len(data) > MAX_IMAGE_FRAME_BYTES:
        raise ProtocolValidationError("payload_too_large", "Decoded image frame exceeds limit")
    mime = _opt_str(frame, "mime_type", max_len=64) or "image/jpeg"
    if mime not in ("image/jpeg", "image/png", "image/webp"):
        raise ProtocolValidationError("invalid_field", f"Unsupported image mime_type: {mime!r}")
    record_in_session = _opt_bool(frame, "record_in_session", False)
    return data, mime, record_in_session


# ── Outbound serialization ───────────────────────────────────────────────────


def serialize_capabilities(caps: RealtimeCapabilities) -> Dict[str, Any]:
    return {
        "protocol_mode": caps.protocol_mode,
        "supports_audio_input": caps.supports_audio_input,
        "supports_audio_output": caps.supports_audio_output,
        "supports_text_input": caps.supports_text_input,
        "supports_image_input": caps.supports_image_input,
        "supports_tool_calling": caps.supports_tool_calling,
        "supports_conversation_item_create": caps.supports_conversation_item_create,
        "supports_function_call_item_create": caps.supports_function_call_item_create,
        "supports_function_call_output_item_create": caps.supports_function_call_output_item_create,
        "supports_item_truncate": caps.supports_item_truncate,
        "supports_response_cancel": caps.supports_response_cancel,
        "supports_output_audio_clear": caps.supports_output_audio_clear,
        "supports_assistant_audio_replay": caps.supports_assistant_audio_replay,
        "preferred_history_injection": caps.preferred_history_injection,
    }


def serialize_history_report(report: Optional[HistoryReplayReport]) -> Optional[Dict[str, Any]]:
    if report is None:
        return None
    return {
        "mode": report.mode,
        "injected_item_count": report.injected_item_count,
        "degraded_item_count": report.degraded_item_count,
        "summary_injected": report.summary_injected,
        "audio_lossless": report.audio_lossless,
        "lossless": report.lossless,
        "seeded_call_ids": list(report.seeded_call_ids),
        "warnings": [
            {
                "code": w.code,
                "message": w.message,
                "source_index": w.source_index,
                "item_count": w.item_count,
            }
            for w in report.warnings
        ],
    }


def serialize_call_summary(summary: RealtimeCallSummary) -> Dict[str, Any]:
    return {
        "call_id": summary.call_id,
        "conversation_id": summary.session_id,
        "provider": summary.provider,
        "model": summary.model,
        "close_reason": summary.close_reason,
        "write_back_count": summary.write_back_count,
        "tool_calls_completed": summary.tool_calls_completed,
        "tool_calls_aborted": summary.tool_calls_aborted,
        "tool_calls_uncertain": summary.tool_calls_uncertain,
        "interruptions": summary.interruptions,
        "history_report": serialize_history_report(summary.history_replay_report),
    }


def serialize_output_event(event: RealtimeOutputEvent) -> Optional[Dict[str, Any]]:
    """Convert a framework :class:`RealtimeOutputEvent` into a product relay JSON dict.

    Returns ``None`` for internal-only events that do not need a client frame.
    """
    if isinstance(event, HistorySeedApplied):
        return {
            "type": "history.seeded",
            "history_report": serialize_history_report(event.report),
        }
    if isinstance(event, UserSpeechStarted):
        return {
            "type": "speech.started",
            "item_id": event.item_id,
            "audio_start_ms": event.audio_start_ms,
        }
    if isinstance(event, UserSpeechStopped):
        return {
            "type": "speech.stopped",
            "item_id": event.item_id,
            "audio_end_ms": event.audio_end_ms,
        }
    if isinstance(event, InputAudioCommitted):
        return {
            "type": "audio.committed",
            "item_id": event.item_id,
            "previous_item_id": event.previous_item_id,
        }
    if isinstance(event, UserTranscriptDelta):
        return {
            "type": "transcript.user.delta",
            "item_id": event.item_id,
            "delta": event.delta,
            "content_index": event.content_index,
        }
    if isinstance(event, UserTranscriptDone):
        return {
            "type": "transcript.user.done",
            "item_id": event.item_id,
            "transcript": event.transcript,
            "content_index": event.content_index,
        }
    if isinstance(event, UserTranscriptFailed):
        return {
            "type": "transcript.user.failed",
            "item_id": event.item_id,
            "error_code": event.error_code,
            "message": event.error_message,
        }
    if isinstance(event, ResponseStarted):
        return {
            "type": "response.started",
            "response_id": event.response_id,
        }
    if isinstance(event, ResponseDone):
        return {
            "type": "response.done",
            "response_id": event.response_id,
            "status": event.status,
            "usage": dict(event.usage) if event.usage else None,
        }
    if isinstance(event, ResponseInterrupted):
        return {
            "type": "response.interrupted",
            "response_id": event.response_id,
            "item_id": event.item_id,
            "reason": event.reason,
            "truncated_at_ms": event.truncated_at_ms,
            "truncation_supported": event.truncation_supported,
        }
    if isinstance(event, AssistantAudioDelta):
        fmt = event.format
        return {
            "type": "audio.delta",
            "audio_b64": base64.b64encode(event.audio).decode("ascii"),
            "response_id": event.response_id,
            "item_id": event.item_id,
            "content_index": event.content_index,
            "format": (
                {
                    "encoding": fmt.encoding,
                    "sample_rate": fmt.sample_rate,
                    "channels": fmt.channels,
                }
                if fmt is not None
                else None
            ),
        }
    if isinstance(event, AssistantAudioDone):
        return {
            "type": "audio.done",
            "response_id": event.response_id,
            "item_id": event.item_id,
            "content_index": event.content_index,
        }
    if isinstance(event, AssistantTranscriptDelta):
        return {
            "type": "transcript.assistant.delta",
            "delta": event.delta,
            "response_id": event.response_id,
            "item_id": event.item_id,
            "content_index": event.content_index,
        }
    if isinstance(event, AssistantTranscriptDone):
        return {
            "type": "transcript.assistant.done",
            "transcript": event.transcript,
            "response_id": event.response_id,
            "item_id": event.item_id,
            "content_index": event.content_index,
        }
    if isinstance(event, AssistantTextDelta):
        return {
            "type": "text.assistant.delta",
            "delta": event.delta,
            "response_id": event.response_id,
            "item_id": event.item_id,
            "content_index": event.content_index,
        }
    if isinstance(event, AssistantTextDone):
        return {
            "type": "text.assistant.done",
            "text": event.text,
            "response_id": event.response_id,
            "item_id": event.item_id,
            "content_index": event.content_index,
        }
    if isinstance(event, ConversationItemTruncated):
        return {
            "type": "assistant.truncated",
            "item_id": event.item_id,
            "content_index": event.content_index,
            "audio_end_ms": event.audio_end_ms,
        }
    if isinstance(event, RealtimeToolCallRequested):
        return {
            "type": "tool.requested",
            "call_id": event.call_id,
            "name": event.name,
            "arguments": event.arguments,
            "response_id": event.response_id,
            "item_id": event.item_id,
        }
    if isinstance(event, RealtimeToolResultRecorded):
        return {
            "type": "tool.recorded",
            "call_id": event.call_id,
            "tool_name": event.tool_name,
            "ok": event.ok,
        }
    if isinstance(event, SessionWriteBackEvent):
        return {
            "type": "session.write_back",
            "call_id": event.call_id,
            "conversation_id": event.session_id,
            "record_kind": event.record_kind,
            "operation": event.operation,
            "idempotency_key": event.idempotency_key,
            "fidelity": event.fidelity,
            "interrupted": event.interrupted,
            "heard_audio_end_ms": event.heard_audio_end_ms,
            "message_count": len(event.messages),
        }
    if isinstance(event, RealtimeErrorEvent):
        return {
            "type": "error",
            "code": event.code or event.category,
            "category": event.category,
            "recoverable": event.recoverable,
            "action": event.action,
            "message": event.message,
        }
    if isinstance(event, RealtimeSessionEnded):
        return {
            "type": "session.ended",
            "reason": event.reason,
            "code": event.code,
            "detail": event.detail,
            "clean": event.clean,
        }
    return None


def maybe_seal_ws_payload(
    payload: Mapping[str, Any],
    *,
    k_conv: Optional[bytes],
    encrypt_events: bool,
) -> Dict[str, Any]:
    """Optionally seal outbound WS JSON frames with ``K_conv`` (AES-256-GCM),
    matching the product's ``encrypted_chunk`` envelope convention."""
    if not encrypt_events or k_conv is None:
        return dict(payload)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ct_b64 = base64.b64encode(aes_gcm_encrypt(body, k_conv)).decode("ascii")
    return {"type": "encrypted_event", "ciphertext": ct_b64}


__all__ = [
    "MAX_AUDIO_B64_CHARS",
    "MAX_AUDIO_CHUNK_BYTES",
    "MAX_CONTROL_FRAME_BYTES",
    "MAX_IMAGE_B64_CHARS",
    "MAX_IMAGE_FRAME_BYTES",
    "MAX_INSTRUCTIONS_CHARS",
    "MAX_JSON_AUDIO_FRAME_BYTES",
    "MAX_JSON_IMAGE_FRAME_BYTES",
    "MAX_TEXT_MESSAGE_CHARS",
    "MEDIA_TOPOLOGY",
    "PROTOCOL_VERSION",
    "ProtocolValidationError",
    "RealtimeProviderName",
    "START_HANDSHAKE_TIMEOUT_S",
    "SUPPORTED_PROVIDERS",
    "StartCallRequest",
    "WS_HEARTBEAT_INTERVAL_S",
    "decode_audio_b64",
    "decode_image_frame",
    "decode_json_control_frame",
    "maybe_seal_ws_payload",
    "parse_start_call_request",
    "serialize_call_summary",
    "serialize_capabilities",
    "serialize_history_report",
    "serialize_output_event",
]
