"""End-to-end & unit tests for structured flops_refs pre-LLM auto-open tool packages.

Uses only root conftest's isolated temporary SQLite/Redis environment and a stubbed
LLM stream client (no real credentials or network calls).
"""
from __future__ import annotations

import asyncio
import base64
import json
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest

from agent.conversation_system.data import conversation as conversations
from agent.conversation_system.data import hybrid_store
from agent.conversation_system.data import message as messages_store
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.message_crypto import decrypt_message_for_use, encrypt_message_for_storage
from agent.conversation_system.message_normalize import replay_opened_tool_packages_from_messages
from agent.llm_system.reasoning_wire import wire_assistant_messages_for_model
from agent.tools.ref_auto_open import (
    PROGRAMMATIC_LLM_KIND,
    REF_AUTO_OPEN_CALL_ID_SUFFIX,
    REF_AUTO_OPEN_SOURCE,
    build_programmatic_call_meta,
    extract_trailing_unanswered_user_flops_refs,
    resolve_ref_auto_open_packages,
)
from infra import redis_clients


def _flowtask_task_ref(project_id: str = "proj-1", task_id: str = "task-1", title: str = "完成设计") -> Dict[str, Any]:
    return {
        "key": f"flowtask_task:{project_id}:{task_id}",
        "kind": "flowtask_task",
        "title": title,
        "mention_text": f"@{title}",
        "content_md": "",
        "char_count": 0,
        "source": {"project_id": project_id, "task_id": task_id},
    }


def _flowtask_subtree_ref(project_id: str = "proj-1", task_id: str = "task-2", title: str = "子任务树") -> Dict[str, Any]:
    return {
        "key": f"flowtask_subtree:{project_id}:{task_id}",
        "kind": "flowtask_subtree",
        "title": f"{title} +子树",
        "mention_text": f"@{title} +子树",
        "content_md": "- 子任务树\n  - 子项 A",
        "char_count": 12,
        "source": {"project_id": project_id, "task_id": task_id, "task_count": 2},
    }


def _flowtask_project_ref(project_id: str = "proj-1", title: str = "Q4 规划") -> Dict[str, Any]:
    return {
        "key": f"flowtask_project:{project_id}",
        "kind": "flowtask_project",
        "title": title,
        "mention_text": f"@{title}",
        "content_md": "",
        "char_count": 0,
        "source": {"project_id": project_id},
    }


# ── Pure unit tests: extensible mapping, protocol, replay & encryption safety ─


def test_mapping_flowtask_project_task_subtree_dedup_and_extensibility() -> None:
    refs = [
        _flowtask_project_ref("p1"),
        _flowtask_task_ref("p1", "t1"),
        _flowtask_subtree_ref("p1", "t2"),
    ]
    assert resolve_ref_auto_open_packages(refs) == ["/tools/planning"]
    assert resolve_ref_auto_open_packages(refs, opened_packages=["/tools/planning"]) == []
    assert resolve_ref_auto_open_packages(refs, overlay_packages=["/tools/planning"]) == []

    # Unstructured / plain-text-like junk must not trigger.
    assert resolve_ref_auto_open_packages([{"kind": "flowtask_project", "source": {}}]) == []
    assert resolve_ref_auto_open_packages([{"kind": "flowtask_task", "source": {}}]) == []
    assert resolve_ref_auto_open_packages([{"kind": "url_full", "source": {"url": "https://example.com"}}]) == []

    # Extensible mapping + custom rule.
    custom_refs = [
        _flowtask_task_ref("p1", "t1"),
        {"kind": "flowdoc_full", "source": {"doc_id": "d1"}},
        {"kind": "custom_ext", "source": {"needs_web": True}},
    ]
    planned = resolve_ref_auto_open_packages(
        custom_refs,
        mapping={"flowtask_task": ("/tools/planning",), "flowdoc_full": ("/tools/flowdoc",)},
        rules=[lambda r: ["/tools/web_search"] if (r.get("source") or {}).get("needs_web") else []],
    )
    assert planned == ["/tools/planning", "/tools/flowdoc", "/tools/web_search"]


