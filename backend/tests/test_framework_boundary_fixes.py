"""Product-layer regression tests for the three flops_agent/Flops boundary fixes:

1. on_executor basic tool definitions injected by Flops without leaking product
   copy into the framework, with a single description source of truth across
   registration and capability projection.
2. Flops compaction ProjectionConfig explicitly passing
   ``user_soft_trim_exempt_field="isMeta"`` without widening exemption to
   ``is_system`` or ordinary user pastes.
3. FlopsRunner async persistence paths routing through Runtime's serialized,
   cancel-shielded session I/O lane (suspend, replace, history delta, meta patch).
"""
from __future__ import annotations

import asyncio
import copy
import threading
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional

from flops_agent import InMemoryDatabase, ROUTE_EXECUTOR, Runtime, Session, ToolRegistry
from flops_agent.tools.on_executor import BASIC_PATH, BASIC_TOOL_REQUIRES, BASIC_TOOLS, register_on_executor_package


def test_flops_on_executor_injection_and_single_source_cap_projection() -> None:
    from agent.tools import init_tool_registry
    from agent.tools.local_exec_command import (
        _project_local_exec_command_tool_for_caps,
        build_flops_local_exec_command_description,
    )
    from agent.tools.on_executor.basic_tools import FLOPS_ON_EXECUTOR_BASIC_TOOL_DEFINITIONS
    from flops_agent.tools import DEFAULT_REGISTRY

    init_tool_registry()

    # Framework defaults remain clean even after product registry initialization.
    fw_by_name = {t["function"]["name"]: t for t in BASIC_TOOLS}
    for leaked in ("tmp/` is exempt from review", "local_terminal_open", "local_file_to_attachment_url"):
        assert leaked not in fw_by_name["local_exec_command"]["function"]["description"]
        assert leaked not in fw_by_name["local_read_file"]["function"]["description"]

    # Product registry receives Flops's full schemas, route, and capability requirements.
    reg_tools = {t["function"]["name"]: t for t in DEFAULT_REGISTRY.tools_for_domain(BASIC_PATH)}
    for tool_name, expected_caps in BASIC_TOOL_REQUIRES.items():
        assert tool_name in reg_tools
        assert DEFAULT_REGISTRY.is_executor_routed(tool_name)
        assert DEFAULT_REGISTRY.tools[BASIC_PATH][tool_name]["_requires"] == expected_caps

    exec_tool = reg_tools["local_exec_command"]
    exec_desc = exec_tool["function"]["description"]
    exec_props = exec_tool["function"]["parameters"]["properties"]
    assert exec_desc == build_flops_local_exec_command_description(has_conda=True, has_wsl=True)
    assert "tmp/` is exempt from review" in exec_desc
    assert "local_terminal_open" in exec_desc
    assert "conda_env" in exec_props and "conda_prefix" in exec_props and "use_wsl" in exec_props and "venv" in exec_props

    read_tool = reg_tools["local_read_file"]
    assert "local_file_to_attachment_url" in read_tool["function"]["description"]
    assert {"device_id", "path", "file_path", "max_bytes", "offset", "limit"} <= set(
        read_tool["function"]["parameters"]["properties"]
    )

    # Capability projection keeps single source of truth without mutating input or dropping Flops semantics.
    original_snapshot = copy.deepcopy(exec_tool)
    no_wsl = _project_local_exec_command_tool_for_caps(exec_tool, ["executor.command.conda"])
    assert exec_tool == original_snapshot
    assert "use_wsl" not in no_wsl["function"]["parameters"]["properties"]
    assert "conda_env" in no_wsl["function"]["parameters"]["properties"]
    assert no_wsl["function"]["description"] == build_flops_local_exec_command_description(has_conda=True, has_wsl=False)
    assert "tmp/` is exempt from review" in no_wsl["function"]["description"]
    assert "local_terminal_open" in no_wsl["function"]["description"]

    no_conda = _project_local_exec_command_tool_for_caps(exec_tool, ["executor.command.wsl"])
    assert "conda_env" not in no_conda["function"]["parameters"]["properties"]
    assert "conda_prefix" not in no_conda["function"]["parameters"]["properties"]
    assert "venv" in no_conda["function"]["parameters"]["properties"]
    assert "use_wsl" in no_conda["function"]["parameters"]["properties"]
    assert no_conda["function"]["description"] == build_flops_local_exec_command_description(has_conda=False, has_wsl=True)
    assert "tmp/` is exempt from review" in no_conda["function"]["description"]
    assert "local_terminal_open" in no_conda["function"]["description"]

    neither = _project_local_exec_command_tool_for_caps(exec_tool, [])
    assert "conda_env" not in neither["function"]["parameters"]["properties"]
    assert "use_wsl" not in neither["function"]["parameters"]["properties"]
    assert "venv" in neither["function"]["parameters"]["properties"]
    assert neither["function"]["description"] == build_flops_local_exec_command_description(has_conda=False, has_wsl=False)
    assert "tmp/` is exempt from review" in neither["function"]["description"]

    # Isolated registry check with FLOPS_ON_EXECUTOR_BASIC_TOOL_DEFINITIONS.
    isolated = ToolRegistry()
    register_on_executor_package(isolated, tool_definitions=FLOPS_ON_EXECUTOR_BASIC_TOOL_DEFINITIONS)
    assert isolated.route_of("local_exec_command") == ROUTE_EXECUTOR
    assert isolated.route_of("local_read_file") == ROUTE_EXECUTOR


