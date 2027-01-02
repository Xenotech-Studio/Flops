"""Isolated tests for Computer Use run-scoped visual lifecycle and server/runner wiring."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest
import redis

from agent.conversation_system.flops_runner import FlopsRunner
from agent.tools import browser_visual_lifecycle
from agent.tools import computer_use_visual_lifecycle as cu_visual
from agent.tools.executor_sharing import compose_shared_id
from agent.tools.tool_defs import LOCAL_EXECUTOR_TOOLS, LOCAL_EXECUTOR_TOOLS_BY_DOMAIN
from flops_agent import RunStatus
from flops_agent.engine.runner import ToolGate
from infra import redis_clients

_COMMON_COMPUTER_USE_OPENER_TOOLS: Tuple[str, ...] = (
    "local_computer_screenshot",
    "local_computer_mouse_move",
    "local_computer_mouse_click",
    "local_computer_mouse_scroll",
    "local_computer_type",
    "local_computer_press_key",
)
_COMMON_COMPUTER_USE_TOOLS: frozenset[str] = frozenset(
    {"local_computer_screen_info", *_COMMON_COMPUTER_USE_OPENER_TOOLS}
)
_OPTIONAL_DRAG_TOOL = "local_computer_mouse_drag"


def _registered_computer_use_tools() -> frozenset[str]:
    """Read registered Computer Use tools from the independent tool registry definitions."""
    domain_tools = frozenset(LOCAL_EXECUTOR_TOOLS_BY_DOMAIN["/tools/on_executor/computer_use"])
    schema_tools = frozenset(
        str(fn["name"])
        for entry in LOCAL_EXECUTOR_TOOLS
        if isinstance(entry, dict)
        for fn in (entry.get("function"),)
        if isinstance(fn, dict) and str(fn.get("name", "")).startswith("local_computer_")
    )
    assert domain_tools == schema_tools
    return domain_tools


def _unique(prefix: str) -> str:
    return f"{prefix}_{time.time_ns()}"


@pytest.fixture(autouse=True)
def _isolated_redis(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Bind an isolated TestSandbox Redis client to redis_clients and server (if loaded)."""
    client = redis.Redis(decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", client)
    import sys

    srv = sys.modules.get("server")
    if srv is not None:
        monkeypatch.setattr(srv, "redis_client_user", client)
    yield client
    client.close()


def _flush_test_keys(prefix_user: str) -> None:
    r = redis_clients.redis_client_user
    if r is None:
        return
    for pattern in (
        f"cu_visual_run:{prefix_user}:*",
        f"cu_visual_clear_pending:{prefix_user}:*",
        f"browser_visual_run:{prefix_user}:*",
        f"browser_visual_clear_pending:{prefix_user}:*",
    ):
        for key in r.scan_iter(match=pattern):
            r.delete(key)


class _FakeWs:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: List[Dict[str, Any]] = []

    async def send_json(self, payload: Dict[str, Any]) -> None:
        if self.fail:
            raise RuntimeError("socket closed")
        self.sent.append(payload)


def test_same_segment_reuse_screen_info_and_reentry_on_isolated_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    user = _unique("u_cu")
    run_id = _unique("run")
    conv_id = "conv-1"
    dev_id = "mac-1"
    delivered: List[Tuple[str, str, Dict[str, Any]]] = []

    async def sender(u: str, d: str, payload: Dict[str, Any]) -> bool:
        delivered.append((u, d, payload))
        return True

    monkeypatch.setattr(cu_visual, "_sender", sender)
    r = redis_clients.redis_client_user
    assert r is not None
    registered_tools = _registered_computer_use_tools()
    assert _COMMON_COMPUTER_USE_TOOLS.issubset(registered_tools)
    try:
        # 1. Read-only / binding tools MUST NOT open a segment or trigger any clear; unknown local_computer_* rejected.
        for ro_tool in (
            "local_computer_screen_info",
            "local_computer_list_windows",
            "local_computer_bind_window",
            "local_computer_unbind_window",
        ):
            assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, ro_tool) is None
        assert cu_visual.is_computer_use_visual_opener("local_computer_window_observe") is True
        assert cu_visual.is_computer_use_visual_opener("local_computer_window_action") is True
        assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_unknown") is None
        if _OPTIONAL_DRAG_TOOL not in registered_tools:
            assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, _OPTIONAL_DRAG_TOOL) is None
        assert not r.exists(f"cu_visual_run:{user}:{run_id}")
        assert asyncio.run(cu_visual.clear_run(user, run_id, "other_tool", conversation_id=conv_id)) == 0
        assert delivered == []

        # 2. First opener starts a valid 32-char lowercase hex segment with bounded TTL.
        vid1 = cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_screenshot")
        assert vid1 is not None and cu_visual.is_valid_visual_id(vid1)
        ttl = r.ttl(f"cu_visual_run:{user}:{run_id}")
        assert 0 < ttl <= cu_visual._TTL

        # 3. All 7 common CU tools (screen_info + 6 openers) reuse the exact same visual_id;
        #    drag reuses iff registered in the independent tool registry, otherwise MUST be rejected;
        #    unknown local_computer_* MUST always be rejected even when a segment is active.
        for tool_name in ("local_computer_screen_info", *_COMMON_COMPUTER_USE_OPENER_TOOLS):
            assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, tool_name) == vid1
        if _OPTIONAL_DRAG_TOOL in registered_tools:
            assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, _OPTIONAL_DRAG_TOOL) == vid1
        else:
            assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, _OPTIONAL_DRAG_TOOL) is None
        assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_unknown") is None
        assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_unregistered_probe") is None

        # 4. Switching to non-CU tool clears segment 1 with exact wire payload.
        cleared = asyncio.run(cu_visual.clear_run(user, run_id, "other_tool", conversation_id=conv_id))
        assert cleared == 1
        assert not r.exists(f"cu_visual_run:{user}:{run_id}")
        assert len(delivered) == 1
        du, dd, payload = delivered[0]
        assert (du, dd) == (user, dev_id)
        assert set(payload.keys()) == {
            "type",
            "clear_id",
            "conversation_id",
            "run_id",
            "computer_use_visual_id",
            "reason",
        }
        assert payload["type"] == "computer_use_visual_clear"
        assert payload["conversation_id"] == conv_id
        assert payload["run_id"] == run_id
        assert payload["computer_use_visual_id"] == vid1
        assert payload["reason"] == "other_tool"
        assert cu_visual.is_valid_visual_id(payload["clear_id"])

        # 5. Idempotent second clear emits nothing.
        assert asyncio.run(cu_visual.clear_run(user, run_id, "run_done", conversation_id=conv_id)) == 0
        assert len(delivered) == 1

        # 6. Re-entering CU starts a NEW visual_id distinct from vid1; screen_info before opener still does not open.
        assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_screen_info") is None
        vid2 = cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_mouse_move")
        assert vid2 is not None and cu_visual.is_valid_visual_id(vid2)
        assert vid2 != vid1
    finally:
        _flush_test_keys(user)


