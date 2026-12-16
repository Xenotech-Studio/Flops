"""Opt-in final HTTP body capture in an independent, bounded diagnostic archive.

Explicitly consenting owners may record plaintext without a conversation key;
other owners retain K_conv encryption. No credentials, keys or exception text are
queued. One bounded writer thread accepts jobs without awaiting disk I/O.
Failures only lose diagnostic samples; they never change the provider operation.
"""
from __future__ import annotations

import asyncio
import base64
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager, contextmanager
import contextvars
from dataclasses import dataclass, field, replace
from functools import lru_cache, wraps
import hashlib
import hmac
import itertools
from importlib.metadata import PackageNotFoundError, version
import json
import marshal
from pathlib import Path
import queue
import re
import sys
import threading
import time
from typing import Any, AsyncGenerator, AsyncIterator, Awaitable, Callable, Generator, Iterator, cast
import uuid

import httpx
from flops_agent.crypto import aes_gcm_encrypt, aes_gcm_decrypt
from flops_agent.entities.contracts import FinishStreamChunk, StreamChunk
from agent.crypto_system.crypto_context import get_active_kconv
from .request_capture_store import (CaptureStore, MAX_BODY_BYTES, SCHEMA_VERSION, user_wrapped_key_envelope,
                                   capture_encoding, AGENT_ENCODING, ENCRYPTED_ENCODING, PLAINTEXT_ENCODING)

CAPTURE_KWARG = "_flops_request_capture"
PROJECTION_RECORD_VERSION = "final-http-body-v1"
_scope: contextvars.ContextVar[CaptureContext | None] = contextvars.ContextVar("capture_scope", default=None)
_attempt: contextvars.ContextVar[Attempt | None] = contextvars.ContextVar("capture_http_attempt", default=None)
_SECRET_FIELDS = frozenset(("authorization", "proxy_authorization", "api_key", "apikey", "x_api_key", "x_goog_api_key", "access_token",
                            "refresh_token", "cookie", "cookies", "client_secret", "password", "k_conv_wire", "k_agent_wire", "k_conv_b64",
                            "token", "id_token", "session_token", "secret_key", "private_key", "credentials",
                            "k_agent_b64", "set_cookie", "x_auth_token"))


@dataclass(frozen=True)
class CaptureContext:
    user_id: str
    conversation_id: str
    model: str
    run_id: str | None = None
    request_id: str | None = None
    step: int | None = None
    runner_attempt: int | None = None
    retry: int | None = None
    purpose: str = "main"
    projection: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())
    key_envelope: str | None = field(default=None, repr=False)
    operation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    attempts: Iterator[int] = field(default_factory=lambda: itertools.count(1), repr=False, compare=False)
    force_encrypted: bool = False
    authorized: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    agent_scope: dict[str, Any] | None = None

    def allows_capture(self) -> bool:
        try:
            return (self.authorized is None or self.authorized()) and (
                self.agent_scope is None or agent_capture_authorized(self.user_id, self.conversation_id, self.agent_scope, self.run_id)
            )
        except Exception:
            return False


def agent_capture_authorized(user: str, conversation: str, marker: Any, run_id: str | None) -> bool:
    from agent.conversation_system.agent_run_crypto import authorized_receipt
    from agent.conversation_system.protected_reply import RunAuthorization
    from infra.redis_clients import redis_client_user

    if not isinstance(marker, dict) or not run_id:
        return False
    scope = cast(dict[str, Any], marker)
    values = tuple(scope.get(name) for name in ("agent_id", "binding_revision", "agent_key_revision"))
    receipt = scope.get("receipt_event_id")
    if (scope.get("v") != 1 or scope.get("run_id") != run_id
            or not all(isinstance(value, str) and value for value in values)
            or (receipt is not None and not isinstance(receipt, str))):
        return False
    auth = RunAuthorization(user, conversation, cast(tuple[str, str, str], values))
    return auth.authorized(redis_client_user) and (receipt is None or authorized_receipt(auth, receipt))


_CONTROL_CACHE: dict[tuple[str, str, str], tuple[tuple[int, int, int, int], dict[str, Any] | None]] = {}


