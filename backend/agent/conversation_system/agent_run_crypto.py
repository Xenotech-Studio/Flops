"""Message encryption for a keyed run in otherwise plaintext history."""
from __future__ import annotations

import base64
import hmac
import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, cast

from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from typing_extensions import override

from .message_crypto import (
    decrypt_message_for_use,
    encrypt_message_for_storage,
)
from .protected_reply import RunAuthorization

SCOPE_FIELD = "protected_agent_run"
METADATA_CIPHERTEXT = "protected_agent_run_metadata_ciphertext"
_PUBLIC_METADATA = frozenset({SCOPE_FIELD, METADATA_CIPHERTEXT, "background_event_anchor", "protected_tool_call_ids"})


@dataclass(frozen=True, slots=True)
class AgentRunCrypto:
    authorization: RunAuthorization
    run_id: str
    agent_key: bytes = field(repr=False)
    receipt_event_id: str = ""
    site_notification: dict[str, str] | None = field(default=None, repr=False)

    @property
    def key(self) -> bytes:
        return self.derive_key("message")

    @property
    def stream_key(self) -> bytes:
        return self.derive_key("stream")

    def derive_key(self, purpose: str) -> bytes:
        auth = self.authorization
        scope = json.dumps(
            [purpose, auth.account_id, auth.conversation_id, *auth.binding_revision, self.run_id],
            ensure_ascii=False, separators=(",", ":"),
        ).encode()
        return hmac.digest(self.agent_key, b"flops:protected-agent-run:v1\0" + scope, "sha256")

    @property
    def marker(self) -> dict[str, Any]:
        aid, binding_rev, key_rev = self.authorization.binding_revision
        marker = {"v": 1, "agent_id": aid, "binding_revision": binding_rev,
                  "agent_key_revision": key_rev, "run_id": self.run_id}
        if self.receipt_event_id:
            marker["receipt_event_id"] = self.receipt_event_id
        return marker

    def authorized(self, redis: Any) -> bool:
        if not self.authorization.authorized(redis):
            return False
        if not self.receipt_event_id:
            return True
        return authorized_receipt(self.authorization, self.receipt_event_id)

    def prior(self, marker: dict[str, Any], run_id: str) -> AgentRunCrypto:
        receipt = marker.get("receipt_event_id")
        return AgentRunCrypto(
            self.authorization, run_id, self.agent_key, receipt if isinstance(receipt, str) else "",
        )

    def protect_frame(self, frame: str) -> str:
        from agent.crypto_system.sse_crypto import encrypt_sse_frame

        protected = encrypt_sse_frame(frame, self.stream_key, strict=True)
        payload: dict[str, Any] = json.loads(protected.removeprefix("data: "))
        payload[SCOPE_FIELD] = self.marker
        return "data: " + json.dumps(payload, separators=(",", ":")) + "\n\n"

    def owns(self, user_id: str, conversation_id: str, message: dict[str, Any]) -> bool:
        return ((user_id, conversation_id) == (self.authorization.account_id, self.authorization.conversation_id)
                and message.get("run_id") == self.run_id and message.get("role") in ("assistant", "tool"))

    def seal(self, message: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
        stored = encrypt_message_for_storage(message, self.key, existing=existing)
        metadata = cast(dict[str, Any], stored.get("metadata") or {})
        public = public_metadata(metadata)
        public[SCOPE_FIELD] = self.marker
        calls = message.get("tool_calls")
        if isinstance(calls, list):
            public["protected_tool_call_ids"] = [
                str(cast(dict[str, Any], item)["id"]) for item in cast(list[Any], calls)
                if isinstance(item, dict) and isinstance(cast(dict[str, Any], item).get("id"), str)
            ]
        private = {name: value for name, value in metadata.items() if name not in _PUBLIC_METADATA}
        if private:
            if METADATA_CIPHERTEXT in public:
                prior = open_metadata(public, self.key)
                private = {**{name: value for name, value in prior.items() if name not in _PUBLIC_METADATA}, **private}
            raw = json.dumps(private, ensure_ascii=False, separators=(",", ":")).encode()
            public[METADATA_CIPHERTEXT] = base64.b64encode(aes_gcm_encrypt(raw, self.key)).decode("ascii")
        return {**stored, "metadata": public}

    def open(self, message: dict[str, Any], redis: Any) -> dict[str, Any]:
        if (message_scope(message) != self.marker or message.get("run_id") != self.run_id
                or message.get("user_id", self.authorization.account_id) != self.authorization.account_id
                or message.get("conversation_id", self.authorization.conversation_id) != self.authorization.conversation_id):
            raise PermissionError("Protected message encryption scope mismatch")
        if not self.authorized(redis):
            raise PermissionError("Agent authorization expired before protected message read")
        metadata = cast(dict[str, Any], message.get("metadata") or {})
        return decrypt_message_for_use({**message, "metadata": open_metadata(metadata, self.key)}, self.key)


def receipt_key_for_agent(agent_key: bytes, binding: dict[str, str]) -> bytes:
    root = hmac.digest(agent_key, b"flops:external-wait:agent-notification:v1", "sha256")
    scope = json.dumps(list(binding.values()), ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.digest(root, scope, "sha256")


def authorized_receipt(auth: RunAuthorization, event_id: str) -> bool:
    from subsystems.external_wait_system.data import protected_receipt_scope

    parts = event_id.split(":")
    if len(parts) != 3 or parts[0] != "xwait" or parts[2] not in ("registered", "terminal"):
        return False
    receipt = protected_receipt_scope(auth.account_id, auth.conversation_id, parts[1], parts[2])
    return (receipt is not None and receipt["agent_id"] == auth.binding_revision[0]
            and receipt["binding_revision"] == list(auth.binding_revision))


def public_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in metadata.items() if name in _PUBLIC_METADATA}


def open_metadata(metadata: dict[str, Any], key: bytes) -> dict[str, Any]:
    blob = metadata.get(METADATA_CIPHERTEXT)
    if blob is None:
        return metadata
    if not isinstance(blob, str):
        raise ValueError("Invalid protected metadata")
    opened = json.loads(aes_gcm_decrypt(base64.b64decode(blob, validate=True), key))
    if not isinstance(opened, dict):
        raise ValueError("Invalid protected metadata")
    return {**cast(dict[str, Any], opened), **{
        name: value for name, value in metadata.items() if name != METADATA_CIPHERTEXT
    }}


def message_scope(message: dict[str, Any]) -> dict[str, Any] | None:
    metadata = message.get("metadata")
    marker = cast(dict[str, Any], metadata).get(SCOPE_FIELD) if isinstance(metadata, dict) else None
    return cast(dict[str, Any], marker) if isinstance(marker, dict) else None


active_agent_run_crypto: ContextVar[AgentRunCrypto | None] = ContextVar("active_agent_run_crypto", default=None)


class _ProtectedRunnerLogFilter(logging.Filter):
    @override
    def filter(self, record: logging.LogRecord) -> bool:
        if active_agent_run_crypto.get() is not None:
            # Framework diagnostics still retain the run ID and failure site.
            # Provider exceptions can include the original request/response body.
            record.exc_info = None
            record.exc_text = None
        return True


logging.getLogger("flops_agent.engine.runner").addFilter(_ProtectedRunnerLogFilter())


_SUMMARY_PREFIX = "flops:protected-agent-summary:v1:"


def is_protected_run_text(text: str) -> bool:
    return text.startswith(_SUMMARY_PREFIX)


def protected_summary_run_id(text: str) -> str | None:
    if not is_protected_run_text(text):
        return None
    try:
        marker, _ = json.loads(text.removeprefix(_SUMMARY_PREFIX))
    except (TypeError, ValueError):
        return None
    run_id = cast(dict[str, Any], marker).get("run_id") if isinstance(marker, dict) else None
    return run_id if isinstance(run_id, str) else None


def seal_summary(text: str, user_id: str, conversation_id: str, summary_id: str) -> str:
    scope = active_agent_run_crypto.get()
    if scope is None:
        return text
    auth = scope.authorization
    if (auth.account_id, auth.conversation_id) != (user_id, conversation_id):
        return text
    from infra.redis_clients import redis_client_user

    if not scope.authorized(redis_client_user):
        raise PermissionError("Agent authorization expired before protected summary persistence")
    if is_protected_run_text(text):
        try:
            if open_summary(text, user_id, conversation_id, summary_id) != text:
                return text
        except Exception:
            pass  # A model-generated string can start with the envelope prefix.
    key = scope.derive_key("summary:" + summary_id)
    blob = base64.b64encode(aes_gcm_encrypt(text.encode(), key)).decode("ascii")
    return _SUMMARY_PREFIX + json.dumps([scope.marker, blob], separators=(",", ":"))


def open_summary(text: str, user_id: str, conversation_id: str, summary_id: str) -> str:
    if not text.startswith(_SUMMARY_PREFIX):
        return text
    active = active_agent_run_crypto.get()
    if active is None or (active.authorization.account_id, active.authorization.conversation_id) != (user_id, conversation_id):
        return text
    from infra.redis_clients import redis_client_user

    marker, blob = json.loads(text.removeprefix(_SUMMARY_PREFIX))
    run_id = cast(dict[str, Any], marker).get("run_id") if isinstance(marker, dict) else None
    if not isinstance(run_id, str):
        raise ValueError("Invalid protected summary")
    original = active.prior(cast(dict[str, Any], marker), run_id)
    if marker != original.marker or not original.authorized(redis_client_user):
        raise PermissionError("Agent authorization expired before protected summary read")
    key = original.derive_key("summary:" + summary_id)
    return aes_gcm_decrypt(base64.b64decode(blob, validate=True), key).decode()


INTERACTION_CIPHERTEXT = "protected_interaction_ciphertext"
_INTERACTION_PUBLIC = frozenset({
    "status", "kind", "run_id", "tool_index", "tool_call_id", "tool_name", "review_id",
    "titles_request_id", "access_request_id",
    "created_at", "msg_count_at_suspend", "resolved_at", "resolved_by_device_id", "thinking_selection",
    "cu_collab_device_id", "cu_collab_binding_id", "cu_collab_interrupted_dispatched",
    "cu_collab_decision", "cu_collab_source",
})


def seal_interaction(record: dict[str, Any], purpose: str, scope: AgentRunCrypto | None = None) -> dict[str, Any]:
    scope = scope or active_agent_run_crypto.get()
    if scope is None or INTERACTION_CIPHERTEXT in record:
        return record
    from infra.redis_clients import redis_client_user

    if not scope.authorized(redis_client_user):
        raise PermissionError("Agent authorization expired before protected interaction persistence")
    private = {name: value for name, value in record.items() if name not in _INTERACTION_PUBLIC}
    raw = json.dumps(private, ensure_ascii=False, separators=(",", ":")).encode()
    cipher = aes_gcm_encrypt(raw, scope.derive_key("interaction:" + purpose))
    return {
        **{name: value for name, value in record.items() if name in _INTERACTION_PUBLIC},
        SCOPE_FIELD: scope.marker, INTERACTION_CIPHERTEXT: base64.b64encode(cipher).decode("ascii"),
    }


def open_interaction(record: dict[str, Any], purpose: str, scope: AgentRunCrypto | None = None) -> dict[str, Any]:
    if INTERACTION_CIPHERTEXT not in record:
        return record
    active = scope or active_agent_run_crypto.get()
    marker = record.get(SCOPE_FIELD)
    if active is None or not isinstance(marker, dict):
        raise PermissionError("Protected interaction requires a keyed Agent run")
    marker = cast(dict[str, Any], marker)
    run_id = marker.get("run_id")
    if not isinstance(run_id, str):
        raise PermissionError("Invalid protected interaction")
    original = active.prior(marker, run_id)
    from infra.redis_clients import redis_client_user

    if marker != original.marker or not original.authorized(redis_client_user):
        raise PermissionError("Agent authorization expired before protected interaction read")
    raw = aes_gcm_decrypt(
        base64.b64decode(record[INTERACTION_CIPHERTEXT], validate=True),
        original.derive_key("interaction:" + purpose),
    )
    body: dict[str, Any] = json.loads(raw)
    return {**body, **{name: value for name, value in record.items() if name in _INTERACTION_PUBLIC}}