def test_extract_trailing_user_refs_stops_at_assistant_and_handles_encrypted_locked() -> None:
    user_msg = {"role": "user", "_msg_id": "u1", "content": "看下 @完成设计", "metadata": {"flops_refs": [_flowtask_task_ref()]}}
    refs, anchors = extract_trailing_unanswered_user_flops_refs([user_msg])
    assert len(refs) == 1
    assert anchors == ("u1",)

    # After programmatic assistant+tool turn (even failed), extraction returns empty -> idempotent!
    history_after = [
        user_msg,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": f"call_1{REF_AUTO_OPEN_CALL_ID_SUFFIX}", "type": "function", "function": {"name": "open_tool_packages", "arguments": '{"package_paths": ["/tools/planning"]}'}}],
        },
        {"role": "tool", "tool_call_id": f"call_1{REF_AUTO_OPEN_CALL_ID_SUFFIX}", "content": '{"success": false, "error": "boom"}'},
    ]
    assert extract_trailing_unanswered_user_flops_refs(history_after) == ([], ())

    # Undecrypted encrypted user message (ciphertext only) safely returns empty.
    locked_user = {"role": "user", "_msg_id": "u2", "content": "[encrypted]", "metadata": {"flops_refs_ciphertext": "enc-blob"}}
    assert extract_trailing_unanswered_user_flops_refs([locked_user]) == ([], ())


def test_failed_open_tool_packages_is_not_replayed_as_opened() -> None:
    tc_fail = f"call_fail{REF_AUTO_OPEN_CALL_ID_SUFFIX}"
    tc_ok = "call_ok_1"
    msgs = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": tc_fail, "type": "function", "function": {"name": "open_tool_packages", "arguments": '{"package_paths": ["/tools/planning"]}'}}],
        },
        {"role": "tool", "tool_call_id": tc_fail, "content": json.dumps({"success": False, "error": "unavailable"})},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": tc_ok, "type": "function", "function": {"name": "open_tool_packages", "arguments": '{"package_paths": ["/tools/general"]}'}}],
        },
        {"role": "tool", "tool_call_id": tc_ok, "content": json.dumps({"success": True, "opened_tool_packages": ["/tools/general"]})},
    ]
    assert replay_opened_tool_packages_from_messages(msgs) == ["/tools/general"]
    sess = FlopsSession("s-fail-replay", owner_id="u-test", messages=msgs, meta={"opened_tool_packages": []})
    assert sess.replay_opened_tool_packages() == ["/tools/general"]


def test_wire_deepseek_protocol_adds_empty_reasoning_only_for_programmatic_turn() -> None:
    prog_asst = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"call_abc{REF_AUTO_OPEN_CALL_ID_SUFFIX}",
                "type": "function",
                "function": {"name": "open_tool_packages", "arguments": '{"package_paths": ["/tools/planning"]}'},
            }
        ],
    }
    normal_asst = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_normal_1",
                "type": "function",
                "function": {"name": "get_tasks", "arguments": "{}"},
            }
        ],
    }
    wired_ds = wire_assistant_messages_for_model("u:deepseek/deepseek-v4-pro", [prog_asst, normal_asst], has_tools=True)
    assert wired_ds[0].get("reasoning_content") == ""
    assert "reasoning_content" not in wired_ds[1]
    # Non-DeepSeek routes omit reasoning_content completely.
    wired_oai = wire_assistant_messages_for_model("u:openai/gpt-5", [prog_asst], has_tools=True)
    assert "reasoning_content" not in wired_oai[0]


# ── End-to-end server / FlopsRunner tests (no real credentials) ──────────────


class _CapturingFakeLLM:
    """Stub litellm stream client that records every acompletion request payload."""

    def __init__(self, reply_text: str = "已看到任务，准备处理。") -> None:
        self.requests: List[Dict[str, Any]] = []
        self.reply_text = reply_text

    async def acompletion(self, **kw: Any) -> Any:
        from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk

        self.requests.append(dict(kw))
        text = self.reply_text

        async def _gen():
            yield TextStreamChunk(text=text)
            yield FinishStreamChunk(
                reason="stop",
                usage={
                    "prompt_tokens": 1200,
                    "completion_tokens": 40,
                    "total_tokens": 1240,
                    "prompt_tokens_details": {"cached_tokens": 300},
                },
            )

        return _gen()


