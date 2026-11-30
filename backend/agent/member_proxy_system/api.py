"""One authenticated WebSocket per local HTTP CONNECT tunnel."""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable, Coroutine, Mapping
from typing import Any, cast

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from agent.llm_system.user_entitlements import MEMBER_PROXY, has_entitlement

from subsystems.port_relay_system.protocol import (
    HELLO_TIMEOUT_S, MAX_CONTROL_BYTES, MAX_DATA_PAYLOAD, OPEN_TIMEOUT_S,
    REVALIDATE_INTERVAL_S, SEND_TIMEOUT_S, STREAM_WINDOW, decode_data, encode_data,
)

from .data import ProxyError, account, charge, identity
from .egress import Egress, attempt_id, log_attempt

router = APIRouter()
_LIFETIME = 3600
_TEMPORARY = {"upstream_unavailable", "service_unavailable"}


def _control(message: Mapping[str, Any], error: str) -> dict[str, Any]:
    raw = message.get("text")
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_CONTROL_BYTES:
        raise ProxyError(error)
    try:
        value: Any = json.loads(raw)
    except (ValueError, RecursionError):
        raise ProxyError(error) from None
    if not isinstance(value, dict):
        raise ProxyError(error)
    return cast(dict[str, Any], value)


async def _backend(operation: Callable[..., Any], *args: Any) -> Any:
    try:
        return await asyncio.wait_for(asyncio.to_thread(operation, *args), SEND_TIMEOUT_S)
    except ProxyError:
        raise
    except Exception:
        raise ProxyError("service_unavailable") from None