def test_registry_generation_compatibility_7_tool_vs_8_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Positive/negative control across 7-tool (pre-drag) and 8-tool (with drag) registries."""
    assert cu_visual.COMPUTER_USE_TOOL_NAMES == _registered_computer_use_tools()

    user = _unique("u_cu_gen")
    conv_id = "conv-gen"
    dev_id = "mac-gen"
    r = redis_clients.redis_client_user
    assert r is not None
    try:
        # Generation A: 7-tool registry (without local_computer_mouse_drag)
        run_7 = _unique("run_7tool")
        with monkeypatch.context() as mp:
            mp.setattr(cu_visual, "COMPUTER_USE_TOOL_NAMES", _COMMON_COMPUTER_USE_TOOLS)
            assert cu_visual.is_computer_use_tool("local_computer_screen_info") is True
            assert cu_visual.is_computer_use_visual_opener("local_computer_screen_info") is False
            assert cu_visual.is_computer_use_tool(_OPTIONAL_DRAG_TOOL) is False
            assert cu_visual.is_computer_use_visual_opener(_OPTIONAL_DRAG_TOOL) is False
            assert cu_visual.is_computer_use_tool("local_computer_unknown") is False

            assert cu_visual.resolve_or_start_segment(user, run_7, conv_id, dev_id, "local_computer_screen_info") is None
            assert cu_visual.resolve_or_start_segment(user, run_7, conv_id, dev_id, _OPTIONAL_DRAG_TOOL) is None
            assert cu_visual.resolve_or_start_segment(user, run_7, conv_id, dev_id, "local_computer_unknown") is None
            assert not r.exists(f"cu_visual_run:{user}:{run_7}")

            vid7 = cu_visual.resolve_or_start_segment(user, run_7, conv_id, dev_id, "local_computer_screenshot")
            assert vid7 is not None and cu_visual.is_valid_visual_id(vid7)
            for tool_name in ("local_computer_screen_info", *_COMMON_COMPUTER_USE_OPENER_TOOLS):
                assert cu_visual.resolve_or_start_segment(user, run_7, conv_id, dev_id, tool_name) == vid7
            assert cu_visual.resolve_or_start_segment(user, run_7, conv_id, dev_id, _OPTIONAL_DRAG_TOOL) is None
            assert cu_visual.resolve_or_start_segment(user, run_7, conv_id, dev_id, "local_computer_unknown") is None

        # Generation B: 8-tool registry (with local_computer_mouse_drag)
        run_8 = _unique("run_8tool")
        with monkeypatch.context() as mp:
            mp.setattr(cu_visual, "COMPUTER_USE_TOOL_NAMES", _COMMON_COMPUTER_USE_TOOLS | {_OPTIONAL_DRAG_TOOL})
            assert cu_visual.is_computer_use_tool(_OPTIONAL_DRAG_TOOL) is True
            assert cu_visual.is_computer_use_visual_opener(_OPTIONAL_DRAG_TOOL) is True
            assert cu_visual.is_computer_use_tool("local_computer_unknown") is False

            assert cu_visual.resolve_or_start_segment(user, run_8, conv_id, dev_id, "local_computer_screen_info") is None
            assert cu_visual.resolve_or_start_segment(user, run_8, conv_id, dev_id, "local_computer_unknown") is None
            assert not r.exists(f"cu_visual_run:{user}:{run_8}")

            vid8 = cu_visual.resolve_or_start_segment(user, run_8, conv_id, dev_id, _OPTIONAL_DRAG_TOOL)
            assert vid8 is not None and cu_visual.is_valid_visual_id(vid8)
            for tool_name in ("local_computer_screen_info", *_COMMON_COMPUTER_USE_OPENER_TOOLS, _OPTIONAL_DRAG_TOOL):
                assert cu_visual.resolve_or_start_segment(user, run_8, conv_id, dev_id, tool_name) == vid8
            assert cu_visual.resolve_or_start_segment(user, run_8, conv_id, dev_id, "local_computer_unknown") is None
    finally:
        _flush_test_keys(user)


def test_multidevice_cross_conv_cross_account_and_browser_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    user1 = _unique("u1_cu")
    user2 = _unique("u2_cu")
    run_id = _unique("run")
    conv_a = "conv:alpha:中文"
    conv_b = "conv:beta:2"
    delivered: List[Tuple[str, str, Dict[str, Any]]] = []

    async def sender(u: str, d: str, payload: Dict[str, Any]) -> bool:
        delivered.append((u, d, payload))
        return True

    monkeypatch.setattr(cu_visual, "_sender", sender)
    r = redis_clients.redis_client_user
    assert r is not None
    try:
        # Two devices in conv_a + another device in conv_b + browser visual target in same run
        vid_a1 = cu_visual.resolve_or_start_segment(user1, run_id, conv_a, "mac-a", "local_computer_screenshot")
        vid_a2 = cu_visual.resolve_or_start_segment(user1, run_id, conv_a, "mac-b:2", "local_computer_mouse_click")
        vid_b1 = cu_visual.resolve_or_start_segment(user1, run_id, conv_b, "mac-a", "local_computer_screenshot")
        vid_u2 = cu_visual.resolve_or_start_segment(user2, run_id, conv_a, "mac-a", "local_computer_screenshot")
        browser_visual_lifecycle.note_target(user1, run_id, conv_a, "mac-a")

        assert vid_a1 and vid_a2 and vid_b1 and vid_u2
        assert len({vid_a1, vid_a2, vid_b1, vid_u2}) == 4

        # Clear only user1 + conv_a -> mac-a and mac-b:2 cleared; conv_b, user2, and browser key untouched.
        assert asyncio.run(cu_visual.clear_run(user1, run_id, "other_tool", conversation_id=conv_a)) == 2
        cleared_targets = {(u, d, p["conversation_id"], p["computer_use_visual_id"]) for u, d, p in delivered}
        assert cleared_targets == {
            (user1, "mac-a", conv_a, vid_a1),
            (user1, "mac-b:2", conv_a, vid_a2),
        }
        # conv_b, user2, and browser visual state MUST remain untouched.
        assert cu_visual.resolve_or_start_segment(user1, run_id, conv_b, "mac-a", "local_computer_screen_info") == vid_b1
        assert cu_visual.resolve_or_start_segment(user2, run_id, conv_a, "mac-a", "local_computer_screen_info") == vid_u2
        assert r.smembers(f"browser_visual_run:{user1}:{run_id}")

        # Cross-account / cross-device ACK MUST NOT remove user1/mac-a's pending clear.
        clear_a1 = next(p["clear_id"] for _, d, p in delivered if d == "mac-a")
        assert cu_visual.acknowledge(user2, "mac-a", clear_a1) is False
        assert cu_visual.acknowledge(user1, "mac-b:2", clear_a1) is False
        assert cu_visual.acknowledge(user1, "mac-a", clear_a1) is True
        # Duplicate ACK returns False.
        assert cu_visual.acknowledge(user1, "mac-a", clear_a1) is False
    finally:
        _flush_test_keys(user1)
        _flush_test_keys(user2)


def test_concurrent_new_segment_not_wiped_by_inflight_clear_or_late_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    user = _unique("u_race")
    run_id = _unique("run")
    conv_id = "conv-race"
    dev_id = "mac-race"
    delivered: List[Dict[str, Any]] = []
    vid2_holder: List[Optional[str]] = []

    async def racing_sender(u: str, d: str, payload: Dict[str, Any]) -> bool:
        delivered.append(payload)
        # While clear_run for segment 1 is awaiting transport, a new segment opens for the same run/conv/device!
        if len(delivered) == 1:
            vid2 = cu_visual.resolve_or_start_segment(u, run_id, conv_id, d, "local_computer_mouse_click")
            vid2_holder.append(vid2)
        return True

    monkeypatch.setattr(cu_visual, "_sender", racing_sender)
    try:
        vid1 = cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_screenshot")
        assert vid1 is not None

        assert asyncio.run(cu_visual.clear_run(user, run_id, "other_tool", conversation_id=conv_id)) == 1
        assert len(vid2_holder) == 1
        vid2 = vid2_holder[0]
        assert vid2 is not None and vid2 != vid1

        # Segment 2 MUST still be active in Redis (never wiped by clear_run finishing after await)!
        assert cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_screen_info") == vid2

        # Late ACK for segment 1's clear MUST NOT disturb segment 2 or segment 2's later pending clear.
        clear_id_1 = delivered[0]["clear_id"]
        assert asyncio.run(cu_visual.clear_run(user, run_id, "run_done", conversation_id=conv_id)) == 1
        clear_id_2 = delivered[1]["clear_id"]
        assert delivered[1]["computer_use_visual_id"] == vid2
        assert clear_id_2 != clear_id_1

        assert cu_visual.acknowledge(user, dev_id, clear_id_1) is True
        r = redis_clients.redis_client_user
        assert r is not None
        pending = r.hgetall(f"cu_visual_clear_pending:{user}:{dev_id}")
        assert clear_id_1 not in {k.decode() if isinstance(k, bytes) else k for k in pending}
        assert clear_id_2 in {k.decode() if isinstance(k, bytes) else k for k in pending}
    finally:
        _flush_test_keys(user)


def test_disconnect_replay_bounded_cap_and_stale_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    user = _unique("u_replay")
    dev_id = "mac-offline"
    online = False
    delivered: List[Dict[str, Any]] = []

    async def sender(u: str, d: str, payload: Dict[str, Any]) -> bool:
        if not online:
            return False
        delivered.append(payload)
        return True

    monkeypatch.setattr(cu_visual, "_sender", sender)
    monkeypatch.setattr(cu_visual, "_MAX_PENDING_PER_DEVICE", 4)
    r = redis_clients.redis_client_user
    assert r is not None
    try:
        # Enqueue 6 clears while offline -> capped at 4 newest entries (oldest evicted).
        vids: List[str] = []
        for idx in range(6):
            rid = f"run-{idx}"
            vid = cu_visual.resolve_or_start_segment(user, rid, "conv-1", dev_id, "local_computer_screenshot")
            assert vid is not None
            vids.append(vid)
            assert asyncio.run(cu_visual.clear_run(user, rid, "run_done", conversation_id="conv-1")) == 1
            time.sleep(0.002)

        pending_key = f"cu_visual_clear_pending:{user}:{dev_id}"
        assert r.hlen(pending_key) == 4
        assert 0 < r.ttl(pending_key) <= cu_visual._TTL

        # Inject a corrupted record and an expired record -> flush_device drops both and replays only valid ones.
        r.hset(pending_key, "bad_json", "{not-json")
        r.hset(
            pending_key,
            "expired_id",
            json.dumps(
                {
                    "clear_id": "expired_id",
                    "conversation_id": "conv-1",
                    "run_id": "run-old",
                    "computer_use_visual_id": "a" * 32,
                    "reason": "run_done",
                    "created_at": int((time.time() - cu_visual._TTL - 10) * 1000),
                }
            ),
        )

        # Device reconnects -> flush_device replays the 4 valid newest clears in order without created_at.
        online = True
        sent = asyncio.run(cu_visual.flush_device(user, dev_id))
        assert sent == 4
        assert [p["computer_use_visual_id"] for p in delivered] == vids[-4:]
        assert all("created_at" not in p for p in delivered)
        assert not r.hexists(pending_key, "bad_json")
        assert not r.hexists(pending_key, "expired_id")

        # Pending stays until strictly acknowledged.
        assert r.hlen(pending_key) == 4
        for p in delivered:
            assert cu_visual.acknowledge(user, dev_id, p["clear_id"]) is True
        assert r.hlen(pending_key) == 0
    finally:
        _flush_test_keys(user)


def test_redis_and_sender_failures_degrade_without_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BrokenRedis:
        def exists(self, *_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("redis down")

        def hget(self, *_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("redis down")

        def eval(self, *_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("redis down")

        def hgetall(self, *_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("redis down")

        def hdel(self, *_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("redis down")

    with monkeypatch.context() as mp:
        mp.setattr(redis_clients, "redis_client_user", _BrokenRedis())
        assert cu_visual.resolve_or_start_segment("u", "r", "c", "d", "local_computer_screenshot") is None
        assert cu_visual.resolve_or_start_segment("u", "r", "c", "d", "local_computer_screen_info") is None
        assert asyncio.run(cu_visual.clear_run("u", "r", "run_done", conversation_id="c")) == 0
        assert asyncio.run(cu_visual.flush_device("u", "d")) == 0
        assert cu_visual.acknowledge("u", "d", "k") is False

    # With isolated Redis active and broken sender -> clear_run still pops segment and persists pending without raising.
    user = _unique("u_sendfail")
    run_id = _unique("run")

    async def broken_sender(_u: str, _d: str, _p: Dict[str, Any]) -> bool:
        raise RuntimeError("ws write boom")

    monkeypatch.setattr(cu_visual, "_sender", broken_sender)
    r = redis_clients.redis_client_user
    assert r is not None
    try:
        vid = cu_visual.resolve_or_start_segment(user, run_id, "conv-1", "mac-1", "local_computer_screenshot")
        assert vid is not None
        assert asyncio.run(cu_visual.clear_run(user, run_id, "run_failed", conversation_id="conv-1")) == 1
        assert not r.exists(f"cu_visual_run:{user}:{run_id}")
        assert r.hlen(f"cu_visual_clear_pending:{user}:mac-1") == 1
    finally:
        _flush_test_keys(user)


def test_server_dispatch_ack_reconnect_and_compat_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    import server  # noqa: PLC0415

    user = _unique("u_srv")
    other_user = _unique("u_other")
    dev_id = "mac-srv"
    conv_id = "conv-srv"
    run_id = _unique("run")
    dispatched: List[Dict[str, Any]] = []
    ws = _FakeWs()

    async def fake_dispatch(
        *,
        task_id: str,
        message: Dict[str, Any],
        send: Any,
        stream_sink: Any,
        timeout: float,
        resume: bool,
    ) -> Dict[str, Any]:
        dispatched.append(dict(message))
        return {"success": True}

    async def fake_noop(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(server._executor_link, "dispatch", fake_dispatch)
    monkeypatch.setattr(server, "_executor_register_inflight", fake_noop)
    monkeypatch.setattr(server, "_executor_unregister_inflight", fake_noop)
    monkeypatch.setattr(server, "redis_client_user", redis_clients.redis_client_user)
    monkeypatch.setitem(server._executor_ws_connections, (user, dev_id), ws)

    r = redis_clients.redis_client_user
    assert r is not None
    try:
        # 1. Standalone screen_info: no computer_use_visual_id, no segment opened.
        res = asyncio.run(
            server._send_run_tool_and_wait_stream(
                user_id=user,
                device_id=dev_id,
                task_id="t0",
                tool_name="local_computer_screen_info",
                arguments={"device_id": dev_id, "computer_use_visual_id": "f" * 32},
                stream_sink=None,
                timeout_seconds=5.0,
                conversation_id=conv_id,
                run_id=run_id,
            )
        )
        assert res["success"] is True
        assert "computer_use_visual_id" not in dispatched[-1]
        assert dispatched[-1]["run_id"] == run_id

        # 2. Eligible opener: attaches trusted 32-hex visual_id (ignoring spoofed arguments).
        spoofed = "0" * 32
        asyncio.run(
            server._send_run_tool_and_wait_stream(
                user_id=user,
                device_id=dev_id,
                task_id="t1",
                tool_name="local_computer_screenshot",
                arguments={"device_id": dev_id, "computer_use_visual_id": spoofed},
                stream_sink=None,
                timeout_seconds=5.0,
                conversation_id=conv_id,
                run_id=run_id,
            )
        )
        vid1 = dispatched[-1].get("computer_use_visual_id")
        assert cu_visual.is_valid_visual_id(vid1)
        assert vid1 != spoofed

        # 3. Subsequent screen_info & click reuse vid1.
        for tid, tname in (("t2", "local_computer_screen_info"), ("t3", "local_computer_mouse_click")):
            asyncio.run(
                server._send_run_tool_and_wait_stream(
                    user_id=user,
                    device_id=dev_id,
                    task_id=tid,
                    tool_name=tname,
                    arguments={"device_id": dev_id},
                    stream_sink=None,
                    timeout_seconds=5.0,
                    conversation_id=conv_id,
                    run_id=run_id,
                )
            )
            assert dispatched[-1].get("computer_use_visual_id") == vid1

        # 4. Non-eligible dispatches: resume=True, ephemeral=True, missing run_id, non-CU tool, unknown local_computer_*
        for kw in (
            {"tool_name": "local_computer_mouse_click", "resume": True, "run_id": run_id, "conversation_id": conv_id},
            {"tool_name": "local_computer_mouse_click", "ephemeral": True, "run_id": run_id, "conversation_id": conv_id},
            {"tool_name": "local_computer_mouse_click", "run_id": None, "conversation_id": conv_id},
            {"tool_name": "local_computer_mouse_click", "run_id": run_id, "conversation_id": None},
            {"tool_name": "local_computer_unknown", "run_id": run_id, "conversation_id": conv_id},
            {"tool_name": "local_run_command", "run_id": run_id, "conversation_id": conv_id},
        ):
            asyncio.run(
                server._send_run_tool_and_wait_stream(
                    user_id=user,
                    device_id=dev_id,
                    task_id="t_skip",
                    arguments={"device_id": dev_id},
                    stream_sink=None,
                    timeout_seconds=5.0,
                    **kw,
                )
            )
            assert "computer_use_visual_id" not in dispatched[-1]

        # 5. Shared executor MUST be blocked and NEVER touch visual segments.
        shared_ref = SimpleNamespace(shared=True, owner=other_user, device_id=dev_id, public_id=compose_shared_id(other_user, dev_id))
        with monkeypatch.context() as mp:
            mp.setattr(server, "_xref", lambda _u, _d: shared_ref)
            shared_res = asyncio.run(
                server._send_run_tool_and_wait_stream(
                    user_id=user,
                    device_id=shared_ref.public_id,
                    task_id="t_shared",
                    tool_name="local_computer_screenshot",
                    arguments={"device_id": shared_ref.public_id},
                    stream_sink=None,
                    timeout_seconds=5.0,
                    conversation_id=conv_id,
                    run_id=_unique("run_shared"),
                )
            )
        assert shared_res["success"] is False
        assert shared_res["error_code"] == "shared_executor_computer_use_disabled"

        # 6. Clear via server's bound sender -> delivered over WS, strict ACK gate via _receive_executor_protocol_message.
        assert asyncio.run(cu_visual.clear_run(user, run_id, "run_done", conversation_id=conv_id)) == 1
        assert len(ws.sent) == 1
        clear_msg = ws.sent[0]
        assert clear_msg["type"] == "computer_use_visual_clear"
        assert clear_msg["computer_use_visual_id"] == vid1
        clear_id = clear_msg["clear_id"]

        pending_key = f"cu_visual_clear_pending:{user}:{dev_id}"
        assert r.hexists(pending_key, clear_id)

        # Non-strict / wrong-account / wrong-device ACKs MUST NOT remove pending!
        for bad_ack, ack_u, ack_d in (
            ({"type": "computer_use_visual_clear_ack", "clear_id": clear_id, "ok": False}, user, dev_id),
            ({"type": "computer_use_visual_clear_ack", "clear_id": clear_id, "ok": 1}, user, dev_id),
            ({"type": "computer_use_visual_clear_ack", "clear_id": clear_id, "ok": "true"}, user, dev_id),
            ({"type": "computer_use_visual_clear_ack", "clear_id": clear_id}, user, dev_id),
            ({"type": "computer_use_visual_clear_ack", "clear_id": clear_id, "ok": True}, other_user, dev_id),
            ({"type": "computer_use_visual_clear_ack", "clear_id": clear_id, "ok": True}, user, "other-dev"),
        ):
            assert server._receive_executor_protocol_message(bad_ack, ack_u, ack_d) is None
            assert r.hexists(pending_key, clear_id)

        # Reconnect replay via server's bound sender re-delivers unacked clear.
        ws_reconnected = _FakeWs()
        monkeypatch.setitem(server._executor_ws_connections, (user, dev_id), ws_reconnected)
        assert asyncio.run(cu_visual.flush_device(user, dev_id)) == 1
        assert ws_reconnected.sent == [clear_msg]

        # Strict ok:True from authenticated owning (user, dev_id) removes pending!
        assert (
            server._receive_executor_protocol_message(
                {"type": "computer_use_visual_clear_ack", "clear_id": clear_id, "ok": True},
                user,
                dev_id,
            )
            is None
        )
        assert not r.hexists(pending_key, clear_id)
    finally:
        _flush_test_keys(user)
        _flush_test_keys(other_user)


def test_ws_executor_replays_pending_clear_strictly_after_auth_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    import server  # noqa: PLC0415

    user = _unique("u_wsreplay")
    dev_id = "mac-wsreplay"
    conv_id = "conv-wsreplay"
    run_id = _unique("run")
    r = redis_clients.redis_client_user
    assert r is not None

    class _ReplayWebSocket:
        def __init__(self) -> None:
            self.sent: List[Dict[str, Any]] = []
            self.app = SimpleNamespace(state=SimpleNamespace(redis_user=r))
            self._recv_count = 0

        async def accept(self) -> None:
            return None

        async def receive_text(self) -> str:
            self._recv_count += 1
            if self._recv_count == 1:
                return json.dumps({"type": "auth", "access_token": "tok-ok", "device_id": dev_id})
            raise RuntimeError("client disconnected after replay")

        async def send_json(self, payload: Dict[str, Any]) -> None:
            self.sent.append(dict(payload))

        async def close(self, code: int = 1000) -> None:
            return None

    async def _fake_register(
        key: Tuple[str, str],
        ws: Any,
        _conn_id: str,
        _started: float,
        _msg: Dict[str, Any],
        _eff_ver: Any,
    ) -> None:
        server._executor_ws_connections[key] = ws
        await ws.send_json({"type": "auth_ok", "device_id": key[1]})

    async def _fake_unregister(key: Tuple[str, str], ws: Any, *_a: Any, **_kw: Any) -> bool:
        if server._executor_ws_connections.get(key) is ws:
            server._executor_ws_connections.pop(key, None)
        return True

    try:
        vid = cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_screenshot")
        assert vid is not None
        # Clear while offline -> queued in pending.
        assert asyncio.run(cu_visual.clear_run(user, run_id, "run_stopped", conversation_id=conv_id)) == 1
        assert r.hlen(f"cu_visual_clear_pending:{user}:{dev_id}") == 1

        monkeypatch.setattr(server, "get_user_id_from_token", lambda tok, _ru: user if tok == "tok-ok" else None)
        monkeypatch.setattr(server, "_register_executor_ws", _fake_register)
        monkeypatch.setattr(server, "_unregister_executor_ws", _fake_unregister)
        monkeypatch.setattr(
            "subsystems.releasing_system.executor_compat.is_core_version_supported",
            lambda _v: (True, "1.0.0", None),
        )

        ws = _ReplayWebSocket()
        asyncio.run(server.ws_executor(ws))  # type: ignore[arg-type]
        types = [m.get("type") for m in ws.sent]
        assert types == ["auth_ok", "computer_use_visual_clear"]
        assert ws.sent[1]["computer_use_visual_id"] == vid
        assert ws.sent[1]["run_id"] == run_id
        assert ws.sent[1]["conversation_id"] == conv_id
        assert ws.sent[1]["reason"] == "run_stopped"
    finally:
        server._executor_ws_connections.pop((user, dev_id), None)
        _flush_test_keys(user)


def test_cancel_conversation_clears_orphaned_run_visual_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    import server  # noqa: PLC0415

    user = _unique("u_cancel")
    conv_id = _unique("conv_cancel")
    run_id = _unique("run_cancel")
    dev_id = "mac-cancel"
    ws = _FakeWs()
    r = redis_clients.redis_client_user
    assert r is not None
    monkeypatch.setattr(server, "redis_client_user", r)
    conv_key = f"conversation:{user}:{conv_id}"
    try:
        r.set(conv_key, json.dumps({"id": conv_id, "messages": []}))
        vid = cu_visual.resolve_or_start_segment(user, run_id, conv_id, dev_id, "local_computer_screenshot")
        assert vid is not None
        monkeypatch.setitem(server._executor_ws_connections, (user, dev_id), ws)

        async def _fake_cancel_inflight(_u: str, _c: str) -> int:
            return 0

        async def _fake_rt_end(_u: str, _c: str, reason: str = "") -> Any:
            return SimpleNamespace(still_stopping=False, stopped=False)

        async def _fake_abort(_u: str, _c: str, set_cancel_signal: bool = True) -> Dict[str, Any]:
            return {"stopped": True, "run_id": run_id, "had_in_process_run": False}

        monkeypatch.setattr(server, "_executor_cancel_inflight_for_conversation", _fake_cancel_inflight)
        monkeypatch.setattr(server._realtime_call_manager, "end_active_call_for_conversation", _fake_rt_end)
        monkeypatch.setattr(server, "_chat_v2_abort_active_run", _fake_abort)

        resp = asyncio.run(server.cancel_conversation(conv_id, {}, user_id=user, x_flops_device_id=""))
        assert isinstance(resp, dict) and resp["ok"] is True
        assert len(ws.sent) == 1
        assert ws.sent[0]["type"] == "computer_use_visual_clear"
        assert ws.sent[0]["computer_use_visual_id"] == vid
        assert ws.sent[0]["reason"] == "run_cancelled"
    finally:
        r.delete(conv_key)
        _flush_test_keys(user)


def test_flops_runner_on_tool_executing_before_tool_and_finalize_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    user = _unique("u_runner")
    conv_id = "conv-runner"
    dev_id = "mac-runner"
    delivered: List[Dict[str, Any]] = []

    async def sender(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
        delivered.append(payload)
        return True

    monkeypatch.setattr(cu_visual, "_sender", sender)

    def _make_runner(run_id: str) -> FlopsRunner:
        runner = object.__new__(FlopsRunner)
        runner.user_id = user
        runner.conversation_id = conv_id
        runner.chat_run_id = run_id
        runner.tool_args_text = "{}"
        runner.dispatch_committed_count = 0
        runner.tool_calls_dict = []
        runner._attempt_active = False
        runner.request_start_time = time.time()
        runner._error_message = ""
        runner.request_id = "req-1"
        runner.suspend_marker = None
        runner._memory_snapshot = None
        runner._direct_subagent_terminal_step = False
        runner.final_conversation = None
        runner.final_messages = None
        runner.session = SimpleNamespace(meta={}, messages=[])
        runner.runtime = SimpleNamespace(registry=None)
        runner.client_ip = None
        runner.tool_domains_current = ["/tools"]
        runner.resuming = {}
        runner._attribution_input = ""
        runner._attribution_origin = ""
        runner.tts_synth = None

        async def _noop_async(*_a: Any, **_kw: Any) -> None:
            return None

        runner.emit = _noop_async  # type: ignore[method-assign]
        runner._stop_prefill_progress = _noop_async  # type: ignore[method-assign]
        runner._stop_compaction_activity = _noop_async  # type: ignore[method-assign]
        runner._publish_context_usage = _noop_async  # type: ignore[method-assign]
        runner._reset_step_contexts = lambda: None  # type: ignore[method-assign]
        runner._cleanup_failed_interaction_resume = _noop_async  # type: ignore[method-assign]
        runner._stage_tool_slot = lambda _i: None  # type: ignore[method-assign]
        return runner

    def _call(name: str) -> Any:
        return SimpleNamespace(id="tc-1", function=SimpleNamespace(name=name, arguments="{}"))

    try:
        # 1. ctx.run_id from FlopsRunner.tool_context matches chat_run_id used by finalize & on_tool_executing.
        run1 = _unique("run_exec")
        runner = _make_runner(run1)
        ctx = runner.tool_context(_call("local_computer_screenshot"))
        assert ctx.run_id == runner.chat_run_id == run1

        # 2. Active CU segment stays open across CU tools including screen_info, and closes on non-CU / multi_tool_use.parallel.
        vid1 = cu_visual.resolve_or_start_segment(user, run1, conv_id, dev_id, "local_computer_screenshot")
        assert vid1 is not None
        asyncio.run(runner.on_tool_executing(_call("local_computer_screen_info"), 0))
        asyncio.run(runner.on_tool_executing(_call("local_computer_mouse_click"), 1))
        assert delivered == []

        asyncio.run(runner.on_tool_executing(_call("multi_tool_use.parallel"), 2))
        assert len(delivered) == 1
        assert delivered[-1]["computer_use_visual_id"] == vid1
        assert delivered[-1]["reason"] == "other_tool"

        # 3. Denied non-CU tool in before_tool closes active segment; denied CU tool preserves it.
        vid2 = cu_visual.resolve_or_start_segment(user, run1, conv_id, dev_id, "local_computer_mouse_move")
        assert vid2 is not None

        async def _deny_gate(_call_obj: Any) -> ToolGate:
            return ToolGate.deny({"success": False, "error": "malformed"})

        runner._gate_tool = _deny_gate  # type: ignore[method-assign]
        runner.tool_calls_dict = [{"function": {"name": "local_computer_mouse_click", "arguments": "{"}}]
        asyncio.run(runner.before_tool(_call("local_computer_mouse_click")))
        assert len(delivered) == 1  # preserved

        runner.tool_calls_dict = [{"function": {"name": "local_run_command", "arguments": "{"}}]
        asyncio.run(runner.before_tool(_call("local_run_command")))
        assert len(delivered) == 2
        assert delivered[-1]["computer_use_visual_id"] == vid2
        assert delivered[-1]["reason"] == "other_tool"

        # 4. finalize() clears active segments across DONE, FAILED, STOPPED, SUSPENDED.
        def _drop_coro(coro: Any, *_a: Any, **_kw: Any) -> None:
            if hasattr(coro, "close"):
                coro.close()

        monkeypatch.setattr("agent.conversation_system.flops_runner.spawn_push", _drop_coro)
        monkeypatch.setattr("agent.conversation_system.flops_runner.run_memory_snapshot.park", lambda *_a, **_kw: None)
        for status in (RunStatus.DONE, RunStatus.FAILED, RunStatus.STOPPED, RunStatus.SUSPENDED):
            rid = _unique(f"run_{status.name.lower()}")
            r_inst = _make_runner(rid)
            vid = cu_visual.resolve_or_start_segment(user, rid, conv_id, dev_id, "local_computer_screenshot")
            assert vid is not None
            before = len(delivered)
            asyncio.run(r_inst.finalize(status))
            assert len(delivered) == before + 1
            assert delivered[-1]["run_id"] == rid
            assert delivered[-1]["computer_use_visual_id"] == vid
            assert delivered[-1]["reason"] == f"run_{status.name.lower()}"
    finally:
        _flush_test_keys(user)


def test_clear_run_backpressure_bounded_budget_and_healthy_device_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _unique("u_bp_clear")
    run_id = _unique("run_bp")
    conv_id = "conv-bp"
    monkeypatch.setattr(cu_visual, "_SEND_BUDGET_SECONDS", 0.08, raising=False)
    r = redis_clients.redis_client_user
    assert r is not None

    try:
        vid_hang_1 = cu_visual.resolve_or_start_segment(user, run_id, conv_id, "dev-hang-1", "local_computer_screenshot")
        vid_hang_2 = cu_visual.resolve_or_start_segment(user, run_id, conv_id, "dev-hang-2", "local_computer_screenshot")
        vid_ok_1 = cu_visual.resolve_or_start_segment(user, run_id, conv_id, "dev-ok-1", "local_computer_mouse_click")
        vid_ok_2 = cu_visual.resolve_or_start_segment(user, run_id, conv_id, "dev-ok-2", "local_computer_mouse_move")
        assert vid_hang_1 and vid_hang_2 and vid_ok_1 and vid_ok_2

        delivered: List[Tuple[str, Dict[str, Any]]] = []
        cancelled_devices: List[str] = []
        pending_seen_at_first_await: Dict[str, int] = {}

        async def backpressured_sender(_u: str, d: str, payload: Dict[str, Any]) -> bool:
            if not pending_seen_at_first_await:
                for dev in ("dev-hang-1", "dev-hang-2", "dev-ok-1", "dev-ok-2"):
                    pending_seen_at_first_await[dev] = int(r.hlen(f"cu_visual_clear_pending:{user}:{dev}"))
            if d.startswith("dev-hang-"):
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancelled_devices.append(d)
                    raise
            if d == "dev-ok-2":
                await asyncio.sleep(0.01)
            delivered.append((d, payload))
            return True

        monkeypatch.setattr(cu_visual, "_sender", backpressured_sender)

        async def _run() -> Tuple[int, float, int]:
            baseline_tasks = len(asyncio.all_tasks())
            t0 = time.monotonic()
            cleared = await asyncio.wait_for(
                cu_visual.clear_run(user, run_id, "other_tool", conversation_id=conv_id),
                timeout=0.5,
            )
            elapsed = time.monotonic() - t0
            leaked = len(asyncio.all_tasks()) - baseline_tasks
            return cleared, elapsed, leaked

        cleared, elapsed, leaked = asyncio.run(_run())
        assert cleared == 4
        # Single shared budget (~0.08s), NOT 2x linear per hanging device
        assert elapsed < 0.35
        assert leaked == 0
        # All 4 pending clears were persisted in Redis BEFORE any await ran
        assert pending_seen_at_first_await == {
            "dev-hang-1": 1,
            "dev-hang-2": 1,
            "dev-ok-1": 1,
            "dev-ok-2": 1,
        }
        # Healthy devices were NOT starved by hanging devices
        delivered_devs = {d for d, _ in delivered}
        assert delivered_devs == {"dev-ok-1", "dev-ok-2"}
        # Hanging sender tasks were cleanly cancelled (no orphan background tasks)
        assert set(cancelled_devices) == {"dev-hang-1", "dev-hang-2"}
        # Unacknowledged clears remain pending in Redis for all devices
        for dev in ("dev-hang-1", "dev-hang-2", "dev-ok-1", "dev-ok-2"):
            assert r.hlen(f"cu_visual_clear_pending:{user}:{dev}") == 1

        # Recovery: once dev-hang-1 reconnects with a healthy sender, flush_device replays and ACK clears pending
        replayed: List[Dict[str, Any]] = []

        async def healthy_sender(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
            replayed.append(payload)
            return True

        monkeypatch.setattr(cu_visual, "_sender", healthy_sender)
        assert asyncio.run(cu_visual.flush_device(user, "dev-hang-1")) == 1
        assert len(replayed) == 1
        assert replayed[0]["computer_use_visual_id"] == vid_hang_1
        assert cu_visual.acknowledge(user, "dev-hang-1", replayed[0]["clear_id"]) is True
        assert r.hlen(f"cu_visual_clear_pending:{user}:dev-hang-1") == 0
    finally:
        _flush_test_keys(user)


def test_flush_device_backpressure_order_fail_fast_and_recovery_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _unique("u_bp_flush")
    dev_id = "dev-flush-bp"
    monkeypatch.setattr(cu_visual, "_SEND_BUDGET_SECONDS", 0.08, raising=False)
    r = redis_clients.redis_client_user
    assert r is not None

    async def offline_sender(_u: str, _d: str, _p: Dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(cu_visual, "_sender", offline_sender)
    try:
        vids: List[str] = []
        for idx in range(4):
            rid = f"run-flush-{idx}"
            vid = cu_visual.resolve_or_start_segment(user, rid, "conv-1", dev_id, "local_computer_screenshot")
            assert vid is not None
            vids.append(vid)
            assert asyncio.run(cu_visual.clear_run(user, rid, "run_done", conversation_id="conv-1")) == 1
            time.sleep(0.002)

        pending_key = f"cu_visual_clear_pending:{user}:{dev_id}"
        assert r.hlen(pending_key) == 4

        attempted: List[str] = []
        hung_cancelled = False

        async def stall_on_second_sender(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
            nonlocal hung_cancelled
            vid = str(payload["computer_use_visual_id"])
            attempted.append(vid)
            if len(attempted) == 1:
                await asyncio.sleep(0.01)
                return True
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                hung_cancelled = True
                raise
            return True

        monkeypatch.setattr(cu_visual, "_sender", stall_on_second_sender)

        async def _run_flush() -> Tuple[int, float, int]:
            baseline_tasks = len(asyncio.all_tasks())
            t0 = time.monotonic()
            sent = await asyncio.wait_for(cu_visual.flush_device(user, dev_id), timeout=0.5)
            elapsed = time.monotonic() - t0
            leaked = len(asyncio.all_tasks()) - baseline_tasks
            return sent, elapsed, leaked

        sent, elapsed, leaked = asyncio.run(_run_flush())
        assert sent == 1
        assert elapsed < 0.35
        assert leaked == 0
        assert hung_cancelled is True
        # Strict chronological order and fail-fast on timeout (items 3 & 4 NOT attempted)
        assert attempted == vids[:2]
        # None were ACKed yet, so all 4 stay pending
        assert r.hlen(pending_key) == 4

        # Single total budget must NOT scale linearly across multiple slow items either
        slow_attempted: List[str] = []

        async def slow_sender(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
            slow_attempted.append(str(payload["computer_use_visual_id"]))
            await asyncio.sleep(0.05)
            return True

        monkeypatch.setattr(cu_visual, "_sender", slow_sender)
        sent_slow, elapsed_slow, leaked_slow = asyncio.run(_run_flush())
        assert 1 <= sent_slow < 4
        assert elapsed_slow < 0.25
        assert leaked_slow == 0
        assert slow_attempted == vids[: len(slow_attempted)]

        # Recovery: healthy sender replays all 4 in order; ACK clears them cleanly
        recovered: List[Dict[str, Any]] = []

        async def healthy_sender(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
            recovered.append(payload)
            return True

        monkeypatch.setattr(cu_visual, "_sender", healthy_sender)
        assert asyncio.run(cu_visual.flush_device(user, dev_id)) == 4
        assert [p["computer_use_visual_id"] for p in recovered] == vids
        for p in recovered:
            assert cu_visual.acknowledge(user, dev_id, p["clear_id"]) is True
        assert r.hlen(pending_key) == 0
    finally:
        _flush_test_keys(user)


def test_clear_run_and_flush_device_propagate_outer_cancellation_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _unique("u_outer_cancel")
    run_id = _unique("run_cancel")
    monkeypatch.setattr(cu_visual, "_SEND_BUDGET_SECONDS", 5.0, raising=False)
    r = redis_clients.redis_client_user
    assert r is not None

    try:
        assert cu_visual.resolve_or_start_segment(user, run_id, "conv-1", "dev-c1", "local_computer_screenshot")
        assert cu_visual.resolve_or_start_segment(user, run_id, "conv-1", "dev-c2", "local_computer_screenshot")

        async def _test_clear_cancel() -> None:
            entered = asyncio.Event()
            entered_devs: List[str] = []
            cancelled_devs: List[str] = []

            async def hanging_sender(_u: str, d: str, _p: Dict[str, Any]) -> bool:
                entered_devs.append(d)
                if len(entered_devs) == 2:
                    entered.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancelled_devs.append(d)
                    raise
                return True

            monkeypatch.setattr(cu_visual, "_sender", hanging_sender)
            baseline_tasks = len(asyncio.all_tasks())
            task = asyncio.create_task(cu_visual.clear_run(user, run_id, "run_stopped", conversation_id="conv-1"))
            await asyncio.wait_for(entered.wait(), timeout=0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=0.5)
            assert set(cancelled_devs) == {"dev-c1", "dev-c2"}
            assert len(asyncio.all_tasks()) == baseline_tasks
            assert r.hlen(f"cu_visual_clear_pending:{user}:dev-c1") == 1
            assert r.hlen(f"cu_visual_clear_pending:{user}:dev-c2") == 1

        asyncio.run(_test_clear_cancel())

        async def _test_flush_cancel() -> None:
            entered = asyncio.Event()
            child_cancelled = False

            async def hanging_flush_sender(_u: str, _d: str, _p: Dict[str, Any]) -> bool:
                entered.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    nonlocal child_cancelled
                    child_cancelled = True
                    raise
                return True

            monkeypatch.setattr(cu_visual, "_sender", hanging_flush_sender)
            baseline_tasks = len(asyncio.all_tasks())
            task = asyncio.create_task(cu_visual.flush_device(user, "dev-c1"))
            await asyncio.wait_for(entered.wait(), timeout=0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=0.5)
            assert child_cancelled is True
            assert len(asyncio.all_tasks()) == baseline_tasks
            assert r.hlen(f"cu_visual_clear_pending:{user}:dev-c1") == 1

        asyncio.run(_test_flush_cancel())
    finally:
        _flush_test_keys(user)


def test_healthy_clear_run_and_flush_device_have_no_artificial_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = _unique("u_fast_healthy")
    run_id = _unique("run_fast")
    delivered: List[Tuple[str, Dict[str, Any]]] = []

    async def fast_sender(_u: str, d: str, payload: Dict[str, Any]) -> bool:
        delivered.append((d, payload))
        return True

    monkeypatch.setattr(cu_visual, "_sender", fast_sender)
    try:
        for idx in range(8):
            assert cu_visual.resolve_or_start_segment(
                user, run_id, "conv-fast", f"dev-fast-{idx}", "local_computer_screenshot"
            )
        t0 = time.monotonic()
        cleared = asyncio.run(cu_visual.clear_run(user, run_id, "run_done", conversation_id="conv-fast"))
        clear_elapsed = time.monotonic() - t0
        assert cleared == 8
        assert len(delivered) == 8
        assert clear_elapsed < 0.25

        # Replay on one device also completes immediately without delay
        replayed: List[Dict[str, Any]] = []

        async def fast_replay(_u: str, _d: str, payload: Dict[str, Any]) -> bool:
            replayed.append(payload)
            return True

        monkeypatch.setattr(cu_visual, "_sender", fast_replay)
        t1 = time.monotonic()
        sent = asyncio.run(cu_visual.flush_device(user, "dev-fast-0"))
        flush_elapsed = time.monotonic() - t1
        assert sent == 1
        assert len(replayed) == 1
        assert flush_elapsed < 0.25
    finally:
        _flush_test_keys(user)
