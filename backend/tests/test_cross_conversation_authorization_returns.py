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


@pytest.mark.parametrize("status", ["authorization_expired", "failed"])
def test_failed_resume_does_not_claim_successful_authorization(env, status):
    env.set(interrupts.conv_access_req_key(UID, "req"), json.dumps({"status": "approved", "resolved_at": RESOLVED_AT}))
    out = resolve(env, {"kind": "conversation_access", "access_request_id": "req"},
                  AsyncMock(return_value={"success": False, "status": status}))
    assert "authorization" not in out