def test_flops_projection_config_explicit_ismeta_field_without_widening() -> None:
    from agent.conversation_system import compress

    cfg = compress._projection_config()  # pyright: ignore[reportPrivateUsage]
    assert cfg.user_msg_soft_trim_exempt_meta is True
    assert cfg.user_soft_trim_exempt_field == "isMeta"

    long_body = "structured body " * 120
    assert len(long_body) > cfg.user_msg_soft_trim_max_chars
    msgs = [
        {"role": "user", "content": long_body, "isMeta": True},
        {"role": "user", "content": long_body, "is_system": True},
        {"role": "user", "content": long_body},
        {"role": "user", "content": "latest"},
    ]
    projected = [
        m for m in cfg.expand_canonical_to_llm_messages(msgs, format_metadata=lambda _m: "")
        if m.get("role") == "user"
    ]
    assert projected[0]["content"] == long_body, "Flops isMeta message must be exempt"
    assert projected[1]["content"] != long_body, "is_system must not be implicitly exempt under Flops config"
    assert projected[2]["content"] != long_body, "plain user paste must still be soft-trimmed"


def test_flops_runner_suspend_and_sync_serialize_through_runtime_lane(monkeypatch: Any) -> None:
    from agent.conversation_system import flops_runner

    class OrderTrackingDB(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self._guard = threading.Lock()
            self.active = 0
            self.max_concurrent = 0
            self.ops: List[str] = []

        def _enter(self, label: str) -> None:
            with self._guard:
                self.active += 1
                self.max_concurrent = max(self.max_concurrent, self.active)
                self.ops.append(f"start:{label}")

        def _exit(self, label: str) -> None:
            with self._guard:
                self.ops.append(f"end:{label}")
                self.active -= 1

        def append_messages(
            self, session_id: str, messages: List[Dict[str, Any]], *,
            owner_id: str = "", keys: Optional[Mapping[str, Any]] = None,
        ) -> None:
            self._enter("append")
            try:
                super().append_messages(session_id, messages, owner_id=owner_id, keys=keys)
            finally:
                self._exit("append")

        def replace_message(
            self, session_id: str, index: int, message: Dict[str, Any], *,
            owner_id: str = "", keys: Optional[Mapping[str, Any]] = None,
        ) -> None:
            self._enter(f"replace:{index}")
            try:
                super().replace_message(session_id, index, message, owner_id=owner_id, keys=keys)
            finally:
                self._exit(f"replace:{index}")

        def patch_meta(
            self, session_id: str, fields: Dict[str, Any], *,
            owner_id: str = "", keys: Optional[Mapping[str, Any]] = None,
        ) -> None:
            self._enter(f"patch:{','.join(sorted(fields))}")
            try:
                super().patch_meta(session_id, fields, owner_id=owner_id, keys=keys)
            finally:
                self._exit(f"patch:{','.join(sorted(fields))}")

    async def go() -> None:
        db = OrderTrackingDB()
        rt = Runtime(database=db)
        session = Session("test-conv-lane", owner_id="test-owner-lane")
        session.messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "tc_1", "type": "function", "function": {"name": "a", "arguments": "{}"}},
                {"id": "tc_2", "type": "function", "function": {"name": "b", "arguments": "{}"}},
            ],
        })
        await rt.persist_session_delta(session)

        async def _no_publish(*args: Any, **kwargs: Any) -> bool:
            return False

        runner = SimpleNamespace(
            runtime=rt,
            session=session,
            keys={},
            user_id="test-owner-lane",
            conversation_id="test-conv-lane",
            chat_run_id="run-1",
            request_id="req-1",
            _memory_snapshot=None,
            _bound_thinking_selection=lambda: None,
            _publish_context_usage=_no_publish,
        )
        runner._sync_messages_and_touch = flops_runner.FlopsRunner._sync_messages_and_touch.__get__(runner)  # pyright: ignore[reportPrivateUsage]
        runner._persist_suspend_truncation = flops_runner.FlopsRunner._persist_suspend_truncation.__get__(runner)  # pyright: ignore[reportPrivateUsage]

        def _close_coro(coro: Any, *_a: Any, **_kw: Any) -> None:
            if hasattr(coro, "close"):
                coro.close()

        monkeypatch.setattr(flops_runner, "spawn_push", _close_coro)
        monkeypatch.setattr(flops_runner, "notify_pending_decision", lambda *a, **kw: None)
        monkeypatch.setattr(flops_runner, "notify_awaiting_user", lambda *a, **kw: None)
        monkeypatch.setattr(flops_runner.run_memory_snapshot, "park", lambda *a, **kw: None)

        await flops_runner.stage_authorization_suspend(
            runner,  # type: ignore[arg-type]
            0,
            [{"id": "tc_1"}, {"id": "tc_2"}],
            {"kind": "conversation_access", "tool_call_id": "tc_1"},
        )

        assert db.max_concurrent == 1
        stored_msgs = db.load_messages("test-conv-lane", owner_id="test-owner-lane")
        assert len(stored_msgs[0]["tool_calls"]) == 1
        assert stored_msgs[0]["tool_calls"][0]["id"] == "tc_1"
        stored_meta = db.load_meta("test-conv-lane", owner_id="test-owner-lane") or {}
        assert stored_meta["pending_interaction"]["kind"] == "conversation_access"
        assert "updated_at" in stored_meta
        # Strict non-overlapping order: suspend patch -> replace -> sync -> updated_at patch
        op_starts = [op for op in db.ops if op.startswith("start:")]
        assert op_starts[1:3] == ["start:patch:pending_interaction", "start:replace:0"]
        assert op_starts[-1] == "start:patch:updated_at"

    asyncio.run(go())