def _capture_db_stamp(path: Any) -> tuple[int, int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    wal = path.with_name(path.name + "-wal")
    try:
        wst = wal.stat()
        wal_ns, wal_sz = wst.st_mtime_ns, wst.st_size
    except OSError:
        wal_ns, wal_sz = 0, 0
    return (st.st_mtime_ns, st.st_size, wal_ns, wal_sz)


def _cached_control(user_id: str, conversation_id: str) -> dict[str, Any] | None:
    store = CaptureStore()
    stamp = _capture_db_stamp(store.path)
    if stamp is None:
        return None
    key = (str(store.path), user_id, conversation_id)
    cached = _CONTROL_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    control = store.control(user_id, conversation_id)
    if len(_CONTROL_CACHE) > 2048:
        _CONTROL_CACHE.clear()
    _CONTROL_CACHE[key] = (stamp, control)
    return control


def owner_control(context: CaptureContext, *, active_only: bool = False) -> dict[str, Any] | None:
    from agent.conversation_system.protected_reply import active_run_authorization

    authorization = active_run_authorization.get()
    if context.agent_scope is None and authorization is not None and (context.user_id, context.conversation_id) == (
        authorization.account_id, authorization.conversation_id,
    ):
        # Never fall through to an ordinary encoding for a protected run.
        return None
    try:
        if active_only:
            control = CaptureStore().active_control(context.user_id, context.conversation_id)
        else:
            control = _cached_control(context.user_id, context.conversation_id)
        return control if CaptureStore.active(control) and context.allows_capture() else None
    except Exception:
        _writer.note(json.dumps([context.user_id, context.conversation_id]), "control_read_error")
        return None


def auxiliary_control(context: CaptureContext) -> dict[str, Any] | None:
    if context.agent_scope is not None:
        from agent.conversation_system.agent_run_crypto import active_agent_run_crypto

        crypto = active_agent_run_crypto.get()
        if crypto is None or crypto.marker != context.agent_scope:
            return None
    elif (context.force_encrypted or capture_encoding(context.user_id) != PLAINTEXT_ENCODING) and get_active_kconv() is None:
        return None
    return owner_control(context, active_only=True)


def auxiliary_origin(user: str, conversation: str, run: str, request: str,
                     key_envelope: str | None = None, *, encrypted: bool = False) -> CaptureContext | None:
    from agent.conversation_system.agent_run_crypto import active_agent_run_crypto
    from agent.conversation_system.protected_reply import active_run_authorization

    if not (user and conversation and run):
        return None
    crypto = active_agent_run_crypto.get()
    auth = active_run_authorization.get()
    marker = None
    if crypto is not None and (crypto.authorization.account_id, crypto.authorization.conversation_id,
                               crypto.run_id) == (user, conversation, run):
        marker = crypto.marker
    # Incomplete protected scope must never fall through to plaintext capture.
    if (auth is not None or crypto is not None) and marker is None:
        return None
    return CaptureContext(
        user, conversation, "", run_id=run, request_id=request,
        key_envelope=key_envelope, agent_scope=marker,
        force_encrypted=encrypted or get_active_kconv() is not None,
    )


@contextmanager
def scope(context: CaptureContext | None) -> Generator[None, None, None]:
    token = _scope.set(context)
    try:
        yield
    finally:
        _scope.reset(token)


def _runner_context(runner: Any, purpose: str = "main") -> CaptureContext:
    from agent.conversation_system.agent_run_crypto import active_agent_run_crypto

    crypto = active_agent_run_crypto.get()
    meta = runner.session.meta
    projection = {key: meta.get(key) for key in ("active_context_summary_id", "context_usage_snapshot") if key in meta}
    policy_trace = getattr(runner, "_context_policy_trace", None)
    if policy_trace:
        projection["context_policy_v1"] = dict(policy_trace)
    elif meta.get("context_projection_state_v1"):
        from flops_agent.engine.stable_compaction import trace
        projection["context_policy_v1"] = trace(meta["context_projection_state_v1"])
    else:
        projection["context_policy_v1"] = {"strategy_version": "unknown/legacy"}
    return CaptureContext(user_id=runner.user_id, conversation_id=runner.conversation_id,
                          model=runner.model_for_user or "", run_id=runner.chat_run_id or None,
                          request_id=runner.request_id, step=runner.step + 1,
                          runner_attempt=getattr(runner, "_attempt_serial", None),
                          retry=getattr(runner, "_step_retry_count", None), purpose=purpose, projection=projection,
                          agent_scope=crypto.marker if crypto else None,
                          key_envelope=meta.get("k_conv_blob") if isinstance(meta.get("k_conv_blob"), str) else None)


def capture_build_request(function: Callable[..., Any]) -> Any:
    @wraps(function)
    async def wrapped(runner: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            context = _runner_context(runner) if CaptureStore().path.exists() else None
        except Exception:
            context = None
        enabled = context is not None and owner_control(context) is not None
        with scope(context if enabled else None):
            result = await function(runner, *args, **kwargs)
        if enabled:
            # Read counters when the actual attempt starts; retries reuse kwargs.
            # The projection belongs to this body even if a later step advances the runner.
            projection = dict(_runner_context(runner).projection)
            result[CAPTURE_KWARG] = lambda: replace(_runner_context(runner), projection=projection)
        return result
    return wrapped


_compaction_origin: contextvars.ContextVar[tuple[str, str | None, int] | None] = (
    contextvars.ContextVar("compaction_origin", default=None)
)


def compaction_origin(redis_key: str) -> dict[str, str | int]:
    """Return runner correlation independently of body capture authorization."""
    origin = _compaction_origin.get()
    if origin is None or origin[0] != redis_key:
        return {}
    _, run_id, step = origin
    return {"step": step, **({"run_id": run_id} if run_id else {})}


def capture_compaction_schedule(function: Callable[..., Any]) -> Any:
    @wraps(function)
    async def wrapped(runner: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            context = _runner_context(runner, "context_summary") if CaptureStore().path.exists() else None
        except Exception:
            context = None
        token = _compaction_origin.set((
            f"conversation:{runner.user_id}:{runner.conversation_id}", runner.chat_run_id or None, runner.step + 1
        ))
        try:
            with scope(context if context and owner_control(context) else None):
                return await function(runner, *args, **kwargs)
        finally:
            _compaction_origin.reset(token)
    return wrapped


@contextmanager
def summary_scope(
    *,
    redis_key: str,
    request_id: str,
    model: str,
    projection: dict[str, Any] | None = None,
    key_envelope: str | None = None,
) -> Generator[None, None, None]:
    parts = redis_key.split(":", 2)
    inherited = _scope.get()
    if len(parts) != 3 or parts[0] != "conversation":
        with scope(None):
            yield
        return
    user, conversation = parts[1:]
    same = inherited is not None and (inherited.user_id, inherited.conversation_id) == (user, conversation)
    resolved_envelope = key_envelope if key_envelope is not None else (inherited.key_envelope if same and inherited else None)
    context = CaptureContext(user, conversation, model,
                             inherited.run_id if same and inherited else None, request_id,
                             inherited.step if same and inherited else None, purpose="context_summary",
                             projection=projection or (inherited.projection if same and inherited else {}),
                             key_envelope=resolved_envelope)
    with scope(context if owner_control(context) else None):
        yield


def capture_completion(function: Callable[..., Any]) -> Any:
    @wraps(function)
    async def wrapped(instance: Any, **kwargs: Any) -> AsyncIterator[Any]:
        factory = kwargs.pop(CAPTURE_KWARG, None)
        try:
            context = factory() if callable(factory) else None
        except Exception:
            context = None
        if not isinstance(context, CaptureContext):
            context = None
        if context is None and _scope.get() is None:
            return await function(instance, **kwargs)
        with scope(context):
            stream = await function(instance, **kwargs)

        async def iterate() -> AsyncIterator[Any]:
            iterator = stream.__aiter__()
            try:
                while True:
                    with scope(context):
                        try:
                            chunk = await iterator.__anext__()
                        except StopAsyncIteration:
                            break
                    yield chunk
            finally:
                with scope(context):
                    close = getattr(stream, "aclose", None)
                    if callable(close):
                        await cast(Callable[[], Awaitable[Any]], close)()
        return iterate()
    return wrapped


def note_unsupported() -> None:
    if _attempt.get() is not None:
        return  # The scoped recommendation client has a final HTTP hook.
    try:
        context = _scope.get()
        control = owner_control(context) if context else None
        if control:
            _writer.note(str(control["capture_id"]), "unsupported_litellm_transport")
    except Exception:
        pass


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _aad(record: dict[str, Any], part: str) -> bytes:
    # Encryption format v1 is independent of the evolving SQLite schema version.
    if record.get("encoding") == AGENT_ENCODING:
        return _json(["flops-request-capture", AGENT_ENCODING, record["user_id"], record["conversation_id"],
                      record["capture_id"], record["attempt_id"], record["agent_scope"], part])
    return _json(["flops-request-capture", 1, record["user_id"], record["conversation_id"],
                  record["capture_id"], record["attempt_id"], part])


def decrypt_record(record: dict[str, Any], key: bytes) -> tuple[bytes, dict[str, Any]]:
    """Offline/authorized analysis only. Does not fetch or persist any key."""
    body = aes_gcm_decrypt(record["payload_ciphertext"], key, aad=_aad(record, "body"))
    context = json.loads(aes_gcm_decrypt(record["context_ciphertext"], key, aad=_aad(record, "context")))
    return body, cast(dict[str, Any], context)


def read_record(record: dict[str, Any], key: bytes | None = None) -> tuple[bytes, dict[str, Any]]:
    """Read an explicitly encoded body without fetching any key or printing text."""
    encoding = record.get("encoding", ENCRYPTED_ENCODING)
    if encoding == PLAINTEXT_ENCODING:
        body = bytes(record["payload_plaintext"])
        if hashlib.sha256(body).hexdigest() != record["body_sha256"] or len(body) != record["body_bytes"]:
            raise ValueError("capture plaintext integrity mismatch")
        return body, cast(dict[str, Any], json.loads(record["context_plaintext"]))
    if encoding not in (ENCRYPTED_ENCODING, AGENT_ENCODING):
        raise ValueError("unsupported capture encoding")
    if key is None:
        raise ValueError("legacy ciphertext requires an already authorized conversation key")
    return decrypt_record(record, key)


@lru_cache(maxsize=1)
def build_identity() -> dict[str, Any]:
    # Hashes only: configuration credentials and source contents never enter DB.
    root = Path(__file__).resolve().parents[3]
    names = ("server.py", "backend/agent/llm_system/responses_backend.py", "backend/agent/llm_system/codex_stream.py",
             "backend/agent/llm_system/siwc_stream.py", "backend/agent/llm_system/request_capture.py",
             "backend/agent/llm_system/request_capture_store.py", "backend/agent/conversation_system/flops_runner.py",
             "backend/agent/conversation_system/compress.py", "backend/flops_agent/src/flops_agent/engine/compaction.py",
             "backend/agent/llm_system/prompts.py", "backend/agent/llm_system/wire_prep.py",
             "backend/agent/llm_system/responses_metadata.py", "backend/agent/tools/chat_toolset.py",
             "backend/flops_agent/src/flops_agent/tools/registry.py",
             "backend/flops_agent/src/flops_agent/engine/stable_compaction.py",
             "backend/agent/conversation_system/context_policy.py",
             "backend/agent/conversation_system/data/context_policy.py")
    files = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in names if (root / name).is_file()}
    head = "unknown"
    git = root / ".git"
    if git.is_dir():
        value = (git / "HEAD").read_text().strip()
        if value.startswith("ref: "):
            ref = git / value[5:]
            if ref.is_file():
                value = ref.read_text().strip()
        if re.fullmatch(r"[0-9a-f]{40}", value):
            head = value
    code: dict[str, str] = {}
    for module_name, function_name in (("agent.llm_system.responses_backend", "build_responses_payload"),
                                       ("agent.conversation_system.compress", "_projection_config"),
                                       ("agent.conversation_system.context_policy", "compact"),
                                       ("flops_agent.engine.stable_compaction", "project"),
                                       ("flops_agent.engine.stable_compaction", "next_generation")):
        function = getattr(sys.modules.get(module_name), function_name, None)
        if callable(function) and hasattr(function, "__code__"):
            code[module_name + "." + function_name] = hashlib.sha256(marshal.dumps(function.__code__)).hexdigest()
    dependencies: dict[str, str] = {}
    for package in ("httpx", "litellm", "openai", "cryptography", "flops-agent"):
        try:
            dependencies[package] = version(package)
        except PackageNotFoundError:
            dependencies[package] = "unknown"
    identity = {"schema_version": SCHEMA_VERSION, "projection_record_version": PROJECTION_RECORD_VERSION,
                "git_head": head, "source_sha256_at_first_capture": files, "loaded_code_sha256": code,
                "python": sys.version.split()[0], "dependencies": dependencies}
    framework_module = sys.modules.get("flops_agent.engine.stable_compaction")
    if framework_module is not None:
        identity["context_framework_source"] = str(getattr(framework_module, "__file__", "unknown"))
        identity["context_strategy_implementation"] = getattr(framework_module, "STRATEGY_VERSION", "unknown")
    return {**identity, "build_id": hashlib.sha256(_json(identity)).hexdigest()}


def projection_config() -> dict[str, Any]:
    import config
    import os
    result: dict[str, Any] = {}
    allowed = {"FLOPS_CONTEXT_PROJ_RECENCY_GRADING", "FLOPS_CONTEXT_PROJ_RECENT_TOOL_FULL_COUNT",
               "FLOPS_CONTEXT_PROJ_RECENT_TOOL_MAX_CHARS", "FLOPS_CONTEXT_PROJ_TOOL_STUB_AFTER_COUNT",
               "FLOPS_CONTEXT_PROJ_TOOL_STUB_MIN_CHARS", "FLOPS_CONTEXT_PROJ_RECENT_IMAGE_KEEP",
               "FLOPS_TOOL_SOFT_TRIM_ENABLED", "FLOPS_TOOL_SOFT_TRIM_MAX_CHARS", "FLOPS_TOOL_SOFT_TRIM_HEAD_CHARS",
               "FLOPS_TOOL_SOFT_TRIM_TAIL_CHARS", "FLOPS_TOOL_SOFT_TRIM_EXEMPT_TOOLS", "FLOPS_TOK_CJK_CHARS_PER_TOKEN",
               "FLOPS_TOK_LATIN_CHARS_PER_TOKEN", "FLOPS_TOK_IMAGE_TOKENS", "FLOPS_TOK_SAFETY_MARGIN", "FLOPS_TOK_GLOBAL_CALIBRATION"}
    for name in sorted(allowed):
        if name in dir(config) or name in os.environ:
            value = getattr(config, name, None)
            if isinstance(value, (str, bool, int, float)):
                result[name] = value
            if name in os.environ:
                result[name + ":env"] = os.environ[name]
    return result


_REDACTED = "[redacted credential]"
_DIAGNOSTIC_ENVELOPE = re.compile(r"flops-diag:v1:([A-Za-z0-9+/_=-]{80,})")
_CREDENTIAL_TEXT = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}|\bsk-[A-Za-z0-9_-]{20,}"
    r"|\bAIza[0-9A-Za-z_-]{20,}"
    r"|\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{16,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|[?&](?:access_token|api_key|token|auth|signature|x-amz-signature|q-signature)="
)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"""(?i)(?<![\w-])(?:%s)["']?\s*[:=]\s*["']?\S"""
    % "|".join(sorted(key.replace("_", "[-_]") for key in _SECRET_FIELDS))
)


