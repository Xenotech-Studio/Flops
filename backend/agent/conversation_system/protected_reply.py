"""Authorization and isolated dispatch for protected reply continuations."""
from __future__ import annotations

import json
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any, cast

from agent.identity_system.storage import (
    agent_record_access_facts,
    get_agent_key_revision,
    get_agent_profile,
    is_valid_bound_agent_id,
)
from agent.llm_system import request_capture
from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk
from infra import sqlite

from .data import completions, conversation
from .data.protected_replies import ProtectedReplyStore
from .protected_reply_envelope import ReplyScope


def store() -> ProtectedReplyStore:
    sqlite.get_conn()  # Apply the same test isolation guard as the main database.
    return ProtectedReplyStore(sqlite.DB_PATH.with_suffix(".protected-replies.sqlite"))


def binding_state(
    redis: Any, uid: str, cid: str, *, require_sqlite: bool = False,
) -> tuple[str, tuple[str, str, str] | None]:
    """Tri-state encrypted-Agent binding check: ('bound', rev) | ('unbound', None) | ('unknown', None).

    Any missing Redis conversation/Agent key, Redis error, SQLite/Redis binding mismatch, or
    locked conversation returns ('unknown', None) so callers fail closed instead of mistaking
    missing Redis state for an unbound ordinary conversation.
    """
    if redis is None:
        return "unknown", None
    try:
        raw = redis.get(f"conversation:{uid}:{cid}")
    except Exception:
        return "unknown", None
    if raw is None:
        return "unknown", None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return "unknown", None
    if not isinstance(parsed, dict):
        return "unknown", None
    meta = cast(dict[str, Any], parsed)
    try:
        sql_state = conversation.recommendation_root_state(uid, cid)
    except Exception:
        return "unknown", None
    if sql_state is None and require_sqlite:
        return "unknown", None
    if meta.get("locked_reason") or (sql_state is not None and sql_state.get("locked_reason")):
        return "unknown", None
    redis_enc = bool(meta.get("encrypted"))
    if sql_state is not None and redis_enc != bool(sql_state.get("encrypted")):
        return "unknown", None
    if redis_enc:
        return "unbound", None
    redis_aid = str(meta.get("bound_agent_id") or "").strip()
    sql_aid = str(sql_state.get("bound_agent_id") or "").strip() if sql_state is not None else ""
    if sql_state is not None and redis_aid != sql_aid:
        return "unknown", None
    if not redis_aid:
        return "unbound", None
    if not is_valid_bound_agent_id(redis_aid):
        return "unknown", None
    redis_bind_rev = str(meta.get("agent_binding_revision") or "initial")
    if sql_state is not None:
        sql_bind_rev = str(sql_state.get("agent_binding_revision") or "initial")
        if redis_bind_rev != sql_bind_rev:
            return "unknown", None
    try:
        facts = agent_record_access_facts(redis, uid, redis_aid)
    except Exception:
        return "unknown", None
    if facts is None:
        return "unknown", None
    if not facts[0]:
        return "unbound", None
    try:
        revision = get_agent_key_revision(redis, uid, redis_aid)
    except Exception:
        return "unknown", None
    if not revision:
        return "unknown", None
    return "bound", (redis_aid, redis_bind_rev, revision)


def binding(redis: Any, uid: str, cid: str) -> tuple[str, str, str] | None:
    state, rev = binding_state(redis, uid, cid)
    return rev if state == "bound" else None


def ordinary_allowed(redis: Any, uid: str, cid: str) -> bool:
    """Return True only when confirmed NOT bound to an encrypted Agent (unknown fails closed)."""
    return binding_state(redis, uid, cid, require_sqlite=True)[0] == "unbound"


def prune_stale_offers(redis: Any, uid: str, cid: str) -> int:
    """Reclaim only provably superseded/revoked offers; sample live state INSIDE BEGIN IMMEDIATE."""
    def make_predicate() -> Callable[[ReplyScope], bool] | None:
        state, current_binding = binding_state(redis, uid, cid)
        if state == "unknown":
            return None
        try:
            tail = completions.recommendation_tail(uid, cid)
        except Exception:
            tail = None

        def is_provably_stale(scope: ReplyScope) -> bool:
            try:
                current_versions = completions.versions(uid, cid, scope.source_run_id)
            except Exception:
                return False
            if [scope.source_message_id, scope.source_message_version] not in current_versions:
                return True
            if tail is not None and tail != (
                scope.source_run_id, scope.source_message_id, scope.source_message_version, False,
            ):
                return True
            if state == "unbound":
                return True
            if state == "bound" and current_binding != (
                scope.agent_id, scope.binding_revision, scope.agent_key_revision,
            ):
                return True
            return False

        return is_provably_stale

    try:
        storage = store()
        if not storage.has_active_offers(uid, cid):
            return 0
        return storage.prune_stale_offers(uid, cid, make_predicate)
    except Exception:
        return 0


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

    state, revision = binding_state(redis, uid, cid)
    if state == "unknown":
        return {}
    if revision is None or not conversation.allows_protected_reply_snapshot(uid, cid):
        if state == "unbound":
            prune_stale_offers(redis, uid, cid)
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
    if offer is None:
        prune_stale_offers(redis, uid, cid)
    generating = (
        offer is None
        and reply_recommendations.get_generating_identity(
            redis, uid, cid, protected=True, agent_binding=revision,
        )
        is not None
    )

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
        **({"generating": True} if generating else {}),
    }


def offer_publication_state(
    scope: ReplyScope, options_id: str, *, allow_legacy_unexpired: bool = True,
) -> str:
    """Tri-state publication check: 'published' | 'unpublished' | 'unknown'.

    - 'published': confirmed durable published+persistent record in main SQLite matching `scope`
      (or, when `allow_legacy_unexpired=True`, an unexpired pre-patch finite-TTL offer).
    - 'unpublished': confirmed NOT published (storage queries succeeded without a matching record).
    - 'unknown': main SQLite or ProtectedReplyStore query failed; callers MUST fail closed
      (neither expose/adopt NOR overwrite an existing sealed offer).
    """
    if options_id != scope.source_run_id:
        return "unpublished"
    try:
        row = completions.recommendation_for_tail(
            scope.account_id, scope.conversation_id,
            scope.source_run_id, scope.source_message_id, scope.source_message_version, False,
        )
    except Exception:
        return "unknown"
    if row is not None and row.get("agent_scope"):
        try:
            archived_scope = parse_scope(
                json.loads(row["agent_scope"]), scope.account_id, scope.conversation_id,
            )
        except (TypeError, ValueError):
            archived_scope = None
        if archived_scope == scope:
            return "published"
    if not allow_legacy_unexpired:
        return "unpublished"
    try:
        return "published" if store().has_unexpired_finite_offer(scope, options_id) else "unpublished"
    except Exception:
        return "unknown"


def offer_published(scope: ReplyScope, options_id: str, *, allow_legacy_unexpired: bool = True) -> bool:
    """Fail-closed boolean gate for read/adoption paths: True ONLY when positively 'published'."""
    return offer_publication_state(
        scope, options_id, allow_legacy_unexpired=allow_legacy_unexpired,
    ) == "published"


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
