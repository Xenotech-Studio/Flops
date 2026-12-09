"""Projection of pending Flops notifications, stored in the existing subagent session.

A subscription is not work. Only an accepted delegation creates a wait; its revision
is captured at run clearance so an older completion cannot consume a newer wait.
No executor/device identity or separate task registry is introduced here.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, cast

from redis.exceptions import WatchError
from .store import (
    SUBAGENT_SESSION_TTL_SECONDS, subagent_session_key, subagent_sessions_index_key,
    list_subagent_sessions, is_conversation_subscribed,
)


def _update(r: Any, user: str, child: str, change: Callable[[dict[str, Any]], bool]) -> bool:
    key = subagent_session_key(user, child)
    with r.pipeline() as pipe:
        while True:
            try:
                pipe.watch(key)
                rec = json.loads(pipe.get(key) or '{}')
                if not change(rec):
                    return False
                rec.update(session_id=child, updated_at=datetime.now(timezone.utc).isoformat())
                pipe.multi()
                pipe.set(key, json.dumps(rec), ex=SUBAGENT_SESSION_TTL_SECONDS)
                pipe.sadd(subagent_sessions_index_key(user), child)
                pipe.execute()
                return True
            except WatchError:
                continue


def begin_wait(r: Any, user: str, child: str, parent: str, track: str, *, kind: str = 'flops') -> str:
    if kind not in ('flops', 'grok'):
        raise ValueError('unknown cloud subagent kind')
    revision = uuid.uuid4().hex
    def change(rec: dict[str, Any]) -> bool:
        waits = dict(rec.get('notification_waits') or {})
        if track == 'notify':
            waits[parent] = {'started_at': datetime.now(timezone.utc).isoformat()}
        else:
            waits.pop(parent, None)
        rec.update(kind=kind, status='spawned', track=track,
                   notification_revision=revision, notification_waits=waits)
        return True
    _update(r, user, child, change)
    return revision


def cancel_wait(r: Any, user: str, child: str, parent: str) -> None:
    def change(rec: dict[str, Any]) -> bool:
        waits = dict(rec.get('notification_waits') or {})
        if parent not in waits:
            return False
        waits.pop(parent)
        rec.update(notification_waits=waits)
        return True
    _update(r, user, child, change)


def finish_wait(r: Any, user: str, child: str, revision: str, status: str) -> bool:
    def change(rec: dict[str, Any]) -> bool:
        if not revision or rec.get('notification_revision') != revision or rec.get('status') not in {'spawned', 'running', 'awaiting_input'}:
            return False
        rec.update(notification_waits={}, status=status)
        return True
    return _update(r, user, child, change)


def update_result(r: Any, user: str, child: str, revision: str, patch: dict[str, Any]) -> bool:
    def change(rec: dict[str, Any]) -> bool:
        if rec.get('notification_revision') != revision:
            return False
        rec.update(patch)
        return True
    return _update(r, user, child, change)


def input_work_state(counts: dict[str, int], live: bool) -> dict[str, Any]:
    """Real execution takes precedence over other inputs blocked on client keys."""
    waiting = counts.get('waiting_key', 0)
    if live:
        status = 'running'
    elif counts.get('pending', 0):
        status = 'queued'
    elif waiting:
        status = 'waiting_key'
    else:
        return {}
    return {'status': status, 'waiting_key_count': waiting}


def waiting_projection(r: Any, user: str, *, is_busy: Callable[[str, dict[str, Any]], bool] | None = None,
                       work_state: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
                       first_match_for: str | None = None,
                       raise_on_error: bool = False) -> dict[str, dict[str, Any]]:
    """Project authorized accepted waits, or find one for the requested parent."""
    out: dict[str, dict[str, Any]] = {}
    candidates: list[tuple[dict[str, Any], dict[str, dict[str, Any]], str]] = []
    for rec in list_subagent_sessions(r, user, running=True, limit=100000, prune_stale=False,
                                      raise_on_error=raise_on_error):
        if rec.get('kind') not in ('flops', 'grok'):
            continue
        if 'notification_waits' in rec:
            raw_waits = rec.get('notification_waits')
            if not isinstance(raw_waits, dict):
                if raise_on_error:
                    raise ValueError('invalid cloud subagent notification_waits')
                continue
            waits: dict[str, dict[str, Any]] = cast(dict[str, dict[str, Any]], raw_waits)
            if not waits:
                continue
            if first_match_for is not None and first_match_for not in waits:
                continue
        elif rec.get('track') == 'notify':
            waits = {}
        elif rec.get('track') in ('none', 'sync'):
            continue
        else:
            if raise_on_error:
                raise ValueError('incomplete cloud subagent tracking metadata')
            continue
        child = str(rec.get('session_id') or '').strip()
        if not child:
            if raise_on_error:
                raise ValueError('missing cloud subagent session_id')
            continue
        candidates.append((rec, waits, child))
    if not candidates:
        return out
    child_keys = [f'conversation:{user}:{child}' for _, _, child in candidates]
    raw_metas: list[Any] = list(r.mget(child_keys) or []) if len(child_keys) > 1 else [r.get(child_keys[0])]
    if raise_on_error and len(raw_metas) != len(child_keys):
        raise RuntimeError('cloud background child metadata count mismatch')
    parent_exists_cache: dict[str, bool] = {}
    for idx, (rec, waits, child) in enumerate(candidates):
        raw_m = raw_metas[idx] if idx < len(raw_metas) else None
        if raw_m is None:
            if raise_on_error:
                raise RuntimeError(f'missing child conversation metadata: {child}')
            continue
        try:
            parsed_m = json.loads(raw_m)
        except (TypeError, ValueError):
            if raise_on_error:
                raise
            continue
        if not isinstance(parsed_m, dict) or not parsed_m:
            if raise_on_error:
                raise RuntimeError(f'invalid child conversation metadata: {child}')
            continue
        meta = cast(dict[str, Any], parsed_m)
        if is_busy is not None and not is_busy(child, meta):
            continue
        state = work_state(child, meta) if work_state else {'status': 'waiting_notification'}
        if not state:
            continue
        # The notification wait can span queued inputs and multiple runs.
        # Expose only the current live run's own start for elapsed-time displays.
        run_started_at = meta.get('active_chat_v2_run_started_at')
        if state.get('status') == 'running' and meta.get('active_chat_v2_run_id') and isinstance(run_started_at, str) and run_started_at:
            state = {**state, 'runStartedAt': run_started_at}
        # Read-only compatibility for an in-flight native delegation created before
        # this field existed. Explicit empty waits (none/completed/cancelled) stay empty.
        if 'notification_waits' not in rec and rec.get('track') == 'notify' and meta.get('subagent_track') == 'notify':
            parent = str(meta.get('subagent_spawner_conversation_id') or '')
            if parent:
                waits = {parent: {'started_at': rec.get('updated_at')}}
        for parent, wait in waits.items():
            if first_match_for is not None and first_match_for != parent:
                continue
            if parent == child:
                continue
            exists = parent_exists_cache.get(parent)
            if exists is None:
                exists = bool(r.exists(f'conversation:{user}:{parent}'))
                parent_exists_cache[parent] = exists
            if not exists:
                continue
            native = meta.get('subagent_spawner_conversation_id') == parent and meta.get('subagent_track') == 'notify'
            if not native and not is_conversation_subscribed(r, user, parent, child):
                continue
            identity = f"{rec['kind']}:{child}"
            out.setdefault(parent, {})[identity] = {
                'kind': 'flops_conversation', 'conversationId': child,
                'agent_type': rec['kind'],
                'description': (str(meta.get('title') or '') if not meta.get('encrypted') else '') or ('Grok · X 研究' if rec['kind'] == 'grok' else 'Flops 对话（标题不可用）'),
                **state, 'startedAt': wait.get('started_at'),
            }
            if first_match_for is not None:
                return out
    return out
