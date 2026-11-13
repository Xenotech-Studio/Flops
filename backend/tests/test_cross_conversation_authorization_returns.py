"""跨对话工具返回契约：真实标题加解密、决策续起和所有成功旁路。"""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

import server
from server import _read_authorized_conversation_kconv as read_saved_key
from agent.conversation_system import interrupt_helpers as interrupts
from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
from agent.tools.registry import ToolContext

UID, REQUESTER, TARGET = "authz_return_test", "requester", "target"
KEY = b"T" * 32
RESOLVED_AT = "2026-10-05T01:30:00"
HIDDEN = "[加密标题·需授权解密]"


class MemoryRedis:
    # Use root-conftest's isolated Redis for WATCH/MULTI and subscription sets.
    # The former dict fake could not exercise accepted Flops delegation state.
    def __init__(self):
        from redis import Redis
        self.backend = Redis(db=7, decode_responses=True)
        for key in self.backend.scan_iter(match=f"*:{UID}:*"):
            self.backend.delete(key)
        self.backend.delete(f"conversations:{UID}", f"subagent_sessions:{UID}")

    def __getattr__(self, name):
        return getattr(self.backend, name)

    def conv(self, cid, *, encrypted=False, title="普通标题", **meta):
        self.backend.sadd(f"conversations:{UID}", cid)
        self.set(f"conversation:{UID}:{cid}", json.dumps({
            "encrypted": encrypted, "title": HIDDEN if encrypted else title,
            **({"title_ciphertext": server._enc_field_ct(title, KEY)} if encrypted else {}),
            **meta,
        }, ensure_ascii=False))


@pytest.fixture
def env(monkeypatch):
    redis = MemoryRedis()
    monkeypatch.setattr(server, "redis_client_user", redis)
    monkeypatch.setattr(server, "_get_encrypted_child_kconv", lambda *a: None)
    monkeypatch.setattr(server, "_read_authorized_conversation_kconv", lambda *a: None)
    monkeypatch.setattr(server, "get_subagent_session", lambda *a: None)
    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", AsyncMock())
    monkeypatch.setattr(server, "SUSPEND_RESUME_USER_INPUT", False)
    # 中转状态仅隔离本文件，不接触真实存储。
    monkeypatch.setattr(interrupts, "_titles_plain_relay", {})
    return redis


def run_tool(name, **args):
    return asyncio.run(server._execute_flops_subagent(
        function_name=name, arguments={"agent_type": "flops", **args},
        user_id=UID, conversation_id=REQUESTER,
    ))


def find(**args):
    return run_tool("subagent_find_sessions", scope="all", **args)


def ctx(name):
    return ToolContext(user_id=UID, conversation_id=REQUESTER,
                       function_name=name, tool_domains=["/tools/subagent"])


def subscription(action, **args):
    return asyncio.run(server._u_conversation_subscription(
        {"action": action, "target_conversation_id": TARGET, **args}, ctx("conversation_subscription")))


def resolve(env, marker, execute=None):
    return asyncio.run(interrupts.resolve_pending_interaction(
        marker, None, user_id=UID, conversation_id=REQUESTER, redis_client=env,
        execute_tool_fn=execute or AsyncMock(side_effect=AssertionError("titles must not rerun")),
        tool_domains=["/tools/subagent"], client_ip="", request_id="test",
        get_sensitive_review_key=lambda *a: "unused", get_ask_user_question_key=lambda *a: "unused",
    ))


def decide_titles(env, presented, decision="approve", titles=None):
    rid = presented["titles_request_id"]
    asyncio.run(server.submit_conversation_titles_decision(REQUESTER, {
        "request_id": rid, "decision": decision,
        "titles": titles if titles is not None else [{"conversation_id": TARGET, "title": "新批准的标题"}],
    }, user_id=UID))
    key = interrupts.conv_titles_req_key(UID, rid)
    record = json.loads(env.get(key))
    record["resolved_at"] = RESOLVED_AT
    env.set(key, json.dumps(record))
    return resolve(env, {"kind": "titles_authorization", "tool_call_id": "call_1",
                         "tool_name": "subagent_find_sessions", "titles_request_id": rid})


