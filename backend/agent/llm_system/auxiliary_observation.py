"""Observe authorized title/steward HTTP exchanges without changing their transport."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from functools import wraps
import itertools
import json
import logging
from threading import Lock
import time
from types import SimpleNamespace
from typing import Any, AsyncIterator, Generator, Iterator, cast
import uuid
from weakref import ReferenceType, ref

import httpx

from . import request_capture
from .request_capture_store import CaptureStore, MAX_BODY_BYTES

logger = logging.getLogger(__name__)
_EVENT_LIMIT = 2 * 1024 * 1024
_DEFAULT_BASES = {
    "openai": ("OPENAI_BASE_URL", "OPENAI_API_BASE", "https://api.openai.com/v1"),
    "dashscope": ("DASHSCOPE_API_BASE", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    "minimax": ("MINIMAX_API_BASE", "https://api.minimax.io/v1"),
    "deepseek": ("DEEPSEEK_API_BASE", "https://api.deepseek.com/beta"),
    "openrouter": ("OPENROUTER_API_BASE", "https://openrouter.ai/api/v1"),
}
_Endpoint = tuple[str, str, int, bytes]


def _endpoint_key(url: httpx.URL) -> _Endpoint | None:
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo:
        return None
    port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
    return (url.scheme, url.host, port, url.raw_path)


def chat_endpoint(model: str, api_base: Any) -> str | None:
    if _active.get() is None:
        return None
    # Use the SDK's model/provider resolution and secret lookup. The ordered
    # defaults below mirror the pinned Chat Completions branches.
    try:
        import litellm
        from litellm.secret_managers.main import get_secret_str  # pyright: ignore[reportMissingTypeStubs]
        from litellm.types.utils import LlmProviders  # pyright: ignore[reportMissingTypeStubs]
        from litellm.utils import ProviderConfigManager  # pyright: ignore[reportMissingTypeStubs]

        alias = litellm.model_alias_map.get(model, model)
        prefix, separator, _ = alias.partition("/")
        if separator and prefix not in _DEFAULT_BASES:
            return None
        resolved_model, provider, _, resolved_base = litellm.get_llm_provider(
            model=alias, api_base=api_base if isinstance(api_base, str) else None,
        )
        defaults = _DEFAULT_BASES.get(provider)
        if defaults is None:
            return None
        *variables, fallback = defaults
        sdk_base = litellm.api_base if provider in {"openai", "openrouter", "minimax"} else None
        api_base = resolved_base or sdk_base or next(
            (value for name in variables if (value := get_secret_str(name))), fallback,
        )
        url = httpx.URL(api_base)
        if _endpoint_key(url) is None or url.fragment:
            return None
        if provider == "openai":
            # Use the installed SDK's own URL routines without constructing a
            # client. Across releases even the trailing-slash behavior for
            # query-bearing base URLs differs. Only the base_url field is read.
            from openai import _base_client  # pyright: ignore[reportPrivateUsage]

            sdk = cast(Any, _base_client)
            base = sdk.BaseClient._enforce_trailing_slash(None, sdk.URL(api_base))
            prepared = sdk.BaseClient._prepare_url(SimpleNamespace(base_url=base), "/chat/completions")
            target = httpx.URL(str(prepared))
            return str(target) if _endpoint_key(target) is not None and not target.fragment else None
        config = ProviderConfigManager.get_provider_chat_config(
            model=resolved_model, provider=LlmProviders(provider),
        )
        if config is None:
            return None
        endpoint_url = config.get_complete_url(  # pyright: ignore[reportUnknownMemberType]
            api_base=api_base, api_key=None, model=resolved_model,
            optional_params={}, litellm_params={},
        )
        target = httpx.URL(endpoint_url)
        return str(target) if _endpoint_key(target) is not None and not target.fragment else None
    except Exception:
        # An unrecognized SDK configuration cannot authorize observation of a URL.
        return None


@dataclass
class Exchange:
    backend: str
    started_at: float = field(default_factory=time.time)
    status: int | None = None
    finished_at: float | None = None
    outcome: str = "transport_error"
    terminal: str | None = None
    send_evidence: str = "unconfirmed"
    capture_checked_at: float | None = None
    capture_generation: str | None = field(default=None, repr=False)
    sealed: bool = False
    retention_task: asyncio.Task[bool] | None = field(default=None, repr=False)
    request: httpx.Request | None = field(default=None, repr=False)
    usage: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())

    def parse_event(self, payload: bytes) -> None:
        if payload.strip() == b"[DONE]":
            if self.terminal is None:
                self.terminal = "completed"
            return
        try:
            decoded = json.loads(payload)
        except (ValueError, RecursionError):
            return
        if not isinstance(decoded, dict):
            return
        event = cast(dict[str, Any], decoded)
        kind = event.get("type")
        if kind in ("response.failed", "error") or event.get("error"):
            self.terminal = "provider_error"
        elif kind == "response.incomplete":
            self.terminal = "provider_incomplete"
        elif kind in ("response.completed", "message_stop") and self.terminal is None:
            self.terminal = "completed"
        choices = event.get("choices")
        if isinstance(choices, list) and choices and self.terminal is None:
            first = cast(list[Any], choices)[0]
            if isinstance(first, dict) and cast(dict[str, Any], first).get("finish_reason"):
                self.terminal = "completed"
        for obj in (event, event.get("response"), event.get("message")):
            if isinstance(obj, dict):
                for key, value in request_capture.safe_usage(cast(dict[str, Any], obj).get("usage")).items():
                    if isinstance(value, dict) and isinstance(self.usage.get(key), dict):
                        self.usage[key].update(value)
                    else:
                        self.usage[key] = value

    def observe_body(self, response: httpx.Response, *, asynchronous: bool) -> None:
        self.status = response.status_code
        if response.is_redirect:
            self.outcome = "http_redirect"
        elif response.is_error:
            self.outcome = "http_error"
        else:
            self.outcome = "response_unread"
        pending = bytearray()
        is_sse = "text/event-stream" in response.headers.get("content-type", "").lower()
        oversized = False

        event = bytearray()
        line_oversized = False

        def end_line() -> None:
            nonlocal oversized, line_oversized
            blank = not pending or (len(pending) == 1 and pending[0] == 13)
            if not line_oversized and blank:
                if event and not oversized:
                    self.parse_event(bytes(event))
                event.clear()
                oversized = False
            elif line_oversized:
                oversized = True
                event.clear()
            elif not oversized and pending.startswith(b"data:"):
                data = pending[5:].rstrip(b"\r")
                if len(event) + len(data) + 1 <= _EVENT_LIMIT:
                    event.extend(data)
                    event.extend(b"\n")
                else:
                    oversized = True
                    event.clear()
            pending.clear()
            line_oversized = False

        def receive(chunk: bytes) -> None:
            nonlocal oversized, line_oversized
            if not is_sse:
                if not oversized and len(pending) + len(chunk) <= _EVENT_LIMIT:
                    pending.extend(chunk)
                else:
                    pending.clear()
                    oversized = True
                return
            offset = 0
            while offset < len(chunk):
                end = chunk.find(b"\n", offset)
                stop = len(chunk) if end == -1 else end
                if not line_oversized and len(pending) + stop - offset <= _EVENT_LIMIT:
                    pending.extend(chunk[offset:stop])
                else:
                    pending.clear()
                    line_oversized = True
                if end == -1:
                    break
                end_line()
                offset = end + 1

        def ended(outcome: str) -> None:
            self.finished_at = time.time()
            if outcome == "eof":
                if is_sse:
                    if pending or line_oversized:
                        end_line()
                    if event and not oversized:
                        self.parse_event(bytes(event))
                elif not oversized:
                    self.parse_event(bytes(pending))
            pending.clear()
            event.clear()
            if self.outcome in {"http_redirect", "http_error"}:
                return
            if outcome == "eof":
                self.outcome = self.terminal or ("stream_interrupted" if is_sse else "completed")
            elif outcome == "stream_closed" and self.terminal is not None:
                self.outcome = self.terminal
            else:
                self.outcome = outcome

        if response.is_stream_consumed:
            try:
                receive(response.content)
            except httpx.ResponseNotRead:
                ended("stream_closed")
            else:
                ended("eof")
        elif asynchronous:
            async_source = response.aiter_bytes

            async def decoded_async(chunk_size: int | None = None) -> AsyncIterator[bytes]:
                state = "stream_closed"
                try:
                    async for chunk in async_source(chunk_size):
                        receive(chunk)
                        yield chunk
                    state = "eof"
                except asyncio.CancelledError:
                    state = "cancelled"
                    raise
                except Exception:
                    state = "stream_interrupted"
                    raise
                finally:
                    ended(state)

            response.aiter_bytes = decoded_async  # type: ignore[method-assign]
        else:
            source = response.iter_bytes

            def decoded_sync(chunk_size: int | None = None) -> Iterator[bytes]:
                state = "stream_closed"
                try:
                    for chunk in source(chunk_size):
                        receive(chunk)
                        yield chunk
                    state = "eof"
                except Exception:
                    state = "stream_interrupted"
                    raise
                finally:
                    ended(state)

            response.iter_bytes = decoded_sync  # type: ignore[method-assign]


@dataclass
class Observation:
    context: request_capture.CaptureContext
    batch_id: str
    started_at: float = field(default_factory=time.time)
    exchanges: list[Exchange] = field(default_factory=lambda: list[Exchange]())
    outcome: str = "completed"
    finished_at: float = 0.0

    def finish(self) -> None:
        context = self.context
        store = CaptureStore()
        store.initialize()
        marker = json.dumps(context.agent_scope) if context.agent_scope is not None else None
        records: list[tuple[Any, ...]] = []
        exchanges = self.exchanges or [Exchange("", self.started_at, outcome="unobserved")]
        for index, exchange in enumerate(exchanges, 1):
            capture_id = None
            finished_at = exchange.finished_at or self.finished_at
            request = exchange.request
            control = request_capture.auxiliary_control(context) if request is not None else None
            if control is not None and control["capture_id"] == exchange.capture_generation and request is not None:
                capture = request_capture.Attempt(context, control, exchange.backend)
                capture.http_attempt = index
                capture.usage = exchange.usage
                capture.result.update(outcome=exchange.outcome, http_status=exchange.status,
                                      terminal=exchange.terminal, finished_at=finished_at,
                                      duration_ms=max(0.0, finished_at - exchange.started_at) * 1000)
                asyncio.run(capture.request(request, observed_at=exchange.started_at, final=True))
                capture_id = capture.id if capture.accepted else None
            counts = request_capture.usage_columns(exchange.usage)
            records.append((
                context.user_id, context.conversation_id, context.run_id, context.request_id, self.batch_id,
                context.purpose, context.step, context.retry, index if self.exchanges else None,
                context.operation_id, capture_id, int(exchange.capture_generation is not None), context.model, exchange.backend or None,
                exchange.started_at, finished_at, exchange.status, exchange.outcome,
                self.outcome if index == len(exchanges) else None,
                counts["input_tokens"], counts["output_tokens"], counts["cached_tokens"], marker,
                exchange.send_evidence, exchange.capture_checked_at,
            ))
        store.add_auxiliary(records)

    def schedule(self) -> None:
        self.finished_at = time.time()
        with _body_lock:
            for item in self.exchanges:
                item.sealed = True
            retained = [item.request for item in self.exchanges if item.request is not None]
            size = sum(len(request.content) for request in retained)
        context = copy_context() if retained else None
        del retained

        def job() -> None:
            try:
                if context is None:
                    self.finish()
                else:
                    context.run(self.finish)
            finally:
                self.release_bodies()

        if not request_capture.defer_auxiliary(job, size):
            self.release_bodies()
            if not request_capture.defer_auxiliary_metadata(self.finish):
                # Finite, nondurable queues cannot promise lossless writes
                # without backpressure. This last resort carries metadata only.
                self.finish()

    def release_bodies(self) -> None:
        global _retained_body_bytes
        with _body_lock:
            for item in self.exchanges:
                if item.request is not None:
                    _retained_body_bytes -= len(item.request.content)
                    item.request = None


_active: ContextVar[Observation | None] = ContextVar("auxiliary_observation", default=None)
_private: ContextVar[bool] = ContextVar("auxiliary_private_call", default=False)
_route: ContextVar[tuple[_Endpoint, str] | None] = ContextVar("auxiliary_endpoint", default=None)

_body_lock = Lock()
_retained_body_bytes = 0
_BODY_BUDGET = 16 * 1024 * 1024


def _set_capture(exchange: Exchange, control: dict[str, Any] | None) -> None:
    global _retained_body_bytes
    with _body_lock:
        if exchange.sealed:
            return
        if exchange.request is not None:
            _retained_body_bytes -= len(exchange.request.content)
            exchange.request = None
        exchange.capture_checked_at = time.time()
        exchange.capture_generation = str(control["capture_id"]) if control is not None else None


def _check_capture(exchange: Exchange, context: request_capture.CaptureContext) -> None:
    _set_capture(exchange, request_capture.auxiliary_control(context))


async def _check_capture_async(exchange: Exchange, context: request_capture.CaptureContext) -> None:
    # A missing archive cannot have a committed control. Avoid scheduling a
    # worker in that case. Existing archives always get a live SQLite read.
    try:
        missing = not CaptureStore().path.exists()
    except OSError:
        missing = False  # Delegate the fail-closed lookup to the worker.
    if missing:
        _set_capture(exchange, None)
        return
    await asyncio.to_thread(_check_capture, exchange, context)


def _may_retain(exchange: Exchange, context: request_capture.CaptureContext) -> bool:
    generation = exchange.capture_generation
    if generation is None or exchange.sealed:
        return False
    control = request_capture.auxiliary_control(context)
    if control is None or control["capture_id"] != generation:
        return False
    if context.agent_scope is not None or context.authorized is not None:
        # The authorization check may have waited on Redis. Refresh the
        # independently stored SQLite control after that check.
        try:
            control = CaptureStore().active_control(context.user_id, context.conversation_id)
        except Exception:
            return False
    return control is not None and control["capture_id"] == generation


@contextmanager
def endpoint(url: str | None, backend: str) -> Generator[None, None, None]:
    if _active.get() is None:
        yield
        return
    try:
        key = _endpoint_key(httpx.URL(url)) if url else None
    except (httpx.InvalidURL, ValueError, TypeError):
        key = None
    token = _route.set((key, backend) if key is not None else None)
    try:
        yield
    finally:
        _route.reset(token)


@contextmanager
def observe(
    origin: request_capture.CaptureContext | None, *, stage: str,
    model: str, step: int, attempt: int = 1,
) -> Generator[Observation | None, None, None]:
    privacy = _private.set(True)
    observation = None
    if origin is not None:
        context = replace(origin, purpose=stage, model=model, step=step, retry=attempt,
                          operation_id=uuid.uuid4().hex, attempts=itertools.count(1))
        observation = Observation(context, origin.operation_id)
    token = _active.set(observation)
    route = _route.set(None)
    try:
        yield observation
    except BaseException as exc:
        if observation is not None:
            observation.outcome = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        raise
    finally:
        _route.reset(route)
        _active.reset(token)
        _private.reset(privacy)
        if observation is not None:
            try:
                observation.schedule()
            except Exception:
                observation.release_bodies()
                logger.warning("Auxiliary model metadata scheduling failed")


def is_observing() -> bool:
    return _private.get()


def _exchange(request: httpx.Request) -> Exchange | None:
    observation, route = _active.get(), _route.get()
    if observation is None or route is None or request.method != "POST" or _endpoint_key(request.url) != route[0]:
        return None
    exchange = Exchange(route[1])
    observation.exchanges.append(exchange)
    return exchange


@contextmanager
def _trace(request: httpx.Request, exchange: Exchange, context: request_capture.CaptureContext, *, asynchronous: bool) -> Generator[None, None, None]:
    previous = request.extensions.get("trace")

    body_started = False
    targets = (request.url.raw_path, str(request.url).encode("utf-8"))

    def mark(name: str, info: dict[str, Any]) -> str | None:
        nonlocal body_started
        protocol, _, event = name.partition(".")
        if protocol not in {"http11", "http2"}:
            return None
        if event == "send_request_body.started":
            wire_request = info.get("request")
            # The proxy CONNECT uses this same trace, but is not the model POST.
            body_started = (getattr(wire_request, "method", None) == b"POST"
                            and getattr(getattr(wire_request, "url", None), "target", None) in targets)
            if body_started:
                return "start"
        elif event == "send_request_body.complete" and body_started:
            body_started = False
            exchange.send_evidence = "httpcore_body_sent"
            return "sent"
        elif event == "send_request_body.failed":
            body_started = False
        return None

    def observe_trace(name: str, info: dict[str, Any]) -> None:
        state = mark(name, info)
        if state == "start":
            _check_capture(exchange, context)
        elif state == "sent":
            _retain_if_live(request, exchange, context)

    def sync(name: str, info: dict[str, Any]) -> None:
        if previous is not None:
            previous(name, info)
        observe_trace(name, info)

    async def async_trace(name: str, info: dict[str, Any]) -> None:
        if previous is not None:
            await previous(name, info)
        # Only the paired model body trace requires the authorization checks.
        state = mark(name, info)
        if state == "start":
            await _check_capture_async(exchange, context)
        elif state == "sent" and exchange.capture_generation is not None:
            await asyncio.to_thread(_retain_if_live, request, exchange, context)

    request.extensions["trace"] = async_trace if asynchronous else sync
    try:
        yield
    finally:
        if previous is None:
            request.extensions.pop("trace", None)
        else:
            request.extensions["trace"] = previous


def _retain(exchange: Exchange, url: httpx.URL, raw: bytes) -> None:
    global _retained_body_bytes
    if exchange.capture_generation is None or len(raw) > MAX_BODY_BYTES:
        return
    with _body_lock:
        if exchange.sealed or exchange.request is not None or _retained_body_bytes + len(raw) > _BODY_BUDGET:
            return
        target = httpx.URL(scheme=url.scheme, host=url.host)
        exchange.request = httpx.Request("POST", target, content=raw)
        _retained_body_bytes += len(raw)


def _retain_if_live(request: httpx.Request, exchange: Exchange, context: request_capture.CaptureContext) -> None:
    if _may_retain(exchange, context):
        _retain_buffered(request, exchange)


def _retain_buffered(request: httpx.Request, exchange: Exchange) -> None:
    try:
        raw = request.content
    except httpx.RequestNotRead:
        return
    _retain(exchange, request.url, raw)


_aiohttp_exchange: ContextVar[tuple[_Endpoint | None, Exchange, request_capture.CaptureContext, ReferenceType[httpx.Request]] | None] = ContextVar(
    "auxiliary_aiohttp_exchange", default=None,
)
_aiohttp_writer: ContextVar[tuple[Any, bool] | None] = ContextVar("auxiliary_aiohttp_writer", default=None)


def _install_aiohttp_observer() -> type[Any] | None:
    """Pinned LiteLLM uses aiohttp under its AsyncClient transport."""
    try:
        from aiohttp.client_reqrep import ClientRequest
        from aiohttp.http_writer import StreamWriter
        from aiohttp.payload import BytesPayload
        from litellm.llms.custom_httpx.aiohttp_transport import LiteLLMAiohttpTransport  # pyright: ignore[reportMissingTypeStubs]
    except ImportError:
        return None
    write = ClientRequest.write_bytes
    eof = StreamWriter.write_eof

    @wraps(write)
    async def write_body(self: ClientRequest, writer: Any, conn: Any) -> None:
        candidate = _aiohttp_exchange.get()
        if candidate is None or type(self) is not ClientRequest or type(writer) is not StreamWriter:
            await write(self, writer, conn)
            return
        route, exchange, context, original = candidate
        if (self.method != "POST" or _endpoint_key(httpx.URL(str(self.url))) != route
                or self.compress or type(self.body) is not BytesPayload):
            await write(self, writer, conn)
            return
        await _check_capture_async(exchange, context)
        exact = False
        if exchange.capture_generation is not None:
            request = original()
            if request is not None:
                try:
                    exact = request.content == getattr(self.body, "_value", None)
                except httpx.RequestNotRead:
                    pass
                del request
        token = _aiohttp_writer.set((writer, exact))
        try:
            await write(self, writer, conn)
        finally:
            _aiohttp_writer.reset(token)

    @wraps(eof)
    async def write_eof(self: StreamWriter, chunk: bytes = b"") -> None:
        await eof(self, chunk)
        candidate = _aiohttp_exchange.get()
        writer = _aiohttp_writer.get()
        if candidate is not None and writer is not None and writer[0] is self:
            _, exchange, context, _ = candidate
            exchange.send_evidence = "aiohttp_body_sent"
            if writer[1]:
                # Keep the authorization task metadata-only. The dispatch
                # still owns the original HTTPX request while awaiting it.
                exchange.retention_task = asyncio.create_task(asyncio.to_thread(_may_retain, exchange, context))

    ClientRequest.write_bytes = write_body
    StreamWriter.write_eof = write_eof
    return LiteLLMAiohttpTransport


async def _finish_aiohttp_retention(
    exchange: Exchange, request: httpx.Request, context: request_capture.CaptureContext,
) -> None:
    if exchange.retention_task is not None:
        try:
            if await asyncio.shield(exchange.retention_task):
                # A receiver can delay its headers until after stop/revocation.
                # Check again in the same worker that takes ownership of bytes.
                await asyncio.to_thread(_retain_if_live, request, exchange, context)
        except Exception:
            logger.warning("Auxiliary send-completion capture failed")


def install_httpx_observer() -> None:
    """Use HTTPX 0.28 dispatch and the standard HTTPcore body-send trace."""
    if getattr(httpx.Client._send_single_request, "__flops_auxiliary__", False):  # pyright: ignore[reportPrivateUsage]
        return
    aiohttp_transport = _install_aiohttp_observer()
    sync_send = httpx.Client._send_single_request  # pyright: ignore[reportPrivateUsage]
    async_send = httpx.AsyncClient._send_single_request  # pyright: ignore[reportPrivateUsage]

    @wraps(sync_send)
    def sync(self: httpx.Client, request: httpx.Request) -> httpx.Response:
        exchange = _exchange(request)
        observation = _active.get()
        if exchange is None or observation is None:
            return sync_send(self, request)
        transport = self._transport_for_url(request.url)  # pyright: ignore[reportPrivateUsage]
        try:
            if type(transport) is httpx.HTTPTransport:
                with _trace(request, exchange, observation.context, asynchronous=False):
                    response = sync_send(self, request)
            else:
                response = sync_send(self, request)
        except BaseException:
            exchange.finished_at = time.time()
            raise
        exchange.observe_body(response, asynchronous=False)
        return response

    @wraps(async_send)
    async def asynchronous(self: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
        exchange = _exchange(request)
        observation = _active.get()
        if exchange is None or observation is None:
            return await async_send(self, request)
        transport = self._transport_for_url(request.url)  # pyright: ignore[reportPrivateUsage]
        try:
            if type(transport) is httpx.AsyncHTTPTransport:
                with _trace(request, exchange, observation.context, asynchronous=True):
                    response = await async_send(self, request)
            elif aiohttp_transport is not None and type(transport) is aiohttp_transport:
                token = _aiohttp_exchange.set((_endpoint_key(request.url), exchange, observation.context, ref(request)))
                try:
                    response = await async_send(self, request)
                finally:
                    _aiohttp_exchange.reset(token)
            else:
                response = await async_send(self, request)
        except BaseException as error:
            exchange.finished_at = time.time()
            if isinstance(error, asyncio.CancelledError):
                exchange.outcome = "cancelled"
            elif isinstance(error, Exception):
                await _finish_aiohttp_retention(exchange, request, observation.context)
            raise
        try:
            await _finish_aiohttp_retention(exchange, request, observation.context)
        except asyncio.CancelledError:
            exchange.outcome = "cancelled"
            await response.aclose()
            raise
        exchange.observe_body(response, asynchronous=True)
        return response

    setattr(sync, "__flops_auxiliary__", True)
    httpx.Client._send_single_request = sync  # pyright: ignore[reportPrivateUsage]
    httpx.AsyncClient._send_single_request = asynchronous  # pyright: ignore[reportPrivateUsage]