def _credential_field(key: str) -> bool:
    return key.lower().replace("-", "_") in _SECRET_FIELDS


def _credential_text(value: str, secrets: tuple[str, ...]) -> bool:
    if any(secret in value for secret in secrets) or _CREDENTIAL_TEXT.search(value):
        return True
    for match in _DIAGNOSTIC_ENVELOPE.finditer(value):
        try:
            descriptor = json.loads(base64.b64decode(match.group(1), validate=True))
            if not isinstance(descriptor, dict) or any(_credential_field(key) for key in cast(dict[str, Any], descriptor)):
                return True
        except (ValueError, UnicodeError, RecursionError):
            return True
    return False


def _tool_schema_properties(path: tuple[str, ...]) -> tuple[bool, bool]:
    """Recognize declared properties via schema keywords, never via arbitrary data."""
    if len(path) < 3 or path[0] != "tools" or not path[1].isdecimal():
        return False, False
    tail = path[2:]
    if tail[:2] == ("function", "parameters"):
        tail = tail[2:]
    elif tail[0] in {"parameters", "input_schema"}:
        tail = tail[1:]
    else:
        return False, False
    sensitive = False
    while tail:
        field, rest = tail[0], tail[1:]
        if field in {"properties", "$defs", "definitions", "patternProperties"}:
            if not rest:
                return field == "properties", sensitive
            sensitive = sensitive or field == "properties" and _credential_field(rest[0])
            tail = rest[1:]
        elif field in {"items", "additionalProperties", "not", "if", "then", "else", "contains"}:
            tail = rest
        elif field in {"oneOf", "anyOf", "allOf", "prefixItems"} and rest and rest[0].isdecimal():
            tail = rest[1:]
        else:
            break
    return False, sensitive


