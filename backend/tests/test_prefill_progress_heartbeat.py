"""Unit tests for per-request prefill_progress thinking heartbeat semantics."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Dict, List

from agent.conversation_system.flops_runner import (
    PREFILL_PROGRESS_TEXTS,
    FlopsRunner,
)
from agent.conversation_system.llm_call_identity import new_call_identity, scope_sse
from flops_agent import (
    FinishStreamChunk,
    ReasoningStreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)


def _make_stub_runner(interval_s: float = 0.02) -> tuple[FlopsRunner, List[Dict[str, Any]]]:
    runner = object.__new__(FlopsRunner)
    runner._init_chat_state()
    runner.chat_run_id = "run_test_heartbeat"
    runner.step = 0
    runner.request_id = "req_test"
    runner._prefill_progress_interval_seconds = interval_s  # type: ignore[attr-defined]
    runner.run = SimpleNamespace(id="run_test_heartbeat", stop_requested=False)  # type: ignore[assignment]
    runner.runtime = SimpleNamespace()  # type: ignore[assignment]

    emitted: List[Dict[str, Any]] = []

    async def _fake_emit(event: Any) -> None:
        payload = dict(getattr(event, "payload", {}) or {})
        frame = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        scoped = scope_sse(frame, runner.llm_call_identity)
        emitted.append(json.loads(scoped[len("data: "):].strip()))

    runner.emit = _fake_emit  # type: ignore[method-assign]
    return runner, emitted


def test_scope_sse_attaches_llm_call_to_prefill_progress() -> None:
    identity = new_call_identity("run_1", 2)
    raw = 'data: {"type": "prefill_progress", "phase": 0, "text": "Thinking", "elapsed_ms": 0}\n\n'
    scoped = scope_sse(raw, identity)
    parsed = json.loads(scoped[len("data: "):].strip())
    assert parsed["type"] == "prefill_progress"
    assert parsed["llm_call"] == identity

    unscoped = scope_sse(raw, None)
    parsed_unscoped = json.loads(unscoped[len("data: "):].strip())
    assert "llm_call" not in parsed_unscoped


def test_step1_and_step2_heartbeat_cadence_and_llm_call_scoping() -> None:
    async def _run() -> None:
        runner, emitted = _make_stub_runner(interval_s=0.02)
        try:
            # Step 1: on_loop_start starts prefill task before llm_call_identity exists.
            await runner._start_prefill_progress()
            runner._prefill_started_at_run_start = True
            await asyncio.sleep(0.005)
            assert len(emitted) >= 1
            assert emitted[0]["type"] == "prefill_progress"
            assert emitted[0]["phase"] == 0
            assert "llm_call" not in emitted[0]

            # Step 1 before_llm_call keeps the running task without resetting phase,
            # and subsequent ticks automatically carry step=1 llm_call identity.
            await runner.before_llm_call()
            await asyncio.sleep(0.055)
            step1_ticks = [
                e for e in emitted
                if e.get("type") == "prefill_progress"
                and (e.get("llm_call") or {}).get("step") == 1
            ]
            assert len(step1_ticks) >= 1
            assert all(isinstance(e.get("elapsed_ms"), int) and e["elapsed_ms"] >= 0 for e in step1_ticks)

            # First valid text chunk stops step 1 heartbeat immediately.
            await runner.on_chunk(TextStreamChunk("hello"))
            assert runner._prefill_progress_task is None
            count_after_stop = len(emitted)
            await asyncio.sleep(0.05)
            assert len(emitted) == count_after_stop

            # Step 2 (tool follow-up): before_llm_call emits phase=0 immediately with step=2,
            # then ticks continuously at interval until valid output arrives.
            runner.step = 1
            await runner.before_llm_call()
            step2_immediate = [
                e for e in emitted
                if e.get("type") == "prefill_progress"
                and (e.get("llm_call") or {}).get("step") == 2
            ]
            assert len(step2_immediate) == 1
            assert step2_immediate[0]["phase"] == 0
            assert step2_immediate[0]["text"] == PREFILL_PROGRESS_TEXTS[0]
            assert step2_immediate[0]["llm_call"]["attempt"] == 1

            await asyncio.sleep(0.075)
            step2_ticks = [
                e for e in emitted
                if e.get("type") == "prefill_progress"
                and (e.get("llm_call") or {}).get("step") == 2
            ]
            assert len(step2_ticks) >= 3
            assert [e["phase"] for e in step2_ticks[:3]] == [0, 1, 2]
            assert step2_ticks[-1]["elapsed_ms"] >= step2_ticks[0]["elapsed_ms"]

            await runner.on_chunk(ReasoningStreamChunk("thinking step 2"))
            assert runner._prefill_progress_task is None
            count_after_step2 = len(emitted)
            await asyncio.sleep(0.05)
            assert len(emitted) == count_after_step2
        finally:
            await runner._stop_prefill_progress()

    asyncio.run(_run())


def test_empty_and_usage_only_chunks_do_not_stop_heartbeat() -> None:
    async def _run() -> None:
        for stopping_chunk in (
            TextStreamChunk("A"),
            ReasoningStreamChunk("R"),
            ToolCallStreamChunk(index=0, id="call_1", name="get_time", arguments_delta=None),
            ToolCallStreamChunk(index=0, id=None, name=None, arguments_delta='{"x":1}'),
        ):
            runner, emitted = _make_stub_runner(interval_s=0.02)
            try:
                runner.step = 1
                await runner.before_llm_call()
                assert runner._prefill_progress_task is not None

                # Empty chunks & usage-only FinishStreamChunk must NOT stop heartbeat.
                await runner.on_chunk(TextStreamChunk(""))
                await runner.on_chunk(ReasoningStreamChunk(""))
                await runner.on_chunk(ToolCallStreamChunk(index=0, id=None, name=None, arguments_delta=None))
                await runner.on_chunk(FinishStreamChunk(reason=None, usage={"prompt_tokens": 5}))
                assert runner._prefill_progress_task is not None

                before_wait = len(emitted)
                await asyncio.sleep(0.035)
                assert len(emitted) > before_wait

                # Real substantive chunk stops heartbeat immediately.
                await runner.on_chunk(stopping_chunk)
                assert runner._prefill_progress_task is None
            finally:
                await runner._stop_prefill_progress()

    asyncio.run(_run())


def test_retry_and_cancel_cleanly_stop_and_restart_heartbeat() -> None:
    async def _run() -> None:
        runner, emitted = _make_stub_runner(interval_s=0.02)
        try:
            runner.step = 1
            await runner.before_llm_call()
            assert runner._prefill_progress_task is not None
            first_req_id = (runner.llm_call_identity or {}).get("request_id")

            # Mid-stream retry stops heartbeat and emits rollback.
            await runner.on_llm_stream_retry(1, RuntimeError("boom"), "")
            assert runner._prefill_progress_task is None
            count_during_backoff = len(emitted)
            await asyncio.sleep(0.045)
            assert len(emitted) == count_during_backoff

            # Retry attempt 2 starts fresh heartbeat with attempt=2 and new request_id.
            await runner.before_llm_call()
            assert runner._prefill_progress_task is not None
            second_identity = runner.llm_call_identity or {}
            assert second_identity.get("step") == 2
            assert second_identity.get("attempt") == 2
            assert second_identity.get("request_id") != first_req_id

            attempt2_ticks = [
                e for e in emitted
                if e.get("type") == "prefill_progress"
                and (e.get("llm_call") or {}).get("attempt") == 2
            ]
            assert len(attempt2_ticks) == 1
            assert attempt2_ticks[0]["phase"] == 0

            # Stop cleans up task with no lingering emissions.
            await runner._stop_prefill_progress()
            assert runner._prefill_progress_task is None
            count_after_cancel = len(emitted)
            await asyncio.sleep(0.045)
            assert len(emitted) == count_after_cancel
        finally:
            await runner._stop_prefill_progress()

    asyncio.run(_run())
