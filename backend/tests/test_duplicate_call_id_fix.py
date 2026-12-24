"""Regression & safety tests for Duplicate 'call_id' fix:
1. Real cancellation timing in FlopsRunner (post-tool on_step_end / top-of-loop / mid-dispatch /
   mid-stream / plain-text post-commit / idempotency);
2. Fast-path normal non-duplicate wire balancing (zero extra json.loads, non-mutating);
3. Duplicate & collision matrix in balance_tool_calls_for_wire + build_responses_payload
   (true redundant cancel duplicate, reverse synthetic-then-real, different-call same-ID collision,
   ambiguous two-real-results, non-stealing cross-segment relocation, stray/orphan tool rows,
   partial-exec cancel treated as real, >64-char call_id remapping, Codex _responses_history);
4. Encrypted conversation roundtrip (real AES-GCM K_conv in isolated temp SQLite via conftest).
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
from typing import Any, Dict, List

import pytest

from agent.conversation_system.flops_runner import CHAT_INTERRUPT_MARK, FlopsRunner
from agent.conversation_system.message_crypto import (
    decrypt_message_for_use,
    encrypt_message_for_storage,
)
from agent.llm_system import wire_prep
from agent.llm_system.codex_stream import CODEX_BACKEND_CONFIG
from agent.llm_system.deepseek_responses import DEEPSEEK_BACKEND_CONFIG
from agent.llm_system.responses_backend import build_responses_payload
from agent.llm_system.responses_metadata import NativeHistory
from agent.llm_system.wire_prep import (
    _DANGLING_TOOL_CALL_FILLER,
    balance_tool_calls_for_wire,
)
from flops_agent import (
    ReasoningStreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)
from flops_agent.engine.stream import StreamAccumulator


def _asst_call(
    tid: str,
    name: str = "local_exec_command",
    args: Any = '{"command": "echo ok"}',
    *,
    content: Any = None,
    extra: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    arg_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    msg: Dict[str, Any] = {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {"id": tid, "type": "function", "function": {"name": name, "arguments": arg_str}}
        ],
    }
    if extra:
        msg.update(extra)
    return msg


def _tool_real(tid: str, payload: Any) -> Dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {"role": "tool", "tool_call_id": tid, "content": text}


def _tool_cancel(tid: str) -> Dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": tid,
        "content": json.dumps({"cancelled": True, "error": CHAT_INTERRUPT_MARK}, ensure_ascii=False),
    }


def _assert_unique_responses_call_ids(
    messages: List[Dict[str, Any]], config=DEEPSEEK_BACKEND_CONFIG, *, check_max_len: bool = False
) -> Dict[str, Any]:
    payload, _ = build_responses_payload({"model": "deepseek-flash", "messages": messages}, config)
    fc_ids: List[str] = []
    fco_ids: List[str] = []
    for item in payload["input"]:
        if item.get("type") == "function_call":
            fc_ids.append(item["call_id"])
            if check_max_len:
                assert len(item["call_id"]) <= 64
        elif item.get("type") == "function_call_output":
            fco_ids.append(item["call_id"])
            if check_max_len:
                assert len(item["call_id"]) <= 64
    assert len(fc_ids) == len(set(fc_ids)), f"Duplicate function_call call_id: {fc_ids}"
    assert len(fco_ids) == len(set(fco_ids)), f"Duplicate function_call_output call_id: {fco_ids}"
    assert set(fc_ids) == set(fco_ids), f"Mismatched call_ids: fc={fc_ids} fco={fco_ids}"
    return payload


def _make_minimal_flops_runner(
    messages: Any,
    run_id: str = "run_test_1",
    *,
    in_dispatch: bool = False,
    dispatch_slot: int = 0,
    tool_calls_dict: List[Dict[str, Any]] | None = None,
    stream_acc: Any = None,
    last_call_meta: Dict[str, Any] | None = None,
    active_tool_index: int | None = None,
) -> FlopsRunner:
    """Create a lightweight FlopsRunner instance consuming framework authoritative state."""
    r = object.__new__(FlopsRunner)
    r.request_id = "req_test"
    r.request_start_time = 0.0
    r.chat_run_id = run_id
    r.chat_messages = messages
    r.stream_acc = stream_acc
    r.reasoning_started_ts = 1.0
    r.reasoning_ended_ts = 2.0
    r.last_call_meta = last_call_meta
    r.in_dispatch = in_dispatch
    r.dispatch_committed_count = dispatch_slot
    r.tool_calls = []
    r._active_tool_index = active_tool_index
    r._cancel_messages_appended = False
    r._cancel_persisted = False
    r.tool_calls_dict = list(tool_calls_dict) if tool_calls_dict is not None else []
    r.acc_partial = None
    r._tool_started_at = None
    r._prefill_progress_task = None
    r._persisted_calls = 0  # type: ignore[attr-defined]
    r._test_persisted_count = 0  # type: ignore[attr-defined]

    async def _stop_prefill() -> None:
        return None

    async def _persist_after_interrupt() -> None:
        r._persisted_calls += 1  # type: ignore[attr-defined]
        r._test_persisted_count += 1  # type: ignore[attr-defined]

    r._stop_prefill_progress = _stop_prefill  # type: ignore[method-assign]
    r._persist_after_interrupt = _persist_after_interrupt  # type: ignore[method-assign]
    return r


_make_stub_runner = _make_minimal_flops_runner


# ───────────────────────── 1. 框架权威状态 + FlopsRunner 取消真实时序与幂等 ─────────────────────────


def test_cancel_after_tool_committed_does_not_duplicate_via_real_runtime():
    """复现本案场景（方案 Y 真实 Runtime 驱动）：step 1 的 assistant + real tool 提交后，
    框架同步清空 stream_acc 并在工具循环结束同步置 in_dispatch=False；无论在 on_step_end
    遭硬取消还是步顶遭软停，FlopsRunner 直接消费框架状态，零历史倒扫且绝不重复写入。"""
    from flops_agent import FinishStreamChunk, Query, Runner, Runtime, Session
    from flops_agent.engine.execution import RunStatus

    tid = "call_00_MInJfS8N0RPwBvGbPusH9762"

    class _OneToolLLM:
        async def acompletion(self, **kw: Any) -> Any:
            async def _gen():
                yield ReasoningStreamChunk("step 23 reasoning")
                yield ToolCallStreamChunk(index=0, id=tid, name="local_exec_command", arguments_delta='{"command":"echo ok"}')
                yield FinishStreamChunk("tool_calls")
            return _gen()

    async def _case_hard_cancel_in_step_end() -> None:
        entered_step_end = asyncio.Event()
        session = Session("s_plan_y_step_end")

        class _StepEndCancelRunner(Runner):
            async def execute_tool(self, call: Any, stream_sink: Any = None) -> Any:
                return {"stdout": "real output", "exit_code": 0}

            async def on_step_end(self) -> None:
                assert self.stream_acc is None and self.in_dispatch is False
                entered_step_end.set()
                await asyncio.sleep(10)

            async def on_cancelled(self) -> None:
                stub = _make_minimal_flops_runner(
                    self.session.messages,
                    run_id="run_2c36",
                    in_dispatch=self.in_dispatch,
                    dispatch_slot=self.dispatch_committed_count,
                    stream_acc=self.stream_acc,
                )
                await stub.on_cancelled()
                await stub.on_cancelled()  # idempotent
                assert stub._persisted_calls == 1  # type: ignore[attr-defined]

        rt = Runtime(llm=_OneToolLLM(), runner=_StepEndCancelRunner)
        run = rt.start(session, Query.text("run check"))
        await asyncio.wait_for(entered_step_end.wait(), 2.0)
        await run.stop()
        assert run.task is not None
        run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
        assert run.status is RunStatus.STOPPED
        tool_ids = [m["tool_call_id"] for m in session.messages if m.get("role") == "tool"]
        assert tool_ids == [tid]
        asst_with_tc = [m for m in session.messages if m.get("role") == "assistant" and m.get("tool_calls")]
        assert len(asst_with_tc) == 1
        assert session.messages[-1] == {"role": "assistant", "content": CHAT_INTERRUPT_MARK}

    asyncio.run(_case_hard_cancel_in_step_end())


def test_cancel_during_on_tool_result_await_skips_committed_slot_and_isolates_partial_stdout():
    """独立缺陷 A（多工具派发期 on_tool_result 11 个 await 窗口）：
    slot 0 执行完毕、session.append(tool_0) 后框架立刻推进 dispatch_committed_count=1；
    若硬取消打在 slot 0 的 on_tool_result await 期间，FlopsRunner 只给 slot 1 补取消，
    绝不重复 slot 0，也不把 slot 0 的 acc_partial stdout 串味给 slot 1。"""
    from flops_agent import FinishStreamChunk, Query, Runner, Runtime, Session
    from flops_agent.engine.execution import RunStatus

    class _TwoToolLLM:
        async def acompletion(self, **kw: Any) -> Any:
            async def _gen():
                yield ToolCallStreamChunk(index=0, id="call_s0", name="local_exec_command", arguments_delta='{"cmd":"s0"}')
                yield ToolCallStreamChunk(index=1, id="call_s1", name="local_exec_command", arguments_delta='{"cmd":"s1"}')
                yield FinishStreamChunk("tool_calls")
            return _gen()

    async def _run() -> None:
        in_post_tool = asyncio.Event()
        session = Session("s_plan_y_post_tool")
        holder: Dict[str, Any] = {}

        class _PostToolRaceRunner(Runner):
            async def prepare_dispatch(self, tool_calls: List[Any]) -> List[Any]:
                holder["tcd"] = [
                    {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                    for c in tool_calls
                ]
                return tool_calls

            async def on_tool_executing(self, call: Any, index: int) -> None:
                holder["active_tool_index"] = index
                holder["acc_partial"] = {"stdout": "SLOT_0_PARTIAL_STDOUT"}

            async def execute_tool(self, call: Any, stream_sink: Any = None) -> Any:
                return {"stdout": f"done {call.id}"}

            async def build_tool_message(self, call: Any, result: Any) -> Dict[str, Any]:
                # Mirrors FlopsRunner.build_tool_message clearing per-slot partial state before return
                holder["active_tool_index"] = None
                holder["acc_partial"] = None
                return {"role": "tool", "tool_call_id": call.id, "content": json.dumps(result)}

            async def on_tool_result(self, call: Any, result: Any, index: int) -> None:
                assert self.in_dispatch is True
                assert self.dispatch_committed_count == 1
                in_post_tool.set()
                await asyncio.sleep(10)

            async def on_cancelled(self) -> None:
                stub = _make_minimal_flops_runner(
                    self.session.messages,
                    run_id="run_par",
                    in_dispatch=self.in_dispatch,
                    dispatch_slot=self.dispatch_committed_count,
                    tool_calls_dict=holder["tcd"],
                    stream_acc=self.stream_acc,
                    active_tool_index=holder.get("active_tool_index"),
                )
                stub.acc_partial = holder.get("acc_partial")
                await stub.on_cancelled()

        rt = Runtime(llm=_TwoToolLLM(), runner=_PostToolRaceRunner)
        run = rt.start(session, Query.text("two tools"))
        await asyncio.wait_for(in_post_tool.wait(), 2.0)
        await run.stop()
        assert run.task is not None
        run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
        assert run.status is RunStatus.STOPPED

        tool_rows = [m for m in session.messages if m.get("role") == "tool"]
        assert [m["tool_call_id"] for m in tool_rows] == ["call_s0", "call_s1"]
        assert "done call_s0" in tool_rows[0]["content"]
        assert CHAT_INTERRUPT_MARK in tool_rows[1]["content"]
        # Slot 0's partial stdout MUST NOT leak into slot 1's cancel payload!
        assert "SLOT_0_PARTIAL_STDOUT" not in tool_rows[1]["content"]
        assert session.messages[-1]["content"] == CHAT_INTERRUPT_MARK

    asyncio.run(_run())


def test_cancel_mid_stream_uncommitted_tool_call_lands_once():
    """真正 LLM 流中途打断（尚未提交 assistant）→ 正常落 1 份 assistant + 1 份取消 tool + 尾注。"""
    msgs: List[Dict[str, Any]] = [{"role": "user", "content": "hi"}]
    r = _make_minimal_flops_runner(msgs, run_id="run_mid")
    acc = StreamAccumulator()
    list(acc.feed(ToolCallStreamChunk(index=0, id="call_uncommitted", name="local_read_file", arguments_delta='{"path":"a.py"}')))
    r.stream_acc = acc
    r.last_call_meta = {"step": 1, "request_id": "req_mid"}
    r.in_dispatch = False

    asyncio.run(r.on_cancelled())

    assert len(msgs) == 4
    assert msgs[1]["role"] == "assistant" and msgs[1]["tool_calls"][0]["id"] == "call_uncommitted"
    assert msgs[2]["role"] == "tool" and msgs[2]["tool_call_id"] == "call_uncommitted"
    assert msgs[3] == {"role": "assistant", "content": CHAT_INTERRUPT_MARK}
    _assert_unique_responses_call_ids(msgs)


def test_cancel_after_plain_text_reply_committed_via_real_runtime_does_not_duplicate_text():
    """纯文本步已提交后（框架同步清 stream_acc=None），在 on_step_end 取消绝不重复抄写正文，只补打断尾注。"""
    from flops_agent import FinishStreamChunk, Query, Runner, Runtime, Session
    from flops_agent.engine.execution import RunStatus

    class _PlainTextLLM:
        async def acompletion(self, **kw: Any) -> Any:
            async def _gen():
                yield TextStreamChunk("Final answer text")
                yield FinishStreamChunk("stop")
            return _gen()

    async def _run() -> None:
        in_step_end = asyncio.Event()
        session = Session("s_plan_y_plain")

        class _PlainCancelRunner(Runner):
            async def on_step_end(self) -> None:
                assert self.stream_acc is None and self.in_dispatch is False
                in_step_end.set()
                await asyncio.sleep(10)

            async def on_cancelled(self) -> None:
                stub = _make_minimal_flops_runner(
                    self.session.messages,
                    run_id="run_txt",
                    in_dispatch=self.in_dispatch,
                    dispatch_slot=self.dispatch_committed_count,
                    stream_acc=self.stream_acc,
                )
                await stub.on_cancelled()

        rt = Runtime(llm=_PlainTextLLM(), runner=_PlainCancelRunner)
        run = rt.start(session, Query.text("explain"))
        await asyncio.wait_for(in_step_end.wait(), 2.0)
        await run.stop()
        assert run.task is not None
        run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
        assert run.status is RunStatus.STOPPED
        assert len(session.messages) == 3
        assert session.messages[1]["content"] == "Final answer text"
        assert session.messages[2] == {"role": "assistant", "content": CHAT_INTERRUPT_MARK}

    asyncio.run(_run())


# ───────────────────────── 2. 正常非重复快路径（零额外 json.loads） ─────────────────────────


def test_normal_non_duplicate_fast_path_zero_json_loads(monkeypatch: pytest.MonkeyPatch):
    """正常无重复历史走快路径：不改顺序、不改输入、且绝对不调用 json.loads。"""
    msgs: List[Dict[str, Any]] = [{"role": "system", "content": "sys"}]
    for k in range(25):
        cid = f"call_norm_{k:03d}"
        msgs.append({"role": "user", "content": f"u{k}"})
        msgs.append(_asst_call(cid, args={"k": k}))
        msgs.append(_tool_real(cid, {"ok": True, "k": k}))
    snapshot = copy.deepcopy(msgs)

    loads_calls = 0
    real_loads = wire_prep.json.loads

    def _counting_loads(*a: Any, **kw: Any) -> Any:
        nonlocal loads_calls
        loads_calls += 1
        return real_loads(*a, **kw)

    monkeypatch.setattr(wire_prep.json, "loads", _counting_loads)
    out = balance_tool_calls_for_wire(msgs)
    assert loads_calls == 0, f"fast path must not call json.loads, got {loads_calls}"
    assert out == snapshot
    assert msgs == snapshot


# ───────────────────────── 3. 存量重复 & 碰撞 & 歧义矩阵 ─────────────────────────


def test_incident_duplicate_cancel_remapped_without_mutating_canonical():
    """本案精确形态（idx=179/180 真结果 + idx=181/182 重复合成取消 + idx=183 尾注）：
    旧行没有可靠来源标记，保留两对调用和尾注，仅在 wire 中改 ID。"""
    tid = "call_00_MInJfS8N0RPwBvGbPusH9762"
    canonical = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "go"},
        _asst_call(tid, "local_exec_command", '{"command": "run_job"}', content=None),
        _tool_real(tid, {"stdout": "REAL_RESULT_PAYLOAD", "exit_code": 0}),
        _asst_call(tid, "local_exec_command", '{"command": "run_job"}', content=""),
        _tool_cancel(tid),
        {"role": "assistant", "content": CHAT_INTERRUPT_MARK},
        {"role": "user", "content": "continue"},
    ]
    before = copy.deepcopy(canonical)

    wire = balance_tool_calls_for_wire(canonical)
    assert canonical == before, "canonical list must never be mutated"

    tool_msgs = [m for m in wire if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    assert tool_msgs[0]["tool_call_id"] == tid
    assert tool_msgs[1]["content"] == canonical[5]["content"]
    assert "REAL_RESULT_PAYLOAD" in tool_msgs[0]["content"]
    assert any(m.get("role") == "assistant" and m.get("content") == CHAT_INTERRUPT_MARK for m in wire)
    _assert_unique_responses_call_ids(wire)


def test_reverse_order_synthetic_then_real_keeps_real():
    """即使调用参数相同，历史中也可能确实发生了两次调用。"""
    tid = "call_rev_1"
    msgs = [
        {"role": "user", "content": "run"},
        _asst_call(tid, "local_exec_command", '{"cmd":"ls"}'),
        {"role": "tool", "tool_call_id": tid, "content": _DANGLING_TOOL_CALL_FILLER},
        _asst_call(tid, "local_exec_command", '{"cmd": "ls"}'),
        _tool_real(tid, {"stdout": "file_a.py"}),
    ]
    wire = balance_tool_calls_for_wire(msgs)
    tool_msgs = [m for m in wire if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    assert tool_msgs[0]["content"] == _DANGLING_TOOL_CALL_FILLER
    assert "file_a.py" in tool_msgs[1]["content"]
    _assert_unique_responses_call_ids(wire)


def test_different_calls_same_id_collision_remaps_and_keeps_both_real_results():
    """不同调用撞同 ID（如供应商复用 call_0）：两条调用与两条真实结果全部保留，第二对同步改名。"""
    msgs = [
        {"role": "user", "content": "step 1"},
        _asst_call("call_0", "local_read_file", '{"path": "a.py"}'),
        _tool_real("call_0", {"content": "CONTENT_A"}),
        {"role": "user", "content": "step 2"},
        _asst_call("call_0", "local_exec_command", '{"command": "pytest"}'),
        _tool_real("call_0", {"stdout": "CONTENT_B_PASSED"}),
    ]
    wire = balance_tool_calls_for_wire(msgs)
    tool_msgs = [m for m in wire if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    assert tool_msgs[0]["tool_call_id"] == "call_0"
    assert "CONTENT_A" in tool_msgs[0]["content"]
    assert tool_msgs[1]["tool_call_id"] == "call_0__dup2"
    assert "CONTENT_B_PASSED" in tool_msgs[1]["content"]
    asst_tcs = [m["tool_calls"][0]["id"] for m in wire if m.get("role") == "assistant" and m.get("tool_calls")]
    assert asst_tcs == ["call_0", "call_0__dup2"]
    _assert_unique_responses_call_ids(wire)


def test_ambiguous_same_call_two_real_results_preserves_both_via_remap():
    """歧义场景：同工具名同参数、但两次均返回真实结果（例如不同时刻两次跑 git status 撞 ID）→ 不丢任何真结果。"""
    msgs = [
        {"role": "user", "content": "check 1"},
        _asst_call("call_dup_real", "local_exec_command", '{"command": "git status"}'),
        _tool_real("call_dup_real", {"stdout": "clean"}),
        {"role": "user", "content": "check 2"},
        _asst_call("call_dup_real", "local_exec_command", '{"command": "git status"}'),
        _tool_real("call_dup_real", {"stdout": "modified: app.py"}),
    ]
    wire = balance_tool_calls_for_wire(msgs)
    tool_msgs = [m for m in wire if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    assert "clean" in tool_msgs[0]["content"]
    assert "modified: app.py" in tool_msgs[1]["content"]
    assert tool_msgs[0]["tool_call_id"] != tool_msgs[1]["tool_call_id"]
    _assert_unique_responses_call_ids(wire)


def test_no_cross_owner_stealing_on_dangling_collision():
    """歧义不猜配：[0] 悬空调用 call_0(read a.py)，[2] 另一调用 call_0(exec pytest) 且紧跟其真结果 [3]。
    [0] 绝不得越过 [2] 抢走 [3]！[0] 应拿悬空占位，[2] 保留真结果 [3] 并重映射。"""
    msgs = [
        _asst_call("call_0", "local_read_file", '{"path": "a.py"}'),
        {"role": "user", "content": "skip that, run tests"},
        _asst_call("call_0", "local_exec_command", '{"command": "pytest"}'),
        _tool_real("call_0", {"stdout": "PYTEST_OK"}),
    ]
    wire = balance_tool_calls_for_wire(msgs)
    tool_msgs = [m for m in wire if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    # First call gets pending filler, second call keeps its real PYTEST_OK result!
    assert tool_msgs[0]["content"] == _DANGLING_TOOL_CALL_FILLER
    assert "PYTEST_OK" in tool_msgs[1]["content"]
    assert tool_msgs[0]["tool_call_id"] != tool_msgs[1]["tool_call_id"]
    _assert_unique_responses_call_ids(wire)


def test_partial_exec_cancel_with_stdout_is_treated_as_real_not_dropped():
    """工具执行中途取消产生的部分输出（除 cancelled/error 外还含 stdout/executor_elapsed_seconds）
    属于真实结果，撞 ID 时绝不得被当成空取消占位删掉。"""
    tid = "call_partial"
    partial_cancel = {
        "stdout": "partial build output line 1",
        "executor_elapsed_seconds": 12,
        "cancelled": True,
        "error": CHAT_INTERRUPT_MARK,
    }
    msgs = [
        _asst_call(tid, "local_exec_command", '{"cmd":"build"}'),
        _tool_real(tid, {"stdout": "earlier run"}),
        _asst_call(tid, "local_exec_command", '{"cmd":"build"}'),
        _tool_real(tid, partial_cancel),
    ]
    wire = balance_tool_calls_for_wire(msgs)
    tool_msgs = [m for m in wire if m.get("role") == "tool"]
    assert len(tool_msgs) == 2
    assert any("partial build output line 1" in m["content"] for m in tool_msgs)
    _assert_unique_responses_call_ids(wire)


def test_excess_results_are_preserved_without_guessing():
    """一槽有三份无来源标记的响应时，结果全部独立保留。"""
    msgs = [
        _asst_call("call_stray", "local_exec_command", '{"cmd":"x"}'),
        _tool_real("call_stray", {"stdout": "PRIMARY_OUT"}),
        _tool_cancel("call_stray"),
        _tool_real("call_stray", {"stdout": "EXTRA_REAL_OUT"}),
    ]
    wire = balance_tool_calls_for_wire(msgs)
    tool_msgs = [m for m in wire if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["content"] == _DANGLING_TOOL_CALL_FILLER
    user_notes = "\n".join(m["content"] for m in wire if m.get("role") == "user")
    assert "PRIMARY_OUT" in user_notes and "EXTRA_REAL_OUT" in user_notes
    assert CHAT_INTERRUPT_MARK in user_notes
    _assert_unique_responses_call_ids(wire)


def test_long_call_id_remap_updates_native_calls_and_keeps_reasoning():
    """Change the native function call ID while keeping native reasoning intact."""
    long_id = "call_" + "x" * 60  # 65 chars
    native = NativeHistory(
        items=[
            {"type": "reasoning", "encrypted_content": "opaque fixture"},
            {"type": "function_call", "call_id": long_id, "name": "local_exec_command", "arguments": '{"cmd":"b"}'}
        ]
    )
    msgs = [
        {"role": "user", "content": "u"},
        _asst_call(long_id, "local_exec_command", '{"cmd":"a"}'),
        _tool_real(long_id, {"stdout": "A"}),
        _asst_call(long_id, "local_exec_command", '{"cmd":"b"}', extra={"_responses_history": native}),
        _tool_real(long_id, {"stdout": "B"}),
    ]
    wire = balance_tool_calls_for_wire(msgs)
    assts = [m for m in wire if m.get("role") == "assistant"]
    updated_native = assts[1]["_responses_history"]
    assert updated_native.items[0] == native.items[0]
    assert updated_native.items[1]["call_id"] == assts[1]["tool_calls"][0]["id"]
    assert native.items[1]["call_id"] == long_id
    assert len(assts[1]["tool_calls"][0]["id"]) <= 64
    assert assts[1]["tool_calls"][0]["id"] != long_id
    _assert_unique_responses_call_ids(wire, config=CODEX_BACKEND_CONFIG, check_max_len=True)

    # Also test direct bypass of balance_tool_calls_for_wire into build_responses_payload
    ds_payload = _assert_unique_responses_call_ids(msgs, config=DEEPSEEK_BACKEND_CONFIG)
    remapped_ds = [it["call_id"] for it in ds_payload["input"] if it.get("type") == "function_call"][1]
    assert len(remapped_ds) <= 64 and remapped_ds != long_id
    _assert_unique_responses_call_ids(msgs, config=CODEX_BACKEND_CONFIG, check_max_len=True)


# ───────────────────────── 4. 加密对话端到端适用性（真实 AES-GCM + 临时隔离 SQLite） ─────────────────────────


def test_encrypted_conversation_duplicate_call_id_wire_compat_and_db_untouched():
    """真实加密对话（32B K_conv AES-GCM，经 conftest 隔离临时 SQLite）：
    1. 数据库中加密存储的重复 call_id 对话解出后经 wire 兼容层输出合法唯一 call_id，不丢真实结果；
    2. 原加密 SQLite 行 100% 未被修改（不改数据库）。"""
    from agent.conversation_system.data import conversation as conv_data
    from agent.conversation_system.data import message as msg_data

    conv_data.init_schema()
    msg_data.init_schema()

    k_conv = os.urandom(32)
    uid = "test_enc_dup_user"
    cid = "test_enc_dup_conv_001"
    tid = "call_00_MInJfS8N0RPwBvGbPusH9762"

    conv_data.save_conversation(
        {
            "id": cid,
            "user_id": uid,
            "encrypted": True,
            "model": "test:deepseek/deepseek-flash",
        }
    )

    plain_msgs: List[Dict[str, Any]] = [
        {"role": "user", "content": "run encrypted task"},
        _asst_call(tid, "local_exec_command", '{"command":"echo secret_ok"}', content=None),
        _tool_real(tid, {"stdout": "ENCRYPTED_REAL_OUTPUT_42", "exit_code": 0}),
        _asst_call(tid, "local_exec_command", '{"command":"echo secret_ok"}', content=""),
        _tool_cancel(tid),
        {"role": "assistant", "content": CHAT_INTERRUPT_MARK},
        {"role": "user", "content": "next turn"},
    ]
    enc_msgs = []
    for idx, m in enumerate(plain_msgs):
        enc = encrypt_message_for_storage(dict(m), k_conv)
        assert "content_ciphertext" in enc or enc.get("content") is None
        enc["_msg_id"] = f"m_enc_{idx:03d}"
        enc["_msg_index"] = idx
        enc["conversation_id"] = cid
        enc["user_id"] = uid
        msg_data.save_message(enc)
        enc_msgs.append(enc)

    # Read back encrypted rows from SQLite (canonical), snapshot ciphertexts
    stored_before = msg_data.list_conv_messages(cid)
    assert len(stored_before) == len(plain_msgs)
    ct_snapshot_before = [
        (r.get("content_ciphertext"), r.get("tool_calls_ciphertext"), r.get("tool_call_id"))
        for r in stored_before
    ]

    # Decrypt for LLM wire projection (same path as FlopsRunner)
    decrypted = [decrypt_message_for_use(dict(r), k_conv) for r in stored_before]
    wire = balance_tool_calls_for_wire(decrypted)
    payload = _assert_unique_responses_call_ids(wire, config=DEEPSEEK_BACKEND_CONFIG)

    outputs = [it["output"] for it in payload["input"] if it.get("type") == "function_call_output"]
    assert len(outputs) == 2
    assert "ENCRYPTED_REAL_OUTPUT_42" in outputs[0]
    assert CHAT_INTERRUPT_MARK in outputs[1]

    # Confirm canonical SQLite rows are 100% untouched
    stored_after = msg_data.list_conv_messages(cid)
    ct_snapshot_after = [
        (r.get("content_ciphertext"), r.get("tool_calls_ciphertext"), r.get("tool_call_id"))
        for r in stored_after
    ]
    assert ct_snapshot_after == ct_snapshot_before


# ───────────────────────── 5. 独立验收缺陷 D1–D6 专项回归测试 ─────────────────────────


def test_d1_windowed_message_list_cancel_never_triggers_prefix_io_on_event_loop():
    """D1：窗口化 MessageList（window_start > 0 且窗口内无普通 user / 其他 run_id）在
    asyncio 事件循环上取消时，绝不得越界读 index < window_start 触发 RuntimeError；
    并同时覆盖真实 Runtime + 窗口化 MessageList 驱动路径。"""
    from agent.conversation_system.message_list import MessageList
    from flops_agent import Query, Runner, Runtime, Session
    from flops_agent.engine.execution import RunStatus

    prefix_loader_called = False

    def _forbid_slot_loader(idx: int) -> Dict[str, Any]:
        nonlocal prefix_loader_called
        prefix_loader_called = True
        raise AssertionError(f"prefix slot_loader must not be called on cancel (idx={idx})")

    async def _run() -> None:
        # 1. Direct FlopsRunner.on_cancelled on windowed MessageList on active event loop
        window_msgs: List[Dict[str, Any]] = [
            {"role": "assistant", "content": f"step {k}", "run_id": "run_win"}
            for k in range(8)
        ] + [
            _asst_call("call_win", "local_exec_command", '{"cmd":"sleep"}', extra={"run_id": "run_win"}),
        ]
        ml = MessageList(
            window_msgs,
            conversation_id="conv_windowed_d1",
            window_start=90,
            slot_loader=_forbid_slot_loader,
        )
        r = _make_stub_runner(
            ml,
            run_id="run_win",
            in_dispatch=True,
            dispatch_slot=0,
            tool_calls_dict=[
                {"id": "call_win", "type": "function", "function": {"name": "local_exec_command", "arguments": '{"cmd":"sleep"}'}}
            ],
        )
        await r.on_cancelled()
        assert not prefix_loader_called
        assert len(ml) == 90 + len(window_msgs) + 2
        assert ml.raw_at(len(ml) - 2)["role"] == "tool"
        assert ml.raw_at(len(ml) - 2)["tool_call_id"] == "call_win"
        assert ml.raw_at(len(ml) - 1)["content"] == CHAT_INTERRUPT_MARK

        # 2. Real Runtime driving a Runner whose Session.messages is a windowed MessageList
        ml2 = MessageList(
            [{"role": "assistant", "content": "in-window", "run_id": "run_rt"}] * 5,
            conversation_id="conv_rt_d1",
            window_start=50,
            slot_loader=_forbid_slot_loader,
        )
        session = Session("conv_rt_d1", messages=ml2)
        entered = asyncio.Event()
        cancelled_ok = False

        class _SlowLLM:
            async def acompletion(self, **kw: Any) -> Any:
                async def _gen():
                    yield TextStreamChunk("half")
                    entered.set()
                    await asyncio.sleep(10)
                return _gen()

        class _WindowedCancelRunner(Runner):
            async def accept_query(self) -> None:
                # 模拟 continue_agent：窗口内无普通 user，直接继续生成
                return None

            async def build_request(self) -> Dict[str, Any]:
                return {"messages": []}

            async def on_cancelled(self) -> None:
                nonlocal cancelled_ok
                stub = _make_stub_runner(self.session.messages, run_id="run_rt", stream_acc=self.stream_acc)
                await stub.on_cancelled()
                cancelled_ok = True

        rt = Runtime(llm=_SlowLLM(), runner=_WindowedCancelRunner)
        run = rt.start(session, Query.text("go"))
        await asyncio.wait_for(entered.wait(), 2.0)
        await run.stop()
        assert run.task is not None
        run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
        assert run.status is RunStatus.STOPPED
        assert cancelled_ok is True
        assert not prefix_loader_called

    asyncio.run(_run())


def test_d2_early_stray_tool_and_cross_segment_stray_never_produce_duplicate_or_downgrade_real():
    """D2：早到孤立 tool、跨段滞留 rest_items、段外歧义、以及早到孤立 tool+悬空调用
    4 种形态均不得产出重复 tool_call_id，且进 Responses 后真实配对输出不得被降级，孤立真实内容不丢失。"""
    # 形态 1：早到孤立 tool 位于配对 assistant 之前
    msgs1 = [
        _tool_real("call_1", {"stdout": "EARLY_STRAY"}),
        _asst_call("call_1", "local_exec_command", '{"cmd":"ok"}'),
        _tool_real("call_1", {"stdout": "REAL_PAIRED"}),
    ]
    w1 = balance_tool_calls_for_wire(msgs1)
    assert [m["tool_call_id"] for m in w1 if m.get("role") == "tool"] == ["call_1"]
    assert any("EARLY_STRAY" in str(m.get("content")) for m in w1 if m.get("role") == "user")
    p1 = _assert_unique_responses_call_ids(w1)
    fco1 = [it for it in p1["input"] if it.get("type") == "function_call_output"]
    assert len(fco1) == 1 and "REAL_PAIRED" in fco1[0]["output"]

    # 形态 2：跨段滞留前段 rest_items
    msgs2 = [
        _asst_call("call_A", "local_exec_command", '{"cmd":"a"}'),
        _tool_real("call_A", {"stdout": "OUT_A"}),
        _tool_real("call_B", {"stdout": "STRAY_B"}),
        _asst_call("call_B", "local_exec_command", '{"cmd":"b"}'),
        _tool_real("call_B", {"stdout": "REAL_B"}),
    ]
    w2 = balance_tool_calls_for_wire(msgs2)
    assert [m["tool_call_id"] for m in w2 if m.get("role") == "tool"] == ["call_A", "call_B"]
    assert any("STRAY_B" in str(m.get("content")) for m in w2 if m.get("role") == "user")
    p2 = _assert_unique_responses_call_ids(w2)
    fco2 = {it["call_id"]: it["output"] for it in p2["input"] if it.get("type") == "function_call_output"}
    assert "OUT_A" in fco2["call_A"] and "REAL_B" in fco2["call_B"]

    # 形态 3：段外歧义及后段独立真结果
    msgs3 = [
        _asst_call("call_0", "local_exec_command", '{"cmd":"x"}'),
        {"role": "assistant", "content": "intervening"},
        _tool_real("call_0", {"stdout": "REAL_1"}),
        _tool_real("call_0", {"stdout": "REAL_2"}),
        _asst_call("call_0", "local_exec_command", '{"cmd":"x"}'),
        _tool_real("call_0", {"stdout": "REAL_3"}),
    ]
    w3 = balance_tool_calls_for_wire(msgs3)
    assert [m["tool_call_id"] for m in w3 if m.get("role") == "tool"] == ["call_0", "call_0__dup2"]
    user_blob3 = "\n".join(str(m.get("content")) for m in w3 if m.get("role") == "user")
    assert "REAL_1" in user_blob3 and "REAL_2" in user_blob3
    p3 = _assert_unique_responses_call_ids(w3)
    fco3 = [it for it in p3["input"] if it.get("type") == "function_call_output"]
    assert fco3[0]["output"] == _DANGLING_TOOL_CALL_FILLER
    assert len(fco3) == 2 and "REAL_3" in fco3[1]["output"]

    # 形态 4：早到孤立 tool 后跟悬空 assistant（无第二条 tool）
    msgs4 = [
        _tool_real("call_early_only", {"stdout": "EARLY_ONLY"}),
        _asst_call("call_early_only", "local_exec_command", '{"cmd":"dangling"}'),
    ]
    w4 = balance_tool_calls_for_wire(msgs4)
    assert [m["tool_call_id"] for m in w4 if m.get("role") == "tool"] == ["call_early_only"]
    assert any("EARLY_ONLY" in str(m.get("content")) for m in w4 if m.get("role") == "user")
    _assert_unique_responses_call_ids(w4)


def test_d3_responses_guard_non_stealing_on_dangling_collision_and_early_stray():
    """D3：绕过 wire_prep 直接进 build_responses_payload 时，禁止 FIFO 把后轮真实输出
    错配到前轮悬空调用；同时同轮并发重复 ID 保持顺序、早到孤立 output 不抢占真配对。"""
    # 1. Dangling earlier call + later call with same ID and real output
    msgs_dangling = [
        _asst_call("call_0", "local_read_file", '{"path":"a.py"}'),
        {"role": "user", "content": "skip"},
        _asst_call("call_0", "local_exec_command", '{"cmd":"pytest"}'),
        _tool_real("call_0", {"stdout": "PYTEST_OK"}),
    ]
    payload, _ = build_responses_payload(
        {"model": "deepseek-flash", "messages": msgs_dangling},
        DEEPSEEK_BACKEND_CONFIG,
    )
    fcs = [it for it in payload["input"] if it.get("type") == "function_call"]
    fcos = [it for it in payload["input"] if it.get("type") == "function_call_output"]
    assert len(fcs) == len(fcos) == 2
    assert len({it["call_id"] for it in fcs}) == 2
    assert fcs[0]["name"] == "local_read_file" and fcs[0]["call_id"] == "call_0"
    assert fcs[1]["name"] == "local_exec_command" and fcs[1]["call_id"] == "call_0__dup2"
    # PYTEST_OK must pair with local_exec_command (call_0__dup2), NEVER local_read_file (call_0)!
    assert fcos[0]["output"] == _DANGLING_TOOL_CALL_FILLER
    assert fcos[1]["call_id"] == "call_0__dup2"
    assert "PYTEST_OK" in fcos[1]["output"]

    # 2. Same-turn concurrent duplicate IDs preserve positional pairing
    msgs_same_turn = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_0", "type": "function", "function": {"name": "local_read_file", "arguments": '{"path":"a.py"}'}},
                {"id": "call_0", "type": "function", "function": {"name": "local_read_file", "arguments": '{"path":"b.py"}'}},
            ],
        },
        _tool_real("call_0", {"content": "OUT_A"}),
        _tool_real("call_0", {"content": "OUT_B"}),
    ]
    payload_st = _assert_unique_responses_call_ids(msgs_same_turn, config=DEEPSEEK_BACKEND_CONFIG)
    fco_st = [it for it in payload_st["input"] if it.get("type") == "function_call_output"]
    assert len(fco_st) == 2
    assert fco_st[0]["call_id"] == "call_0" and "OUT_A" in fco_st[0]["output"]
    assert fco_st[1]["call_id"] == "call_0__dup2" and "OUT_B" in fco_st[1]["output"]

    # 3. Early stray output directly into build_responses_payload must not hijack later paired call
    msgs_early = [
        _tool_real("call_x", {"stdout": "EARLY_DIRECT"}),
        _asst_call("call_x", "local_exec_command", '{"cmd":"ok"}'),
        _tool_real("call_x", {"stdout": "REAL_DIRECT"}),
    ]
    payload_early = _assert_unique_responses_call_ids(msgs_early, config=DEEPSEEK_BACKEND_CONFIG)
    fco_early = [it for it in payload_early["input"] if it.get("type") == "function_call_output"]
    assert len(fco_early) == 1
    assert fco_early[0]["call_id"] == "call_x" and "REAL_DIRECT" in fco_early[0]["output"]
    user_texts = [
        p.get("text", "")
        for it in payload_early["input"]
        if it.get("type") == "message" and it.get("role") == "user"
        for p in (it.get("content") or [])
    ]
    assert any("EARLY_DIRECT" in t for t in user_texts)

    # 4. Single reversed pair [fco(x), fc(x)] directly into build_responses_payload
    msgs_rev_only = [
        _tool_real("call_rev", {"stdout": "EARLY_REV_ONLY"}),
        _asst_call("call_rev", "local_exec_command", '{"cmd":"later"}'),
    ]
    payload_rev, _ = build_responses_payload(
        {"model": "deepseek-flash", "messages": msgs_rev_only},
        DEEPSEEK_BACKEND_CONFIG,
    )
    assert [it["output"] for it in payload_rev["input"] if it.get("type") == "function_call_output"] == [
        _DANGLING_TOOL_CALL_FILLER,
    ]
    rev_users = [
        p.get("text", "")
        for it in payload_rev["input"]
        if it.get("type") == "message" and it.get("role") == "user"
        for p in (it.get("content") or [])
    ]
    assert any("EARLY_REV_ONLY" in t for t in rev_users)


def test_d4_concurrent_same_assistant_duplicate_id_preserves_slot_order():
    """D4：同条 assistant 并发工具撞 ID 且混有合成取消与真实结果时，严格保持槽位顺序，
    不得把后续槽位的真实输出提前错配到前槽取消调用。"""
    msgs = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_0", "type": "function", "function": {"name": "local_read_file", "arguments": '{"path":"a.py"}'}},
                {"id": "call_0", "type": "function", "function": {"name": "local_read_file", "arguments": '{"path":"b.py"}'}},
            ],
        },
        _tool_cancel("call_0"),
        _tool_real("call_0", {"content": "CONTENT_B"}),
    ]
    wire = balance_tool_calls_for_wire(msgs)
    asst = [m for m in wire if m.get("role") == "assistant"][0]
    tools = [m for m in wire if m.get("role") == "tool"]
    assert len(asst["tool_calls"]) == 2 and len(tools) == 2
    assert asst["tool_calls"][0]["id"] == "call_0"
    assert '"a.py"' in asst["tool_calls"][0]["function"]["arguments"]
    assert tools[0]["tool_call_id"] == "call_0" and '"cancelled": true' in tools[0]["content"]
    assert asst["tool_calls"][1]["id"] == "call_0__dup2"
    assert '"b.py"' in asst["tool_calls"][1]["function"]["arguments"]
    assert tools[1]["tool_call_id"] == "call_0__dup2" and "CONTENT_B" in tools[1]["content"]
    _assert_unique_responses_call_ids(wire)

    # A surplus response without provenance makes the positional assignment ambiguous.
    msgs_excess = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_0", "type": "function", "function": {"name": "local_read_file", "arguments": '{"path":"a.py"}'}},
                {"id": "call_0", "type": "function", "function": {"name": "local_read_file", "arguments": '{"path":"b.py"}'}},
            ],
        },
        _tool_real("call_0", {"content": "CONTENT_A"}),
        _tool_cancel("call_0"),
        _tool_real("call_0", {"content": "CONTENT_B"}),
    ]
    wire_ex = balance_tool_calls_for_wire(msgs_excess)
    tools_ex = [m for m in wire_ex if m.get("role") == "tool"]
    assert len(tools_ex) == 2
    assert all(m["content"] == _DANGLING_TOOL_CALL_FILLER for m in tools_ex)
    notes = "\n".join(m["content"] for m in wire_ex if m["role"] == "user")
    assert "CONTENT_A" in notes and "CONTENT_B" in notes and CHAT_INTERRUPT_MARK in notes
    _assert_unique_responses_call_ids(wire_ex)


def test_d5_same_run_short_id_reuse_does_not_drop_step2_stream_or_dispatch():
    """D5：同 run 内供应商跨步复用短 ID（如 call_0）时：
    1. Step 2 流中取消有全新 request_id，绝不得因 Step 1 用过 call_0 而误丢 Step 2 整步内容；
    2. Step 2 已提交进 dispatch 且在 call_0 完成前取消，绝不得因 Step 1 有 tool(call_0) 而漏补 Step 2 的取消行。"""
    # 1. Mid-stream cancel on Step 2 (req_2) reusing short ID call_0 + new call_1
    msgs1: List[Dict[str, Any]] = [
        {"role": "user", "content": "go"},
        _asst_call("call_0", "local_read_file", '{"path":"a.py"}', extra={"run_id": "run_short", "metadata": {"llm": {"request_id": "req_1"}}}),
        _tool_real("call_0", {"content": "A"}),
    ]
    acc = StreamAccumulator()
    list(acc.feed(ToolCallStreamChunk(index=0, id="call_0", name="local_read_file", arguments_delta='{"path":"b.py"}')))
    list(acc.feed(ToolCallStreamChunk(index=1, id="call_1", name="local_exec_command", arguments_delta='{"cmd":"ls"}')))
    r1 = _make_stub_runner(
        msgs1,
        run_id="run_short",
        in_dispatch=False,
        stream_acc=acc,
        last_call_meta={"request_id": "req_2", "run_id": "run_short", "step": 2, "attempt": 1},
    )
    asyncio.run(r1.on_cancelled())
    assts1 = [m for m in msgs1 if m.get("role") == "assistant" and m.get("tool_calls")]
    assert len(assts1) == 2
    assert [tc["id"] for tc in assts1[1]["tool_calls"]] == ["call_0", "call_1"]
    step2_tools = msgs1[4:6]
    assert [m["role"] for m in step2_tools] == ["tool", "tool"]
    assert [m["tool_call_id"] for m in step2_tools] == ["call_0", "call_1"]
    assert msgs1[-1]["content"] == CHAT_INTERRUPT_MARK
    # Wire prep resolves the cross-step short-ID collision safely without losing A or Step 2
    _assert_unique_responses_call_ids(balance_tool_calls_for_wire(msgs1))

    # 2. Mid-dispatch cancel on Step 2 (req_2) reusing call_0 before Step 2's tool finishes
    msgs2: List[Dict[str, Any]] = [
        {"role": "user", "content": "go"},
        _asst_call("call_0", "local_read_file", '{"path":"a.py"}', extra={"run_id": "run_short", "metadata": {"llm": {"request_id": "req_1"}}}),
        _tool_real("call_0", {"content": "A"}),
        _asst_call("call_0", "local_read_file", '{"path":"b.py"}', extra={"run_id": "run_short", "metadata": {"llm": {"request_id": "req_2"}}}),
    ]
    r2 = _make_stub_runner(
        msgs2,
        run_id="run_short",
        in_dispatch=True,
        dispatch_slot=0,
        tool_calls_dict=[{"id": "call_0", "type": "function", "function": {"name": "local_read_file", "arguments": '{"path":"b.py"}'}}],
    )
    asyncio.run(r2.on_cancelled())
    assert msgs2[4]["role"] == "tool" and msgs2[4]["tool_call_id"] == "call_0"
    assert '"cancelled": true' in msgs2[4]["content"]
    assert msgs2[5]["content"] == CHAT_INTERRUPT_MARK


def test_d6_on_cancelled_reentry_after_prefill_or_persist_cancel():
    """D6：软停进 on_cancelled 后若在 await _stop_prefill_progress 或 await _persist_after_interrupt
    处被硬取消打断，二次重入必须安全补齐且不重复追加消息、落库恰好完成一次。"""
    # Phase 1 interrupt: CancelledError during _stop_prefill_progress
    async def _case_prefill_cancel() -> None:
        msgs: List[Dict[str, Any]] = [
            {"role": "user", "content": "hi"},
            _asst_call("call_d6a", "local_exec_command", "{}"),
        ]
        r = _make_stub_runner(
            msgs,
            in_dispatch=True,
            dispatch_slot=0,
            tool_calls_dict=[{"id": "call_d6a", "type": "function", "function": {"name": "local_exec_command", "arguments": "{}"}}],
        )
        first = True

        async def _flaky_stop_prefill() -> None:
            nonlocal first
            if first:
                first = False
                raise asyncio.CancelledError()

        r._stop_prefill_progress = _flaky_stop_prefill  # type: ignore[method-assign]
        with pytest.raises(asyncio.CancelledError):
            await r.on_cancelled()
        assert r._test_persisted_count == 0 and len(msgs) == 2  # type: ignore[attr-defined]
        await r.on_cancelled()
        await r.on_cancelled()  # 3rd call must be idempotent no-op
        assert r._test_persisted_count == 1  # type: ignore[attr-defined]
        assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "assistant"]

    # Phase 2 interrupt: CancelledError during _persist_after_interrupt (after append already ran)
    async def _case_persist_cancel() -> None:
        msgs: List[Dict[str, Any]] = [
            {"role": "user", "content": "hi"},
            _asst_call("call_d6b", "local_exec_command", "{}"),
        ]
        r = _make_stub_runner(
            msgs,
            in_dispatch=True,
            dispatch_slot=0,
            tool_calls_dict=[{"id": "call_d6b", "type": "function", "function": {"name": "local_exec_command", "arguments": "{}"}}],
        )
        attempts = 0
        succeeded = 0

        async def _flaky_persist() -> None:
            nonlocal attempts, succeeded
            attempts += 1
            if attempts == 1:
                raise asyncio.CancelledError()
            succeeded += 1

        r._persist_after_interrupt = _flaky_persist  # type: ignore[method-assign]
        with pytest.raises(asyncio.CancelledError):
            await r.on_cancelled()
        assert len(msgs) == 4 and succeeded == 0
        await r.on_cancelled()
        await r.on_cancelled()
        # Messages must NOT be duplicated on re-entry; persistence completes cleanly once.
        assert len(msgs) == 4
        assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "assistant"]
        assert succeeded == 1

    asyncio.run(_case_prefill_cancel())
    asyncio.run(_case_persist_cancel())


def test_incomplete_batch_is_ambiguous_and_repeated_turn_keeps_reasoning():
    assistant = _asst_call("same", "first")
    assistant["tool_calls"].extend(_asst_call("same", "second")["tool_calls"])
    rows = [assistant, _tool_real("same", "ambiguous output")]
    wire = balance_tool_calls_for_wire(rows)
    assert [m["content"] for m in wire if m["role"] == "tool"] == [_DANGLING_TOOL_CALL_FILLER] * 2
    assert any("ambiguous output" in m["content"] for m in wire if m["role"] == "user")
    _assert_unique_responses_call_ids(rows)
    _assert_unique_responses_call_ids(wire)

    rows = [
        _asst_call("same"), _tool_real("same", "first execution"),
        {"role": "user", "content": "please run it again"},
        _asst_call("same", extra={"reasoning_content": "reasoning from the second run"}),
        _tool_cancel("same"),
    ]
    before = copy.deepcopy(rows)
    wire = balance_tool_calls_for_wire(rows)
    assert rows == before
    assert wire[3]["reasoning_content"] == rows[3]["reasoning_content"]
    assert wire[3]["tool_calls"][0]["id"] == wire[4]["tool_call_id"] == "same__dup2"
    _assert_unique_responses_call_ids(wire)


def test_failed_cancel_save_can_retry_without_appending_again():
    async def go():
        r = _make_minimal_flops_runner([])
        r._persist_after_interrupt = FlopsRunner._persist_after_interrupt.__get__(r)
        attempts = 0

        async def sync():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("injected message write failure")

        r._sync_messages_and_touch = sync
        with pytest.raises(OSError, match="injected message write failure"):
            await r.on_cancelled()
        assert not r._cancel_persisted
        await r.on_cancelled()
        assert attempts == 2 and r._cancel_persisted
        assert r.chat_messages == [{"role": "assistant", "content": CHAT_INTERRUPT_MARK}]

    asyncio.run(go())


@pytest.mark.parametrize("authorized", [True, False])
def test_cancel_recovers_terminal_output_through_authorization_gate(authorized):
    from types import SimpleNamespace
    from flops_agent.engine.runner import Interaction, ToolGate
    from agent.conversation_system.flops_runner import PreflightError

    async def go():
        assistant = _asst_call("tool_probe", "probe")
        runner = _make_minimal_flops_runner([assistant], in_dispatch=True, active_tool_index=0,
                                            tool_calls_dict=assistant["tool_calls"])
        runner.session = SimpleNamespace(append=runner.chat_messages.append)
        runner.slot_index = 0
        runner.acc_partial = {"stdout": "protected partial"}
        runner.before_tool = lambda call: asyncio.sleep(0, result=ToolGate.proceed())
        runner.emit = lambda event: asyncio.sleep(0)
        runner.on_tool_executing = lambda call, index: asyncio.sleep(0)
        runner._execute_streaming = lambda call, index: asyncio.sleep(
            0, result=SimpleNamespace(value={"final_only_value": "received"}, ok=True))
        runner.after_execute = lambda call, result, index: asyncio.sleep(0, result=Interaction.proceed(result))
        runner.after_tool = lambda call, result: asyncio.sleep(0, result=result)

        entered = asyncio.Event()

        async def authorization():
            if not entered.is_set():
                entered.set()
                await asyncio.Event().wait()
            if not authorized:
                raise PreflightError("injected revocation")

        runner._check_bound_agent_authorization = authorization
        call = SimpleNamespace(id="tool_probe", function=SimpleNamespace(name="probe"))
        worker = asyncio.create_task(runner.handle_tool_call(0, call))
        await asyncio.wait_for(entered.wait(), 2)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        await runner.on_cancelled()
        assert [m["role"] for m in runner.chat_messages] == ["assistant", "tool", "assistant"]
        result = json.loads(runner.chat_messages[1]["content"])
        assert "protected partial" not in runner.chat_messages[1]["content"]
        if authorized:
            assert result == {"final_only_value": "received"}
            assert runner.dispatch_committed_count == 1
        else:
            assert result == {"cancelled": True, "error": CHAT_INTERRUPT_MARK}

    asyncio.run(go())


def test_interrupted_sqlite_sync_finishes_before_cancel_snapshot(request, monkeypatch):
    import threading
    from types import SimpleNamespace
    from uuid import uuid4

    import redis
    from agent.conversation_system.flops_database import FlopsDatabase
    from agent.conversation_system.flops_session import FlopsSession
    from agent.conversation_system.message_list import MessageList

    client = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket)
    db = FlopsDatabase(client)
    uid, cid = "test-cancel-sync-owner", uuid4().hex
    db.create_session(cid, owner_id=uid, meta={"encrypted": False})
    db.append_messages(cid, [_asst_call("pending")], owner_id=uid)
    rows = db.open_session_messages(cid, owner_id=uid)
    session = FlopsSession(cid, owner_id=uid, messages=rows, meta={"encrypted": False})
    committed = threading.Event()
    release = threading.Event()
    commit_sync = MessageList.commit_sync
    tail_lengths = []

    def pause_after_commit(self, *args, **kwargs):
        if self is rows:
            tail_lengths.append(len(self))
            if len(tail_lengths) == 1:
                committed.set()
                assert release.wait(5)
        return commit_sync(self, *args, **kwargs)

    monkeypatch.setattr(MessageList, "commit_sync", pause_after_commit)

    async def go():
        from flops_agent import Runtime

        r = _make_minimal_flops_runner(rows, in_dispatch=True,
                                      tool_calls_dict=_asst_call("pending")["tool_calls"])
        r.runtime = Runtime(database=db)
        r.session, r.keys, r.user_id, r.conversation_id = session, {}, uid, cid
        r._persist_after_interrupt = FlopsRunner._persist_after_interrupt.__get__(r)
        r._publish_context_usage = lambda **kwargs: asyncio.sleep(0, result=True)
        rows.append({"role": "user", "content": "already being committed"})

        async def worker():
            try:
                await r._sync_messages_and_touch()
            except asyncio.CancelledError:
                await r.on_cancelled()
                raise

        task = asyncio.create_task(worker())
        try:
            assert await asyncio.to_thread(committed.wait, 3)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert tail_lengths == [2] and len(rows) == 2
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert tail_lengths == [2, 4]
        assert [m["role"] for m in db.load_messages(cid, owner_id=uid)] == [
            "assistant", "user", "tool", "assistant",
        ]

    asyncio.run(go())


def test_cancel_endpoint_does_not_acknowledge_failed_settlement(monkeypatch):
    from types import SimpleNamespace

    import server
    from flops_agent.engine.execution import RunStatus

    async def go():
        entered = asyncio.Event()
        run = server._ChatV2Run("test-cancel-save-run", owner_id="test-cancel-save", session_id="test-conv")
        run.user_id = "test-cancel-save"
        run.conversation_id = "test-conv"

        async def worker():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await run.finish(RunStatus.FAILED, emit_error=False)
                raise

        run.task = asyncio.create_task(worker())
        await entered.wait()
        monkeypatch.setattr(server, "runtime", SimpleNamespace(
            runs=SimpleNamespace(find=lambda cid: run),
            clear_session_active_run=lambda *args, **kwargs: None,
        ))
        result = await server._chat_v2_abort_active_run(run.user_id, run.conversation_id, set_cancel_signal=False)
        assert result["stopped"] is False
        assert result["error"] == "cancel_settlement_failed"

    asyncio.run(go())


def test_late_native_attachment_does_not_restore_trimmed_tool_arguments():
    from agent.llm_system.responses_metadata import fingerprint

    first = _asst_call("same")
    original = _asst_call("same", args='{"path":"before trim"}')
    native = NativeHistory([
        {"type": "reasoning", "encrypted_content": "opaque fixture"},
        {"type": "function_call", "call_id": "same", "arguments": '{"path":"before trim"}'},
    ], fingerprint(original))
    rows = [first, _tool_real("same", "first"), {**original, "_responses_history_key": "key"},
            _tool_real("same", "second")]
    wire = balance_tool_calls_for_wire(rows)
    trimmed = dict(wire[2])
    trimmed["tool_calls"] = copy.deepcopy(trimmed["tool_calls"])
    trimmed["tool_calls"][0]["function"]["arguments"] = "{}"
    missing_authorization = dict(wire[2])
    wire_prep.attach_wire_native_history(wire[2], {"key": native})
    wire_prep.attach_wire_native_history(trimmed, {"key": native})
    wire_prep.attach_wire_native_history(missing_authorization, {})
    assert wire[2]["_responses_history"].items[0] == native.items[0]
    assert wire[2]["_responses_history"].items[1]["call_id"] == "same__dup2"
    assert "_responses_history" not in trimmed
    assert "_responses_history" not in missing_authorization


def test_cancel_timeout_keeps_admission_fenced_until_worker_finishes(monkeypatch):
    from types import SimpleNamespace

    import server
    from flops_agent.engine.execution import RunStatus

    async def go():
        entered, settling, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
        cleared = []
        run = server._ChatV2Run("test-cancel-timeout", owner_id="test-cancel-timeout", session_id="test-conv")
        run.user_id, run.conversation_id = run.owner_id, run.session_id

        async def worker():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                settling.set()
                await finish.wait()
                await run.finish(RunStatus.STOPPED)
                raise

        async def timed_out(tasks, *, timeout):
            assert timeout == 60.0
            await settling.wait()
            return set(), set(tasks)

        run.task = asyncio.create_task(worker())
        await entered.wait()
        monkeypatch.setattr(server.asyncio, "wait", timed_out)
        monkeypatch.setattr(server, "runtime", SimpleNamespace(
            runs=SimpleNamespace(find=lambda cid: run),
            clear_session_active_run=lambda *args, **kwargs: cleared.append(True),
        ))
        try:
            result = await server._chat_v2_abort_active_run(run.user_id, run.conversation_id, set_cancel_signal=False)
            assert result["error"] == "worker_did_not_finish_in_time"
            assert not run.done and not cleared
        finally:
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await run.task

    asyncio.run(go())
