"""Memory-steward background tasks.

After-turn memory maintenance run off the request path: a per (user, agent)
serialized background job that hands recent messages to the steward model.
Split out of tool_defs.py.

The product LLM client and time-offset formatter are injected by the caller.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextvars import copy_context
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, cast

from flops_agent import FinishStreamChunk, LLMStreamClient, StreamAccumulator

from agent.llm_system import request_capture
from agent.llm_system.model_config import MODEL_PRICE_REFERENCE
from agent.usage_system.metering import ConversationUsageTracker, merge_usage_stats
from agent.usage_system.aggregation import accumulate_user_usage_for_request
from agent.memory_system.steward import (
    append_memstew_log,
    resolve_memory_steward_requested_phases_sync,
    run_memory_steward_after_turn_sync,
    steward_content_protected,
)
from agent.conversation_system.store import patch_conversation_root_meta

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

logger = logging.getLogger(__name__)


def _conversation_id_from_conv_redis_key(conv_redis_key: str, user_id: str) -> str:
    uid = (user_id or "").strip()
    prefix = f"conversation:{uid}:"
    crk = conv_redis_key or ""
    if crk.startswith(prefix):
        return crk[len(prefix) :]
    return ""


async def _collect_steward_completion(llm: LLMStreamClient, **request: Any) -> SimpleNamespace:
    """Collect the product client's stream for the synchronous steward policy."""
    accumulator = StreamAccumulator()
    usage = None
    stream = await llm.acompletion(stream=True, **request)
    try:
        async for chunk in stream:
            for _ in accumulator.feed(chunk):
                pass
            if isinstance(chunk, FinishStreamChunk) and chunk.usage is not None:
                usage = chunk.usage
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            await close()
    message = SimpleNamespace(content=accumulator.text, tool_calls=accumulator.tool_calls())
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


