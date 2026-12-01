"""Model-visible message content — the storage identity invariant.

Invariant: within a conversation, one ``msg_id`` names one model-visible content
forever. The single message write boundary (``store._persist_one_message``) compares
an overwrite with the stored row through :func:`compare_stored`; any model-visible
difference makes it issue a new ``msg_id`` instead of rewriting the row in place.
A pure re-encoding (the same plaintext encrypted again, a ratchet carry-forward, a
round-trip resave) keeps the id and the stored ciphertext bytes.

Because of that invariant the ordered canonical ``msg_id`` sequence identifies the
model-visible history, so a context summary's covered prefix is authenticated by
ids alone (``flops_agent.engine.stable_compaction`` v3) without decrypting or
hashing message bodies.

Model-visible, i.e. everything the context projection can put on the wire from a
stored row:

* ``role``, ``content``, ``tool_calls``, ``tool_call_id``, ``reasoning_content``;
* ``isMeta`` (selects the user soft-trim regime);
* user ``metadata``: the line rendered by :func:`format_message_metadata` (the
  storage marker ``_inbound_content_json`` excluded — it only records the content
  type that ``content`` already compares) and ``flops_attachments`` (attachment
  URL context added at projection time);
* assistant ``metadata.responses_history`` / ``metadata.reasoning_kind`` (native
  response replay for the conversation's model).

Not model-visible: ``run_id``, ``arrival``, ``created_at``, ``reasoning_seconds``,
``kind``/``task_event`` (their text is in ``content``), ``flops_refs`` (reference
bodies are never inlined; readers resolve them through the reference protocol),
audio and other assistant/tool metadata.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, cast

from flops_agent.crypto.aes import aes_gcm_decrypt

from .message_metadata import format_message_metadata
from infra.time_policy import naive_clock_matches_utc, parse_instant, utc_iso

#: (plaintext key, ciphertext key) of model-visible encrypted fields.
VISIBLE_ENCRYPTED_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("content", "content_ciphertext"),
    ("tool_calls", "tool_calls_ciphertext"),
    ("reasoning_content", "reasoning_content_ciphertext"),
)
_STORAGE_METADATA_MARKERS = frozenset({"_inbound_content_json"})


class _Unknowable(Exception):
    """A ciphertext differs and cannot be decrypted here (no key / bad blob)."""


def _canonical(value: Any) -> Any:
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return value


def _decrypt(blob: Any, key: Optional[bytes]) -> Any:
    if key is None or not isinstance(blob, str):
        raise _Unknowable()
    try:
        return json.loads(aes_gcm_decrypt(base64.b64decode(blob), key).decode("utf-8"))
    except Exception as exc:  # wrong key, corrupt blob: never guess equality
        raise _Unknowable() from exc


def _field_value(message: Dict[str, Any], plain: str, ct: str, key: Optional[bytes]) -> Any:
    blob = message.get(ct)
    if blob:
        # Storage rule: a present ciphertext is canonical over any plaintext beside it.
        return _canonical(_decrypt(blob, key))
    return _canonical(message.get(plain))


def _metadata(message: Dict[str, Any]) -> Dict[str, Any]:
    raw = message.get("metadata")
    return cast(Dict[str, Any], raw) if isinstance(raw, dict) else {}


def metadata_view(message: Dict[str, Any]) -> Tuple[Any, ...]:
    """The model-visible part of a message's metadata (role-dependent)."""
    meta = _metadata(message)
    role = message.get("role")
    if role == "user":
        rendered = {k: v for k, v in meta.items() if k not in _STORAGE_METADATA_MARKERS}
        if "timestamp" in rendered:
            value = rendered["timestamp"]
            try:
                zone = "UTC" if naive_clock_matches_utc(value, message.get("created_at")) else "Asia/Shanghai"
                rendered["timestamp"] = utc_iso(parse_instant(value, naive_time_zone=zone))
            except (ValueError, TypeError, OverflowError, OSError):
                pass  # Invalid values remain distinguishable; never guess equality.
        return ("user", format_message_metadata(rendered).strip(), _canonical(meta.get("flops_attachments")))
    if role == "assistant":
        return ("assistant", _canonical(meta.get("responses_history")), _canonical(meta.get("reasoning_kind")))
    return ()


def _plain_view(message: Dict[str, Any]) -> Tuple[Any, ...]:
    return (message.get("role"), _canonical(message.get("tool_call_id")),
            bool(message.get("isMeta")), metadata_view(message))


@dataclass
class StoredComparison:
    """Outcome of comparing an overwrite with the stored row of the same id."""

    same: bool
    #: Name of the first differing model-visible part (never its value).
    differs: Optional[str] = None
    #: Ciphertext keys whose plaintext is equal but whose stored bytes would change
    #: (re-encryption, or plaintext written over ciphertext): keep the stored bytes.
    reencoded: List[str] = field(default_factory=lambda: [])
    #: Ciphertext keys newly encrypting a non-empty value the row held in plaintext.
    #: Equality was proven with the key; a keyless check cannot repeat it.
    newly_encrypted: List[str] = field(default_factory=lambda: [])
    #: Ciphertext keys encrypting an empty value where the row stores nothing: drop
    #: them so the stored bytes stay as they are.
    empty_encrypted: List[str] = field(default_factory=lambda: [])


def compare_stored(incoming: Dict[str, Any], existing: Dict[str, Any], key: Optional[bytes]) -> StoredComparison:
    """Compare two storage-form records (after encryption/ratchet) by model-visible content.

    Equal ciphertext bytes are equal without decryption. Different bytes are
    decrypted with ``key``; when that is impossible the records are reported as
    different (the caller then issues a new identity, which is always safe).
    """
    from .agent_run_crypto import METADATA_CIPHERTEXT, open_metadata

    new_meta, old_meta = _metadata(incoming), _metadata(existing)
    new_blob, old_blob = new_meta.get(METADATA_CIPHERTEXT), old_meta.get(METADATA_CIPHERTEXT)
    new_message, old_message = incoming, existing
    if new_blob != old_blob:
        if key is None:
            return StoredComparison(False, differs="metadata")
        try:
            new_message = {**incoming, "metadata": open_metadata(new_meta, key)}
            old_message = {**existing, "metadata": open_metadata(old_meta, key)}
        except Exception:
            return StoredComparison(False, differs="metadata")
    new_view, old_view = _plain_view(new_message), _plain_view(old_message)
    if new_view != old_view:
        names = ("role", "tool_call_id", "isMeta", "metadata")
        return StoredComparison(False, differs=next(n for n, a, b in zip(names, new_view, old_view) if a != b))
    reencoded: List[str] = []
    newly_encrypted: List[str] = []
    empty_encrypted: List[str] = []
    for plain, ct in VISIBLE_ENCRYPTED_FIELDS:
        new_ct, old_ct = incoming.get(ct), existing.get(ct)
        if new_ct and old_ct and new_ct == old_ct:
            continue
        try:
            old_value = _field_value(existing, plain, ct, key)
            if _field_value(incoming, plain, ct, key) != old_value:
                return StoredComparison(False, differs=plain)
        except _Unknowable:
            return StoredComparison(False, differs=ct)
        if old_ct:
            reencoded.append(ct)
        elif new_ct and old_value is None:
            empty_encrypted.append(ct)
        elif new_ct:
            newly_encrypted.append(ct)
    return StoredComparison(True, reencoded=reencoded, newly_encrypted=newly_encrypted,
                            empty_encrypted=empty_encrypted)


__all__ = ["VISIBLE_ENCRYPTED_FIELDS", "StoredComparison", "compare_stored", "metadata_view"]