def assert_axis(result, value, at=None):
    assert result["authorization"] == value
    assert result["authorized_at"] == at


@pytest.mark.parametrize("legacy", [False, True])
def test_titles_just_granted_from_decision_record(env, legacy):
    env.conv(TARGET, encrypted=True)
    pending = (asyncio.run(server._u_list_conversations({}, ctx("list_conversations"))) if legacy else find())
    assert pending["status"] == "titles_presented"
    assert "authorization" not in pending  # 待决不能假称授权成功。
    out = decide_titles(env, pending)
    assert out["titles_decision"] == "approve"  # 旧枚举不变。
    assert_axis(out, "just_granted", RESOLVED_AT)
    assert out["conversations"][0]["title"] == "新批准的标题"
    assert "刚刚" in out["note"]


def test_titles_pre_existing_uses_real_saved_credential(env, monkeypatch):
    # 真正解开用 requester K_conv 加密保存的授权 map，不只 mock 返回一个授权标签。
    import base64
    requester_key = b"R" * 32
    env.conv(REQUESTER, encrypted=True, title="当前标题")
    env.conv(TARGET, encrypted=True, title="历史授权的标题", updated_at="2")
    meta_key = f"conversation:{UID}:{REQUESTER}"
    meta = json.loads(env.get(meta_key))
    meta["title_ciphertext"] = server._enc_field_ct("当前标题", requester_key)
    meta["authorized_conversations_ciphertext"] = server._enc_field_ct(
        {TARGET: base64.b64encode(KEY).decode()}, requester_key)
    env.set(meta_key, json.dumps(meta))
    monkeypatch.setattr(server, "_read_authorized_conversation_kconv", read_saved_key)
    token = set_active_kconv(requester_key)
    try:
        out = find()
    finally:
        clear_active_kconv(token)
    assert_axis(out, "pre_existing")
    assert "titles_request_id" not in out
    assert [r["title"] for r in out["conversations"]] == ["历史授权的标题", "当前标题"]
    assert "此前" in out["note"]


@pytest.mark.parametrize("kind", ["plain", "child", "current", "hidden_metadata", "empty"])
def test_titles_not_required(env, monkeypatch, kind):
    token = None
    if kind != "empty":
        env.conv(REQUESTER if kind == "current" else TARGET, encrypted=kind != "plain")
    if kind == "child":
        monkeypatch.setattr(server, "_get_encrypted_child_kconv", lambda *a: KEY)
    if kind == "current":
        token = set_active_kconv(KEY)
    try:
        out = find(request_title_decrypt=kind != "hidden_metadata")
    finally:
        if token:
            clear_active_kconv(token)
    assert_axis(out, "not_required")
    assert "titles_request_id" not in out
    if kind == "hidden_metadata":
        assert out["conversations"][0]["title"] == HIDDEN


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_mixed_titles_preserve_known_titles_without_persisting_plaintext(env, monkeypatch, decision):
    env.conv("known", encrypted=True, title="旧授权私密标题")
    env.conv(TARGET, encrypted=True)
    monkeypatch.setattr(server, "_read_authorized_conversation_kconv",
                        lambda u, r, target: KEY if target == "known" else None)
    pending = find()
    assert pending["hidden_ids"] == [TARGET]
    raw = env.get(interrupts.conv_titles_req_key(UID, pending["titles_request_id"]))
    assert "旧授权私密标题" not in raw
    out = decide_titles(env, pending, decision)
    rows = {row["id"]: row for row in out["conversations"]}
    assert rows["known"]["title"] == "旧授权私密标题"
    assert out["titles_decision"] == decision
    assert_axis(out, "just_granted" if decision == "approve" else "pre_existing",
                RESOLVED_AT if decision == "approve" else None)
    assert rows[TARGET]["title"] == ("新批准的标题" if decision == "approve" else HIDDEN)
    assert interrupts.take_titles_plain(pending["titles_request_id"]) == {}


def test_titles_reject_has_no_new_authorization(env):
    env.conv(TARGET, encrypted=True)
    out = decide_titles(env, find(), "reject")
    assert_axis(out, "not_required")
    assert out["titles_decision"] == "reject"
    assert out["conversations"][0]["title"] == HIDDEN
    assert "刚刚" not in out["note"]


