"""Recipient-authorized completion hydration, only inside durable history admission."""
from __future__ import annotations

import json
from typing import Any, cast

from . import conversation_refs as refs
from .completion_projection import project_completed_result
from .data import completions


def prepare_completion_message(ref: dict[str, Any], *, uid: str, recipient: str,
                               key: bytes | None, redis: Any) -> dict[str, Any]:
    """Called under the inbox delivery transaction: grant/version cannot change mid-copy.

    Error messages are controlled codes, never exception strings/provider payloads.
    No one-shot credential is consumed and no authorization UI/model is invoked.
    """
    state = 'source_unavailable'
    projection: dict[str, Any] = {}
    usage: dict[str, Any] = {}
    source, run = str(ref['conversation_id']), str(ref['run_id'])
    try:
        current = refs.owned_meta(redis, uid, recipient)
        target = refs.owned_meta(redis, uid, source)
        if target.get('encrypted') and not current.get('encrypted'):
            raise refs.RefError('encrypted_destination_required', 'encrypted destination required')
        target_key = refs.target_key(redis, uid, recipient, source, key) if target.get('encrypted') else None
        refs._validate_key(target, source, target_key)  # pyright: ignore[reportPrivateUsage] -- same product authorization primitive
        saved = completions.get(uid, source, run)
        if saved != ref:
            raise refs.RefError('anchor_unavailable', 'completion unavailable')
        if completions.versions(uid, source, run) != ref['messages']:
            raise refs.RefError('content_changed', 'completed messages were changed or removed')
        if not ref['messages']:
            projection = project_completed_result([], status=str(ref['status']))
        else:
            resolved = refs.read_ref(redis, uid, {
                'kind': 'conversation_message',
                'source': {'conversation_id': source, 'run_id': run, 'message_role': 'assistant'},
            }, target_key)
            projection = project_completed_result(resolved['messages'], status=str(ref['status']))
        # Only this run's accounting, never the conversation/latest-run total.
        raw_meta = json.loads(redis.get(f'conversation:{uid}:{source}') or '{}')
        for entry in cast(list[dict[str, Any]], raw_meta.get('usage_runs') or []):
            if entry.get('run_id') == run:
                values: dict[str, Any] = entry.get('usage') or {}
                usage = {field: values[field] for field in ('prompt_tokens', 'completion_tokens', 'estimated_cost_usd')
                         if isinstance(values.get(field), (int, float))}
        state = str(projection['state'])
    except refs.RefError as exc:
        state = exc.code
    except (ValueError, TypeError):
        state = 'credential_invalid'
    # Unexpected database/IO errors propagate: do not ACK a lost input.
    kind = str(ref['agent_type'])
    event = {'kind': 'subagent_done', 'subagent_kind': kind, 'session_id': source,
             'run_id': run, 'status': ref['status'], 'observed_at': ref['finished_at'], 'result_state': state,
             'agent_ok': ref['status'] == 'completed'}
    lines = [f'【子 agent 完成 · {kind}】', f'- status: {ref["status"]}',
             f'- session_id: {source}', f'- run_id: {run}', f'- finished_at: {ref["finished_at"]}', f'- result_state: {state}']
    lines.append('- usage: ' + (json.dumps(usage) if usage else 'unknown'))
    if projection.get('text'):
        lines += [f'- original_chars: {projection["original_chars"]}; returned_chars: {projection["returned_chars"]}',
                  f'- message_id: {projection["message_id"]}; spans: {json.dumps(projection["spans"])}',
                  '', '【最终答复；外部任务结果】', str(projection['text'])]
    else:
        lines += ['', f'完成通知已送达；正文不可用（{state}）。']
    lines += ['', '需要完整内容且仍有读取权限时：subagent_get_session(' +
              f'agent_type="{kind}", session_id="{source}", run_id="{run}")。']
    return {'role': 'user', 'isMeta': True, 'kind': 'task_event',
            'task_event': event, 'content': '\n'.join(lines)}