def _egress() -> Egress:
    if any(os.getenv(name, "1") != "1" for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS")):
        raise ProxyError("service_unavailable")
    return Egress.from_environment()


@router.get("/api/member-proxy/v1/status")
async def proxy_status(request: Request) -> JSONResponse:
    headers = {"Cache-Control": "no-store", "Vary": "Authorization"}
    authorization = request.headers.get("authorization", "").split()
    if (request.url.scheme != "https" or len(authorization) != 2
            or authorization[0].lower() != "bearer" or len(authorization[1]) > 256):
        return JSONResponse({"error": "invalid_token"}, status_code=401, headers=headers)
    redis = getattr(request.app.state, "redis_user", None)
    if redis is None:
        return JSONResponse({"error": "service_unavailable"}, status_code=503, headers=headers)
    try:
        user: str = await _backend(identity, redis, authorization[1])
        eligible: bool = await _backend(has_entitlement, user, MEMBER_PROXY)
    except ProxyError as exc:
        status = 401 if str(exc) == "invalid_token" else 503
        return JSONResponse({"error": str(exc)}, status_code=status, headers=headers)
    try:
        _egress()
    except ProxyError:
        configured = False
    else:
        configured = True
    return JSONResponse({"eligible": eligible, "configured": configured}, headers=headers)


class _Tunnel:
    def __init__(self, ws: WebSocket, user: str, token: str) -> None:
        self.ws = ws
        self.user = user
        self.token = token
        self.redis = ws.app.state.redis_user
        self.down_credit = STREAM_WINDOW
        self.up_credit = STREAM_WINDOW
        self.pending = bytearray()
        self.upload_available = asyncio.Event()
        self.credit_available = asyncio.Event()
        self.credit_available.set()
        self.send_lock = asyncio.Lock()

    async def send(self, value: dict[str, Any] | bytes) -> None:
        async with self.send_lock:
            send = self.ws.send_bytes(value) if isinstance(value, bytes) else self.ws.send_json(value)
            await asyncio.wait_for(send, SEND_TIMEOUT_S)

    async def receive(self) -> None:
        while True:
            message = await self.ws.receive()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect
            data = message.get("bytes")
            if data is not None:
                frame = decode_data(data)
                if frame is None or frame[0] != 1 or not frame[1]:
                    raise ProxyError("protocol_error")
                payload = frame[1]
                if len(payload) > self.up_credit:
                    raise ProxyError("protocol_error")
                self.up_credit -= len(payload)
                self.pending.extend(payload)
                self.upload_available.set()
                continue
            control = _control(message, "protocol_error")
            amount = control.get("bytes")
            if (control.get("type") != "credit" or type(amount) is not int
                    or not 0 < amount <= STREAM_WINDOW - self.down_credit):
                raise ProxyError("protocol_error")
            self.down_credit += amount
            self.credit_available.set()

    async def upload(self, writer: asyncio.StreamWriter) -> None:
        while True:
            await self.upload_available.wait()
            payload = bytes(self.pending[:MAX_DATA_PAYLOAD])
            del self.pending[:MAX_DATA_PAYLOAD]
            if not self.pending:
                self.upload_available.clear()
            await _backend(charge, self.redis, self.user, len(payload))
            writer.write(payload)
            await asyncio.wait_for(writer.drain(), SEND_TIMEOUT_S)
            self.up_credit += len(payload)
            await self.send({"type": "credit", "bytes": len(payload)})

    async def download(self, reader: asyncio.StreamReader) -> None:
        while True:
            await self.credit_available.wait()
            payload = await reader.read(min(MAX_DATA_PAYLOAD, self.down_credit))
            if not payload:
                return
            await _backend(charge, self.redis, self.user, len(payload))
            self.down_credit -= len(payload)
            if not self.down_credit:
                self.credit_available.clear()
            await self.send(encode_data(1, payload))

    async def revalidate(self) -> None:
        while True:
            await asyncio.sleep(REVALIDATE_INTERVAL_S)
            try:
                user = await _backend(account, self.redis, self.token)
            except ProxyError:
                raise ProxyError("revoked") from None
            if user != self.user:
                raise ProxyError("revoked")

    async def run(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        operations: tuple[Coroutine[Any, Any, None], ...] = (
            self.receive(), self.upload(writer), self.download(reader), self.revalidate(),
        )
        tasks = [asyncio.create_task(operation) for operation in operations]
        try:
            done, _ = await asyncio.wait(tasks, timeout=_LIFETIME, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                raise ProxyError("session_expired")
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket("/api/ws/member-proxy/v1")
async def member_proxy(ws: WebSocket) -> None:
    if ws.url.scheme != "wss" or ws.headers.get("origin") is not None:
        await ws.close(code=1008)
        return
    writer: asyncio.StreamWriter | None = None
    attempt = attempt_id()
    started = time.monotonic()
    stage = "hello"

    def log(outcome: str) -> None:
        log_attempt("wss", attempt, stage, outcome, started)

    try:
        await ws.accept()
        egress = _egress()
        try:
            message = await asyncio.wait_for(ws.receive(), HELLO_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise ProxyError("hello_timeout") from None
        if message["type"] == "websocket.disconnect":
            return
        hello = _control(message, "bad_hello")
        if hello.get("type") != "hello" or type(hello.get("version")) is not int or hello["version"] != 1:
            raise ProxyError("bad_hello")
        stage = "authorization"
        token, host, port = (hello.get(field) for field in ("access_token", "host", "port"))
        if not isinstance(token, str) or not 0 < len(token) <= 256:
            raise ProxyError("invalid_token")
        if not isinstance(host, str) or type(port) is not int:
            raise ProxyError("bad_hello")
        if port != 443:
            raise ProxyError("target_denied")
        redis = getattr(ws.app.state, "redis_user", None)
        if redis is None:
            raise ProxyError("service_unavailable")
        user: str = await _backend(account, redis, token)
        supplied_attempt = hello.get("attempt_id")
        if supplied_attempt != token:
            attempt = attempt_id(supplied_attempt)
        await _backend(charge, redis, user, 0)
        stage = "egress"
        reader, writer = await asyncio.wait_for(egress.connect(host, attempt=attempt), OPEN_TIMEOUT_S)
        stage = "reauthorization"
        try:
            current: str = await _backend(account, redis, token)
        except ProxyError:
            raise ProxyError("revoked") from None
        if current != user:
            raise ProxyError("revoked")
        tunnel = _Tunnel(ws, user, token)
        await tunnel.send({"type": "ready", "window": STREAM_WINDOW})
        log("ready")
        stage = "relay"
        await tunnel.run(reader, writer)
        await ws.close(code=1000)
    except WebSocketDisconnect:
        if stage != "relay":
            log("disconnected")
    except (ProxyError, OSError, asyncio.TimeoutError, asyncio.IncompleteReadError,
            asyncio.LimitOverrunError, RecursionError) as exc:
        code = str(exc) if isinstance(exc, ProxyError) else "upstream_unavailable"
        log("deadline" if isinstance(exc, asyncio.TimeoutError) else code)
        try:
            await asyncio.wait_for(ws.send_json({"type": "error", "code": code}), SEND_TIMEOUT_S)
            await asyncio.wait_for(
                ws.close(code=1013 if code in _TEMPORARY else 1008, reason=code), SEND_TIMEOUT_S,
            )
        except (WebSocketDisconnect, RuntimeError, OSError, asyncio.TimeoutError):
            pass
    finally:
        if writer is not None:
            writer.close()
