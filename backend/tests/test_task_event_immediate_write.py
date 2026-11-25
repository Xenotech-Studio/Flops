"""Recoverable immediate publication and run acknowledgement in isolated databases."""
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from redis import Redis

from infra import redis_clients
from agent.conversation_system.store import (
    push_pending_task_event,
    pending_task_events_key,
)
from agent.conversation_system.task_events import _drain_pending_task_events_into_messages


def _mk_redis():
    return Redis(db=7, decode_responses=True)


def test_immediate_write_then_drain_is_idempotent():
    r = _mk_redis()
    redis_clients.redis_client_user = r
    uid = "test-immediate-owner"
    cid = "test_" + uuid.uuid4().hex
    key = pending_task_events_key(uid, cid)
    try:
        # 两条不同 kind 的事件（通用机制：subagent_done + 微信消息 同队列）
        ev_sub = {
            "kind": "subagent_done",
            "subagent_kind": "claude",
            "session_id": "sess-abc",
            "title": "装机验证",
            "summary": "成功",
            "observed_at": "2026-08-31T16:06:11",
        }
        ev_wx = {
            "kind": "wechat_message",
            "session_name": "项目群",
            "sender": "张三",
            "text": "评审会改到下午三点",
            "body_state": "ready",
        }
        push_pending_task_event(r, uid, cid, ev_sub)
        push_pending_task_event(r, uid, cid, ev_wx)
        assert r.llen(key) == 2, "两条事件应都在队列里"

        # ── 入队即写：第一次 drain（模拟 _persist_pending_task_events_now 的写入步）──
        messages1 = []
        drained1 = _drain_pending_task_events_into_messages(
            uid, cid, messages1, arrival="trigger"
        )
        assert len(drained1) == 2, "应 drain 出 2 条事件"
        assert len(messages1) == 2, "应写入 2 条 isMeta user 消息"
        # 写入形态正确：isMeta / kind=task_event / 原 payload 保留 / arrival=trigger
        for msg, ev in zip(messages1, (ev_sub, ev_wx)):
            assert msg["role"] == "user"
            assert msg["isMeta"] is True
            assert msg["kind"] == "task_event"
            assert msg["task_event"] == ev, "原始 payload 必须原样保留（含 text/summary 等字段）"
            assert msg["arrival"] == "trigger"
            assert isinstance(msg["content"], str) and msg["content"], "content 应有渲染文案"

        # Publication persists cards but retains the wake until a run consumes it.
        from agent.conversation_system.flops_database import FlopsDatabase
        from agent.conversation_system.flops_session import FlopsSession
        db = FlopsDatabase(r)
        db.create_session(cid, owner_id=uid)
        db.append_messages(cid, messages1, owner_id=uid)
        assert r.llen(key) == 2
        messages2 = db.load_messages(cid, owner_id=uid)
        session = FlopsSession(cid, owner_id=uid, messages=messages2)
        _drain_pending_task_events_into_messages(uid, cid, messages2)
        assert len(messages2) == 2
        db.synchronize_session(session)
        assert r.llen(key) == 0
        assert len(db.load_messages(cid, owner_id=uid)) == 2
    finally:
        r.delete(key)


def test_empty_queue_drain_is_noop():
    """空队列 drain 不产生消息（SPAWN 的 run 在 A 已写后 entry-drain 的常态）。"""
    r = _mk_redis()
    redis_clients.redis_client_user = r
    uid = "test-immediate-owner"
    cid = "test_" + uuid.uuid4().hex
    try:
        messages = []
        drained = _drain_pending_task_events_into_messages(uid, cid, messages)
        assert drained == []
        assert messages == []
    finally:
        r.delete(pending_task_events_key(uid, cid))


if __name__ == "__main__":
    test_immediate_write_then_drain_is_idempotent()
    print("PASS test_immediate_write_then_drain_is_idempotent")
    test_empty_queue_drain_is_noop()
    print("PASS test_empty_queue_drain_is_noop")
    print("ALL PASS")
