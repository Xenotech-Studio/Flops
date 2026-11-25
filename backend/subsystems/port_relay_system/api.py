"""中继的唯一端点：``WS /portfwd/v1/session``。

薄层：读 hello、交给 hub 认证与注册、把收到的帧转给 hub。hub 实例挂在
``app.state.port_relay_hub``（service.create_app 在启动时放进去）——这个 router 只在
独立中继进程里装配，**不** include 进主 server.py。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional, cast

from fastapi import APIRouter, WebSocket

from .data import AuthError
from .protocol import HELLO_TIMEOUT_S, MAX_CONTROL_BYTES, SESSION_PATH
from .relay import RelayHub, Session

router = APIRouter()


class _WsTransport:
    def __init__(self, ws: WebSocket) -> None:
        self._ws = ws

    async def send_text(self, data: str) -> None:
        await self._ws.send_text(data)

    async def send_bytes(self, data: bytes) -> None:
        await self._ws.send_bytes(data)

    async def close(self, code: int, reason: str) -> None:
        await self._ws.close(code=code, reason=reason)


async def _fail(ws: WebSocket, code: str) -> None:
    try:
        await ws.send_text(json.dumps({"type": "hello_fail", "code": code}))
        await ws.close(code=1008, reason=code)
    except Exception:
        pass


async def _receive_control(ws: WebSocket) -> Dict[str, Any]:
    message = await asyncio.wait_for(ws.receive(), timeout=HELLO_TIMEOUT_S)
    raw = message.get("text")
    if not isinstance(raw, str) or len(raw) > MAX_CONTROL_BYTES:
        return {}
    try:
        parsed: Any = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): v for k, v in cast(Dict[Any, Any], parsed).items()}


@router.websocket(SESSION_PATH)
async def portfwd_session(ws: WebSocket) -> None:
    hub: Optional[RelayHub] = getattr(ws.app.state, "port_relay_hub", None)
    if hub is None:
        await ws.close(code=1013, reason="relay_unavailable")
        return
    peer = ws.client.host if ws.client else "?"
    # Core 不发 Origin；带 Origin 的只能是浏览器页面，一律拒绝（防网页借用户环境连中继）。
    if ws.headers.get("origin") or hub.auth_rate_limited(peer):
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        hello = await _receive_control(ws)
    except Exception:
        await _fail(ws, "hello_timeout")
        return
    sess: Optional[Session] = None
    try:
        ident = await hub.authenticate(hello)
        sess = await hub.register(_WsTransport(ws), ident)
    except AuthError as exc:
        hub.note_auth_failure(peer)
        await _fail(ws, exc.code)
        return
    try:
        while not sess.closed:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            data = msg.get("bytes")
            if isinstance(data, (bytes, bytearray)):
                await hub.on_bytes(sess, bytes(data))
                continue
            text = msg.get("text")
            if isinstance(text, str):
                await hub.on_text(sess, text)
    except Exception:
        pass
    finally:
        await hub.close_session(sess, "disconnected")


__all__ = ["router"]