class _Uninspectable(ValueError):
    pass


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _Uninspectable
        result[key] = value
    return result


def _redact_credentials(value: Any, secrets: tuple[str, ...], reasons: set[str],
                        depth: int = 0, path: tuple[str, ...] = ()) -> Any:
    if depth > 80:
        raise _Uninspectable
    if isinstance(value, dict):
        declarations, sensitive = _tool_schema_properties(path)
        output: dict[str, Any] = {}
        for name, item in cast(dict[str, Any], value).items():
            if _credential_text(name, secrets) or _CREDENTIAL_ASSIGNMENT.search(name):
                reasons.add("credential_key")
                continue
            if (_credential_field(name) and (not declarations or not isinstance(item, dict))
                or sensitive and name in {"default", "const", "enum", "examples", "example"}):
                reasons.add("credential_field")
                output[name] = _REDACTED
                continue
            output[name] = _redact_credentials(item, secrets, reasons, depth + 1, (*path, name))
        return output
    if isinstance(value, list):
        return [_redact_credentials(item, secrets, reasons, depth + 1, (*path, str(index)))
                for index, item in enumerate(cast(list[Any], value))]
    if isinstance(value, str):
        if _credential_text(value, secrets):
            reasons.add("credential_text")
            return _REDACTED
        if value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value, object_pairs_hook=_unique_object)
            except _Uninspectable:
                reasons.add("opaque_json")
                return _REDACTED
            except RecursionError:
                raise _Uninspectable from None
            except ValueError:
                pass
            else:
                cleaned = _redact_credentials(decoded, secrets, reasons, depth + 1)
                return value if cleaned == decoded else _json(cleaned).decode("utf-8")
        if _CREDENTIAL_ASSIGNMENT.search(value):
            reasons.add("credential_text")
            return _REDACTED
    return value


