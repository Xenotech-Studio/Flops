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


