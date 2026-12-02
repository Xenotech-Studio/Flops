"""Bind notification attribution to its owning task, never its execution device."""
from typing import Any, Sequence, cast

from infra.device_attribution import sanitize_device_id


def task_origin(user_id: str, conversation_id: str, task_id: str, source: Any) -> dict[str, str]:
    return {
        'user_id': user_id,
        'conversation_id': conversation_id,
        'task_id': task_id,
        'device_id': sanitize_device_id(source),
    }


def background_origin(messages: Sequence[dict[str, Any]], user_id: str, conversation_id: str) -> str:
    from .message_list import MessageList, _is_on_running_event_loop  # pyright: ignore[reportPrivateUsage]
    sources: set[str] = set()
    lo = (
        messages.window_start
        if (isinstance(messages, MessageList) and messages.is_windowed and _is_on_running_event_loop())
        else 0
    )
    for idx in range(len(messages) - 1, lo - 1, -1):
        message = messages.raw_at(idx) if isinstance(messages, MessageList) else messages[idx]
        if not (message.get('role') == 'user' and message.get('isMeta')
                and message.get('kind') == 'task_event' and message.get('arrival') == 'trigger'):
            break
        event = message.get('task_event')
        if not isinstance(event, dict):
            return ''
        event = cast(dict[str, Any], event)
        binding = event.get('origin_attribution')
        if not isinstance(binding, dict):
            return ''
        binding = cast(dict[str, Any], binding)
        event_id = event.get('task_id') or event.get('child_conversation_id')
        if (not event_id or binding.get('task_id') != event_id
                or binding.get('user_id') != user_id
                or binding.get('conversation_id') != conversation_id):
            return ''
        source = sanitize_device_id(binding.get('device_id'))
        if not source:
            return ''
        sources.add(source)
    return sources.pop() if len(sources) == 1 else ''
