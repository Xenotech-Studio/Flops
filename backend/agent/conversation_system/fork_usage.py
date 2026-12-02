"""Build a child-owned display estimate before exposing a newly created fork.

No Run, model call, message append, or parent usage anchor is involved. Only
numeric telemetry leaves the child-key scope; response history is loaded separately.
"""
from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, cast

from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv, clear_active_kagent, set_active_kagent
from agent.identity_system.storage import _agent_record_key  # pyright: ignore[reportPrivateUsage]
from flops_agent.crypto import aes_gcm_decrypt
from . import context_policy, context_usage
from .data import hybrid_store, context_usage_boundary
from .flops_runner import FlopsRunner
from .flops_session import FlopsSession
from .message_crypto import ENCRYPTED_FIELDS
from .store import patch_conversation_root_meta


async def initialize_fork_usage(*, runtime: Any, redis: Any, user_id: str,
                                conversation_id: str, model_id: str,
                                child_key: bytes | None, agent_key: bytes | None = None,
                                persist: bool = True,
                                preloaded_conversation: dict[str, Any] | None = None) -> dict[str, Any] | None:
    token = set_active_kconv(child_key) if child_key is not None else None
    agent_token = set_active_kagent(agent_key) if agent_key is not None else None
    try:
        if preloaded_conversation is not None:
            # Caller just created & encrypted the child in memory under child_key;
            # reuse its verified plaintext messages directly instead of re-reading and
            # re-decrypting all K rows from SQLite.
            conversation: dict[str, Any] | None = dict(preloaded_conversation)
        else:
            conversation = await asyncio.to_thread(
                hybrid_store.load_merged_conversation, redis, user_id, conversation_id)
        if conversation is None or not model_id:
            return None
        if conversation.get("encrypted") and child_key is None:
            return None
        bound = str(conversation.get("bound_agent_id") or "").strip()
        if not bound or conversation.get("active_chat_v2_run_id"):
            return None
        # Conversation and identity encryption are independent. Validate every
        # supplied identity ciphertext: storage's display sentinel fallback is
        # useful for UI, but must never certify a smaller system prompt.
        raw = await asyncio.to_thread(redis.get, _agent_record_key(user_id, bound))
        record: dict[str, Any] = json.loads(raw) if raw else {}
        soul = record.get("soul")
        if record.get("encrypted"):
            if agent_key is None or not record.get("soul_ciphertext"):
                return None
            for name in ("soul", "memory", "memory_recent", "memory_days", "conversation_impressions"):
                ciphertext = record.get(name + "_ciphertext")
                if ciphertext is not None:
                    plain = json.loads(aes_gcm_decrypt(base64.b64decode(ciphertext, validate=True), agent_key))
                    if name == "soul":
                        soul = plain
        if not persist and (not isinstance(soul, str) or not soul.strip()):
            # Runner.persona seeds missing identities; a read-only preview must
            # not create one as a side effect.
            return None
        if preloaded_conversation is None and conversation.get("encrypted") and child_key is not None:
            # The normal reader deliberately substitutes display sentinels on a
            # bad key. Authenticate stored fields before certifying an estimate,
            # including older rows the projection may reinject as tool context.
            rows = await asyncio.to_thread(hybrid_store.get_conv_messages, conversation_id)
            for message in rows:
                for _, field in ENCRYPTED_FIELDS:
                    if field in message and message[field] is not None:
                        json.loads(aes_gcm_decrypt(base64.b64decode(message[field], validate=True), child_key))
                metadata = cast(dict[str, Any], message.get("metadata") or {})
                refs = metadata.get("flops_refs_ciphertext")
                if refs is not None:
                    json.loads(aes_gcm_decrypt(base64.b64decode(refs, validate=True), child_key))
        session = FlopsSession(conversation_id, owner_id=user_id,
                               messages=conversation["messages"], meta=conversation)
        runner = FlopsRunner(runtime=runtime, session=session, query=None, run=None)
        runner.user_id, runner.conversation_id = user_id, conversation_id
        runner.conv_key = f"conversation:{user_id}:{conversation_id}"
        runner.bound_agent, runner.chat_messages = bound, session.messages
        configuration = context_usage.fork_configuration(model_id)
        system, tools = await runner.prepare_compaction_overhead(model_id)
        await asyncio.to_thread(context_policy.refresh, user_id, conversation_id, conversation)
        if conversation.get("active_context_summary_id") and not conversation.get("context_projection_state_v1"):
            return None
        wire = await asyncio.to_thread(
            context_usage.project_display_wire, conversation, session.messages,
            model_id=model_id, system=system, tools=tools,
            primary_tokens=int(runner.primary_tok or 0), tools_tokens=int(runner.tools_tok or 0),
            primary_chars=runner.primary_cc, tools_chars=runner.tools_cc)
        # Image materialization/resizing happens on the real request path. Do not
        # download media or invent its input cost just to draw the meter.
        media = any(isinstance(m.get("content"), list) and any(
            isinstance(p, dict) and cast(dict[str, Any], p).get("type") not in ("text", "input_text")
            for p in m["content"]) for m in wire)
        snapshot = await asyncio.to_thread(
            context_usage.build_snapshot, user_id=user_id, conversation_id=conversation_id,
            model_id=model_id, run_id="", request_id="", step=0, meta=conversation,
            messages=session.messages, wire=wire, tools=tools, anchor=None,
            projection_unverified=media)
        if configuration != context_usage.fork_configuration(model_id):
            return None
        if media:
            snapshot["display_estimate"] = context_usage.partial_display_estimate(wire, tools)
        snapshot["fork_configuration"] = configuration
        snapshot["requires_final_wire"] = media
        # Revalidate after projection, without loading another copy of history.
        current = await asyncio.to_thread(hybrid_store.load_conversation_meta, redis, user_id, conversation_id)
        boundary = await asyncio.to_thread(context_usage_boundary.load, user_id, conversation_id)
        if current is None or boundary is None or current.get("active_chat_v2_run_id"):
            return None
        if raw is not None and await asyncio.to_thread(redis.get, _agent_record_key(user_id, bound)) != raw:
            return None
        current["message_count"] = boundary["message_count"]
        current["messages"] = [{"_msg_id": boundary["last_message_id"]}] if boundary["last_message_id"] else []
        if (context_usage.history_boundary(current, current["messages"], total=boundary["message_count"])
                != snapshot["history_boundary"] or current.get("model") != conversation.get("model")
                or current.get("bound_agent_id") != bound):
            return None
        if persist:
            await asyncio.to_thread(patch_conversation_root_meta, redis, runner.conv_key,
                                    patch={context_usage.SNAPSHOT_KEY: snapshot})
        return context_usage.context_usage_for_api(current, user_id=user_id, conversation_id=conversation_id,
                                                  selected_model_id=model_id, snapshot=snapshot)
    finally:
        if token is not None:
            clear_active_kconv(token)
        if agent_token is not None:
            clear_active_kagent(agent_token)