def _plaintext_body_authorized(raw: bytes) -> bool:
    from .request_log import contains_wait_site_data

    return not contains_wait_site_data(json.loads(raw, object_pairs_hook=_unique_object))


def safe_usage(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    allowed = {"input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens", "cached_tokens",
               "cache_read_input_tokens", "cache_creation_input_tokens", "cache_write_tokens", "reasoning_tokens",
               "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "ttl_30m_tokens", "ttl_12h_tokens"}
    nested = {"input_tokens_details", "output_tokens_details", "prompt_tokens_details", "completion_tokens_details", "cache_write_tokens_details"}
    result: dict[str, Any] = {}
    for key, item in cast(dict[str, Any], value).items():
        if key in allowed and isinstance(item, int) and not isinstance(item, bool) and item >= 0:
            result[key] = item
        elif key in nested and isinstance(item, dict):
            result[key] = safe_usage(item)
    return result


def usage_columns(usage: dict[str, Any]) -> dict[str, Any]:
    details = cast(dict[str, Any], usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {})
    return {
        "input_tokens": usage.get("input_tokens", usage.get("prompt_tokens")),
        "output_tokens": usage.get("output_tokens", usage.get("completion_tokens")),
        "cached_tokens": details.get("cached_tokens", usage.get("cached_tokens",
            usage.get("cache_read_input_tokens", usage.get("prompt_cache_hit_tokens")))),
    }


def defer_auxiliary(task: Callable[[], None], size: int) -> bool:
    return _writer.submit("auxiliary", task, None, "auxiliary", size)


def defer_auxiliary_metadata(task: Callable[[], None]) -> bool:
    return _metadata_writer.submit("auxiliary", task, None, "auxiliary_metadata")


class _Writer:
    def __init__(self, *, max_jobs: int = 8) -> None:
        self.jobs: queue.Queue[tuple[str, Any, Any, str]] = queue.Queue(maxsize=max_jobs)
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.bytes = 0
        self.counts: OrderedDict[str, Counter[str]] = OrderedDict()

    def note(self, capture_id: str, reason: str) -> None:
        with self.lock:
            if capture_id not in self.counts:
                self.counts[capture_id] = Counter()
            self.counts[capture_id][reason] += 1
            if len(self.counts) > 128:
                self.counts.popitem(last=False)

    def counters(self, capture_id: str) -> dict[str, int]:
        with self.lock:
            return dict(self.counts.get(capture_id, {}))

    def skip(self, capture_id: str, reason: str) -> None:
        self.note(capture_id, reason)
        # Bounded, best effort metadata only. A full queue still has the in-memory
        # counter; do not recursively enqueue failure notifications.
        try:
            self.submit("skip", reason, None, capture_id)
        except Exception:
            self.note(capture_id, "skip_counter_error")

    def submit(self, kind: str, value: Any, extra: Any, capture_id: str, size: int = 0) -> bool:
        with self.lock:
            if self.bytes + size > 32 * 1024 * 1024 or self.jobs.full():
                accepted = False
            else:
                self.bytes += size
                self.jobs.put_nowait((kind, value, (extra, size), capture_id))
                if self.thread is None or not self.thread.is_alive():
                    self.thread = threading.Thread(target=self._run, name="llm-capture-writer", daemon=True)
                    self.thread.start()
                accepted = True
        if not accepted:
            self.note(capture_id, "queue_full")
        return accepted

    def _run(self) -> None:
        while True:
            try:
                kind, value, bundle, capture_id = self.jobs.get(timeout=1)
            except queue.Empty:
                with self.lock:
                    if self.jobs.empty():
                        self.thread = None
                        return
                continue
            extra, size = bundle
            try:
                store = CaptureStore()
                if kind == "auxiliary":
                    value()
                elif kind == "start":
                    build, context = extra
                    if context.allows_capture():
                        self.note(capture_id, store.start(value, build))
                elif kind == "skip":
                    store.note_skip(capture_id, value)
                else:
                    result, context = extra
                    if not context.allows_capture():
                        result = {**result, "outcome": "authorization_lost", "terminal": None,
                                  "usage_json": None, "input_tokens": None, "cached_tokens": None,
                                  "output_tokens": None}
                    store.finish(value, result, require_active=(
                        context.purpose != "title" and not context.purpose.startswith("memory_") and (
                            context.purpose == "reply_recommendation" or context.agent_scope is not None
                        )
                    ))
            except Exception:
                self.note(capture_id, "storage_error")
            finally:
                with self.lock:
                    self.bytes -= size
                self.jobs.task_done()


_writer = _Writer()
_metadata_writer = _Writer(max_jobs=128)


def counters(capture_id: str, user: str = "", conversation: str = "") -> dict[str, int]:
    result = _writer.counters(capture_id)
    result.update(_writer.counters(json.dumps([user, conversation])))
    return result


class Attempt:
    def __init__(self, context: CaptureContext, control: dict[str, Any], backend: str):
        self.context, self.control, self.backend = context, control, backend
        self.id = uuid.uuid4().hex
        self.http_attempt = next(context.attempts)
        self.started = time.monotonic()
        self.observed_at = time.time()
        self.sent = self.started
        self.accepted = False
        self.usage: dict[str, Any] = {}
        self.result: dict[str, Any] = {"outcome": "stream_closed", "terminal": None, "first_event_ms": None, "http_status": None}

    async def request(self, request: httpx.Request, *, observed_at: float | None = None,
                      final: bool = False) -> None:
        try:
            self.started = time.monotonic()
            self.observed_at = observed_at if observed_at is not None else time.time()
            control = self.control
            # Writer rechecks disable/generation/limits atomically before insert.
            if not CaptureStore.active(control):
                return
            if (self.context.authorized is not None or self.context.agent_scope is not None) and not await asyncio.to_thread(self.context.allows_capture):
                return
            marker = self.context.agent_scope
            agent_key: bytes | None = None
            if marker is not None:
                from agent.conversation_system.agent_run_crypto import active_agent_run_crypto

                crypto = active_agent_run_crypto.get()
                if (crypto is None or crypto.marker != marker or
                    (crypto.authorization.account_id, crypto.authorization.conversation_id) !=
                    (self.context.user_id, self.context.conversation_id)):
                    return
                encoding, key = AGENT_ENCODING, crypto.derive_key("request-capture")
                agent_key = crypto.agent_key
            else:
                encoding = ENCRYPTED_ENCODING if self.context.force_encrypted else capture_encoding(self.context.user_id)
                key = None if encoding == PLAINTEXT_ENCODING else get_active_kconv()
            if encoding != PLAINTEXT_ENCODING and key is None:
                _writer.skip(str(control["capture_id"]), "missing_conversation_key")
                return
            raw = request.content  # Final HTTPX serialization; the outgoing request stays untouched.
            if len(raw) > MAX_BODY_BYTES:
                _writer.skip(str(control["capture_id"]), "body_too_large")
                return
            if encoding == PLAINTEXT_ENCODING:
                try:
                    authorized = await asyncio.to_thread(_plaintext_body_authorized, raw)
                except (ValueError, RecursionError):
                    _writer.skip(str(control["capture_id"]), "uninspectable_payload")
                    return
                if not authorized:
                    _writer.skip(str(control["capture_id"]), "external_wait_site_data")
                    return
            secret_values: set[str] = set()
            for secret in (agent_key, key if encoding == ENCRYPTED_ENCODING else None):
                if secret is not None:
                    secret_values.update((
                        base64.b64encode(secret).decode("ascii").rstrip("="),
                        base64.urlsafe_b64encode(secret).decode("ascii").rstrip("="),
                    ))
            for header, value in request.headers.items():
                if not value or not _credential_field(header):
                    continue
                secret_values.add(value)
                scheme, _, credential = value.partition(" ")
                if scheme.lower() in {"bearer", "basic"} and credential:
                    secret_values.add(credential)
                if header == "cookie":
                    secret_values.update(pair.partition("=")[2].strip() for pair in value.split(";"))
            secret_values.discard("")
            secrets = tuple(secret_values)
            build = build_identity()
            context = self.context
            record: dict[str, Any] = {"attempt_id": self.id, "capture_id": control["capture_id"],
                "user_id": context.user_id, "conversation_id": context.conversation_id,
                "run_id": context.run_id, "request_id": context.request_id, "step": context.step,
                "runner_attempt": context.runner_attempt, "retry": context.retry, "purpose": context.purpose,
                "operation_id": context.operation_id, "http_attempt": self.http_attempt,
                "model": context.model, "backend": self.backend, "build_id": build["build_id"],
                "key_envelope": (user_wrapped_key_envelope(context.key_envelope) or control.get("key_envelope"))
                if encoding == ENCRYPTED_ENCODING else None,
                "agent_scope": _json(marker).decode("utf-8") if marker is not None else None,
                "observed_at": self.observed_at, "outcome": "pending", "body_bytes": len(raw),
                "encoding": encoding,
                "body_hmac": hmac.new(key, b"capture-body-v1\0" + raw, hashlib.sha256).hexdigest() if key is not None else "",
                "body_sha256": hashlib.sha256(raw).hexdigest() if key is None else None}
            affinity = {name: (hmac.new(key, request.headers[name].encode(), hashlib.sha256).hexdigest() if key is not None
                              else hashlib.sha256(request.headers[name].encode()).hexdigest())
                        for name in ("session-id", "thread-id") if name in request.headers}
            private_context = {"projection": context.projection, "config": projection_config(),
                               "affinity_hmac": affinity, "endpoint_host": request.url.host,
                               "affinity_digest_algorithm": "hmac-sha256" if key is not None else "sha256",
                               "method": request.method, "wire_encoding": "httpx-request-content",
                               "pre_encryption_ms": (time.monotonic() - self.started) * 1000}
            try:
                context_redactions: set[str] = set()
                private_context = _redact_credentials(private_context, secrets, context_redactions)
            except _Uninspectable:
                _writer.skip(str(control["capture_id"]), "uninspectable_context")
                return
            private_context["config_sha256"] = hashlib.sha256(_json(private_context["config"])).hexdigest()
            if context_redactions:
                private_context["context_redactions"] = sorted(context_redactions)
            record["payload_ciphertext"] = aes_gcm_encrypt(raw, key, aad=_aad(record, "body")) if key is not None else b""
            record["context_ciphertext"] = aes_gcm_encrypt(_json(private_context), key, aad=_aad(record, "context")) if key is not None else b""
            record["payload_plaintext"] = raw if key is None else None
            record["context_plaintext"] = _json(private_context) if key is None else None
            record["encrypted_bytes"] = (len(record["payload_ciphertext"]) + len(record["context_ciphertext"])
                                         + len(record["key_envelope"] or ""))
            record["stored_bytes"] = record["encrypted_bytes"] + len(record["payload_plaintext"] or b"") + len(record["context_plaintext"] or b"")
            writer_context = replace(context, projection={}, key_envelope=None)
            if final:
                # Auxiliary requests arrive here after network and stream observation.
                # Insert the body and final metadata atomically under the live control.
                if not context.allows_capture():
                    return
                record.update(self.result, usage_json=json.dumps(self.usage) if self.usage else None,
                              **usage_columns(self.usage))
                status = CaptureStore().start(record, build)
                self.accepted = status == "recorded"
                _writer.note(str(control["capture_id"]), status)
            else:
                self.accepted = _writer.submit("start", record, (build, writer_context), str(control["capture_id"]), record["stored_bytes"])
        except Exception:
            _writer.skip(str(self.control["capture_id"]), "capture_error")
        finally:
            self.sent = time.monotonic()
            if observed_at is None:
                self.result["send_ready_at"] = time.time()
            self.result["capture_overhead_ms"] = (self.sent - self.started) * 1000

    async def response(self, response: httpx.Response) -> None:
        self.result["http_status"] = response.status_code
        self.result["headers_ms"] = (time.monotonic() - self.sent) * 1000

    def event(self, event: dict[str, Any]) -> None:
        if self.result["first_event_ms"] is None:
            self.result["first_event_ms"] = (time.monotonic() - self.sent) * 1000
        kind = event.get("type")
        response = event.get("response")
        if isinstance(response, dict):
            usage = safe_usage(cast(dict[str, Any], response).get("usage"))
            if usage:
                self.usage = usage
        if kind in ("response.completed", "response.incomplete", "response.failed"):
            self.result["terminal"] = kind
            self.result["outcome"] = str(kind).split(".", 1)[1]

    def finish(self) -> None:
        if not self.accepted:
            return
        usage = self.usage
        self.result.update(finished_at=time.time(), duration_ms=(time.monotonic() - self.started) * 1000,
                           usage_json=json.dumps(usage) if usage else None, **usage_columns(usage))
        _writer.submit("finish", self.id, (self.result, replace(self.context, projection={}, key_envelope=None)), str(self.control["capture_id"]))


def http_options() -> dict[str, Any]:
    attempt = _attempt.get()
    return {"event_hooks": {"request": [attempt.request], "response": [attempt.response]}} if attempt else {}


@asynccontextmanager
async def capture_recommendation_chat() -> AsyncGenerator[Callable[[StreamChunk], None], None]:
    context = _scope.get()
    control = await asyncio.to_thread(owner_control, context) if context and context.purpose == "reply_recommendation" else None
    attempt = Attempt(context, control, "chat_completions") if context and control else None

    def observe(chunk: StreamChunk) -> None:
        if attempt is None:
            return
        if attempt.result["first_event_ms"] is None:
            attempt.result["first_event_ms"] = (time.monotonic() - attempt.sent) * 1000
        if isinstance(chunk, FinishStreamChunk):
            usage = safe_usage(chunk.usage)
            if usage:
                attempt.usage = usage
            if chunk.reason:
                attempt.result.update(terminal=chunk.reason if chunk.reason in {
                    "stop", "tool_calls", "function_call", "length", "content_filter",
                } else "other", outcome="completed")

    token = _attempt.set(attempt)
    try:
        yield observe
    except asyncio.CancelledError:
        if attempt:
            attempt.result["outcome"] = "cancelled"
        raise
    except Exception:
        if attempt:
            attempt.result["outcome"] = "error"
        raise
    finally:
        _attempt.reset(token)
        if attempt:
            try:
                attempt.finish()
            except Exception:
                _writer.note(str(attempt.control["capture_id"]), "finish_capture_error")


def capture_responses_events(function: Callable[..., Any]) -> Any:
    @wraps(function)
    async def wrapped(payload: dict[str, Any], access_token: str, config: Any) -> AsyncIterator[dict[str, Any]]:
        context = _scope.get()
        control = (await asyncio.to_thread(owner_control, context) if context and (context.authorized is not None or context.agent_scope is not None)
                   else owner_control(context) if context else None)
        attempt = Attempt(context, control, config.name) if context and control else None
        stream = function(payload, access_token, config)
        try:
            while True:
                token = _attempt.set(attempt)
                try:
                    event = await stream.__anext__()
                except StopAsyncIteration:
                    break
                finally:
                    _attempt.reset(token)
                if attempt:
                    try:
                        attempt.event(event)
                    except Exception:
                        _writer.note(str(attempt.control["capture_id"]), "event_capture_error")
                yield event
        except asyncio.CancelledError:
            if attempt:
                attempt.result["outcome"] = "cancelled"
            raise
        except GeneratorExit:
            if attempt and attempt.result["terminal"] is None:
                attempt.result["outcome"] = "closed_early"
            raise
        except Exception:
            if attempt:
                attempt.result["outcome"] = "error"
            raise
        finally:
            try:
                await stream.aclose()
            finally:
                if attempt:
                    try:
                        attempt.finish()
                    except Exception:
                        _writer.note(str(attempt.control["capture_id"]), "finish_capture_error")
    return wrapped
