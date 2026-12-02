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
import os
import time
from typing import Any, AsyncIterator, Generator, Iterator, cast
import uuid

import httpx

from . import request_capture
from .request_capture_store import CaptureStore, MAX_BODY_BYTES

logger = logging.getLogger(__name__)
_EVENT_LIMIT = 2 * 1024 * 1024
_DEFAULT_BASES = {
    "openai": ("OPENAI_API_BASE", "https://api.openai.com/v1"),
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
    if not isinstance(api_base, str) or not api_base:
        defaults = _DEFAULT_BASES.get(model.partition("/")[0])
        if defaults is None:
            return None
        variable, fallback = defaults
        api_base = os.getenv(variable) or fallback
    try:
        url = httpx.URL(api_base)
        if _endpoint_key(url) is None or url.fragment:
            return None
        path = url.raw_path.partition(b"?")[0].rstrip(b"/")
        return str(url.copy_with(raw_path=path if path.endswith(b"/chat/completions")
                                 else path + b"/chat/completions", query=url.query or None))
    except (httpx.InvalidURL, ValueError):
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
        control = request_capture.owner_control(context)
        marker = json.dumps(context.agent_scope) if context.agent_scope is not None else None
        records: list[tuple[Any, ...]] = []
        exchanges = self.exchanges or [Exchange("", self.started_at, outcome="unobserved")]
        for index, exchange in enumerate(exchanges, 1):
            capture_id = None
            finished_at = exchange.finished_at or self.finished_at
            eligible = control is not None and control["created_at"] <= exchange.started_at
            request = exchange.request
            if eligible and control is not None and request is not None:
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
                context.operation_id, capture_id, int(eligible), context.model, exchange.backend or None,
                exchange.started_at, finished_at, exchange.status, exchange.outcome,
                self.outcome if index == len(exchanges) else None,
                counts["input_tokens"], counts["output_tokens"], counts["cached_tokens"], marker,
                exchange.send_evidence,
            ))
        store.add_auxiliary(records)

    def schedule(self) -> None:
        self.finished_at = time.time()
        size = sum(len(item.request.content) for item in self.exchanges if item.request is not None)
        context = copy_context()
        job = lambda: context.run(self.finish)
        if not request_capture.defer_auxiliary(job, size):
            for item in self.exchanges:
                item.request = None
            if not request_capture.defer_auxiliary(job, 0):
                job()


_active: ContextVar[Observation | None] = ContextVar("auxiliary_observation", default=None)
_private: ContextVar[bool] = ContextVar("auxiliary_private_call", default=False)
_route: ContextVar[tuple[_Endpoint, str] | None] = ContextVar("auxiliary_endpoint", default=None)


@contextmanager
def endpoint(url: str | None, backend: str) -> Generator[None, None, None]:
    if _active.get() is None:
        yield
        return
    try:
        key = _endpoint_key(httpx.URL(url)) if url else None
    except (httpx.InvalidURL, ValueError):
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
def _trace(request: httpx.Request, exchange: Exchange, *, asynchronous: bool) -> Generator[None, None, None]:
    previous = request.extensions.get("trace")

    body_started = False
    targets = (request.url.raw_path, str(request.url).encode("utf-8"))

    def mark(name: str, info: dict[str, Any]) -> None:
        nonlocal body_started
        protocol, _, event = name.partition(".")
        if protocol not in {"http11", "http2"}:
            return
        if event == "send_request_body.started":
            wire_request = info.get("request")
            # httpcore also passes this trace to proxy CONNECT. Pair the
            # completion with the actual model POST and its request target.
            body_started = (getattr(wire_request, "method", None) == b"POST"
                            and getattr(getattr(wire_request, "url", None), "target", None) in targets)
        elif event == "send_request_body.complete":
            if body_started:
                _sent(request, exchange, "httpcore_body_sent")
            body_started = False
        elif event == "send_request_body.failed":
            body_started = False

    def sync(name: str, info: dict[str, Any]) -> None:
        mark(name, info)
        if previous is not None:
            previous(name, info)

    async def async_trace(name: str, info: dict[str, Any]) -> None:
        mark(name, info)
        if previous is not None:
            await previous(name, info)

    request.extensions["trace"] = async_trace if asynchronous else sync
    try:
        yield
    finally:
        if previous is None:
            request.extensions.pop("trace", None)
        else:
            request.extensions["trace"] = previous


def _sent(request: httpx.Request, exchange: Exchange, evidence: str) -> None:
    exchange.send_evidence = evidence
    try:
        raw = request.content
    except httpx.RequestNotRead:
        return
    if len(raw) <= MAX_BODY_BYTES:
        # Retain the bytes, without retaining request headers or URL credentials.
        url = httpx.URL(scheme=request.url.scheme, host=request.url.host)
        exchange.request = httpx.Request("POST", url, content=raw)


_aiohttp_exchange: ContextVar[tuple[httpx.Request, Exchange] | None] = ContextVar(
    "auxiliary_aiohttp_exchange", default=None,
)
_aiohttp_writer: ContextVar[Any] = ContextVar("auxiliary_aiohttp_writer", default=None)


def _install_aiohttp_observer() -> type[Any] | None:
    """Pinned LiteLLM uses aiohttp under its AsyncClient transport."""
    try:
        from aiohttp.client_reqrep import ClientRequest
        from aiohttp.http_writer import StreamWriter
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
        request, _ = candidate
        # Compression changes the wire bytes. Only certify the pinned transport's
        # buffered BytesPayload on the same authenticated route.
        try:
            raw = request.content
        except httpx.RequestNotRead:
            await write(self, writer, conn)
            return
        if (self.method != "POST" or _endpoint_key(httpx.URL(str(self.url))) != _endpoint_key(request.url)
                or self.compress or getattr(self.body, "_value", None) != raw):
            await write(self, writer, conn)
            return
        token = _aiohttp_writer.set(writer)
        try:
            await write(self, writer, conn)
        finally:
            _aiohttp_writer.reset(token)

    @wraps(eof)
    async def write_eof(self: StreamWriter, chunk: bytes = b"") -> None:
        await eof(self, chunk)
        candidate = _aiohttp_exchange.get()
        if candidate is not None and _aiohttp_writer.get() is self:
            _sent(*candidate, "aiohttp_body_sent")

    ClientRequest.write_bytes = write_body
    StreamWriter.write_eof = write_eof
    return LiteLLMAiohttpTransport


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
        if exchange is None:
            return sync_send(self, request)
        transport = self._transport_for_url(request.url)  # pyright: ignore[reportPrivateUsage]
        try:
            if type(transport) is httpx.HTTPTransport:
                with _trace(request, exchange, asynchronous=False):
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
        if exchange is None:
            return await async_send(self, request)
        transport = self._transport_for_url(request.url)  # pyright: ignore[reportPrivateUsage]
        try:
            if type(transport) is httpx.AsyncHTTPTransport:
                with _trace(request, exchange, asynchronous=True):
                    response = await async_send(self, request)
            elif aiohttp_transport is not None and type(transport) is aiohttp_transport:
                token = _aiohttp_exchange.set((request, exchange))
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
            raise
        exchange.observe_body(response, asynchronous=True)
        return response

    setattr(sync, "__flops_auxiliary__", True)
    httpx.Client._send_single_request = sync  # pyright: ignore[reportPrivateUsage]
    httpx.AsyncClient._send_single_request = asynchronous  # pyright: ignore[reportPrivateUsage]
