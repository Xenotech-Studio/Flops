"""Product-layer lifecycle coordinator for realtime voice/multimodal calls
attached to existing Flops conversations.

Hardened invariants
-------------------
- **Strict two-way & cross-process mutual exclusion**: combines per-process
  ``_by_conv``/``_by_call_id`` with an atomic Redis TTL lease
  (``realtime:call:lock:{uid}:{cid}``, refreshed by heartbeat, auto-expiring on
  worker crash + stale root-meta self-healing) and ``AdmissionGate``.
- **No premature lock release**: ``has_active_call`` remains ``True`` throughout
  ``finalize_call`` until ``bridge.end_call()`` AND ``applier.drain()`` have
  durably committed EVERY in-flight and final write-back; ``_release_handle``
  always executes inside ``try / finally`` off the event loop.
- **Zero dropped write-backs on hangup**: ``_downlink`` synchronously submits
  each ``SessionWriteBackEvent`` to ``applier.submit(ev)`` before awaiting, and
  ``finalize_call`` drains the full FIFO chain before releasing mutual exclusion.
- **Real async ``KernelChatV2Run.is_active()``**: properly awaited; also rejects
  conversations with pending ``send_queue`` items or active compaction.
- **Strict policy & zero-knowledge crypto**:
  - Rejects ``purpose == "x_research"`` and locked conversations (403/4403).
  - Encrypted conversations ALWAYS enforce server-side ``K_conv`` AES-GCM
    sealing on all outbound WS events (never client opt-out).
  - Encrypted bound agents require cryptographic verification of ``K_agent``
    against stored agent ciphertexts; plaintext conversations bound to an
    encrypted agent fail closed (``403 protected_agent_realtime_unsupported``)
    rather than leaking protected history or writing unsealed replies.
- **Safe logging & errors**: never returns raw internal ``str(exc)`` to WS
  clients and omits full tracebacks when session encryption is active.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, cast

from fastapi import HTTPException, WebSocket, WebSocketDisconnect

from flops_agent.crypto import TransportKey, decrypt_with_transport_priv
from flops_agent.realtime import (
    AssistantAudioDelta,
    RealtimeCallSummary,
    RealtimeCloseReason,
    RealtimeSessionBridge,
    RealtimeSessionConfig,
    RealtimeSessionEnded,
    RealtimeToolCallRequested,
    RealtimeTransportFactory,
    RealtimeUnsupportedOperationError,
    SessionWriteBackEvent,
)

from agent.conversation_system import admission as _admission
from agent.conversation_system import compress as _compress
from agent.conversation_system import durable_input as _durable_input
from agent.conversation_system import protected_reply as _protected_reply
from agent.conversation_system.data import inbound as _inbound
from agent.conversation_system.request_keys import (
    CryptoStateUnknown,
    KeyUnwrapError,
    agent_is_encrypted,
    conversation_crypto_state,
    unwrap_key,
)
from agent.conversation_system.store import patch_conversation_root_meta
from agent.crypto_system.sse_crypto import verify_aes_gcm_b64_key
from agent.identity_system.storage import _agent_record_key  # pyright: ignore[reportPrivateUsage]
from agent.realtime_system import data as realtime_data
from agent.realtime_system.persistence import (
    HistoryChangedNotifier,
    RealtimeLeaseLostError,
    RealtimeSessionWriteBackApplier,
    build_product_realtime_seed,
    load_session_history_for_realtime,
)
from agent.realtime_system.protocol import (
    MAX_AUDIO_CHUNK_BYTES,
    MAX_CONTROL_FRAME_BYTES,
    MAX_TEXT_MESSAGE_CHARS,
    PROTOCOL_VERSION,
    ProtocolValidationError,
    START_HANDSHAKE_TIMEOUT_S,
    StartCallRequest,
    decode_audio_b64,
    decode_image_frame,
    decode_json_control_frame,
    maybe_seal_ws_payload,
    parse_start_call_request,
    serialize_call_summary,
    serialize_capabilities,
    serialize_history_report,
    serialize_output_event,
)
from agent.realtime_system.provider import (
    RealtimeClientFactory,
    RealtimeCredentialError,
    get_realtime_provider_status,
    resolve_user_realtime_client,
)
from agent.realtime_system.tool_bridge import (
    RealtimeToolRunner,
    build_realtime_tool_catalog,
)
from infra import redis_clients

logger = logging.getLogger(__name__)

KConvVerifier = Callable[[str, str, bytes], None]
OnlineDevicesGetter = Callable[[str], List[Dict[str, Any]]]

_AGENT_CIPHERTEXT_FIELDS: Tuple[str, ...] = (
    "soul_ciphertext",
    "memory_ciphertext",
    "memory_recent_ciphertext",
    "memory_days_ciphertext",
    "conversation_impressions_ciphertext",
)


class RealtimeCallError(Exception):
    """Structured domain error mapped to HTTP status codes or WS error frames."""

    def __init__(self, http_status: int, code: str, message: str, *, ws_close_code: int = 4400) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message
        self.ws_close_code = ws_close_code


@dataclass(frozen=True)
class RealtimeEndResult:
    """Result of ending a local or cross-process realtime call."""

    summary: RealtimeCallSummary
    stopped: bool = True
    still_stopping: bool = False


@dataclass
class ActiveRealtimeCall:
    call_id: str
    user_id: str
    conversation_id: str
    provider: str
    model: str
    started_at: float
    bridge: Optional[RealtimeSessionBridge] = None
    applier: Optional[RealtimeSessionWriteBackApplier] = None
    tool_runner: Optional[RealtimeToolRunner] = None
    end_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closing: bool = False
    released: bool = False
    lease_lost: bool = False
    summary: Optional[RealtimeCallSummary] = None
    external_end_event: asyncio.Event = field(default_factory=asyncio.Event)
    external_end_reason: RealtimeCloseReason = "call_ended"

    def to_status_dict(self) -> Dict[str, Any]:
        return {
            "active": not self.released,
            "closing": self.closing,
            "call_id": self.call_id,
            "conversation_id": self.conversation_id,
            "provider": self.provider,
            "model": self.model,
            "started_at": self.started_at,
            "active_background_tools": (
                self.tool_runner.active_task_count if self.tool_runner is not None else 0
            ),
        }


def _verify_kagent_against_raw_record(raw_agent: Any, k_agent: bytes) -> bool:
    """Cryptographically verify ``k_agent`` against stored agent record ciphertexts."""
    if raw_agent is None or raw_agent == "":
        return False
    if isinstance(raw_agent, bytes):
        raw_agent = raw_agent.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(str(raw_agent))
    except (TypeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    rec = cast(Dict[str, Any], parsed)
    found_ct = False
    for field_name in _AGENT_CIPHERTEXT_FIELDS:
        val = rec.get(field_name)
        if isinstance(val, str) and val.strip():
            found_ct = True
            if not verify_aes_gcm_b64_key(val.strip(), k_agent):
                return False
    return found_ct


class RealtimeCallManager:
    """Process-scoped + Redis-lease-backed manager orchestrating realtime calls."""

    def __init__(self) -> None:
        self._worker_id: str = f"w_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self._runtime: Any = None
        self._database: Any = None
        self._admission_gate: Optional[_admission.AdmissionGate] = None
        self._transport_key: Optional[TransportKey] = None
        self._verify_kconv: Optional[KConvVerifier] = None
        self._notify_history_changed: Optional[HistoryChangedNotifier] = None
        self._tool_executor: Any = None
        self._tool_registry: Any = None
        self._get_online_executors: Optional[OnlineDevicesGetter] = None
        self._get_online_resource_nodes: Optional[OnlineDevicesGetter] = None
        self._transport_factory: Optional[RealtimeTransportFactory] = None
        self._client_factory: Optional[RealtimeClientFactory] = None
        self._redis_getter: Callable[[], Any] = lambda: redis_clients.redis_client_user
        self._lease_ttl_seconds: int = realtime_data.CALL_LEASE_TTL_SECONDS
        self._lease_heartbeat_seconds: float = float(realtime_data.CALL_LEASE_HEARTBEAT_SECONDS)
        self._stop_poll_interval_seconds: float = float(realtime_data.CALL_STOP_POLL_INTERVAL_SECONDS)
        self._remote_stop_wait_seconds: float = float(realtime_data.REMOTE_STOP_WAIT_SECONDS)
        self._remote_stop_poll_seconds: float = float(realtime_data.REMOTE_STOP_POLL_SECONDS)

        self._by_conv: Dict[Tuple[str, str], ActiveRealtimeCall] = {}
        self._by_call_id: Dict[str, ActiveRealtimeCall] = {}

    def configure(
        self,
        *,
        runtime: Any = None,
        database: Any = None,
        admission_gate: Optional[_admission.AdmissionGate] = None,
        transport_key: Optional[TransportKey] = None,
        verify_kconv: Optional[KConvVerifier] = None,
        notify_history_changed: Optional[HistoryChangedNotifier] = None,
        tool_executor: Any = None,
        tool_registry: Any = None,
        get_online_executors: Optional[OnlineDevicesGetter] = None,
        get_online_resource_nodes: Optional[OnlineDevicesGetter] = None,
        transport_factory: Optional[RealtimeTransportFactory] = None,
        client_factory: Optional[RealtimeClientFactory] = None,
        redis_getter: Optional[Callable[[], Any]] = None,
    ) -> None:
        if runtime is not None:
            self._runtime = runtime
        if database is not None:
            self._database = database
        if admission_gate is not None:
            self._admission_gate = admission_gate
        if transport_key is not None:
            self._transport_key = transport_key
        if verify_kconv is not None:
            self._verify_kconv = verify_kconv
        if notify_history_changed is not None:
            self._notify_history_changed = notify_history_changed
        if tool_executor is not None:
            self._tool_executor = tool_executor
        if tool_registry is not None:
            self._tool_registry = tool_registry
        if get_online_executors is not None:
            self._get_online_executors = get_online_executors
        if get_online_resource_nodes is not None:
            self._get_online_resource_nodes = get_online_resource_nodes
        if transport_factory is not None:
            self._transport_factory = transport_factory
        if client_factory is not None:
            self._client_factory = client_factory
        if redis_getter is not None:
            self._redis_getter = redis_getter

    # ── Mutual exclusion queries (local + cross-process Redis lease) ─────────

    def has_local_active_call(self, user_id: str, conversation_id: str) -> bool:
        """True while this worker holds the conversation's realtime call slot
        (including the full ``finalize_call`` write-back flush window)."""
        return (user_id, conversation_id) in self._by_conv

    def has_active_call(
        self,
        user_id: str,
        conversation_id: str,
        *,
        fail_closed: bool = True,
    ) -> bool:
        """True if this worker OR another worker holds an unexpired call lease.

        When ``fail_closed=True`` (the default for write-path gates), Redis outage
        or query failure raises :class:`RealtimeCallError` (503) rather than
        failing open and risking concurrent writes with a remote active call.
        """
        if (user_id, conversation_id) in self._by_conv:
            return True
        r = self._redis_getter()
        if r is None:
            if fail_closed:
                raise RealtimeCallError(
                    503,
                    "realtime_lock_state_unknown",
                    "Storage is unavailable; cannot verify realtime call lock state.",
                    ws_close_code=1011,
                )
            return False
        try:
            return realtime_data.read_call_lease(r, user_id, conversation_id) is not None
        except Exception as exc:
            logger.warning(
                "realtime lease check failed conv=%s err=%s",
                conversation_id,
                type(exc).__name__,
            )
            if fail_closed:
                raise RealtimeCallError(
                    503,
                    "realtime_lock_state_unknown",
                    "Unable to verify realtime call lock state because storage failed.",
                    ws_close_code=1011,
                ) from exc
            return False

    async def has_active_call_async(
        self,
        user_id: str,
        conversation_id: str,
        *,
        fail_closed: bool = True,
    ) -> bool:
        """Non-blocking version of :meth:`has_active_call` for async endpoints."""
        if (user_id, conversation_id) in self._by_conv:
            return True
        r = self._redis_getter()
        if r is None:
            if fail_closed:
                raise RealtimeCallError(
                    503,
                    "realtime_lock_state_unknown",
                    "Storage is unavailable; cannot verify realtime call lock state.",
                    ws_close_code=1011,
                )
            return False
        try:
            lease = await asyncio.to_thread(realtime_data.read_call_lease, r, user_id, conversation_id)
            return lease is not None
        except Exception as exc:
            logger.warning(
                "realtime async lease check failed conv=%s err=%s",
                conversation_id,
                type(exc).__name__,
            )
            if fail_closed:
                raise RealtimeCallError(
                    503,
                    "realtime_lock_state_unknown",
                    "Unable to verify realtime call lock state because storage failed.",
                    ws_close_code=1011,
                ) from exc
            return False

    def get_active_call(self, user_id: str, conversation_id: str) -> Optional[ActiveRealtimeCall]:
        return self._by_conv.get((user_id, conversation_id))

    def get_active_call_by_id(self, call_id: str) -> Optional[ActiveRealtimeCall]:
        return self._by_call_id.get(call_id)

    # ── Conversation verification & crypto admission ─────────────────────────

    def _get_redis(self) -> Any:
        r = self._redis_getter()
        if r is None:
            raise RealtimeCallError(503, "redis_unavailable", "Storage is not ready", ws_close_code=1011)
        return r

    def _get_database(self) -> Any:
        db = self._database or getattr(self._runtime, "database", None)
        if db is None:
            raise RealtimeCallError(503, "database_unavailable", "Session database is not ready", ws_close_code=1011)
        return db

    async def _has_active_text_run(self, user_id: str, conversation_id: str) -> bool:
        """Accurately check whether a normal text turn (``KernelChatV2Run``) is active
        in this worker OR another worker via shared ``RunStore``.

        - Properly awaits ``async def KernelChatV2Run.is_active()`` (so half-dead
          local runs with ``done=False, worker_task.done()=True`` do NOT block).
        - Passes ``owner_id=user_id`` to cross-process lookups so Redis key
          ``chatv2:latest:{owner_id}:{conversation_id}`` is queried accurately.
        """
        rt = self._runtime
        if rt is None:
            return False

        local_dead_run_id: Optional[str] = None
        runs = getattr(rt, "runs", None)
        if runs is not None:
            existing = runs.find(conversation_id)
            if existing is not None:
                owner = str(
                    getattr(existing, "owner_id", "") or getattr(existing, "user_id", "") or ""
                ).strip()
                if not owner or owner == user_id:
                    is_active_fn = getattr(existing, "is_active", None)
                    if callable(is_active_fn):
                        res = is_active_fn()
                        active_local = bool(await res) if inspect.isawaitable(res) else bool(res)
                    else:
                        active_local = not bool(getattr(existing, "done", False))
                    if active_local:
                        return True
                    dead_id = str(
                        getattr(existing, "id", "") or getattr(existing, "run_id", "") or ""
                    ).strip()
                    if dead_id:
                        local_dead_run_id = dead_id

        # Cross-process check via shared RunStore (avoids Runtime.active_run re-reading
        # the half-dead in-process Run with `not run.done` and guarantees owner_id is passed).
        store = getattr(rt, "run_store", None)
        getter = getattr(store, "get_latest_run_id", None) if store is not None else None
        if store is not None and callable(getter):
            try:
                rid = str(await asyncio.to_thread(getter, user_id, conversation_id) or "").strip()
                if rid and rid != local_dead_run_id:
                    meta = await asyncio.to_thread(store.get_meta, rid)
                    if meta is not None:
                        status = str(getattr(meta, "status", "") or "")
                        if status not in ("done", "stopped", "failed", "suspended"):
                            return True
            except Exception as exc:
                logger.warning(
                    "realtime cross-process active_run check failed conv=%s err=%s",
                    conversation_id,
                    type(exc).__name__,
                )
            return False

        # Fallback for custom/minimal runtimes without `run_store`
        active_fn = getattr(rt, "active_run_async", None) or getattr(rt, "active_run", None)
        if callable(active_fn):
            try:
                try:
                    res2 = active_fn(conversation_id, owner_id=user_id)
                except TypeError:
                    res2 = active_fn(conversation_id)
                active_obj = await res2 if inspect.isawaitable(res2) else res2
                if isinstance(active_obj, str):
                    rid2 = active_obj.strip()
                    if rid2 and rid2 != local_dead_run_id:
                        return True
                elif active_obj is not None:
                    owner2 = str(
                        getattr(active_obj, "owner_id", "") or getattr(active_obj, "user_id", "") or ""
                    ).strip()
                    if not owner2 or owner2 == user_id:
                        is_act2 = getattr(active_obj, "is_active", None)
                        if callable(is_act2):
                            r2 = is_act2()
                            if bool(await r2 if inspect.isawaitable(r2) else r2):
                                return True
                        elif not bool(getattr(active_obj, "done", False)):
                            return True
            except Exception as exc:
                logger.warning(
                    "realtime fallback active_run check failed conv=%s err=%s",
                    conversation_id,
                    type(exc).__name__,
                )
        return False

    async def verify_conversation_owned(self, user_id: str, conversation_id: str) -> str:
        """Verify conversation exists and belongs to ``user_id``; return raw meta JSON."""
        r = self._get_redis()
        key = f"conversation:{user_id}:{conversation_id}"
        exists = await asyncio.to_thread(r.exists, key)
        if not exists:
            await asyncio.to_thread(_durable_input.restore_conversation_cache, r, user_id, conversation_id)
            exists = await asyncio.to_thread(r.exists, key)
        if not exists:
            raise RealtimeCallError(404, "conversation_not_found", "Conversation not found", ws_close_code=4404)
        raw = await asyncio.to_thread(r.get, key)
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
        return str(raw or "")

    def _check_conversation_policy(self, raw_meta: str) -> Dict[str, Any]:
        """Enforce conversation-level policies (``x_research``, locked state, valid JSON)."""
        if not raw_meta:
            return {}
        try:
            parsed = json.loads(raw_meta)
        except (TypeError, ValueError) as exc:
            raise RealtimeCallError(
                503,
                "crypto_state_unknown",
                f"Conversation metadata is unreadable: {exc}",
                ws_close_code=1011,
            ) from exc
        if not isinstance(parsed, dict):
            raise RealtimeCallError(
                503,
                "crypto_state_unknown",
                "Conversation metadata is not a JSON object",
                ws_close_code=1011,
            )
        meta = cast(Dict[str, Any], parsed)
        if meta.get("purpose") == "x_research":
            raise RealtimeCallError(
                403,
                "x_research_realtime_forbidden",
                "X research conversations do not accept direct chat or realtime voice calls.",
                ws_close_code=4403,
            )
        if meta.get("locked_reason"):
            raise RealtimeCallError(
                403,
                "conversation_locked",
                "Conversation is locked and cannot start a realtime call.",
                ws_close_code=4403,
            )
        return meta

    async def _admit_crypto_keys(
        self,
        *,
        user_id: str,
        conversation_id: str,
        raw_meta: str,
        meta_obj: Mapping[str, Any],
        req: StartCallRequest,
    ) -> Tuple[bool, Optional[bytes], Optional[bytes]]:
        """Fail-closed crypto check + key unwrapping + cryptographic verification
        for BOTH ``K_conv`` and ``K_agent``."""
        try:
            encrypted, bound_agent_id = conversation_crypto_state(raw_meta)
        except CryptoStateUnknown as exc:
            raise RealtimeCallError(503, "crypto_state_unknown", str(exc), ws_close_code=1011) from exc

        r = self._get_redis()
        agent_enc = False
        raw_agent: Any = None
        if bound_agent_id:
            try:
                raw_agent = await asyncio.to_thread(r.get, _agent_record_key(user_id, bound_agent_id))
                agent_enc = agent_is_encrypted(raw_agent)
            except CryptoStateUnknown as exc:
                raise RealtimeCallError(503, "crypto_state_unknown", str(exc), ws_close_code=1011) from exc

        # Plaintext conversation bound to an encrypted Agent (protected_agent_run):
        # fail closed until full AgentRunCrypto per-run sealing is integrated for realtime.
        if not encrypted and bound_agent_id:
            if agent_enc:
                raise RealtimeCallError(
                    403,
                    "protected_agent_realtime_unsupported",
                    "Plaintext conversations bound to an encrypted Agent do not support realtime calls.",
                    ws_close_code=4403,
                )
            bind_state, _ = await asyncio.to_thread(
                _protected_reply.binding_state, r, user_id, conversation_id, require_sqlite=False
            )
            if bind_state == "bound":
                raise RealtimeCallError(
                    403,
                    "protected_agent_realtime_unsupported",
                    "Plaintext conversations bound to an encrypted Agent do not support realtime calls.",
                    ws_close_code=4403,
                )
            if bind_state == "unknown":
                raise RealtimeCallError(
                    503,
                    "crypto_state_unknown",
                    "Unable to verify encrypted agent binding state",
                    ws_close_code=1011,
                )

        k_conv: Optional[bytes] = None
        k_agent: Optional[bytes] = None

        if encrypted:
            if self._transport_key is None:
                raise RealtimeCallError(
                    503,
                    "transport_key_unavailable",
                    "Server transport key is not initialized",
                    ws_close_code=1011,
                )
            tk = self._transport_key
            try:
                k_conv = unwrap_key(
                    req.k_conv_wire,
                    label="K_conv",
                    decrypt=lambda ciphertext: decrypt_with_transport_priv(tk, ciphertext),
                )
            except KeyUnwrapError as exc:
                raise RealtimeCallError(400, "k_conv_required_or_invalid", str(exc), ws_close_code=4400) from exc

            if not str(meta_obj.get("title_ciphertext") or "").strip():
                logger.warning(
                    "realtime encrypted conversation has no title_ciphertext conv=%s",
                    conversation_id,
                )

            if self._verify_kconv is not None:
                try:
                    await asyncio.to_thread(self._verify_kconv, user_id, conversation_id, k_conv)
                except HTTPException as exc:
                    detail_any: Any = exc.detail
                    if isinstance(detail_any, dict):
                        detail_d = cast(Dict[str, Any], detail_any)
                        msg = str(detail_d.get("message") or "Conversation encryption key mismatch")
                        code = str(detail_d.get("code") or "k_conv_mismatch")
                    else:
                        msg = str(detail_any or "Conversation encryption key mismatch")
                        code = "k_conv_mismatch"
                    raise RealtimeCallError(
                        exc.status_code,
                        code,
                        msg,
                        ws_close_code=4403,
                    ) from exc

        if agent_enc:
            if self._transport_key is None:
                raise RealtimeCallError(
                    503,
                    "transport_key_unavailable",
                    "Server transport key is not initialized",
                    ws_close_code=1011,
                )
            tk_agent = self._transport_key
            try:
                k_agent = unwrap_key(
                    req.k_agent_wire,
                    label="K_agent",
                    decrypt=lambda ciphertext: decrypt_with_transport_priv(tk_agent, ciphertext),
                )
            except KeyUnwrapError as exc:
                raise RealtimeCallError(400, "k_agent_required_or_invalid", str(exc), ws_close_code=4400) from exc

            # Cryptographically verify K_agent against the agent record's stored ciphertexts!
            verified = await asyncio.to_thread(_verify_kagent_against_raw_record, raw_agent, k_agent)
            if not verified:
                raise RealtimeCallError(
                    403,
                    "k_agent_mismatch",
                    "Agent encryption key verification failed",
                    ws_close_code=4403,
                )

        return encrypted, k_conv, k_agent

    # ── Status & external termination ────────────────────────────────────────

    async def _heal_stale_meta_if_unlocked(
        self,
        user_id: str,
        conversation_id: str,
        raw_meta: str,
    ) -> None:
        """Self-heal ``active_realtime_call_id`` left in root meta after a SIGKILL/crash
        once neither local state nor the Redis TTL lease holds the call."""
        if (user_id, conversation_id) in self._by_conv:
            return
        try:
            parsed: Any = json.loads(raw_meta) if raw_meta else {}
        except (TypeError, ValueError):
            return
        if not isinstance(parsed, dict):
            return
        meta = cast(Dict[str, Any], parsed)
        if not meta.get("active_realtime_call_id"):
            return
        r = self._redis_getter()
        if r is None:
            return
        lease = await asyncio.to_thread(realtime_data.read_call_lease, r, user_id, conversation_id)
        if lease is not None:
            return
        await asyncio.to_thread(
            patch_conversation_root_meta,
            r,
            f"conversation:{user_id}:{conversation_id}",
            {},
            remove_fields=["active_realtime_call_id", "active_realtime_call_started_at"],
        )

    async def get_status(self, user_id: str, conversation_id: str) -> Dict[str, Any]:
        """Return active call status (local or cross-process lease) + safe BYOK readiness."""
        raw_meta = await self.verify_conversation_owned(user_id, conversation_id)
        active = self.get_active_call(user_id, conversation_id)
        active_dict: Optional[Dict[str, Any]] = active.to_status_dict() if active is not None else None
        if active_dict is None:
            r = self._redis_getter()
            lease = (
                await asyncio.to_thread(realtime_data.read_call_lease, r, user_id, conversation_id)
                if r is not None
                else None
            )
            if lease is not None:
                active_dict = {
                    "active": True,
                    "closing": False,
                    "call_id": lease["call_id"],
                    "conversation_id": conversation_id,
                    "provider": lease.get("provider"),
                    "model": lease.get("model"),
                    "started_at": lease.get("started_at"),
                    "remote_worker": lease.get("worker_id") != self._worker_id,
                }
            else:
                await self._heal_stale_meta_if_unlocked(user_id, conversation_id, raw_meta)

        text_active = await self._has_active_text_run(user_id, conversation_id)
        provider_info = await asyncio.to_thread(get_realtime_provider_status, user_id)
        return {
            "conversation_id": conversation_id,
            "active_call": active_dict,
            "text_run_active": text_active,
            **provider_info,
        }

    async def finalize_call(
        self,
        handle: ActiveRealtimeCall,
        *,
        reason: RealtimeCloseReason = "call_ended",
    ) -> RealtimeCallSummary:
        """Idempotently finalize ``handle``, flush & drain ALL in-flight and final
        write-backs BEFORE releasing mutual exclusion (always in ``finally``)."""
        async with handle.end_lock:
            if handle.released and handle.summary is not None:
                return handle.summary
            handle.closing = True
            handle.external_end_reason = reason
            handle.external_end_event.set()
            summary: Optional[RealtimeCallSummary] = None
            try:
                if handle.tool_runner is not None:
                    handle.tool_runner.detach_on_call_end()

                # 1. Close bridge FIRST so _closing_or_ended stops residual inbound frames
                #    and atomically drains all unyielded write-backs into final_write_backs.
                if handle.bridge is not None:
                    try:
                        summary = await handle.bridge.end_call(reason=reason)
                    except Exception as exc:
                        logger.warning(
                            "realtime bridge.end_call error call=%s conv=%s: %s",
                            handle.call_id,
                            handle.conversation_id,
                            type(exc).__name__,
                        )

                # 2. Enqueue all final_write_backs onto the applier's strict FIFO chain
                #    AND wait for EVERY earlier in-flight write-back + every final write-back
                #    to durably commit BEFORE releasing mutual exclusion!
                #    If the Redis lease was lost (split-brain circuit breaker), NEVER enqueue
                #    new final write-backs because another worker may already own the session.
                if handle.applier is not None:
                    if handle.lease_lost or handle.applier.is_lease_lost:
                        handle.applier.mark_lease_lost()
                    elif summary is not None:
                        for wb in summary.final_write_backs:
                            handle.applier.submit(wb)
                    failed_wb = await handle.applier.drain()
                    if failed_wb > 0:
                        logger.warning(
                            "realtime finalize_call drained with failed_write_backs=%d call=%s conv=%s last_err=%s",
                            failed_wb,
                            handle.call_id,
                            handle.conversation_id,
                            handle.applier.last_error_type,
                        )

                if summary is None:
                    summary = RealtimeCallSummary(
                        call_id=handle.call_id,
                        session_id=handle.conversation_id,
                        provider=handle.provider,
                        model=handle.model,
                        close_reason=reason,
                        history_replay_report=None,
                        write_back_count=0,
                        tool_calls_completed=0,
                        tool_calls_aborted=0,
                        interruptions=0,
                    )
                handle.summary = summary
                return summary
            finally:
                # ALWAYS release local map, Redis lease, and root meta ONLY AFTER
                # all write-backs have finished committing (or on fatal/cancel exit)!
                await self._release_handle(handle)

    async def _release_handle(self, handle: ActiveRealtimeCall) -> None:
        if handle.released:
            return
        handle.released = True
        conv_key = (handle.user_id, handle.conversation_id)
        if self._by_conv.get(conv_key) is handle:
            self._by_conv.pop(conv_key, None)
        if self._by_call_id.get(handle.call_id) is handle:
            self._by_call_id.pop(handle.call_id, None)

        r = self._redis_getter()
        if r is None:
            return

        def _cleanup_sync() -> None:
            try:
                realtime_data.release_call_lease(
                    r, handle.user_id, handle.conversation_id, call_id=handle.call_id
                )
            except Exception:
                logger.warning(
                    "realtime failed to release Redis lease conv=%s call=%s",
                    handle.conversation_id,
                    handle.call_id,
                )
            try:
                conv_key_redis = f"conversation:{handle.user_id}:{handle.conversation_id}"
                raw_cur = r.get(conv_key_redis)
                cur_meta: Any = None
                if raw_cur:
                    if isinstance(raw_cur, bytes):
                        raw_cur = raw_cur.decode("utf-8", errors="replace")
                    try:
                        cur_meta = json.loads(str(raw_cur))
                    except (TypeError, ValueError):
                        cur_meta = None
                # Only clear active_realtime_call_id if WE still own that marker
                # (so an evicted split-brain worker never wipes a newer call's marker).
                if isinstance(cur_meta, dict) and cast(Dict[str, Any], cur_meta).get("active_realtime_call_id") == handle.call_id:
                    patch_conversation_root_meta(
                        r,
                        conv_key_redis,
                        {},
                        remove_fields=["active_realtime_call_id", "active_realtime_call_started_at"],
                    )
            except Exception:
                logger.warning(
                    "realtime failed to clear active meta marker conv=%s call=%s",
                    handle.conversation_id,
                    handle.call_id,
                )

        await asyncio.shield(asyncio.to_thread(_cleanup_sync))

    async def _signal_and_wait_remote_stop(
        self,
        r: Any,
        *,
        user_id: str,
        conversation_id: str,
        lease: Mapping[str, Any],
        reason: RealtimeCloseReason,
    ) -> RealtimeEndResult:
        """Signal a remote worker hosting ``lease['call_id']`` to stop and wait
        briefly for the Redis lease to disappear before reporting completion."""
        cid_active = str(lease["call_id"])
        await asyncio.to_thread(realtime_data.signal_call_stop, r, cid_active, reason=reason)

        deadline = time.monotonic() + max(0.0, float(self._remote_stop_wait_seconds))
        poll_s = max(0.02, float(self._remote_stop_poll_seconds))
        released = False
        while True:
            cur = await asyncio.to_thread(realtime_data.read_call_lease, r, user_id, conversation_id)
            if cur is None or str(cur.get("call_id") or "") != cid_active:
                released = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_s, remaining))

        summary = RealtimeCallSummary(
            call_id=cid_active,
            session_id=conversation_id,
            provider=str(lease.get("provider") or "openai"),
            model=str(lease.get("model") or ""),
            close_reason=reason,
            history_replay_report=None,
            write_back_count=0,
            tool_calls_completed=0,
            tool_calls_aborted=0,
            interruptions=0,
        )
        return RealtimeEndResult(summary=summary, stopped=released, still_stopping=not released)

    async def end_call_by_id(
        self,
        *,
        user_id: str,
        conversation_id: str,
        call_id: str,
        reason: RealtimeCloseReason = "call_ended",
    ) -> RealtimeEndResult:
        await self.verify_conversation_owned(user_id, conversation_id)
        handle = self.get_active_call_by_id(call_id)
        if handle is not None and handle.user_id == user_id and handle.conversation_id == conversation_id:
            summary = await self.finalize_call(handle, reason=reason)
            return RealtimeEndResult(summary=summary, stopped=True, still_stopping=False)

        # Cross-process fallback: check Redis lease for another worker hosting call_id
        r = self._get_redis()
        lease = await asyncio.to_thread(realtime_data.read_call_lease, r, user_id, conversation_id)
        if lease is not None and lease.get("call_id") == call_id:
            return await self._signal_and_wait_remote_stop(
                r,
                user_id=user_id,
                conversation_id=conversation_id,
                lease=lease,
                reason=reason,
            )

        raise RealtimeCallError(404, "realtime_call_not_found", "Active realtime call not found", ws_close_code=4404)

    async def end_active_call_for_conversation(
        self,
        user_id: str,
        conversation_id: str,
        *,
        reason: RealtimeCloseReason = "cancelled",
    ) -> Optional[RealtimeEndResult]:
        handle = self.get_active_call(user_id, conversation_id)
        if handle is not None:
            summary = await self.finalize_call(handle, reason=reason)
            return RealtimeEndResult(summary=summary, stopped=True, still_stopping=False)

        r = self._redis_getter()
        if r is None:
            raise RealtimeCallError(
                503,
                "realtime_lock_state_unknown",
                "Storage is unavailable; cannot verify realtime call lock state.",
                ws_close_code=1011,
            )
        try:
            lease = await asyncio.to_thread(realtime_data.read_call_lease, r, user_id, conversation_id)
        except Exception as exc:
            raise RealtimeCallError(
                503,
                "realtime_lock_state_unknown",
                "Unable to verify realtime call lock state because storage failed.",
                ws_close_code=1011,
            ) from exc
        if lease is not None:
            return await self._signal_and_wait_remote_stop(
                r,
                user_id=user_id,
                conversation_id=conversation_id,
                lease=lease,
                reason=reason,
            )
        return None

    async def shutdown_all(self) -> None:
        handles = list(self._by_call_id.values())
        for h in handles:
            try:
                await self.finalize_call(h, reason="server_close")
            except Exception:
                pass

    # ── Reserve slot atomically under AdmissionGate + Redis TTL lease ────────

    async def _reserve_call_slot(
        self,
        *,
        user_id: str,
        conversation_id: str,
        call_id: str,
        provider: str,
        model: str,
    ) -> ActiveRealtimeCall:
        slot_key = f"{user_id}:{conversation_id}"
        gate = self._admission_gate
        r = self._get_redis()

        async def _claim() -> ActiveRealtimeCall:
            if await self._has_active_text_run(user_id, conversation_id):
                raise RealtimeCallError(
                    409,
                    "conversation_run_active",
                    "A normal conversation turn is currently active; wait or cancel before starting a realtime call.",
                    ws_close_code=4409,
                )
            pending_in = await asyncio.to_thread(_inbound.pending, user_id, conversation_id)
            if pending_in:
                raise RealtimeCallError(
                    409,
                    "send_queue_pending",
                    "Pending text messages are queued for this conversation; wait for them to finish before starting a realtime call.",
                    ws_close_code=4409,
                )
            if await asyncio.to_thread(_compress.is_compaction_running, user_id, conversation_id):
                raise RealtimeCallError(
                    409,
                    "compaction_in_progress",
                    "Context compaction is currently running on this conversation; try again shortly.",
                    ws_close_code=4409,
                )
            if (user_id, conversation_id) in self._by_conv:
                raise RealtimeCallError(
                    409,
                    "realtime_call_already_active",
                    "A realtime call is already active on this conversation.",
                    ws_close_code=4409,
                )
            started_at = time.time()
            acquired = await asyncio.to_thread(
                realtime_data.acquire_call_lease,
                r,
                user_id,
                conversation_id,
                call_id=call_id,
                worker_id=self._worker_id,
                provider=provider,
                model=model,
                started_at=started_at,
                ttl_seconds=self._lease_ttl_seconds,
            )
            if not acquired:
                raise RealtimeCallError(
                    409,
                    "realtime_call_already_active",
                    "A realtime call is already active on this conversation.",
                    ws_close_code=4409,
                )
            handle = ActiveRealtimeCall(
                call_id=call_id,
                user_id=user_id,
                conversation_id=conversation_id,
                provider=provider,
                model=model,
                started_at=started_at,
            )
            self._by_conv[(user_id, conversation_id)] = handle
            self._by_call_id[call_id] = handle
            return handle

        if gate is None:
            return await _claim()

        try:
            async with gate.admit(conversation_id, timeout=0.1, slot_key=slot_key):
                return await _claim()
        except _admission.NotOwner as exc:
            raise RealtimeCallError(
                421,
                "not_conversation_owner",
                "This worker does not own the requested conversation shard",
                ws_close_code=4421,
            ) from exc
        except _admission.AdmissionBusy as exc:
            raise RealtimeCallError(
                409,
                "conversation_busy",
                "Conversation is currently busy starting another turn or call",
                ws_close_code=4409,
            ) from exc

    # ── WebSocket relay lifecycle ────────────────────────────────────────────

    async def run_websocket_call(
        self,
        websocket: WebSocket,
        *,
        user_id: str,
        conversation_id: str,
        authorization: Optional[str] = None,
        client_ip: Optional[str] = None,
    ) -> None:
        """Drive one authenticated WebSocket realtime relay session end-to-end."""
        await websocket.accept()
        send_lock = asyncio.Lock()

        async def _send_json(
            payload: Mapping[str, Any],
            *,
            k_conv: Optional[bytes] = None,
            encrypt_events: bool = False,
        ) -> None:
            wrapped = maybe_seal_ws_payload(payload, k_conv=k_conv, encrypt_events=encrypt_events)
            async with send_lock:
                await websocket.send_json(wrapped)

        async def _send_bytes(data: bytes) -> None:
            async with send_lock:
                await websocket.send_bytes(data)

        async def _fail_and_close(code: str, message: str, ws_close_code: int) -> None:
            try:
                await _send_json({
                    "type": "error",
                    "code": code,
                    "category": "protocol",
                    "recoverable": False,
                    "action": "terminate_call",
                    "message": message,
                })
            except Exception:
                pass
            try:
                await websocket.close(code=ws_close_code, reason=code[:120])
            except Exception:
                pass

        # 1. Receive and strictly validate initial `call.start` frame within timeout (64 KiB cap)
        try:
            first_raw = await asyncio.wait_for(
                websocket.receive_text(),
                timeout=START_HANDSHAKE_TIMEOUT_S,
            )
            first_frame = decode_json_control_frame(first_raw, max_bytes=MAX_CONTROL_FRAME_BYTES)
            req = parse_start_call_request(first_frame)
        except asyncio.TimeoutError:
            await _fail_and_close("start_timeout", "Timed out waiting for call.start frame", 4408)
            return
        except WebSocketDisconnect:
            return
        except ProtocolValidationError as exc:
            await _fail_and_close(exc.code, exc.message, 4400)
            return
        except Exception:
            await _fail_and_close("invalid_handshake", "Invalid call handshake", 4400)
            return

        handle: Optional[ActiveRealtimeCall] = None
        hb_task: Optional[asyncio.Task[None]] = None
        k_conv: Optional[bytes] = None
        k_agent: Optional[bytes] = None
        encrypted = False

        try:
            # 2. Verify conversation ownership + policies + fail-closed crypto + BYOK
            raw_meta = await self.verify_conversation_owned(user_id, conversation_id)
            meta_obj = self._check_conversation_policy(raw_meta)
            encrypted, k_conv, k_agent = await self._admit_crypto_keys(
                user_id=user_id,
                conversation_id=conversation_id,
                raw_meta=raw_meta,
                meta_obj=meta_obj,
                req=req,
            )

            # Server-enforced encryption boundary: encrypted conversations ALWAYS seal
            # all outbound WS frames with K_conv (client cannot downgrade to plaintext).
            effective_encrypt_events = True if encrypted else req.encrypt_events
            effective_binary_audio_out = False if effective_encrypt_events else req.binary_audio_out

            resolved = await asyncio.to_thread(
                resolve_user_realtime_client,
                user_id=user_id,
                provider=req.provider,
                model=req.model,
                openai_api_mode=req.openai_api_mode,
                transport=self._transport_factory,
                client_factory=self._client_factory,
            )

            call_id = f"rtcall_{uuid.uuid4().hex[:12]}"
            handle = await self._reserve_call_slot(
                user_id=user_id,
                conversation_id=conversation_id,
                call_id=call_id,
                provider=resolved.provider,
                model=resolved.model,
            )

            # Immediately start the Redis lease heartbeat + stop-signal watcher as soon
            # as the slot is reserved so slow history loading or bridge.start() can NEVER
            # let the TTL expire or allow split-brain double writes.
            r = self._get_redis()
            close_reason_box: List[RealtimeCloseReason] = ["call_ended"]

            def _trip_lease_loss(reason_tag: str) -> None:
                assert handle is not None
                if not handle.lease_lost:
                    logger.error(
                        "realtime lease circuit breaker tripped call=%s conv=%s reason=%s",
                        call_id,
                        conversation_id,
                        reason_tag,
                    )
                handle.lease_lost = True
                if handle.applier is not None:
                    handle.applier.mark_lease_lost()
                close_reason_box[0] = "error"
                handle.external_end_reason = "error"
                handle.external_end_event.set()

            async def _lease_heartbeat() -> None:
                assert handle is not None
                lease_ttl = max(2, int(self._lease_ttl_seconds))
                hb_interval = max(0.05, float(self._lease_heartbeat_seconds))
                poll_interval = max(0.02, min(float(self._stop_poll_interval_seconds), hb_interval / 2.0))
                last_confirmed = time.monotonic()
                last_refresh_attempt = last_confirmed
                consecutive_errors = 0

                while not handle.closing and not handle.released and not handle.lease_lost:
                    await asyncio.sleep(poll_interval)
                    if handle.closing or handle.released or handle.lease_lost:
                        return

                    force_refresh = False
                    stop_sig: Optional[str] = None
                    try:
                        stop_sig = await asyncio.to_thread(realtime_data.read_call_stop_signal, r, call_id)
                    except Exception as exc:
                        consecutive_errors += 1
                        force_refresh = True
                        logger.warning(
                            "realtime stop-signal poll error call=%s conv=%s err=%s failures=%d",
                            call_id,
                            conversation_id,
                            type(exc).__name__,
                            consecutive_errors,
                        )
                    if stop_sig:
                        close_reason_box[0] = "cancelled" if stop_sig == "cancelled" else "call_ended"
                        handle.external_end_reason = close_reason_box[0]
                        handle.external_end_event.set()
                        return

                    now = time.monotonic()
                    if force_refresh or (now - last_refresh_attempt >= hb_interval):
                        last_refresh_attempt = now
                        try:
                            refreshed = await asyncio.to_thread(
                                realtime_data.refresh_call_lease,
                                r,
                                user_id,
                                conversation_id,
                                call_id=call_id,
                                worker_id=self._worker_id,
                                provider=resolved.provider,
                                model=resolved.model,
                                started_at=handle.started_at,
                                ttl_seconds=lease_ttl,
                            )
                        except Exception as exc:
                            consecutive_errors += 1
                            logger.warning(
                                "realtime lease refresh error call=%s conv=%s err=%s failures=%d",
                                call_id,
                                conversation_id,
                                type(exc).__name__,
                                consecutive_errors,
                            )
                            ttl_guard = max(0.2, float(lease_ttl) - min(5.0, float(lease_ttl) / 3.0))
                            if consecutive_errors >= 2 or (now - last_confirmed >= ttl_guard):
                                _trip_lease_loss("lease_refresh_failed")
                                return
                        else:
                            if not refreshed:
                                _trip_lease_loss("lease_lost")
                                return
                            consecutive_errors = 0
                            last_confirmed = now

            hb_task = asyncio.create_task(_lease_heartbeat(), name=f"rt-hb-{call_id}")

            # 3. Load canonical history + authoritative aligned compaction + tool catalog
            database = self._get_database()
            keys_map: Optional[Dict[str, Any]] = {"k_conv": k_conv} if k_conv is not None else None
            loaded_meta = await asyncio.to_thread(
                database.load_meta, conversation_id, owner_id=user_id, keys=keys_map
            )
            meta_dict = cast(Optional[Mapping[str, Any]], loaded_meta if isinstance(loaded_meta, Mapping) else None)
            loaded_history = await asyncio.to_thread(
                load_session_history_for_realtime,
                database,
                user_id=user_id,
                conversation_id=conversation_id,
                keys=keys_map,
                encrypted=encrypted,
                meta=meta_dict,
            )
            history_seed = build_product_realtime_seed(
                loaded_history,
                recent_message_limit=req.recent_message_limit,
                max_history_chars=req.max_history_chars,
                include_tool_history=req.include_tool_history,
            )

            online_execs = (
                await asyncio.to_thread(self._get_online_executors, user_id)
                if self._get_online_executors
                else []
            )
            online_rns = (
                await asyncio.to_thread(self._get_online_resource_nodes, user_id)
                if self._get_online_resource_nodes
                else []
            )
            tool_defs, tool_domains, allowed_tool_names = build_realtime_tool_catalog(
                meta=meta_dict,
                user_id=user_id,
                model_id=resolved.model,
                online_executors=online_execs,
                online_resource_nodes=online_rns,
                enable_tools=req.enable_tools,
                tool_allowlist=req.tool_allowlist,
            )

            session_cfg = RealtimeSessionConfig(
                instructions=req.instructions or "",
                voice=req.voice,
                output_modalities=req.output_modalities,
                tools=tool_defs if req.enable_tools else (),
            )
            bridge = RealtimeSessionBridge(
                client=resolved.client,
                session_id=conversation_id,
                config=session_cfg,
                interruption_policy=req.interruption_policy,
                call_id=call_id,
            )
            applier = RealtimeSessionWriteBackApplier(
                database=database,
                user_id=user_id,
                conversation_id=conversation_id,
                call_id=call_id,
                encrypted=encrypted,
                keys=keys_map,
                initial_idempotency_keys=set(loaded_history.existing_idempotency_keys),
                initial_ext_msg_ids=dict(loaded_history.external_id_msg_ids),
                notify_history_changed=self._notify_history_changed,
            )
            if handle.lease_lost:
                applier.mark_lease_lost()

            async def _on_delivery_uncertain(tool_call_id: str, tool_name: str, exc: BaseException) -> None:
                try:
                    await _send_json(
                        {
                            "type": "tool.delivery_uncertain",
                            "call_id": tool_call_id,
                            "tool_name": tool_name,
                            "delivery_uncertain": True,
                            "retry_safe": False,
                            "message": "Tool result wire delivery status is uncertain; do not blindly retry.",
                        },
                        k_conv=k_conv,
                        encrypt_events=effective_encrypt_events,
                    )
                except Exception:
                    pass

            tool_runner = RealtimeToolRunner(
                bridge=bridge,
                executor=self._tool_executor,
                user_id=user_id,
                conversation_id=conversation_id,
                call_id=call_id,
                tool_domains=tool_domains,
                allowed_tool_names=allowed_tool_names,
                authorization=authorization,
                client_ip=client_ip,
                runtime=self._runtime,
                registry=self._tool_registry,
                k_conv=k_conv,
                k_agent=k_agent,
                encrypted=encrypted or (k_conv is not None),
                on_delivery_uncertain=_on_delivery_uncertain,
            )
            handle.bridge = bridge
            handle.applier = applier
            handle.tool_runner = tool_runner

            if handle.lease_lost or handle.external_end_event.is_set():
                raise RealtimeCallError(
                    409,
                    "realtime_lease_lost" if handle.lease_lost else "realtime_call_cancelled",
                    "Realtime call lease was lost or cancelled before upstream startup",
                    ws_close_code=4409,
                )

            # 4. Mark active realtime call on conversation root meta, then open upstream session
            await asyncio.to_thread(
                patch_conversation_root_meta,
                r,
                f"conversation:{user_id}:{conversation_id}",
                {
                    "active_realtime_call_id": call_id,
                    "active_realtime_call_started_at": handle.started_at,
                },
            )

            # Race bridge.start() against lease loss / remote stop signal so slow startup
            # cannot proceed after lease eviction.
            start_task = asyncio.create_task(bridge.start(history_seed=history_seed), name=f"rt-start-{call_id}")
            start_end_wait = asyncio.create_task(handle.external_end_event.wait(), name=f"rt-start-end-{call_id}")
            done_start, pending_start = await asyncio.wait(
                {start_task, start_end_wait, hb_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p_s in pending_start:
                if p_s is not hb_task:
                    p_s.cancel()
                    try:
                        await p_s
                    except BaseException:
                        pass
            if start_task in done_start:
                history_report = start_task.result()
                if handle.lease_lost or handle.external_end_event.is_set():
                    raise RealtimeCallError(
                        409,
                        "realtime_lease_lost" if handle.lease_lost else "realtime_call_cancelled",
                        "Realtime call ended before session became ready",
                        ws_close_code=4409,
                    )
            else:
                if hb_task in done_start and not handle.external_end_event.is_set():
                    _trip_lease_loss("heartbeat_stopped_during_start")
                raise RealtimeCallError(
                    409,
                    "realtime_lease_lost" if handle.lease_lost else "realtime_call_cancelled",
                    "Realtime call ended before upstream session became ready",
                    ws_close_code=4409,
                )

            await _send_json(
                {
                    "type": "call.ready",
                    "protocol_version": PROTOCOL_VERSION,
                    "call_id": call_id,
                    "conversation_id": conversation_id,
                    "provider": resolved.provider,
                    "model": resolved.model,
                    "encrypted": encrypted,
                    "encrypt_events": effective_encrypt_events,
                    "stores_raw_audio": False,
                    "capabilities": serialize_capabilities(resolved.client.capabilities),
                    "history_report": serialize_history_report(history_report),
                    "tools": [t.name for t in tool_defs],
                },
                k_conv=k_conv,
                encrypt_events=effective_encrypt_events,
            )

            # 5. Run bidirectional uplink/downlink while early-started hb_task monitors lease & stop signals
            async def _downlink() -> None:
                assert handle is not None
                async for ev in bridge.events():
                    if handle.lease_lost or applier.is_lease_lost:
                        break
                    if isinstance(ev, SessionWriteBackEvent):
                        # Synchronously submit onto FIFO chain BEFORE any await so cancelling
                        # _downlink can NEVER drop a write-back already popped from bridge.events()!
                        wb_task = applier.submit(ev)
                        try:
                            msg_ids = await asyncio.shield(wb_task)
                        except RealtimeLeaseLostError:
                            break
                        payload = serialize_output_event(ev)
                        if payload is not None:
                            payload["msg_ids"] = list(msg_ids)
                            await _send_json(payload, k_conv=k_conv, encrypt_events=effective_encrypt_events)
                        continue
                    if isinstance(ev, RealtimeToolCallRequested):
                        if self._tool_executor is not None and req.enable_tools:
                            tool_runner.schedule(ev)
                        payload = serialize_output_event(ev)
                        if payload is not None:
                            await _send_json(payload, k_conv=k_conv, encrypt_events=effective_encrypt_events)
                        continue
                    if isinstance(ev, AssistantAudioDelta) and effective_binary_audio_out:
                        await _send_bytes(ev.audio)
                        continue
                    if isinstance(ev, RealtimeSessionEnded):
                        close_reason_box[0] = ev.reason
                        payload = serialize_output_event(ev)
                        if payload is not None:
                            await _send_json(payload, k_conv=k_conv, encrypt_events=effective_encrypt_events)
                        break
                    payload = serialize_output_event(ev)
                    if payload is not None:
                        await _send_json(payload, k_conv=k_conv, encrypt_events=effective_encrypt_events)

            async def _uplink() -> None:
                while not handle.closing and not handle.released:
                    message = await websocket.receive()
                    msg_type = message.get("type")
                    if msg_type == "websocket.disconnect":
                        close_reason_box[0] = "client_close"
                        return

                    raw_bytes = message.get("bytes")
                    if isinstance(raw_bytes, (bytes, bytearray)):
                        if len(raw_bytes) > MAX_AUDIO_CHUNK_BYTES:
                            await _send_json(
                                {
                                    "type": "error",
                                    "code": "payload_too_large",
                                    "category": "protocol",
                                    "recoverable": True,
                                    "action": "ignore",
                                    "message": "Binary audio chunk exceeds maximum size",
                                },
                                k_conv=k_conv,
                                encrypt_events=effective_encrypt_events,
                            )
                            continue
                        if raw_bytes:
                            await bridge.append_audio(bytes(raw_bytes))
                        continue

                    raw_text = message.get("text")
                    if not isinstance(raw_text, str):
                        continue
                    try:
                        # Per-frame-type byte limits: 64 KiB control, ~353 KiB JSON audio, ~704 KiB JSON image
                        frame = decode_json_control_frame(raw_text)
                        ftype = str(frame["type"])
                        if ftype == "ping":
                            await _send_json({"type": "pong"})
                        elif ftype == "audio.append":
                            chunk = decode_audio_b64(frame)
                            await bridge.append_audio(chunk)
                        elif ftype == "audio.commit":
                            await bridge.commit_audio()
                        elif ftype == "audio.clear":
                            await bridge.clear_audio()
                        elif ftype == "text.send":
                            txt = frame.get("text")
                            if not isinstance(txt, str) or not txt.strip():
                                raise ProtocolValidationError("invalid_field", "text.send requires non-empty 'text'")
                            if len(txt) > MAX_TEXT_MESSAGE_CHARS:
                                raise ProtocolValidationError("payload_too_large", "text.send exceeds max length")
                            item_id_raw = frame.get("item_id")
                            item_id = str(item_id_raw).strip() if isinstance(item_id_raw, str) and item_id_raw.strip() else None
                            trig_raw = frame.get("trigger_response")
                            trig = trig_raw if isinstance(trig_raw, bool) else True
                            await bridge.send_text(txt, item_id=item_id, trigger_response=trig)
                        elif ftype == "image.append":
                            img_bytes, mime, rec = decode_image_frame(frame)
                            await bridge.append_image(img_bytes, mime_type=mime, record_in_session=rec)
                        elif ftype == "response.interrupt":
                            audio_end_raw = frame.get("audio_end_ms")
                            audio_end_ms: Optional[int] = None
                            if audio_end_raw is not None:
                                if not isinstance(audio_end_raw, int) or isinstance(audio_end_raw, bool) or audio_end_raw < 0:
                                    raise ProtocolValidationError("invalid_field", "audio_end_ms must be non-negative int")
                                audio_end_ms = audio_end_raw
                            heard_raw = frame.get("heard_transcript")
                            if heard_raw is not None and not isinstance(heard_raw, str):
                                raise ProtocolValidationError("invalid_field", "heard_transcript must be a string")
                            item_raw = frame.get("item_id")
                            if item_raw is not None and not isinstance(item_raw, str):
                                raise ProtocolValidationError("invalid_field", "item_id must be a string")
                            reason_raw = str(frame.get("reason") or "user_interrupt").strip()[:64] or "user_interrupt"
                            # Speech barge-in NEVER cancels running background tool tasks!
                            await bridge.interrupt(
                                audio_end_ms=audio_end_ms,
                                heard_transcript=heard_raw,
                                item_id=item_raw,
                                reason=reason_raw,
                            )
                        elif ftype == "response.create":
                            if bridge.session is not None and bridge.session.is_open:
                                instr_raw = frame.get("instructions")
                                if instr_raw is not None and not isinstance(instr_raw, str):
                                    raise ProtocolValidationError("invalid_field", "instructions must be a string")
                                await bridge.session.request_response(instructions=instr_raw)
                        elif ftype == "call.end":
                            close_reason_box[0] = "call_ended"
                            return
                        else:
                            raise ProtocolValidationError("unknown_frame_type", f"Unknown frame type: {ftype!r}")
                    except (ProtocolValidationError, RealtimeUnsupportedOperationError) as exc:
                        err_code = exc.code if isinstance(exc, ProtocolValidationError) else "unsupported_operation"
                        await _send_json(
                            {
                                "type": "error",
                                "code": err_code,
                                "category": "protocol",
                                "recoverable": True,
                                "action": "ignore",
                                "message": str(exc),
                            },
                            k_conv=k_conv,
                            encrypt_events=effective_encrypt_events,
                        )

            downlink_task = asyncio.create_task(_downlink(), name=f"rt-down-{call_id}")
            uplink_task = asyncio.create_task(_uplink(), name=f"rt-up-{call_id}")
            ext_end_task = asyncio.create_task(handle.external_end_event.wait(), name=f"rt-ext-{call_id}")
            try:
                done, pending = await asyncio.wait(
                    {downlink_task, uplink_task, ext_end_task, hb_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                # If heartbeat exited unexpectedly without setting external_end_event,
                # trip circuit breaker immediately so call never runs unleased.
                if hb_task in done and not handle.external_end_event.is_set() and not handle.closing:
                    _trip_lease_loss("heartbeat_exited_unexpectedly")

                # Give downlink one event-loop turn if it just received a yielded event before
                # closing bridge (unless lease was lost and writes are fenced off).
                if not downlink_task.done() and not handle.lease_lost:
                    await asyncio.sleep(0)
                if ext_end_task in done or handle.external_end_event.is_set():
                    close_reason_box[0] = handle.external_end_reason

                # Finalize closes bridge, drains ALL in-flight + final write-backs via applier.drain(),
                # and ONLY THEN releases mutual exclusion in finally!
                summary = await self.finalize_call(handle, reason=close_reason_box[0])

                for t in list(pending):
                    if not t.done():
                        t.cancel()
                for t in list(pending):
                    try:
                        await t
                    except BaseException:
                        pass
                for t in done:
                    if not t.cancelled():
                        exc = t.exception()
                        if exc is not None and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                            logger.warning(
                                "realtime relay task error call=%s err=%s",
                                call_id,
                                type(exc).__name__,
                            )

                try:
                    await _send_json(
                        {"type": "call.ended", **serialize_call_summary(summary)},
                        k_conv=k_conv,
                        encrypt_events=effective_encrypt_events,
                    )
                except Exception:
                    pass
                try:
                    await websocket.close(
                        code=4409 if handle.lease_lost else 1000,
                        reason="lease_lost" if handle.lease_lost else "call_ended",
                    )
                except Exception:
                    pass
            finally:
                for t in (downlink_task, uplink_task, ext_end_task, hb_task):
                    if not t.done():
                        t.cancel()
                        try:
                            await t
                        except BaseException:
                            pass

        except RealtimeCallError as exc:
            await _fail_and_close(exc.code, exc.message, exc.ws_close_code)
        except RealtimeCredentialError as exc:
            await _fail_and_close(exc.code, exc.message, 4403)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            if encrypted or k_conv is not None:
                logger.error(
                    "realtime relay unhandled failure conv=%s err=%s",
                    conversation_id,
                    type(exc).__name__,
                )
            else:
                logger.exception("realtime relay unhandled failure conv=%s", conversation_id)
            await _fail_and_close("realtime_internal_error", "Internal realtime session error", 1011)
        finally:
            if hb_task is not None and not hb_task.done():
                hb_task.cancel()
                try:
                    await hb_task
                except BaseException:
                    pass
            if handle is not None and not handle.released:
                await self.finalize_call(handle, reason="error")
            k_conv = None
            k_agent = None


# Process-level singleton configured during server startup
realtime_call_manager = RealtimeCallManager()

__all__ = [
    "ActiveRealtimeCall",
    "KConvVerifier",
    "OnlineDevicesGetter",
    "RealtimeCallError",
    "RealtimeCallManager",
    "RealtimeEndResult",
    "realtime_call_manager",
]
