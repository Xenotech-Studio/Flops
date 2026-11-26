"""Build a child-owned display estimate before exposing a newly created fork.

No Run, model call, message append, or parent usage anchor is involved. Only
numeric telemetry leaves the child-key scope; response history is loaded separately.
"""
from __future__ import annotations

import asyncio
from typing import Any, cast

from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from agent.identity_system.storage import get_agent_profile
from . import context_policy, context_usage
from .data import hybrid_store
from .flops_runner import FlopsRunner
from .flops_session import FlopsSession
from .store import patch_conversation_root_meta


async def initialize_fork_usage(*, runtime: Any, redis: Any, user_id: str,
                                conversation_id: str, model_id: str,
                                child_key: bytes | None) -> None:
    token = set_active_kconv(child_key) if child_key is not None else None
    try:
        conversation = await asyncio.to_thread(
            hybrid_store.load_merged_conversation, redis, user_id, conversation_id)
        if conversation is None or not model_id:
            return
        if conversation.get("encrypted") and child_key is None:
            return
        bound = str(conversation.get("bound_agent_id") or "").strip()
        # The continue endpoint has K_child, not K_agent. Counting encrypted
        # identity placeholders would silently undercount the real system prompt.
        if not bound or get_agent_profile(redis, user_id, bound).get("encrypted"):
            return
        session = FlopsSession(conversation_id, owner_id=user_id,
                               messages=conversation["messages"], meta=conversation)
        runner = FlopsRunner(runtime=runtime, session=session, query=None, run=None)
        runner.user_id, runner.conversation_id = user_id, conversation_id
        runner.conv_key = f"conversation:{user_id}:{conversation_id}"
        runner.bound_agent, runner.chat_messages = bound, session.messages
        configuration = context_usage.fork_configuration(model_id)
        system, tools = await runner.prepare_compaction_overhead(model_id)
        await asyncio.to_thread(context_policy.ensure, user_id, conversation_id,
                                conversation, model_id)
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
            return
        snapshot["fork_configuration"] = configuration
        snapshot["requires_final_wire"] = media
        await asyncio.to_thread(patch_conversation_root_meta, redis, runner.conv_key,
                                patch={context_usage.SNAPSHOT_KEY: snapshot})
    finally:
        if token is not None:
            clear_active_kconv(token)
