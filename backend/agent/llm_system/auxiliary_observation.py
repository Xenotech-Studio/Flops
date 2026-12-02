"""Per-call accounting for title and memory, independent of body capture."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
import itertools
import uuid
import json
import logging
import time
from typing import Any, AsyncIterator, Generator, Iterator, cast

import httpx

from . import request_capture
from .request_capture_store import CaptureStore

logger = logging.getLogger(__name__)


@dataclass
class Exchange:
    started_at: float
    started_monotonic: float = field(default_factory=time.monotonic)
    index: int = 0
    backend: str | None = None
    status: int | None = None
    body_sent: bool = False
    capture: request_capture.Attempt | None = None
    outcome: str = "transport_error"
    control: dict[str, Any] | None = None
    usage: dict[str, Any] = field(default_factory=lambda: dict[str, Any]())

    def parse_usage(self, payload: bytes) -> None:
        try:
            decoded = json.loads(payload)
        except (ValueError, RecursionError):
            return
        if not isinstance(decoded, dict):
            return
        event = cast(dict[str, Any], decoded)
        kind = event.get("type")
        if kind == "response.failed" or kind == "error":
            if self.outcome == "response_received":
                self.outcome = "provider_error"
        elif kind == "response.incomplete" and self.outcome == "response_received":
            self.outcome = "provider_incomplete"
        response = event.get("response", event.get("message", event))
        if isinstance(response, dict):
            usage = request_capture.safe_usage(cast(dict[str, Any], response).get("usage"))
            for key, value in usage.items():
                if isinstance(value, dict) and isinstance(self.usage.get(key), dict):
                    self.usage[key].update(value)
                else:
                    self.usage[key] = value

    def observe_body(self, response: httpx.Response, *, asynchronous: bool) -> None:
        pending = bytearray()
        is_sse = "text/event-stream" in response.headers.get("content-type", "").lower()
        exceeded = False

        def receive(chunk: bytes) -> None:
            nonlocal exceeded
            if exceeded:
                return
            if len(pending) + len(chunk) > 2 * 1024 * 1024:
                exceeded = True
                pending.clear()
                return
            pending.extend(chunk)
            if is_sse:
                while (end := pending.find(b"\n")) != -1:
                    line = bytes(pending[:end])
                    del pending[:end + 1]
                    if line.startswith(b"data:"):
                        self.parse_usage(line[5:])

        def done() -> None:
            if not exceeded:
                if not is_sse:
                    self.parse_usage(bytes(pending))
                elif pending.startswith(b"data:"):
                    self.parse_usage(bytes(pending[5:]))
            pending.clear()

        if asynchronous:
            original_async = response.aiter_bytes

            async def decoded_async(chunk_size: int | None = None) -> AsyncIterator[bytes]:
                async for chunk in original_async(chunk_size):
                    receive(chunk)
                    yield chunk
                done()

            response.aiter_bytes = decoded_async  # type: ignore[method-assign]
        else:
            original_sync = response.iter_bytes

            def decoded_sync(chunk_size: int | None = None) -> Iterator[bytes]:
                for chunk in original_sync(chunk_size):
                    receive(chunk)
                    yield chunk
                done()

            response.iter_bytes = decoded_sync  # type: ignore[method-assign]



@dataclass
class Observation:
    context: request_capture.CaptureContext
    stage: str
    batch_id: str
    started_at: float = field(default_factory=time.time)
    exchanges: list[Exchange] = field(default_factory=lambda: list[Exchange]())
    outcome: str = "completed"

    def begin(self, backend: str) -> Exchange:
        exchange = Exchange(time.time(), index=len(self.exchanges) + 1, backend=backend)
        self.exchanges.append(exchange)
        return exchange

    async def archive(self, exchange: Exchange, request: httpx.Request,
                      response: httpx.Response | None = None) -> None:
        try:
            # Archive bytes only once delivery to the underlying transport is observed.
            control = exchange.control
            if control is not None:
                attempt = request_capture.Attempt(self.context, control, exchange.backend or "httpx")
                attempt.http_attempt = exchange.index
                exchange.capture = attempt
                headers_ms = (time.monotonic() - exchange.started_monotonic) * 1000
                await attempt.request(request, observed_at=exchange.started_at)
                attempt.started = exchange.started_monotonic
                if response is not None:
                    attempt.result.update(http_status=response.status_code, headers_ms=headers_ms)
        except Exception:
            logger.warning("Auxiliary HTTP body capture failed")

    def finish(self) -> None:
        context = self.context
        marker = json.dumps(context.agent_scope) if context.agent_scope is not None else None
        records: list[tuple[Any, ...]] = []
        exchanges = self.exchanges or [Exchange(
            self.started_at, outcome="unobserved", control=_control_at_send(context),
        )]
        for index, exchange in enumerate(exchanges, 1):
            last = index == len(self.exchanges) or not self.exchanges
            usage = exchange.usage
            details = cast(dict[str, Any], usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {})
            counts = (
                usage.get("input_tokens", usage.get("prompt_tokens")),
                usage.get("output_tokens", usage.get("completion_tokens")),
                details.get("cached_tokens", usage.get("cached_tokens",
                    usage.get("cache_read_input_tokens", usage.get("prompt_cache_hit_tokens")))),
            )
            outcome = self.outcome if last and exchange.outcome == "response_received" else exchange.outcome
            capture = exchange.capture
            if capture is not None:
                capture.result["outcome"] = outcome
                capture.usage = usage
                capture.finish()
            records.append((
                context.user_id, context.conversation_id, context.run_id, context.request_id, self.batch_id,
                self.stage, context.step, context.retry, index if self.exchanges else None,
                context.operation_id, capture.id if capture and capture.accepted else None,
                int(exchange.control is not None),
                context.model, exchange.backend, exchange.started_at, time.time(), exchange.status, outcome,
                self.outcome if last else None, *counts, marker,
            ))
        CaptureStore().add_auxiliary(records)


_active: ContextVar[Observation | None] = ContextVar("auxiliary_observation", default=None)


@contextmanager
def observe(
    origin: request_capture.CaptureContext | None, *, stage: str,
    model: str, step: int, attempt: int = 1,
) -> Generator[Observation | None, None, None]:
    if origin is None:
        yield None
        return
    context = replace(
        origin, purpose=stage, model=model, step=step, retry=attempt,
        operation_id=uuid.uuid4().hex, attempts=itertools.count(1),
    )
    observation = Observation(context, stage, origin.operation_id)
    token = _active.set(observation)
    try:
        yield observation
    except BaseException as exc:
        observation.outcome = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        raise
    finally:
        _active.reset(token)
        try:
            observation.finish()
        except Exception:
            logger.warning("Auxiliary model metadata could not be persisted")


def is_observing() -> bool:
    return _active.get() is not None


def _control_at_send(context: request_capture.CaptureContext) -> dict[str, Any] | None:
    try:
        return request_capture.owner_control(context) if CaptureStore().path.exists() else None
    except OSError:
        return None


def _backend(request: httpx.Request) -> str | None:
    if request.method != "POST":
        return None
    path = request.url.path.rstrip("/")
    for suffix, name in (("/chat/completions", "chat_completions"), ("/responses", "responses"), ("/messages", "messages")):
        if path.endswith(suffix):
            return name
    return None


def install_httpx_observer() -> None:
    """Observe a single HTTPX transport dispatch without replacing LiteLLM clients.

    HTTPX 0.28 sends one request at this boundary, including redirects and SDK
    retries. OAuth/token exchanges are outside the model endpoint filter.
    """
    if getattr(httpx.Client._send_single_request, "__flops_auxiliary__", False):  # pyright: ignore[reportPrivateUsage]
        return
    sync_send = httpx.Client._send_single_request  # pyright: ignore[reportPrivateUsage]
    async_send = httpx.AsyncClient._send_single_request  # pyright: ignore[reportPrivateUsage]

    @wraps(sync_send)
    def sync(self: httpx.Client, request: httpx.Request) -> httpx.Response:
        observation = _active.get()
        backend = _backend(request) if observation is not None else None
        if observation is None or backend is None:
            return sync_send(self, request)
        exchange = observation.begin(backend)
        exchange.control = _control_at_send(observation.context)
        previous_trace = request.extensions.get("trace")

        def trace(name: str, info: dict[str, Any]) -> None:
            if name.endswith(".send_request_body.complete"):
                exchange.body_sent = True
            if previous_trace is not None:
                previous_trace(name, info)

        if exchange.control is not None:
            request.extensions["trace"] = trace
        response = None
        try:
            response = sync_send(self, request)
            exchange.status = response.status_code
            exchange.outcome = "http_error" if response.is_error else "response_received"
            exchange.observe_body(response, asynchronous=False)
            return response
        finally:
            if exchange.control is not None:
                if previous_trace is None:
                    request.extensions.pop("trace", None)
                else:
                    request.extensions["trace"] = previous_trace
                if response is not None or exchange.body_sent:
                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        asyncio.run(observation.archive(exchange, request, response))
                    # A sync SDK called from an async loop cannot await archival.

    @wraps(async_send)
    async def asynchronous(self: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
        observation = _active.get()
        backend = _backend(request) if observation is not None else None
        if observation is None or backend is None:
            return await async_send(self, request)
        exchange = observation.begin(backend)
        exchange.control = await asyncio.to_thread(_control_at_send, observation.context)
        previous_trace = request.extensions.get("trace")

        async def trace(name: str, info: dict[str, Any]) -> None:
            if name.endswith(".send_request_body.complete"):
                exchange.body_sent = True
            if previous_trace is not None:
                await previous_trace(name, info)

        if exchange.control is not None:
            request.extensions["trace"] = trace
        response = None
        try:
            response = await async_send(self, request)
            exchange.status = response.status_code
            exchange.outcome = "http_error" if response.is_error else "response_received"
            exchange.observe_body(response, asynchronous=True)
            return response
        except asyncio.CancelledError:
            exchange.outcome = "cancelled"
            raise
        finally:
            if exchange.control is not None:
                if previous_trace is None:
                    request.extensions.pop("trace", None)
                else:
                    request.extensions["trace"] = previous_trace
                if response is not None or exchange.body_sent:
                    await observation.archive(exchange, request, response)

    setattr(sync, "__flops_auxiliary__", True)
    httpx.Client._send_single_request = sync  # pyright: ignore[reportPrivateUsage]
    httpx.AsyncClient._send_single_request = asynchronous  # pyright: ignore[reportPrivateUsage]