def test_titles_lost_relay_does_not_claim_plaintext_is_available(env):
    env.conv(TARGET, encrypted=True)
    pending = find()
    rid = pending["titles_request_id"]
    key = interrupts.conv_titles_req_key(UID, rid)
    record = json.loads(env.get(key))
    record.update(status="approved", resolved_at=RESOLVED_AT)
    env.set(key, json.dumps(record))
    interrupts.take_titles_plain(rid)  # 模拟批准后的进程内中转已丢失。
    out = resolve(env, {"kind": "titles_authorization", "titles_request_id": rid})
    assert_axis(out, "just_granted", RESOLVED_AT)
    assert out["titles_decision"] == "approve"
    assert out["conversations"][0]["title"] == HIDDEN
    assert "未取得明文" in out["note"]


def test_invalid_title_credential_still_requests_authorization(env, monkeypatch):
    env.conv(TARGET, encrypted=True)
    monkeypatch.setattr(server, "_read_authorized_conversation_kconv", lambda *a: b"X" * 32)
    assert find()["status"] == "titles_presented"


def test_title_axis_only_counts_returned_rows(env, monkeypatch):
    env.conv("old", encrypted=True, updated_at="1")
    env.conv(TARGET, updated_at="2")
    monkeypatch.setattr(server, "_read_authorized_conversation_kconv", lambda *a: KEY)
    out = find(limit=1)
    assert_axis(out, "not_required")
    assert [row["id"] for row in out["conversations"]] == [TARGET]


@pytest.mark.parametrize("action", ["list", "unsubscribe", "already_active", "subscribe_plain", "subscribe_existing"])
def test_subscription_return_paths(env, monkeypatch, action):
    env.conv(TARGET, encrypted=action != "subscribe_plain")
    monkeypatch.setattr(server, "get_conversation_subscriptions", lambda *a: [TARGET])
    monkeypatch.setattr(server, "get_conversation_subscribers", lambda *a: [])
    monkeypatch.setattr(server, "remove_conversation_subscription", lambda *a: True)
    monkeypatch.setattr(server, "is_conversation_subscribed", lambda *a: action == "already_active")
    monkeypatch.setattr(server, "add_conversation_subscription", lambda *a: True)
    monkeypatch.setattr(server, "_stash_spawner_keys_for_subagent", lambda *a: False)
    if action == "subscribe_existing":
        monkeypatch.setattr(server, "_read_authorized_conversation_kconv", lambda *a: KEY)
    out = subscription(action if action in ("list", "unsubscribe") else "subscribe")
    assert_axis(out, "pre_existing" if action == "subscribe_existing" else "not_required")
    if action == "already_active":
        assert out["subscription"] == "already_active"
    if action == "list":
        assert out["subscribed_to"][0]["title"] == ""
    if action == "unsubscribe":
        assert out["credentials_retained"] is True


def test_subscription_preserves_probe_timestamp(env, monkeypatch):
    env.conv(TARGET, encrypted=True)
    monkeypatch.setattr(server, "is_conversation_subscribed", lambda *a: False)
    monkeypatch.setattr(server, "add_conversation_subscription", lambda *a: True)
    monkeypatch.setattr(server, "_stash_spawner_keys_for_subagent", lambda *a: False)
    monkeypatch.setattr(server, "_flops_read_conversation_or_authorize", AsyncMock(return_value={
        "success": True, "access": "authorized_once", "authorization": "just_granted", "authorized_at": RESOLVED_AT,
    }))
    assert_axis(subscription("subscribe"), "just_granted", RESOLVED_AT)


def test_subscription_became_active_while_waiting_for_approval(env, monkeypatch):
    env.conv(TARGET, encrypted=True)
    monkeypatch.setattr(server, "is_conversation_subscribed", lambda *a: True)
    env.set(interrupts.conv_access_req_key(UID, "req"), json.dumps({"status": "approved", "resolved_at": RESOLVED_AT}))

    async def execute(call, **kw):
        return await server._u_conversation_subscription(json.loads(call.function.arguments), ctx("conversation_subscription"))

    out = resolve(env, {"kind": "conversation_access", "tool_name": "conversation_subscription", "access_request_id": "req",
                        "parsed_tool_args": {"action": "subscribe", "target_conversation_id": TARGET}}, execute)
    assert_axis(out, "just_granted", RESOLVED_AT)
    assert out["subscription"] == "already_active"
    assert "没有弹授权卡" not in out["note"]


