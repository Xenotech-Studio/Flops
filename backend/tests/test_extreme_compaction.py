"""Isolated contract tests for latest-run exact-boundary compaction."""
from __future__ import annotations

from copy import deepcopy

import pytest

from agent.conversation_system.data import conversation as conversations
from agent.conversation_system.data import run_boundary
from flops_agent.engine import stable_compaction as stable
from flops_agent.engine.compaction import CompactionPolicy, ProjectionConfig
from flops_agent.seams.compaction_store import CompactionRecord


def _messages() -> list[dict[str, object]]:
    return [
        {"_msg_id": "m0", "_msg_index": 0, "role": "user", "content": "old"},
        {"_msg_id": "m1", "_msg_index": 1, "role": "assistant", "content": "old reply"},
        {"_msg_id": "m2", "_msg_index": 2, "role": "user", "content": "new run"},
        {"_msg_id": "m3", "_msg_index": 3, "role": "assistant", "content": "new reply"},
    ]


def _state(messages: list[dict[str, object]]) -> dict[str, object]:
    return stable.initial_state(
        ProjectionConfig(), CompactionPolicy(enabled=True), messages, None,
        format_metadata=lambda _m: "", window_usable=100_000,
    )


def test_exact_plan_summarizes_only_prefix_and_keeps_latest_run_tail() -> None:
    messages = _messages()
    plan = stable.plan_exact_boundary(
        ProjectionConfig(), CompactionPolicy(enabled=True), messages, None, _state(messages),
        format_metadata=lambda _m: "", window_usable=100_000,
        fixed_overhead_tokens=0, exact_tail_start=2,
    )
    assert plan["prev_end"] == 0
    assert plan["new_until"] == 2
    summary_input = stable.summary_history(
        ProjectionConfig(), messages, _state(messages), plan,
        format_metadata=lambda _m: "",
    )
    assert [m["content"] for m in summary_input] == ["old", "old reply"]


def test_exact_plan_refuses_old_summary_past_boundary() -> None:
    messages = _messages()
    active = CompactionRecord("old", 3, "already includes part of latest run")
    state = stable.initial_state(
        ProjectionConfig(), CompactionPolicy(enabled=True), messages, active,
        format_metadata=lambda _m: "", window_usable=100_000,
    )
    with pytest.raises(stable.ProjectionFailure, match="extreme_boundary_before_active_summary"):
        stable.plan_exact_boundary(
            ProjectionConfig(), CompactionPolicy(enabled=True), messages, active, state,
            format_metadata=lambda _m: "", window_usable=100_000,
            fixed_overhead_tokens=0, exact_tail_start=2,
        )


def test_exact_plan_refuses_tool_protocol_split() -> None:
    messages = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "tool_calls": [{"id": "call-1", "type": "function",
          "function": {"name": "tool", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call-1", "content": "result"},
        {"role": "user", "content": "new"},
    ]
    with pytest.raises(stable.ProjectionFailure, match="extreme_boundary_splits_tool_pair"):
        stable.plan_exact_boundary(
            ProjectionConfig(), CompactionPolicy(enabled=True), messages, None, _state(messages),
            format_metadata=lambda _m: "", window_usable=100_000,
            fixed_overhead_tokens=0, exact_tail_start=2,
        )


def test_durable_boundary_is_owner_scoped_and_detects_branch_change(request: pytest.FixtureRequest) -> None:
    cid = "extreme-boundary-" + request.node.name
    user = "extreme-test-owner"
    conversations.save_conversation({"id": cid, "user_id": user})
    messages = _messages()
    saved = run_boundary.record(
        user_id=user, conversation_id=cid, run_id="run-new",
        messages=messages, start_exclusive_end=2, trigger_kind="new_run",
    )
    assert saved["start_exclusive_end"] == 2
    assert run_boundary.resolve_latest(user_id=user, conversation_id=cid, messages=messages)["run_id"] == "run-new"
    with pytest.raises(ValueError, match="unavailable"):
        run_boundary.resolve_latest(user_id="other", conversation_id=cid, messages=messages)
    changed = deepcopy(messages)
    changed[1]["_msg_id"] = "different-branch"
    with pytest.raises(ValueError, match="stale"):
        run_boundary.resolve_latest(user_id=user, conversation_id=cid, messages=changed)


def test_resume_is_idempotent_but_conflicting_boundary_is_rejected(request: pytest.FixtureRequest) -> None:
    cid = "extreme-resume-" + request.node.name
    user = "extreme-test-owner"
    conversations.save_conversation({"id": cid, "user_id": user})
    messages = _messages()
    first = run_boundary.record(user_id=user, conversation_id=cid, run_id="same-run",
        messages=messages, start_exclusive_end=2, trigger_kind="new_run")
    again = run_boundary.record(user_id=user, conversation_id=cid, run_id="same-run",
        messages=messages, start_exclusive_end=2, trigger_kind="resume")
    assert first["prefix_history_sha256"] == again["prefix_history_sha256"]
    with pytest.raises(ValueError, match="identity_conflict"):
        run_boundary.record(user_id=user, conversation_id=cid, run_id="same-run",
            messages=messages, start_exclusive_end=1, trigger_kind="resume")
