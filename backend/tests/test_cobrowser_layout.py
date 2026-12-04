"""CoBrowser 工具调用 → 浏览器模态自动开启（整桶 cowriter_layout SSE 投影）单元测试。

覆盖：
- 全部 18 个浏览器工具（来自 BROWSER_TOOL_NAMES 排除内部 local_browser_relay）在模态未开时均会打开；
- 发整桶格式（不带 layout_mode），完整保留已打开的 cowriter / coplanner / cocoder 子桶；
- 模态已开启时幂等返回 None（不刷多余帧，也不抢其它活跃模态的焦点）；
- 关掉最后标签清空 Redis 根 key 中的 cobrowser 桶后，再次调用浏览器工具会重新打开；
- 工具被拒绝（缺 device_id / 离线 / 共享执行端禁浏览器）或失败、非浏览器工具、内部 relay 不触发；
- 跨会话严格隔离；
- FlowDoc（doc_read）联动不回归。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

import pytest

from agent.conversation_system.store import conversation_meta_key
from agent.llm_system.cobrowser_layout import (
    COBROWSER_LAYOUT_TOOLS,
    apply_cobrowser_layout_after_browser_tool,
)
from agent.llm_system.cowriter_layout import apply_cowriter_layout_after_flowdoc_tool
from agent.tools.executor_target import browser_device_required_refusal
from agent.tools.tool_defs import BROWSER_TOOL_NAMES


class _FakeRedis:
    """最小内存 Redis（仅实现 conversation_meta_key 读写所需的 get/set）。"""

    def __init__(self) -> None:
        self.store: Dict[str, str] = {}

    def get(self, key: str) -> Optional[bytes]:
        val = self.store.get(key)
        return val.encode("utf-8") if val is not None else None

    def set(self, key: str, value: Any) -> bool:
        self.store[key] = value.decode("utf-8") if isinstance(value, bytes) else str(value)
        return True

    def read_meta(self, user_id: str, conv_id: str) -> Dict[str, Any]:
        raw = self.store.get(conversation_meta_key(user_id, conv_id))
        return json.loads(raw) if raw else {}

    def seed_meta(self, user_id: str, conv_id: str, meta: Dict[str, Any]) -> None:
        self.store[conversation_meta_key(user_id, conv_id)] = json.dumps(meta, ensure_ascii=False)


def test_cobrowser_layout_tools_matches_all_public_browser_tools() -> None:
    expected = frozenset(name for name in BROWSER_TOOL_NAMES if name != "local_browser_relay")
    assert COBROWSER_LAYOUT_TOOLS == expected
    assert "local_browser_relay" not in COBROWSER_LAYOUT_TOOLS
    assert len(COBROWSER_LAYOUT_TOOLS) >= 18
    for core_tool in (
        "local_browser_navigate",
        "local_browser_read",
        "local_browser_click",
        "local_browser_screenshot",
        "local_browser_tabs",
        "local_browser_shared_tabs",
        "local_browser_windows",
        "local_browser_wait_change",
    ):
        assert core_tool in COBROWSER_LAYOUT_TOOLS


@pytest.mark.parametrize("tool_name", sorted(COBROWSER_LAYOUT_TOOLS))
def test_every_browser_tool_opens_cobrowser_when_closed(tool_name: str) -> None:
    fake_redis = _FakeRedis()
    fake_redis.seed_meta(
        "test-user-1",
        "conv-open-all",
        {"cowriter_layout": {"active_mode": "default"}, "cowriter_layout_seq": 3},
    )
    conv: Dict[str, Any] = {}

    event = apply_cobrowser_layout_after_browser_tool(
        conv,
        "conv-open-all",
        tool_name,
        {"device_id": "dev-a"},
        {"ok": True, "device_id": "dev-a"},
        user_id="test-user-1",
        redis_client=fake_redis,
    )

    assert event is not None
    assert event["type"] == "cowriter_layout"
    assert event["conversation_id"] == "conv-open-all"
    assert event["seq"] == 4
    layout = event["layout"]
    assert "layout_mode" not in layout
    assert layout["active_mode"] == "cobrowser"
    assert layout["cobrowser"] == {"open": True}

    persisted = fake_redis.read_meta("test-user-1", "conv-open-all")
    assert persisted["cowriter_layout_seq"] == 4
    assert persisted["cowriter_layout"] == {"active_mode": "cobrowser", "cobrowser": {"open": True}}


def test_preserves_existing_other_mode_buckets_when_opening_cobrowser() -> None:
    fake_redis = _FakeRedis()
    existing_layout = {
        "active_mode": "cowriter",
        "cowriter": {"doc_ids": ["doc-1"], "active_doc_id": "doc-1"},
        "cocoder": {"project_ids": ["dev-a:/repo"], "active_project_id": "dev-a:/repo"},
    }
    fake_redis.seed_meta(
        "test-user-1",
        "conv-preserve",
        {"cowriter_layout": existing_layout, "cowriter_layout_seq": 7},
    )
    conv: Dict[str, Any] = {}

    event = apply_cobrowser_layout_after_browser_tool(
        conv,
        "conv-preserve",
        "local_browser_navigate",
        {"device_id": "dev-a", "url": "https://example.invalid"},
        {"success": True, "url": "https://example.invalid"},
        user_id="test-user-1",
        redis_client=fake_redis,
    )

    assert event is not None
    assert event["seq"] == 8
    assert event["layout"]["active_mode"] == "cobrowser"
    assert event["layout"]["cobrowser"] == {"open": True}
    assert event["layout"]["cowriter"] == existing_layout["cowriter"]
    assert event["layout"]["cocoder"] == existing_layout["cocoder"]


@pytest.mark.parametrize("active_mode", ["cobrowser", "cowriter"])
def test_noop_when_cobrowser_bucket_is_already_open(active_mode: str) -> None:
    fake_redis = _FakeRedis()
    initial = {
        "active_mode": active_mode,
        "cowriter": {"doc_ids": ["doc-1"], "active_doc_id": "doc-1"},
        "cobrowser": {"open": True},
    }
    fake_redis.seed_meta(
        "test-user-1",
        "conv-already-open",
        {"cowriter_layout": initial, "cowriter_layout_seq": 10},
    )
    conv: Dict[str, Any] = {}

    event = apply_cobrowser_layout_after_browser_tool(
        conv,
        "conv-already-open",
        "local_browser_read",
        {"device_id": "dev-a"},
        {"ok": True, "url": "https://example.invalid"},
        user_id="test-user-1",
        redis_client=fake_redis,
    )

    assert event is None
    persisted = fake_redis.read_meta("test-user-1", "conv-already-open")
    assert persisted["cowriter_layout_seq"] == 10
    assert persisted["cowriter_layout"]["active_mode"] == active_mode


def test_reopens_after_user_closes_last_tab_even_if_memory_snapshot_stale() -> None:
    fake_redis = _FakeRedis()
    # 模拟前端关闭最后标签后通过 PATCH /cowriter_layout 清掉 cobrowser 桶，
    # 而当前 run 内存里的 conversation 快照仍是旧的 open 状态。
    fake_redis.seed_meta(
        "test-user-1",
        "conv-reopen",
        {"cowriter_layout": {"active_mode": "default"}, "cowriter_layout_seq": 12},
    )
    stale_conv: Dict[str, Any] = {
        "cowriter_layout": {"active_mode": "cobrowser", "cobrowser": {"open": True}},
        "cowriter_layout_seq": 5,
    }

    event = apply_cobrowser_layout_after_browser_tool(
        stale_conv,
        "conv-reopen",
        "local_browser_click",
        {"device_id": "dev-a", "ref": 1},
        {"ok": True},
        user_id="test-user-1",
        redis_client=fake_redis,
    )

    assert event is not None
    assert event["seq"] == 13
    assert event["layout"] == {"active_mode": "cobrowser", "cobrowser": {"open": True}}


def test_refused_failed_or_non_browser_tools_never_open_cobrowser() -> None:
    fake_redis = _FakeRedis()
    fake_redis.seed_meta(
        "test-user-1",
        "conv-negative",
        {"cowriter_layout": {"active_mode": "default"}, "cowriter_layout_seq": 1},
    )
    conv: Dict[str, Any] = {}

    refusal = browser_device_required_refusal(
        function_name="local_browser_navigate",
        online_executors=[],
    )
    negative_cases = [
        ("local_browser_navigate", refusal),
        ("local_browser_navigate", {"ok": False, "error": "executor_offline"}),
        ("local_browser_navigate", {"success": False, "error": "shared_executor_browser_disabled"}),
        ("local_browser_navigate", {"ok": True, "error": "partial_error"}),
        ("local_browser_navigate", None),
        ("local_browser_relay", {"ok": True}),
        ("local_read_file", {"ok": True, "success": True}),
        ("doc_read", {"success": True, "doc_id": "doc-1"}),
    ]
    for tool_name, result in negative_cases:
        assert (
            apply_cobrowser_layout_after_browser_tool(
                conv,
                "conv-negative",
                tool_name,
                {},
                result,
                user_id="test-user-1",
                redis_client=fake_redis,
            )
            is None
        ), f"should not open for {tool_name} result={result!r}"

    persisted = fake_redis.read_meta("test-user-1", "conv-negative")
    assert persisted["cowriter_layout_seq"] == 1
    assert "cobrowser" not in persisted["cowriter_layout"]


def test_cross_conversation_isolation_and_flowdoc_non_regression() -> None:
    fake_redis = _FakeRedis()
    fake_redis.seed_meta(
        "test-user-1",
        "conv-A",
        {"cowriter_layout": {"active_mode": "default"}, "cowriter_layout_seq": 1},
    )
    fake_redis.seed_meta(
        "test-user-1",
        "conv-B",
        {"cowriter_layout": {"active_mode": "default"}, "cowriter_layout_seq": 9},
    )

    conv_a: Dict[str, Any] = {}
    ev_browser = apply_cobrowser_layout_after_browser_tool(
        conv_a,
        "conv-A",
        "local_browser_windows",
        {"device_id": "dev-a"},
        {"ok": True, "windows": []},
        user_id="test-user-1",
        redis_client=fake_redis,
    )
    assert ev_browser is not None
    assert ev_browser["conversation_id"] == "conv-A"

    # conv-B 未受任何影响
    meta_b = fake_redis.read_meta("test-user-1", "conv-B")
    assert meta_b["cowriter_layout_seq"] == 9
    assert meta_b["cowriter_layout"] == {"active_mode": "default"}

    # FlowDoc doc_read 在同一会话继续正常打开 cowriter 并保留 cobrowser 桶
    ev_doc = apply_cowriter_layout_after_flowdoc_tool(
        conv_a,
        "conv-A",
        "doc_read",
        {"doc_id": "doc-42"},
        {"success": True, "doc_id": "doc-42"},
        user_id="test-user-1",
        redis_client=fake_redis,
    )
    assert ev_doc is not None
    assert ev_doc["type"] == "cowriter_layout"
    assert ev_doc["seq"] == 3
    meta_a = fake_redis.read_meta("test-user-1", "conv-A")
    assert meta_a["cowriter_layout"]["active_mode"] == "cowriter"
    assert meta_a["cowriter_layout"]["cowriter"]["doc_ids"] == ["doc-42"]
    assert meta_a["cowriter_layout"]["cobrowser"] == {"open": True}


def test_local_browser_navigate_schema_keeps_url_and_action_optional_and_unstrict() -> None:
    """确认 schema 未将 url 与 action 误标为都必填，且 Responses 转换保留 strict=False。"""
    from agent.llm_system.responses_backend import convert_tools
    from agent.tools.tool_defs import LOCAL_EXECUTOR_TOOLS

    nav_defs = [
        t for t in LOCAL_EXECUTOR_TOOLS
        if t.get("function", {}).get("name") == "local_browser_navigate"
    ]
    assert len(nav_defs) == 1
    assert nav_defs[0]["function"]["strict"] is False
    params = nav_defs[0]["function"]["parameters"]
    assert params.get("required") == []
    assert "url" in params["properties"]
    assert "action" in params["properties"]
    assert "互斥" in params["properties"]["url"]["description"]
    assert "互斥" in params["properties"]["action"]["description"]
    assert "互斥" in params["properties"]["new_tab"]["description"]

    converted = convert_tools(nav_defs)
    assert len(converted) == 1
    assert converted[0]["name"] == "local_browser_navigate"
    assert converted[0]["parameters"].get("required") == []
    assert converted[0]["strict"] is False