@pytest.fixture
def e2e_server(monkeypatch: pytest.MonkeyPatch):
    """Boot minimal isolated server wiring with stubbed LLM and disposable test user."""
    import os
    import redis as _redis
    import server
    from agent.conversation_system import flops_runner as _flops_runner_mod
    from agent.llm_system import user_provider_keys as _upk
    from agent.tools import chat_dispatch as _chat_dispatch
    from subsystems.user_system import user_apis as _uapis

    r_bytes = _redis.Redis(
        host=os.getenv("FLOWSYS_REDIS_HOST", _uapis.REDIS_HOST),
        port=int(os.getenv("FLOWSYS_REDIS_PORT", _uapis.REDIS_PORT)),
        db=int(os.getenv("FLOWSYS_REDIS_DB", _uapis.REDIS_USER_DB)),
        decode_responses=False,
    )
    server.app.state.redis_user = r_bytes
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _r: None)
    server.startup_event()

    uid_a = f"test-autoopen-a-{uuid.uuid4().hex[:10]}"
    uid_b = f"test-autoopen-b-{uuid.uuid4().hex[:10]}"
    active_uid = {"value": uid_a}

    _upk.set_user_provider_key(uid_a, "deepseek", "sk-test-fake-a")
    _upk.set_user_provider_key(uid_b, "deepseek", "sk-test-fake-b")

    monkeypatch.setattr(_flops_runner_mod, "_suggest_conversation_title_sync", lambda *a, **k: (False, "", None))
    monkeypatch.setattr("agent.conversation_system.flops_memory._steward_enabled", lambda: False)
    monkeypatch.setattr("agent.conversation_system.reply_recommendations.schedule", lambda *a, **k: None)

    async def _noop_summary(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(_flops_runner_mod, "refresh_conversation_summary_after_turn", _noop_summary)
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: active_uid["value"])

    fake_llm = _CapturingFakeLLM()
    prev_client = _chat_dispatch._llm_stream_client
    _chat_dispatch.set_llm_stream_client(fake_llm)

    frames: List[Dict[str, Any]] = []
    prev_tap = _flops_runner_mod._FRAME_TAP

    def _tap(raw_frame: str) -> None:
        s = raw_frame.strip()
        if s.startswith("data: "):
            try:
                frames.append(json.loads(s[len("data: "):]))
            except Exception:
                pass

    _flops_runner_mod._FRAME_TAP = _tap

    try:
        yield SimpleNamespace(
            server=server,
            llm=fake_llm,
            frames=frames,
            uid_a=uid_a,
            uid_b=uid_b,
            active_uid=active_uid,
            model_a=f"{uid_a}:deepseek/deepseek-v4-pro",
            model_b=f"{uid_b}:deepseek/deepseek-v4-pro",
        )
    finally:
        _chat_dispatch.set_llm_stream_client(prev_client)
        _flops_runner_mod._FRAME_TAP = prev_tap
        server.app.dependency_overrides.pop(server.get_current_user_id, None)