def test_cleanup_failed_interaction_resume_and_x_research_shielded_under_cancel(monkeypatch: Any) -> None:
    import pytest
    from agent.conversation_system import flops_runner
    from agent.conversation_system.x_research_runner import XResearchRunner
    from flops_agent.engine.execution import RunStatus

    class BlockingDB(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self._guard = threading.Lock()
            self.active = 0
            self.max_concurrent = 0
            self.block_next_patch: Optional[tuple[threading.Event, threading.Event]] = None

        def patch_meta(
            self, session_id: str, fields: Dict[str, Any], *,
            owner_id: str = "", keys: Optional[Mapping[str, Any]] = None,
        ) -> None:
            with self._guard:
                self.active += 1
                self.max_concurrent = max(self.max_concurrent, self.active)
                blocker = self.block_next_patch
                self.block_next_patch = None
            try:
                if blocker is not None:
                    entered, release = blocker
                    entered.set()
                    assert release.wait(5.0)
                super().patch_meta(session_id, fields, owner_id=owner_id, keys=keys)
            finally:
                with self._guard:
                    self.active -= 1

    async def go() -> None:
        db = BlockingDB()
        rt = Runtime(database=db)
        session = Session("test-conv-resume-clean", owner_id="test-owner-clean")
        expected = {"kind": "sensitive_review", "review_id": "rev_old", "tool_call_id": "tc_old"}
        await rt.mark_session_suspended_async(session, expected)

        monkeypatch.setattr(flops_runner, "is_interaction_still_pending", lambda *a, **kw: False)
        monkeypatch.setattr(flops_runner, "cleanup_interaction_record", lambda *a, **kw: None)

        runner = SimpleNamespace(
            runtime=rt,
            session=session,
            user_id="test-owner-clean",
            conversation_id="test-conv-resume-clean",
            request_id="req-clean",
            chat_run_id="run-clean",
            resume_user_interaction=True,
            _interaction_resume_marker=expected,
            _interaction_resume_cleaned=False,
            _error_message="boom",
        )

        entered = threading.Event()
        release = threading.Event()
        db.block_next_patch = (entered, release)

        clean_task = asyncio.create_task(
            flops_runner.FlopsRunner._cleanup_failed_interaction_resume(runner)  # type: ignore[arg-type]  # pyright: ignore[reportPrivateUsage]
        )
        assert await asyncio.to_thread(entered.wait, 3.0)
        # Concurrent marker write arrives while cleanup is mid-patch and gets cancelled repeatedly.
        new_marker = {"kind": "sensitive_review", "review_id": "rev_new", "tool_call_id": "tc_new"}
        mark_task = asyncio.create_task(rt.mark_session_suspended_async(session, new_marker))
        for _ in range(3):
            clean_task.cancel()
            await asyncio.sleep(0.01)
        assert not clean_task.done()
        assert not mark_task.done()

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(clean_task, 3.0)
        await asyncio.wait_for(mark_task, 3.0)

        assert db.max_concurrent == 1
        final_marker = (db.load_meta("test-conv-resume-clean", owner_id="test-owner-clean") or {}).get(
            session.suspended_field
        )
        assert final_marker == new_marker

        # Also verify XResearchRunner.finalize routes patch_meta through Runtime.patch_session_meta.
        xsess = Session("test-x-conv", owner_id="test-owner-clean")
        xsess.messages.append({"role": "assistant", "content": "result"})
        called_via_runtime: List[Dict[str, Any]] = []
        orig_patch = rt.patch_session_meta

        async def _spy_patch(sess: Session, patch: Mapping[str, Any], *, keys: Optional[Mapping[str, Any]] = None) -> None:
            called_via_runtime.append(dict(patch))
            await orig_patch(sess, patch, keys=keys)

        monkeypatch.setattr(rt, "patch_session_meta", _spy_patch)
        xrunner = SimpleNamespace(
            runtime=rt,
            session=xsess,
            keys={},
            reply_saved=True,
            stream_acc=None,
            assistant_text="",
            reasoning_text="",
            upstream_status="completed",
            research_usage={"cost_status": "known"},
            search_performed=True,
            run=SimpleNamespace(id="xrun-1"),
            persist=lambda: rt.persist_session_delta(xsess, keys={}),
        )
        await XResearchRunner.finalize(xrunner, RunStatus.DONE)  # type: ignore[arg-type]
        assert len(called_via_runtime) == 1
        assert called_via_runtime[0]["x_research_execution_status"] == "done"
        assert called_via_runtime[0]["x_research_last_run_id"] == "xrun-1"

    asyncio.run(go())
