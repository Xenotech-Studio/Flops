"""Run-scoped Computer Use visual hold lifecycle (backend segment tracking & clear replay)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, cast

from agent.tools.tool_defs import COMPUTER_USE_TOOL_NAMES
from infra import redis_clients

logger = logging.getLogger(__name__)

_TTL = 3600
_MAX_SEGMENTS_PER_RUN = 32
_MAX_PENDING_PER_DEVICE = 64
_SEND_BUDGET_SECONDS: float = 1.5
_VISUAL_ID_RE = re.compile(r"^[0-9a-f]{32}$")

COMPUTER_USE_READONLY_VISUAL_TOOLS: frozenset[str] = frozenset({
    "local_computer_screen_info",
    "local_computer_list_windows",
    "local_computer_bind_window",
    "local_computer_unbind_window",
})

SenderFn = Callable[[str, str, Dict[str, Any]], Awaitable[bool]]
_sender: Optional[SenderFn] = None

# Atomic resolve-or-start on cu_visual_run:{user_id}:{run_id}:
# - Reuses existing valid 32-char lowercase hex visual_id and refreshes TTL.
# - Otherwise creates candidate visual_id if hash size < max_segments and sets TTL.
_LUA_RESOLVE_OR_START = """
local cur = redis.call('HGET', KEYS[1], ARGV[1])
if cur and string.match(cur, '^[0-9a-f]+$') and #cur == 32 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
    return cur
end
if not cur then
    local count = redis.call('HLEN', KEYS[1])
    if count >= tonumber(ARGV[4]) then
        return false
    end
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
return ARGV[2]
"""

# Atomic pop on cu_visual_run:{user_id}:{run_id}:
# Pops matching fields (all fields when ARGV[1] == '', or fields matching conversation prefix)
# and deletes the key only if no other fields remain.
_LUA_POP_SEGMENTS = """
local items = redis.call('HGETALL', KEYS[1])
if #items == 0 then
    return {}