def _tool_names(req: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for t in req.get("tools") or []:
        fn = t.get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and fn.get("name"):
            out.append(str(fn["name"]))
    return out


async def _run_chat_v2(
    client: httpx.AsyncClient,
    cid: str,
    payload: Dict[str, Any],
) -> List[Dict[str, Any]]:
    sse_events: List[Dict[str, Any]] = []
    async with client.stream(
        "POST",
        f"/api/conversations/{cid}/chat_v2",
        json=payload,
        headers={"X-Flops-Device-Id": "test-autoopen-dev"},
    ) as resp:
        assert resp.status_code == 200, await resp.aread()
        async for line in resp.aiter_lines():
            if line.startswith("data: "):
                try:
                    sse_events.append(json.loads(line[len("data: "):]))
                except Exception:
                    pass
    return sse_events


def test_e2e_flowtask_ref_auto_opens_planning_before_first_llm_request(e2e_server: Any) -> None:
    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_create = await client.post("/api/conversations", json={"title": "AutoOpen Test"})
            assert r_create.status_code == 200
            cid = r_create.json()["id"]

            # Pre-check: /tools/planning is NOT open initially.
            conv0 = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv0.get("opened_tool_packages") == []

            # Snapshot admin LLM analytics before our 2 real turns (other tests in the
            # same pytest process may share the isolated test Redis DB).
            from subsystems.admin_system import llm_analytics
            analytics_before = llm_analytics.get_llm_analytics(redis_clients.redis_client_user, days=7, force=True)
            req_before = int(analytics_before["overview"]["requests"])
            unknown_before = sum(int(row["requests"]) for row in analytics_before["models"] if row["model"] == "unknown")

            # Send message with duplicate project + task + subtree FlowTask refs.
            e2e_server.frames.clear()
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "请帮我看看 @Q4 规划 @完成设计 @子任务树 +子树",
                    "model": e2e_server.model_a,
                    "flops_refs": [
                        _flowtask_project_ref("proj-1", "Q4 规划"),
                        _flowtask_task_ref("proj-1", "task-1", "完成设计"),
                        _flowtask_subtree_ref("proj-1", "task-2", "子任务树"),
                    ],
                },
            )

            # Exactly ONE real LLM request was made, and its VERY FIRST request already
            # has /tools/planning tool schemas AND the open_tool_packages call+result in messages!
            assert len(e2e_server.llm.requests) == 1
            first_req = e2e_server.llm.requests[0]
            names = _tool_names(first_req)
            assert "get_tasks" in names
            assert "list_flowtask_projects" in names
            assert "show_task_tree_in_project" in names

            wire_msgs = first_req["messages"]
            # System prompt reflects /tools/planning opened
            assert "/tools/planning" in str(wire_msgs[0].get("content") or "")
            # Assistant programmatic call + tool result precede the LLM completion
            asst_open = [
                m for m in wire_msgs
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(asst_open) == 1
            # DeepSeek protocol satisfied on wire (empty string, not fake prose)
            assert asst_open[0].get("reasoning_content") == ""
            open_tc = asst_open[0]["tool_calls"][0]
            assert json.loads(open_tc["function"]["arguments"]) == {"package_paths": ["/tools/planning"]}

            tool_results = [m for m in wire_msgs if m.get("role") == "tool" and m.get("tool_call_id") == open_tc["id"]]
            assert len(tool_results) == 1
            parsed_res = json.loads(tool_results[0]["content"])
            assert parsed_res["success"] is True
            assert "/tools/planning" in parsed_res["opened_tool_packages"]

            # Persisted history & metadata verification
            conv1 = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv1["opened_tool_packages"] == ["/tools/planning"]
            persisted_msgs = conv1["messages"]
            prog_assts = [
                m for m in persisted_msgs
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(prog_assts) == 1
            prog_meta = prog_assts[0]["metadata"]["llm"]
            assert prog_meta["programmatic"] is True
            assert prog_meta["kind"] == PROGRAMMATIC_LLM_KIND
            assert prog_meta["source"] == REF_AUTO_OPEN_SOURCE
            assert prog_meta["model"] is None
            assert prog_meta["prompt_tokens"] is None
            assert prog_meta["completion_tokens"] is None
            assert prog_meta["total_tokens"] is None
            assert prog_meta["cached_tokens"] is None
            # Canonical history stores NO synthetic reasoning_content!
            assert not prog_assts[0].get("reasoning_content")

            # Real LLM assistant message has real model & usage
            real_assts = [
                m for m in persisted_msgs
                if m.get("role") == "assistant" and not m.get("tool_calls")
            ]
            assert len(real_assts) == 1
            real_meta = real_assts[0]["metadata"]["llm"]
            assert real_meta["model"] == e2e_server.model_a
            assert real_meta["prompt_tokens"] == 1200
            assert real_meta["cached_tokens"] == 300
            assert real_meta.get("programmatic") is not True

            # SSE frames: programmatic llm_call_end (model=None) emitted before real LLM llm_call_start
            frame_types = [(f.get("type"), (f.get("metadata") or {}).get("llm", {}).get("programmatic")) for f in e2e_server.frames]
            prog_end_idx = next(i for i, (t, p) in enumerate(frame_types) if t == "llm_call_end" and p is True)
            llm_start_idx = next(i for i, (t, _) in enumerate(frame_types) if t == "llm_call_start")
            assert prog_end_idx < llm_start_idx

            # Second turn with another FlowTask ref: /tools/planning is ALREADY OPEN -> NO duplicate auto-open!
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "再看看 @完成设计",
                    "model": e2e_server.model_a,
                    "flops_refs": [_flowtask_task_ref("proj-1", "task-1", "完成设计")],
                },
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])
            conv2 = (await client.get(f"/api/conversations/{cid}")).json()
            all_open_calls = [
                m for m in conv2["messages"]
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(all_open_calls) == 1

            # Admin LLM analytics must ignore the programmatic round!
            analytics_after = llm_analytics.get_llm_analytics(redis_clients.redis_client_user, days=7, force=True)
            # Only the 2 real LLM turns (turn 1 + turn 2) are counted, never the programmatic step!
            assert int(analytics_after["overview"]["requests"]) - req_before == 2
            unknown_after = sum(int(row["requests"]) for row in analytics_after["models"] if row["model"] == "unknown")
            assert unknown_after == unknown_before

    asyncio.run(_run())


def test_e2e_plain_message_does_not_auto_open(e2e_server: Any) -> None:
    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "Plain"})).json()["id"]
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "我只是随便聊聊 project 和 task，没有引用任何结构化对象",
                    "model": e2e_server.model_a,
                },
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" not in _tool_names(e2e_server.llm.requests[0])
            conv = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv["opened_tool_packages"] == []
            assert all(
                not any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
                for m in conv["messages"]
                if m.get("role") == "assistant"
            )

    asyncio.run(_run())


