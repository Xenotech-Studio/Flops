"""Route browser-control visual cleanup to the Desktop that owns the browser."""
from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional, Set, cast

from infra import redis_clients

_TTL = 3600
_sender: Optional[Callable[[str, str, Dict[str, Any]], Awaitable[bool]]] = None


def bind_sender(sender: Callable[[str, str, Dict[str, Any]], Awaitable[bool]]) -> None:
    global _sender
    _sender = sender


def _run_key(user_id: str, run_id: str) -> str:
    return f"browser_visual_run:{user_id}:{run_id}"


def _pending_key(user_id: str, device_id: str) -> str:
    return f"browser_visual_clear_pending:{user_id}:{device_id}"


def _encode(run_id: str, conversation_id: str, reason: str = "") -> str:
    return json.dumps({"run_id": run_id, "conversation_id": conversation_id, "reason": reason},
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def note_target(user_id: str, run_id: str, conversation_id: str, device_id: str) -> None:
    r = redis_clients.redis_client_user
    if r is None or not all((user_id, run_id, conversation_id, device_id)):
        return
    value = json.dumps({"device_id": device_id, "conversation_id": conversation_id},
                       ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    key = _run_key(user_id, run_id)
    r.sadd(key, value)
    r.expire(key, _TTL)


def _decode_set(values: Any) -> Set[str]:
    decoded: Set[str] = set()
    for value in cast(Iterable[object], values or ()):
        decoded.add(value.decode("utf-8") if isinstance(value, bytes) else str(value))
    return decoded


async def clear_run(user_id: str, run_id: str, reason: str) -> None:
    r = redis_clients.redis_client_user
    if r is None or not user_id or not run_id:
        return
    key = _run_key(user_id, run_id)
    for raw in _decode_set(r.smembers(key)):
        try:
            target = json.loads(raw)
            device_id = str(target.get("device_id") or "")
            conversation_id = str(target.get("conversation_id") or "")
        except Exception:
            continue
        if not device_id or not conversation_id:
            continue
        payload = {"type": "browser_visual_clear", "run_id": run_id,
                   "conversation_id": conversation_id, "reason": reason}
        pending = _encode(run_id, conversation_id, reason)
        pending_key = _pending_key(user_id, device_id)
        r.sadd(pending_key, pending)
        r.expire(pending_key, _TTL)
        if _sender is not None and await _sender(user_id, device_id, payload):
            r.srem(pending_key, pending)
    r.delete(key)


async def flush_device(user_id: str, device_id: str) -> None:
    r = redis_clients.redis_client_user
    if r is None or _sender is None:
        return
    key = _pending_key(user_id, device_id)
    for raw in _decode_set(r.smembers(key)):
        try:
            payload = {"type": "browser_visual_clear", **json.loads(raw)}
        except Exception:
            r.srem(key, raw)
            continue
        if await _sender(user_id, device_id, payload):
            r.srem(key, raw)