@pytest.mark.parametrize("status,expected", [("not_needed", "not_required"),
    ("resolved_same_agent", "not_required"), ("resolved_pre_existing", "pre_existing"),
    ("resolved_just_granted", "just_granted")])
@pytest.mark.parametrize("name", ["subagent_start", "subagent_continue"])
def test_start_continue_return_axis(env, monkeypatch, name, status, expected):
    env.conv(REQUESTER, bound_agent_id="agent-a")
    env.conv(TARGET)
    monkeypatch.setattr(server, "_resolve_kagent_for_target", lambda *a, **kw: (None, status))
    monkeypatch.setattr(server, "_spawn_flops_subagent", AsyncMock(return_value={"success": True, "session_id": TARGET}))
    monkeypatch.setattr(server, "push_send_queue_item", lambda *a: None)
    monkeypatch.setattr(server, "_spawn_send_queue_drain_run", AsyncMock())
    out = run_tool(name, prompt="继续", track="none", session_id=TARGET,
                   **({"title": "授权测试"} if name == "subagent_start" else {}))
    assert_axis(out, expected)
    assert out["agent_key_source"] == status


@pytest.mark.parametrize("name", ["subagent_find_sessions", "subagent_stop"])
def test_other_subagent_metadata_operations(env, monkeypatch, name):
    monkeypatch.setattr(server, "list_subagent_sessions", lambda *a, **kw: [])
    monkeypatch.setattr(server, "upsert_subagent_session", lambda *a: None)
    monkeypatch.setattr(server, "_set_native_subagent_track", lambda *a: False)
    monkeypatch.setattr(server, "_evict_spawner_keys_for_subagent", lambda *a: None)
    assert_axis(run_tool(name, session_id=TARGET), "not_required")


@pytest.mark.parametrize("name", ["subagent_get_session", "request_conversation_access"])
@pytest.mark.parametrize("existing", [False, True])
def test_read_returns_timestamp_field(env, monkeypatch, name, existing):
    env.conv(TARGET, encrypted=existing)
    monkeypatch.setattr(server, "_read_conversation_with_kconv", lambda *a, **kw: {"messages": []})
    if existing:
        monkeypatch.setattr(server, "_read_authorized_conversation_kconv", lambda *a: KEY)
    out = (run_tool(name, session_id=TARGET) if name == "subagent_get_session" else
           asyncio.run(server._u_request_conversation_access({"target_conversation_id": TARGET}, ctx(name))))
    assert_axis(out, "pre_existing" if existing else "not_required")
    assert out["access"] == ("authorized_persisted" if existing else "plaintext_own")
    assert out["grade"] == "A"


@pytest.mark.parametrize("name", ["subagent_get_session", "subagent_start", "subagent_continue", "conversation_subscription"])
def test_resume_uses_real_timestamp_and_replaces_stale_note(env, name):
    env.set(interrupts.conv_access_req_key(UID, "req"), json.dumps({
        "status": "approved", "resolved_at": RESOLVED_AT}))
    out = resolve(env, {"kind": "conversation_access", "tool_name": name, "access_request_id": "req"},
        AsyncMock(return_value={"success": True, "authorization": "pre_existing", "access": "authorized_persisted",
                               "note": server._authz_note("pre_existing") + "操作已完成。"}))
    assert_axis(out, "just_granted", RESOLVED_AT)
    assert out["access"] == "authorized_persisted"
    assert "此前" not in out["note"] and "操作已完成" in out["note"]


@pytest.mark.parametrize("status", ["authorization_expired", "failed"])
def test_failed_resume_does_not_claim_successful_authorization(env, status):
    env.set(interrupts.conv_access_req_key(UID, "req"), json.dumps({"status": "approved", "resolved_at": RESOLVED_AT}))
    out = resolve(env, {"kind": "conversation_access", "access_request_id": "req"},
                  AsyncMock(return_value={"success": False, "status": status}))
    assert "authorization" not in out