async def _run_memory_steward_background(
    r: "SyncRedisLike",
    user_id: str,
    conv_redis_key: str,
    chat_run_id: str,
    agent_id: str,
    messages_for_steward: List[Dict[str, Any]],
    main_model_id: str,
    request_id: str,
    request_start_time: float,
    today_iso: str,
    get_time_offset_fn: Callable[[float], str],
    conversation_id: str = "",
    *,
    llm: LLMStreamClient,
    origin: request_capture.CaptureContext | None = None,
    still_authorized: Optional[Callable[[], bool]] = None,
) -> None:
    """
    记忆 steward：在 SSE 已结束后后台执行；完成后把用量合并进对话 usage_stats、
    匹配到的本轮 usage_runs 条目，并累加用户级聚合。
    """
    loop = asyncio.get_running_loop()
    stopping = False

    async def collect(**request: Any) -> SimpleNamespace:
        if stopping:
            raise RuntimeError("Memory steward is stopping")
        if still_authorized is not None and not await asyncio.to_thread(still_authorized):
            raise RuntimeError("Memory steward authorization expired")
        if steward_content_protected():
            with request_capture.scope(None):
                return await _collect_steward_completion(llm, **request)
        return await _collect_steward_completion(llm, **request)

    def completion(**request: Any) -> SimpleNamespace:
        return asyncio.run_coroutine_threadsafe(
            collect(**request), loop,
        ).result()

    try:
        def _sync_memory_steward_with_phase_router():
            if still_authorized is not None and not still_authorized():
                return None, None, None, ""
            phases, router_usage, router_model_id, router_note = (
                resolve_memory_steward_requested_phases_sync(
                    messages_for_steward,
                    main_model_id,
                    request_id,
                    request_start_time,
                    get_time_offset_fn,
                    completion=completion,
                    origin=origin,
                )
            )
            if not phases:
                return None, None, None, router_note
            mem_usage, _mem_applied = run_memory_steward_after_turn_sync(
                r,
                user_id,
                agent_id,
                messages_for_steward,
                main_model_id,
                request_id,
                request_start_time,
                get_time_offset_fn,
                today_iso,
                (conversation_id or "").strip()
                or _conversation_id_from_conv_redis_key(conv_redis_key, user_id),
                phases,
                completion=completion,
                still_authorized=still_authorized,
                origin=origin,
            )
            return router_usage, router_model_id, mem_usage, router_note

        worker = loop.run_in_executor(None, copy_context().run, _sync_memory_steward_with_phase_router)
        try:
            router_usage, router_model_id, mem_usage, router_note = await asyncio.shield(worker)
        except asyncio.CancelledError:
            stopping = True
            # Wait for in-flight synchronous work before releasing the per-agent lock.
            await asyncio.gather(worker, return_exceptions=True)
            raise
        if router_note:
            try:
                append_memstew_log(
                    user_id,
                    (conversation_id or "").strip()
                    or _conversation_id_from_conv_redis_key(conv_redis_key, user_id),
                    f"[{request_id}] phase_router: {router_note}",
                )
            except Exception:
                pass
        if router_usage is None and mem_usage is None:
            return
        t = ConversationUsageTracker(MODEL_PRICE_REFERENCE)
        if router_usage:
            t.add_step(
                (router_model_id or main_model_id).strip() or main_model_id,
                router_usage,
            )
        if mem_usage:
            t.add_step(main_model_id, mem_usage)
        delta = t.to_dict()
        if not delta:
            return
        raw = r.get(conv_redis_key)
        if not raw:
            return
        conv = json.loads(raw)
        _patch: Dict[str, Any] = {
            "usage_stats": merge_usage_stats(conv.get("usage_stats"), delta, MODEL_PRICE_REFERENCE),
        }
        _ur = conv.get("usage_runs")
        if isinstance(_ur, list) and _ur:
            _ur = cast(List[Dict[str, Any]], _ur)
            last = _ur[-1]
            if last.get("run_id") == chat_run_id:
                last["usage"] = merge_usage_stats(last.get("usage") or {}, delta, MODEL_PRICE_REFERENCE)
                _patch["usage_runs"] = _ur
        # 原先裸 r.set 漏了 SQLite dual-write（hybrid load 会读回旧 usage）——走 helper 补同步。
        patch_conversation_root_meta(r, conv_redis_key, _patch)
        try:
            accumulate_user_usage_for_request(r, user_id, MODEL_PRICE_REFERENCE, delta)
        except Exception as _uagg:
            logger.warning(
                f"[{request_id}] {get_time_offset_fn(request_start_time)} "
                f"记忆 steward 后台用户用量聚合失败: {_uagg}",
                exc_info=False,
            )
    except Exception as e:
        _cid = (conversation_id or "").strip() or _conversation_id_from_conv_redis_key(
            conv_redis_key, user_id
        )
        try:
            append_memstew_log(
                user_id,
                _cid,
                f"[{request_id}] memory_steward 后台任务外层异常: {type(e).__name__}",
            )
        except Exception:
            pass
        detail = type(e).__name__
        logger.warning(
            f"[{request_id}] {get_time_offset_fn(request_start_time)} 记忆 steward 后台任务失败: {detail}",
            exc_info=False,
        )


_memory_steward_locks: Dict[str, asyncio.Lock] = {}


_memory_steward_locks_guard = asyncio.Lock()


async def _get_memory_steward_lock(user_id: str, agent_id: str) -> asyncio.Lock:
    key = f"{(user_id or '').strip()}::{(agent_id or '').strip()}"
    async with _memory_steward_locks_guard:
        lk = _memory_steward_locks.get(key)
        if lk is None:
            lk = asyncio.Lock()
            _memory_steward_locks[key] = lk
        return lk


async def _run_memory_steward_background_serialized(  # pyright: ignore[reportUnusedFunction] —— 跨模块共用的私有 helper，被 conversation_system/flops_memory.py 与 server.py 引用
    r: "SyncRedisLike",
    user_id: str,
    conv_redis_key: str,
    chat_run_id: str,
    agent_id: str,
    messages_for_steward: List[Dict[str, Any]],
    main_model_id: str,
    request_id: str,
    request_start_time: float,
    today_iso: str,
    get_time_offset_fn: Callable[[float], str],
    conversation_id: str = "",
    *,
    llm: LLMStreamClient,
    origin: request_capture.CaptureContext | None = None,
    still_authorized: Optional[Callable[[], bool]] = None,
) -> None:
    """
    同一 user_id + agent_id 的记忆 steward 串行执行，避免并发写入互相覆盖。
    """
    lk = await _get_memory_steward_lock(user_id, agent_id)
    async with lk:
        await _run_memory_steward_background(
            r,
            user_id,
            conv_redis_key,
            chat_run_id,
            agent_id,
            messages_for_steward,
            main_model_id,
            request_id,
            request_start_time,
            today_iso,
            get_time_offset_fn,
            conversation_id,
            llm=llm,
            origin=origin,
            still_authorized=still_authorized,
        )