def test_e2e_open_failure_does_not_pretend_success_or_loop(
    e2e_server: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from flops_agent.engine.runtime import Runtime

    async def _fail_open(self: Any, session: Any, package_paths: Any) -> Dict[str, Any]:
        return {"success": False, "error": "simulated planning package failure"}

    monkeypatch.setattr(Runtime, "open_packages_async", _fail_open)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "FailOpen"})).json()["id"]
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "看下 @完成设计",
                    "model": e2e_server.model_a,
                    "flops_refs": [_flowtask_task_ref()],
                },
            )
            # No infinite loop: still makes 1 LLM request after recording the failure!
            assert len(e2e_server.llm.requests) == 1
            first_req = e2e_server.llm.requests[0]
            # Failed open must NOT expose planning tools
            assert "get_tasks" not in _tool_names(first_req)
            # Tool result in wire & persisted history faithfully records failure
            tool_msgs = [m for m in first_req["messages"] if m.get("role") == "tool"]
            assert len(tool_msgs) == 1
            assert json.loads(tool_msgs[0]["content"])["success"] is False

            conv = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv["opened_tool_packages"] == []
            assert replay_opened_tool_packages_from_messages(conv["messages"]) == []

    asyncio.run(_run())


def test_e2e_permission_isolation_and_concurrent_preopened_meta(e2e_server: Any) -> None:
    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # User A creates two conversations; conv_a2 already has /tools/planning opened concurrently.
            cid_a1 = (await client.post("/api/conversations", json={"title": "A1"})).json()["id"]
            cid_a2 = (await client.post("/api/conversations", json={"title": "A2"})).json()["id"]

            # Simulate concurrent meta update opening /tools/planning on cid_a2 before send.
            e2e_server.server.patch_conversation_root_meta(
                redis_clients.redis_client_user,
                f"conversation:{e2e_server.uid_a}:{cid_a2}",
                {"opened_tool_packages": ["/tools/planning"]},
            )
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid_a2,
                {
                    "message": "看下 @完成设计",
                    "model": e2e_server.model_a,
                    "flops_refs": [_flowtask_task_ref()],
                },
            )
            # Already open concurrently -> zero programmatic open_tool_packages!
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])
            conv_a2 = (await client.get(f"/api/conversations/{cid_a2}")).json()
            assert all(
                not any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
                for m in conv_a2["messages"]
                if m.get("role") == "assistant"
            )

            # User A's cid_a1 remains isolated (still closed).
            conv_a1 = (await client.get(f"/api/conversations/{cid_a1}")).json()
            assert conv_a1["opened_tool_packages"] == []

            # Switch to User B: cannot read or trigger auto-open on User A's conversation.
            e2e_server.active_uid["value"] = e2e_server.uid_b
            r_forbid = await client.post(
                f"/api/conversations/{cid_a1}/chat_v2",
                json={"message": "越权 @完成设计", "model": e2e_server.model_b, "flops_refs": [_flowtask_task_ref()]},
            )
            assert r_forbid.status_code in (403, 404)
            # User A's cid_a1 state untouched
            e2e_server.active_uid["value"] = e2e_server.uid_a
            assert (await client.get(f"/api/conversations/{cid_a1}")).json()["opened_tool_packages"] == []

    asyncio.run(_run())


