"""Optional native Responses history and safe hosted activity projection.

Opaque upstream items are encrypted again for storage. An encrypted conversation
must use its own key; it can never fall back to the server key. Plain conversations
use a separately derived service key. No credential or provider identity is saved.
"""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Sequence, cast
from urllib.parse import urlsplit
from typing_extensions import override

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from flops_agent.crypto import aes_gcm_decrypt, aes_gcm_encrypt

from agent.llm_system.model_identity import owner_of


@lru_cache(maxsize=1)
def _service_key() -> bytes:
    from infra.transport_key import transport_private_key_der
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=b"flops-responses-history-v1").derive(transport_private_key_der())


def _mapping(value: Any) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme in ("https", "http") and parsed.netloc and not parsed.username and not parsed.password else ""
    except ValueError:
        return ""


def citation_display(item: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for content in cast(list[Any], item.get("content") or []):
        for raw in cast(list[Any], _mapping(content).get("annotations") or []):
            annotation = _mapping(raw)
            url = _url(annotation.get("url"))
            if annotation.get("type") == "url_citation" and url:
                result.append({"url": url, "title": str(annotation.get("title") or url),
                               "start_index": annotation.get("start_index"), "end_index": annotation.get("end_index")})
    return result


def hosted_display(item: dict[str, Any], index: int) -> dict[str, Any]:
    action = _mapping(item.get("action"))
    result: dict[str, Any] = {"id": str(item.get("id") or item.get("call_id") or index), "output_index": index,
                              "type": str(item.get("type") or "hosted_tool"),
                              "status": str(item.get("status") or "in_progress")}
    if isinstance(item.get("call_id"), str):
        result["call_id"] = item["call_id"]
    if item.get("type") == "custom_tool_call" and isinstance(item.get("name"), str):
        result["name"] = item["name"]
    if isinstance(action.get("query"), str):
        result["query"] = action["query"]
    sources: list[dict[str, Any]] = []
    for source in cast(list[Any], action.get("sources") or []):
        row = _mapping(source)
        url = _url(row.get("url"))
        if url:
            sources.append({"url": url, "title": str(row.get("title") or url)})
    if sources:
        result["sources"] = sources
    if item.get("type") == "code_interpreter_call":
        if isinstance(item.get("code"), str):
            result["code"] = item["code"]
        logs = [str(_mapping(v).get("logs") or "") for v in cast(list[Any], item.get("outputs") or [])
                if _mapping(v).get("type") == "logs"]
        if logs:
            result["output"] = "\n".join(logs)
    if item.get("type") == "mcp_call":
        for name in ("name", "arguments", "output"):
            if isinstance(item.get(name), str):
                result[name] = item[name]
    if item.get("type") in ("x_search_call", "custom_tool_call"):
        from .x_research_display import tool_details
        result.update(tool_details(item))
    return result


def fingerprint(message: dict[str, Any]) -> str:
    material = {k: message.get(k) for k in ("content", "tool_calls")}
    return hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class NativeHistory:
    """Request-local state, explicitly redacted in request logs and repr."""
    items: list[dict[str, Any]] = field(repr=False)
    message_fingerprint: str = ""

    @override
    def __repr__(self) -> str:
        return "<native Responses history: redacted>"


def pack_history(message: dict[str, Any], items: list[dict[str, Any]], *,
                 user_id: str, model: str, encrypted: bool, k_conv: bytes | None, extra_tokens: int = 0) -> dict[str, Any]:
    if owner_of(model) != user_id:
        raise ValueError("native history owner mismatch")
    if encrypted and k_conv is None:
        raise ValueError("conversation key required for native history")
    key = k_conv if encrypted else _service_key()
    assert key is not None
    data = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode()
    ct = aes_gcm_encrypt(data, key, aad=f"responses:v1:{user_id}:{model}".encode())
    return {"v": 1, "model": model, "key_scope": "conversation" if encrypted else "service",
            "fingerprint": fingerprint(message), "wire_extra_tokens": max(0, extra_tokens),
            "ciphertext": base64.b64encode(ct).decode()}


def unpack_history(message: dict[str, Any], *, user_id: str, model: str,
                   k_conv: bytes | None) -> NativeHistory | None:
    envelope = _mapping(_mapping(message.get("metadata")).get("responses_history"))
    if not envelope or envelope.get("model") != model or owner_of(model) != user_id:
        return None
    if envelope.get("fingerprint") != fingerprint(message):
        return None  # Editing/trimming invalidates this native replacement, never resurrect old text.
    if envelope.get("key_scope") == "conversation":
        if k_conv is None:
            raise ValueError("conversation key required for native history")
        key = k_conv
    elif envelope.get("key_scope") == "service":
        key = _service_key()
    else:
        raise ValueError("unknown native history encryption")
    try:
        decoded: Any = json.loads(aes_gcm_decrypt(base64.b64decode(envelope["ciphertext"]), key,
                           aad=f"responses:v1:{user_id}:{model}".encode()))
        if not isinstance(decoded, list) or not all(isinstance(v, dict) for v in cast(list[Any], decoded)):
            raise ValueError()
        return NativeHistory(cast(list[dict[str, Any]], decoded), fingerprint(message))
    except Exception:
        raise ValueError("native response history cannot be decrypted") from None


def store_display(metadata: dict[str, Any], display: list[dict[str, Any]], *,
                  encrypted: bool, k_conv: bytes | None) -> None:
    if not display:
        return
    if encrypted:
        if k_conv is None:
            raise ValueError("conversation key required for provider display")
        metadata["responses_display_ciphertext"] = base64.b64encode(
            aes_gcm_encrypt(json.dumps(display, ensure_ascii=False).encode(), k_conv)).decode()
    else:
        metadata["responses_display"] = display


def project_research_display(metadata: dict[str, Any], *, k_conv: bytes | None,
                             message: dict[str, Any] | None = None, user_id: str = "", model: str = "") -> dict[str, Any]:
    """Authorized read: rebuild allowlisted tool fields, never return native items."""
    from .x_research_display import HOSTED_NAMES, merge_display
    result = dict(metadata)
    result.pop("responses_history", None)
    ciphertext = result.pop("responses_display_ciphertext", None)
    if ciphertext:
        if k_conv is None:
            raise ValueError("conversation key required for research display")
        try:
            value: Any = json.loads(aes_gcm_decrypt(base64.b64decode(ciphertext), k_conv))
            if not isinstance(value, list):
                raise ValueError()
            result["responses_display"] = cast(list[Any], value)
        except Exception:
            raise ValueError("research display cannot be decrypted") from None
    display = [cast(dict[str, Any], v) for v in cast(list[Any], result.get("responses_display") or []) if isinstance(v, dict)]
    native_display: list[dict[str, Any]] = []
    if message is not None and user_id and model and message.get("role") == "assistant":
        native = unpack_history(message, user_id=user_id, model=model, k_conv=k_conv)
        if native is not None:
            for index, item in enumerate(native.items):
                if item.get("type") == "x_search_call" or (item.get("type") == "custom_tool_call" and item.get("name") in HOSTED_NAMES):
                    native_display.append({"event": "hosted_tool", "provider": "xai", **hosted_display(item, index)})
    if display or native_display:
        # Establish native ID/index aliases before legacy status events, then restore
        # authoritative completed items. No writes or native reasoning enter the view.
        result["responses_display"] = merge_display(native_display + display + native_display)
    return result


def rekey_history(message: dict[str, Any], *, user_id: str, old_key: bytes, new_key: bytes) -> None:
    """Existing encrypted-conversation fork: retain state without lowering encryption."""
    metadata = dict(_mapping(message.get("metadata")))
    envelope = _mapping(metadata.get("responses_history"))
    if envelope:
        model = str(envelope.get("model") or "")
        native = unpack_history(message, user_id=user_id, model=model, k_conv=old_key)
        if native is None:
            metadata.pop("responses_history", None)  # fork trimmed this message; never replay removed calls.
        else:
            metadata["responses_history"] = pack_history(message, native.items, user_id=user_id,
                model=model, encrypted=True, k_conv=new_key, extra_tokens=int(envelope.get("wire_extra_tokens") or 0))
    display = metadata.get("responses_display_ciphertext")
    if isinstance(display, str):
        metadata["responses_display_ciphertext"] = base64.b64encode(
            aes_gcm_encrypt(aes_gcm_decrypt(base64.b64decode(display), old_key), new_key)).decode()
    if metadata:
        message["metadata"] = metadata


def add_projection_markers(projected: list[dict[str, Any]], canonical_tail: Sequence[dict[str, Any]],
                           model: str) -> list[dict[str, Any]]:
    """Nonsecret identity/estimated size shared by actual wire and display reconstruction.

    The projection's tail boundary and assistant order bind records. A fingerprint
    check prevents restoring soft-trimmed text/arguments. No decryption/key lookup.
    """
    result = [dict(m) for m in projected]
    originals = [m for m in canonical_tail if m.get("role") == "assistant"]
    assistants = [m for m in result if m.get("role") == "assistant"]
    if len(originals) != len(assistants):
        raise ValueError("native response projection identity mismatch")
    for message, original in zip(assistants, originals):
        metadata = _mapping(original.get("metadata"))
        if metadata.get("reasoning_kind") == "summary":
            # Display summaries must never become another provider's hidden reasoning.
            for key in ("reasoning_content", "thinking", "reasoning"):
                message.pop(key, None)
        envelope = _mapping(metadata.get("responses_history"))
        if not model.partition(":")[2].startswith(("codex/", "openai/", "gemini/", "anthropic/", "xingchiapi/")) or not envelope or envelope.get("model") != model or envelope.get("fingerprint") != fingerprint(message):
            continue
        extra = envelope.get("wire_extra_tokens")
        if not isinstance(extra, int) or isinstance(extra, bool) or extra < 0:
            continue
        message["_responses_history_key"] = hashlib.sha256(str(envelope.get("ciphertext") or "").encode()).hexdigest()
        message["_responses_history_extra_tokens"] = extra
    return result
