"""Request-scoped, self-reported edit attribution; never an authorization source."""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Generator, Mapping
from urllib.parse import parse_qs

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_origin: ContextVar[str] = ContextVar('origin_device_id', default='')
_logger = logging.getLogger('flops.device_attribution')


def sanitize_device_id(value: Any) -> str:
    if not isinstance(value, str):
        return ''
    return ''.join(character for character in str(value or '') if character.isprintable() and not character.isspace())[:128]


def current_origin_device_id() -> str:
    return _origin.get()


def origin_headers() -> dict[str, str]:
    device_id = current_origin_device_id()
    return {'X-Flops-Device-Id': device_id} if device_id else {}


@contextmanager
def origin_device_context(device_id: Any) -> Generator[None, None, None]:
    token = _origin.set(sanitize_device_id(device_id))
    try:
        yield
    finally:
        _origin.reset(token)


def audit_event(event: str, **fields: Any) -> None:
    _logger.info(json.dumps({'event': event, 'time': time.time(), **fields}, ensure_ascii=True, separators=(',', ':')))


class UpdateAudit:
    def __init__(self, path: str, device_id: str) -> None:
        self.path = path
        self.device_id = device_id or '-'
        self.connection_id = uuid.uuid4().hex[:16]
        self.count = 0
        self.bytes = 0
        self.pending = 0
        self.last_log = 0.0

    def record(self, size: int) -> None:
        self.count += 1
        self.bytes += size
        self.pending += 1
        if time.monotonic() - self.last_log >= 30:
            self.flush()

    def flush(self) -> None:
        if self.pending:
            audit_event('ws_updates', path=self.path, device=self.device_id, connection=self.connection_id, updates=self.count, bytes=self.bytes)
            self.pending = 0
            self.last_log = time.monotonic()


def record_ws_update(scope: Mapping[str, Any], size: int) -> None:
    audit = scope.get('state', {}).get('device_audit')
    if isinstance(audit, UpdateAudit):
        audit.record(size)


class DeviceAttributionMiddleware:
    def __init__(self, app: ASGIApp, audit_path: str | None = None) -> None:
        self.app = app
        self.worker_id = uuid.uuid4().hex
        path = Path(audit_path or os.getenv('FLOPS_DEVICE_AUDIT_PATH', 'logs/device-attribution.jsonl')).resolve()
        if not any(isinstance(handler, RotatingFileHandler) and handler.baseFilename == str(path) for handler in _logger.handlers):
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3, encoding='utf-8')
            handler.setFormatter(logging.Formatter('%(message)s'))
            _logger.addHandler(handler)
        _logger.setLevel(logging.INFO)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] == 'lifespan':
            async def observed_lifespan_send(message: Message) -> None:
                kind = message['type']
                if kind in ('lifespan.startup.complete', 'lifespan.shutdown.complete', 'lifespan.shutdown.failed'):
                    audit_event(
                        'worker_started' if kind == 'lifespan.startup.complete' else 'worker_stopped',
                        worker_id=self.worker_id, outcome='failed' if kind.endswith('.failed') else 'complete',
                    )
                await send(message)

            await self.app(scope, receive, observed_lifespan_send)
            return
        if scope['type'] not in ('http', 'websocket'):
            await self.app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in scope.get('headers', [])}
        identity = headers.get(b'x-flops-device-id', b'').decode('latin-1')
        if scope['type'] == 'websocket' and not identity:
            identity = parse_qs(scope.get('query_string', b'').decode('utf-8', errors='replace')).get('origin_device_id', [''])[0]
        device_id = sanitize_device_id(identity)
        path = ''.join(character for character in scope.get('path', '') if character.isprintable())[:512]
        scope.setdefault('state', {})['origin_device_id'] = device_id
        audit = UpdateAudit(path, device_id)
        scope['state']['device_audit'] = audit
        scope['state']['audit_worker_id'] = self.worker_id
        status = 500

        async def observed_send(message: Message) -> None:
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            elif message['type'] == 'websocket.accept':
                audit_event('ws_connect', path=path, device=device_id or '-', connection=audit.connection_id)
            await send(message)

        with origin_device_context(device_id):
            try:
                await self.app(scope, receive, observed_send)
            finally:
                if scope['type'] == 'websocket':
                    audit.flush()
                    audit_event('ws_disconnect', path=path, device=device_id or '-', connection=audit.connection_id, updates=audit.count, bytes=audit.bytes)
                elif scope.get('method') in ('POST', 'PUT', 'PATCH', 'DELETE') and path.startswith('/api/'):
                    audit_event('http_write', method=scope['method'], path=path, device=device_id or '-', status=status)