def test_e2e_encrypted_conversation_auto_open_preserves_ciphertext_semantics(
    e2e_server: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Encrypted conversation: auto-open works with k_conv, persists encrypted tool_calls/tool
    content at rest, and leaks zero user plaintext into metadata.llm."""
    from flops_agent.crypto.transport import encrypt_with_transport_pub

    k_conv = b"e" * 32
    k_conv_wire = base64.b64encode(
        encrypt_with_transport_pub(e2e_server.server.TRANSPORT_KEY, k_conv)
    ).decode("ascii")

    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_create = await client.post(
                "/api/conversations",
                json={"title": "加密对话", "encrypted": True, "k_conv_blob": "dummy-blob"},
            )
            assert r_create.status_code == 200
            cid = r_create.json()["id"]

            secret_title = "绝密项目计划XYZ"
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": f"请分析 @{secret_title}",
                    "model": e2e_server.model_a,
                    "k_conv_wire": k_conv_wire,
                    "flops_refs": [_flowtask_project_ref("proj-secret", secret_title)],
                },
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])

            # Inspect raw stored rows in SQLite: tool_calls & tool content must be ciphertext,
            # and metadata.llm must not leak secret_title!
            raw_rows = messages_store.list_conv_messages(cid)
            assert len(raw_rows) >= 4  # user, prog assistant, tool result, real assistant
            prog_rows = [
                row for row in raw_rows
                if row.get("role") == "assistant"
                and isinstance((row.get("metadata") or {}).get("llm"), dict)
                and (row["metadata"]["llm"].get("programmatic") is True)
            ]
            assert len(prog_rows) == 1
            prog_row = prog_rows[0]
            assert prog_row.get("tool_calls_ciphertext")
            assert not prog_row.get("tool_calls")
            assert secret_title not in json.dumps(prog_row.get("metadata"), ensure_ascii=False)
            assert prog_row["metadata"]["llm"]["model"] is None

            # Decrypted view restores exact open_tool_packages call.
            dec = decrypt_message_for_use(prog_row, k_conv)
            assert dec["tool_calls"][0]["function"]["name"] == "open_tool_packages"

    asyncio.run(_run())


def test_e2e_retry_continue_idempotency_and_regenerate_reopens_cleanly(e2e_server: Any) -> None:
    """continue_agent must not duplicate auto-open; regenerate rewinds & cleanly auto-opens once."""
    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "RetryRegen"})).json()["id"]
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "分析 @完成设计",
                    "model": e2e_server.model_a,
                    "flops_refs": [_flowtask_task_ref("proj-1", "task-1", "完成设计")],
                },
            )
            # continue_agent must NOT emit a second open_tool_packages
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {"continue_agent": True, "model": e2e_server.model_a},
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])
            conv_cont = (await client.get(f"/api/conversations/{cid}")).json()
            open_calls_after_cont = [
                m for m in conv_cont["messages"]
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(open_calls_after_cont) == 1

            # regenerate after_user_index=0 rewinds opened_tool_packages back to [] and
            # cleanly runs one programmatic auto-open before the regenerated first LLM call.
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {"regenerate": True, "after_user_index": 0, "model": e2e_server.model_a},
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])
            conv_regen = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv_regen["opened_tool_packages"] == ["/tools/planning"]
            open_calls_after_regen = [
                m for m in conv_regen["messages"]
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(open_calls_after_regen) == 1

    asyncio.run(_run())
