"""Authorization and isolated dispatch for protected reply continuations."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from typing import Any, cast

from agent.identity_system.storage import agent_record_access_facts, get_agent_profile
from agent.llm_system import request_capture
from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk
from infra import sqlite

from .data import completions
from .data.protected_replies import ProtectedReplyStore
from .protected_reply_envelope import ReplyScope


def store() -> ProtectedReplyStore:
    sqlite.get_conn()  # Apply the same test isolation guard as the main database.
    return ProtectedReplyStore(sqlite.DB_PATH.with_suffix(".protected-replies.sqlite"))


def binding(redis: Any, uid: str, cid: str) -> tuple[str, str, str] | None:
    if redis is None:
        return None
    meta = json.loads(redis.get(f"conversation:{uid}:{cid}") or "{}")
    aid = meta.get("bound_agent_id")
    if meta.get("encrypted") or not isinstance(aid, str) or not aid:
        return None
    attributes = agent_record_access_facts(redis, uid, aid)
    if not attributes or not attributes[0]:
        return None
    profile = get_agent_profile(redis, uid, aid)
    blob = profile.get("k_agent_blob")
    if not blob:
        return None
    revision = hashlib.sha256(json.dumps([attributes[1], blob]).encode()).hexdigest()
    return aid, str(meta.get("agent_binding_revision") or "initial"), revision


def authorized(redis: Any, scope: ReplyScope, *, tail: bool = True) -> bool:
    if binding(redis, scope.account_id, scope.conversation_id) != (
        scope.agent_id, scope.binding_revision, scope.agent_key_revision,
    ):
        return False
    if tail:
        return completions.recommendation_tail(scope.account_id, scope.conversation_id) == (
            scope.source_run_id, scope.source_message_id, scope.source_message_version, False,
        )
    return [scope.source_message_id, scope.source_message_version] in completions.versions(
        scope.account_id, scope.conversation_id, scope.source_run_id,
    )


def parse_scope(value: Any, uid: str, cid: str) -> ReplyScope | None:
    if not isinstance(value, dict):
        return None
    try:
        scope = ReplyScope(**cast(dict[str, Any], value))
    except TypeError:
        return None
    if scope.account_id != uid or scope.conversation_id != cid:
        return None
    if type(scope.source_message_version) is not int or scope.source_message_version < 0:
        return None
    if any(not isinstance(item, str) or not item or len(item) > 256
           for name, item in asdict(scope).items() if name != "source_message_version"):
        return None
    return scope


async def respond(llm: Any, messages: list[dict[str, Any]], text: str, model: str) -> str:
    """A protected text continuation. No tools, normal chat history, capture or dispatch."""
    from agent.llm_system.auxiliary_model import get_litellm_model_and_kwargs
    from .reply_recommendations import RECOMMENDATION_MODEL_KWARG

    wire_model, options = get_litellm_model_and_kwargs(model)
    with request_capture.scope(None):
        stream = await llm.acompletion(
            **{
                **options, "model": wire_model, "stream": True, "max_tokens": 1024,
                "messages": [*messages, {"role": "user", "content": text}],
                "no-log": True, "num_retries": 0, "_flops_retry_managed": True,
                RECOMMENDATION_MODEL_KWARG: model,
            },
        )
        answer = ""
        terminal = None
        try:
            async for chunk in stream:
                if isinstance(chunk, TextStreamChunk):
                    answer += chunk.text
                    if len(answer) > 8192:
                        return ""
                elif isinstance(chunk, FinishStreamChunk):
                    terminal = chunk.reason or terminal
        finally:
            close = getattr(stream, "aclose", None)
            if close:
                await close()
    return answer if terminal in {"stop", "end_turn", "completed", "done"} else ""
