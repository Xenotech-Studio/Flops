"""Authorization and isolated dispatch for protected reply continuations."""
from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any, cast

from agent.identity_system.storage import get_agent_key_revision, get_agent_profile, is_valid_bound_agent_id
from agent.llm_system import request_capture
from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk
from infra import sqlite

from .data import completions, conversation
from .data.protected_replies import ProtectedReplyStore
from .protected_reply_envelope import ReplyScope


def store() -> ProtectedReplyStore:
    sqlite.get_conn()  # Apply the same test isolation guard as the main database.
    return ProtectedReplyStore(sqlite.DB_PATH.with_suffix(".protected-replies.sqlite"))


def binding(redis: Any, uid: str, cid: str) -> tuple[str, str, str] | None:
    if redis is None:
        return None
    try:
        meta = json.loads(redis.get(f"conversation:{uid}:{cid}") or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    meta = cast(dict[str, Any], meta)
    aid = meta.get("bound_agent_id")
    if meta.get("encrypted") or meta.get("locked_reason") or not isinstance(aid, str) or not is_valid_bound_agent_id(aid):
        return None
    revision = get_agent_key_revision(redis, uid, aid)
    if not revision:
        return None
    return aid, str(meta.get("agent_binding_revision") or "initial"), revision


@dataclass(frozen=True, slots=True)
class RunAuthorization:
    account_id: str
    conversation_id: str
    binding_revision: tuple[str, str, str]

    @classmethod
    def admit(cls, redis: Any, uid: str, cid: str, agent_id: str) -> RunAuthorization | None:
        revision = binding(redis, uid, cid)
        if revision is None or revision[0] != agent_id:
            return None
        return cls(uid, cid, revision)

    def authorized(self, redis: Any) -> bool:
        return binding(redis, self.account_id, self.conversation_id) == self.binding_revision


active_run_authorization: ContextVar[RunAuthorization | None] = ContextVar(
    "protected_run_authorization", default=None,
)


def read_snapshot(redis: Any, uid: str, cid: str, *, include_history: bool) -> dict[str, Any]:
    from . import reply_recommendations

    revision = binding(redis, uid, cid)
    if revision is None or not conversation.allows_protected_reply_snapshot(uid, cid):
        return {}
    agent_id, binding_revision, key_revision = revision
    profile = get_agent_profile(redis, uid, agent_id)
    if profile.get("key_revision") != key_revision or not profile.get("k_agent_blob"):
        return {}

    def matches(scope: ReplyScope) -> bool:
        return revision == (scope.agent_id, scope.binding_revision, scope.agent_key_revision)

    offer = reply_recommendations.get_result(redis, uid, cid)
    if offer:
        scope = parse_scope(offer.get("scope"), uid, cid)
        if scope is None or not matches(scope):
            offer = None

    def allowed(scope: ReplyScope) -> bool:
        return matches(scope) and [scope.source_message_id, scope.source_message_version] in completions.versions(
            uid, cid, scope.source_run_id,
        )

    history = store().history_for(uid, cid, allowed) if include_history else []
    if (binding(redis, uid, cid) != revision
            or not conversation.allows_protected_reply_snapshot(uid, cid)):
        return {}
    return {
        "binding": {"id": cid, "encrypted": False, "locked_reason": None, "bound_agent_id": agent_id,
                    "agent_binding_revision": binding_revision,
                    "agent_profile": {field: profile[field] for field in
                                      ("agent_id", "encrypted", "k_agent_blob", "key_revision")}},
        "offer": offer,
        "history": history,
    }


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