end
local prefix = ARGV[1]
local popped = {}
local kept = 0
for i = 1, #items, 2 do
    local f = items[i]
    local v = items[i + 1]
    if prefix == '' or string.sub(f, 1, #prefix) == prefix then
        table.insert(popped, f)
        table.insert(popped, v)
        redis.call('HDEL', KEYS[1], f)
    else
        kept = kept + 1
    end
end
if kept == 0 then
    redis.call('DEL', KEYS[1])
end
return popped
"""


def bind_sender(sender: Optional[SenderFn]) -> None:
    global _sender
    _sender = sender


def is_computer_use_tool(tool_name: Any) -> bool:
    return isinstance(tool_name, str) and tool_name in COMPUTER_USE_TOOL_NAMES


def is_computer_use_visual_opener(tool_name: Any) -> bool:
    return is_computer_use_tool(tool_name) and tool_name not in COMPUTER_USE_READONLY_VISUAL_TOOLS


def is_valid_visual_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_VISUAL_ID_RE.fullmatch(value))


def _clean(value: Any) -> str:
    return str(value or "").strip() if isinstance(value, str) else ""


def _decode_str(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="strict")
    return str(raw) if raw is not None else ""


def _run_key(user_id: str, run_id: str) -> str:
    return f"cu_visual_run:{user_id}:{run_id}"


def _pending_key(user_id: str, device_id: str) -> str:
    return f"cu_visual_clear_pending:{user_id}:{device_id}"


def _conversation_prefix(conversation_id: str) -> str:
    conv_bytes = conversation_id.encode("utf-8")
    return f"{len(conv_bytes)}:{conversation_id}:"


def _encode_target_field(conversation_id: str, device_id: str) -> str:
    return f"{_conversation_prefix(conversation_id)}{device_id}"


def _decode_target_field(field: str) -> Optional[Tuple[str, str]]:
    raw = field.encode("utf-8")
    sep = raw.find(b":")
    if sep <= 0:
        return None
    try:
        conv_len = int(raw[:sep].decode("ascii"))
    except ValueError:
        return None
    if conv_len <= 0:
        return None
    conv_start = sep + 1
    conv_end = conv_start + conv_len
    if conv_end >= len(raw) or raw[conv_end : conv_end + 1] != b":":
        return None
    try:
        conversation_id = raw[conv_start:conv_end].decode("utf-8")
        device_id = raw[conv_end + 1 :].decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not conversation_id or not device_id:
        return None
    return conversation_id, device_id


def _now_ms() -> int:
    return int(time.time() * 1000)


def _wire_payload(
    *,
    clear_id: str,
    conversation_id: str,
    run_id: str,
    visual_id: str,
    reason: str,
) -> Dict[str, Any]:
    return {
        "type": "computer_use_visual_clear",
        "clear_id": clear_id,
        "conversation_id": conversation_id,
        "run_id": run_id,
        "computer_use_visual_id": visual_id,
        "reason": reason,
    }


def _decode_hash(raw_map: Any) -> Dict[str, str]:
    result: Dict[str, str] = {}
    if not isinstance(raw_map, dict):
        return result
    for k, v in cast(Dict[object, object], raw_map).items():
        try:
            result[_decode_str(k)] = _decode_str(v)
        except UnicodeDecodeError:
            continue
    return result


def resolve_or_start_segment(
    user_id: str,
    run_id: str,
    conversation_id: str,
    device_id: str,
    tool_name: str,
) -> Optional[str]:
    """Return the active 32-hex visual_id for (user, run, conv, device), or open one for opener tools.

    ``local_computer_screen_info`` never opens a new segment on its own: if an active segment
    already exists it reuses and refreshes TTL; otherwise it returns ``None`` with zero writes.
    Redis errors degrade silently to ``None`` so tool dispatch is never blocked.
    """
    uid = _clean(user_id)
    rid = _clean(run_id)
    cid = _clean(conversation_id)
    did = _clean(device_id)
    if not (uid and rid and cid and did) or not is_computer_use_tool(tool_name):
        return None
    r = redis_clients.redis_client_user
    if r is None:
        return None

    key = _run_key(uid, rid)
    field = _encode_target_field(cid, did)
    allow_create = is_computer_use_visual_opener(tool_name)

    try:
        if not allow_create:
            raw_cur = r.hget(key, field)
            cur = _decode_str(raw_cur) if raw_cur is not None else ""
            if is_valid_visual_id(cur):
                r.expire(key, _TTL)
                return cur
            return None

        candidate = uuid.uuid4().hex
        eval_fn = getattr(r, "eval", None)
        if callable(eval_fn):
            raw_res = eval_fn(
                _LUA_RESOLVE_OR_START,
                1,
                key,
                field,
                candidate,
                str(_TTL),
                str(_MAX_SEGMENTS_PER_RUN),
            )
            if not raw_res:
                return None
            vid = _decode_str(raw_res)
            return vid if is_valid_visual_id(vid) else None

        # Fallback for minimal mock Redis clients without Lua eval.
        raw_cur = r.hget(key, field)
        cur = _decode_str(raw_cur) if raw_cur is not None else ""
        if is_valid_visual_id(cur):
            r.expire(key, _TTL)
            return cur
        existing = _decode_hash(r.hgetall(key))
        if raw_cur is None and len(existing) >= _MAX_SEGMENTS_PER_RUN:
            return None
        hsetnx_fn = getattr(r, "hsetnx", None)
        if raw_cur is None and callable(hsetnx_fn):
            hsetnx_fn(key, field, candidate)
            cur = _decode_str(r.hget(key, field))
        else:
            r.hset(key, field, candidate)
            cur = candidate
        r.expire(key, _TTL)
        return cur if is_valid_visual_id(cur) else None
    except Exception:
        logger.warning(
            "computer_use_visual resolve_or_start_segment failed run=%s device=%s tool=%s",
            rid, did, tool_name, exc_info=True,
        )
        return None


def _pop_active_segments(r: Any, key: str, conversation_id: str) -> List[Tuple[str, str]]:
    """Atomically pop matching active segments before any await."""
    prefix = _conversation_prefix(conversation_id) if conversation_id else ""
    eval_fn = getattr(r, "eval", None)
    if callable(eval_fn):
        raw_list = eval_fn(_LUA_POP_SEGMENTS, 1, key, prefix)
        if not isinstance(raw_list, (list, tuple)):
            return []
        seq: List[object] = list(cast(Any, raw_list))
        out: List[Tuple[str, str]] = []
        for idx in range(0, len(seq) - 1, 2):
            try:
                out.append((_decode_str(seq[idx]), _decode_str(seq[idx + 1])))
            except UnicodeDecodeError:
                continue
        return out

    # Fallback for minimal mock Redis clients without Lua eval.
    # Always delete matched fields synchronously before returning (before any await).
    entries = _decode_hash(r.hgetall(key))
    matched: List[Tuple[str, str]] = []
    matched_fields: List[str] = []
    for field, visual_id in entries.items():
        if not prefix or field.startswith(prefix):
            matched.append((field, visual_id))
            matched_fields.append(field)
    if matched_fields:
        r.hdel(key, *matched_fields)
    return matched


def _record_pending_clear(
    r: Any,
    user_id: str,
    device_id: str,
    *,
    clear_id: str,
    conversation_id: str,
    run_id: str,
    visual_id: str,
    reason: str,
) -> None:
    pending_key = _pending_key(user_id, device_id)
    now_ms = _now_ms()
    entries = _decode_hash(r.hgetall(pending_key))
    if len(entries) >= _MAX_PENDING_PER_DEVICE:
        overflow = len(entries) - _MAX_PENDING_PER_DEVICE + 1
        ranked: List[Tuple[int, str]] = []
        for raw_cid, raw_val in entries.items():
            ts = 0
            try:
                parsed = json.loads(raw_val)
                if isinstance(parsed, dict):
                    ts = int(cast(Dict[str, Any], parsed).get("created_at") or 0)
            except Exception:
                ts = 0
            ranked.append((ts, raw_cid))
        ranked.sort()
        evict_fields = [cid_key for _, cid_key in ranked[:overflow]]
        if evict_fields:
            r.hdel(pending_key, *evict_fields)

    record = {
        "clear_id": clear_id,
        "conversation_id": conversation_id,
        "run_id": run_id,
        "computer_use_visual_id": visual_id,
        "reason": reason,
        "created_at": now_ms,
    }
    r.hset(
        pending_key,
        clear_id,
        json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )
    r.expire(pending_key, _TTL)


async def clear_run(
    user_id: str,
    run_id: str,
    reason: str,
    *,
    conversation_id: Optional[str] = None,
) -> int:
    """Atomically close active Computer Use visual segments for a run and emit WS clears.

    - O(1) no-op when no active segment exists for the run.
    - Pops active segments and writes bounded pending entries BEFORE any await so concurrent
      new segments can never be wiped by an in-flight clear.
    - Never raises on Redis or transport failure.
    """
    uid = _clean(user_id)
    rid = _clean(run_id)
    cid_filter = _clean(conversation_id)
    clean_reason = _clean(reason)
    if not uid or not rid:
        return 0
    r = redis_clients.redis_client_user
    if r is None:
        return 0

    key = _run_key(uid, rid)
    deliveries: List[Tuple[str, Dict[str, Any]]] = []
    try:
        exists_fn = getattr(r, "exists", None)
        if callable(exists_fn) and not exists_fn(key):
            return 0
        popped = _pop_active_segments(r, key, cid_filter)
        if not popped:
            return 0
        for field, visual_id in popped:
            target = _decode_target_field(field)
            if target is None or not is_valid_visual_id(visual_id):
                continue
            conv_id, device_id = target
            clear_id = uuid.uuid4().hex
            try:
                _record_pending_clear(
                    r,
                    uid,
                    device_id,
                    clear_id=clear_id,
                    conversation_id=conv_id,
                    run_id=rid,
                    visual_id=visual_id,
                    reason=clean_reason,
                )
            except Exception:
                logger.warning(
                    "computer_use_visual record_pending failed run=%s device=%s",
                    rid, device_id, exc_info=True,
                )
            deliveries.append(
                (
                    device_id,
                    _wire_payload(
                        clear_id=clear_id,
                        conversation_id=conv_id,
                        run_id=rid,
                        visual_id=visual_id,
                        reason=clean_reason,
                    ),
                )
            )
    except Exception:
        logger.warning("computer_use_visual clear_run failed run=%s", rid, exc_info=True)
        return 0

    sender = _sender
    if sender is not None and deliveries:
        by_device: Dict[str, List[Dict[str, Any]]] = {}
        for device_id, payload in deliveries:
            by_device.setdefault(device_id, []).append(payload)
        budget = max(0.0, float(_SEND_BUDGET_SECONDS))
        tasks: List[asyncio.Task[None]] = [
            asyncio.create_task(_send_device_batch(sender, uid, dev_id, payloads, rid))
            for dev_id, payloads in by_device.items()
        ]
        try:
            done, pending = await asyncio.wait(tasks, timeout=budget)
            if pending:
                logger.warning(
                    "computer_use_visual_clear send timed out run=%s pending_devices=%d/%d",
                    rid,
                    len(pending),
                    len(tasks),
                )
                await _cancel_and_drain(list(pending))
            for t in done:
                if not t.cancelled():
                    exc = t.exception()
                    if exc is not None:
                        raise exc
        except asyncio.CancelledError:
            await _cancel_and_drain(tasks)
            raise
    return len(deliveries)


async def _cancel_and_drain(tasks: List[asyncio.Task[None]]) -> None:
    pending = [t for t in tasks if not t.done()]
    if not pending:
        return
    for t in pending:
        t.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def _send_device_batch(
    sender: SenderFn,
    uid: str,
    device_id: str,
    payloads: List[Dict[str, Any]],
    run_id: str,
) -> None:
    for payload in payloads:
        try:
            ok = await sender(uid, device_id, payload)
        except Exception:
            logger.warning(
                "computer_use_visual_clear send failed run=%s device=%s",
                run_id,
                device_id,
                exc_info=True,
            )
            break
        if not ok:
            break


async def flush_device(user_id: str, device_id: str) -> int:
    """Replay unacknowledged pending clears to a freshly authenticated device connection."""
    uid = _clean(user_id)
    did = _clean(device_id)
    sender = _sender
    r = redis_clients.redis_client_user
    if not uid or not did or r is None or sender is None:
        return 0

    key = _pending_key(uid, did)
    now_ms = _now_ms()
    max_age_ms = _TTL * 1000
    valid_items: List[Tuple[int, str, Dict[str, Any]]] = []
    stale_fields: List[str] = []

    try:
        entries = _decode_hash(r.hgetall(key))
        if not entries:
            return 0
        for raw_field, raw_val in entries.items():
            try:
                parsed: Any = json.loads(raw_val)
            except Exception:
                stale_fields.append(raw_field)
                continue
            if not isinstance(parsed, dict):
                stale_fields.append(raw_field)
                continue
            item = cast(Dict[str, Any], parsed)
            clear_id = _clean(item.get("clear_id"))
            conv_id = _clean(item.get("conversation_id"))
            run_id = _clean(item.get("run_id"))
            visual_id = _clean(item.get("computer_use_visual_id"))
            reason = _clean(item.get("reason"))
            try:
                created_at = int(item.get("created_at") or 0)
            except (TypeError, ValueError):
                created_at = 0
            if (
                not clear_id
                or clear_id != raw_field
                or not conv_id
                or not run_id
                or not is_valid_visual_id(visual_id)
                or (created_at > 0 and now_ms - created_at > max_age_ms)
            ):
                stale_fields.append(raw_field)
                continue
            valid_items.append(
                (
                    created_at,
                    clear_id,
                    _wire_payload(
                        clear_id=clear_id,
                        conversation_id=conv_id,
                        run_id=run_id,
                        visual_id=visual_id,
                        reason=reason,
                    ),
                )
            )
        if stale_fields:
            r.hdel(key, *stale_fields)
    except Exception:
        logger.warning("computer_use_visual flush_device read failed device=%s", did, exc_info=True)
        return 0

    valid_items.sort(key=lambda entry: (entry[0], entry[1]))
    deadline = time.monotonic() + max(0.0, float(_SEND_BUDGET_SECONDS))
    sent = 0
    for idx, (_, _, payload) in enumerate(valid_items):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning(
                "computer_use_visual flush_device timed out device=%s sent=%d remaining=%d",
                did,
                sent,
                len(valid_items) - idx,
            )
            break
        try:
            ok = await asyncio.wait_for(sender(uid, did, payload), timeout=remaining)
        except asyncio.TimeoutError:
            logger.warning(
                "computer_use_visual flush_device send timed out device=%s sent=%d remaining=%d",
                did,
                sent,
                len(valid_items) - idx,
            )
            break
        except Exception:
            logger.warning("computer_use_visual flush_device send failed device=%s", did, exc_info=True)
            break
        if not ok:
            break
        sent += 1
    return sent


def acknowledge(user_id: str, device_id: str, clear_id: str) -> bool:
    """Remove a pending clear only after the authenticated owning device confirms ok:true."""
    uid = _clean(user_id)
    did = _clean(device_id)
    cid = _clean(clear_id)
    if not uid or not did or not cid:
        return False
    r = redis_clients.redis_client_user
    if r is None:
        return False
    try:
        removed = r.hdel(_pending_key(uid, did), cid)
        return bool(int(cast(Any, removed) or 0) > 0)
    except Exception:
        logger.warning("computer_use_visual acknowledge failed device=%s", did, exc_info=True)
        return False
