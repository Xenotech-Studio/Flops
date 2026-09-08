"""三件套修复 A/去重 的单测：入队即写 + drain 幂等（不二次渲染）+ 通用 kind。

核心不变量（去重靠原子出队）：
  push_pending_task_event 只入队；_drain_pending_task_events_into_messages 内部走
  drain_pending_task_events（pipeline LRANGE+DELETE，原子 drain 整条队列）。所以「入队即写」
  把事件落成 isMeta user 消息的同时，队列已被清空 —— 随后 SPAWN 出去的 run 的
  drain_task_events_at_chat_entry 再 drain 只会拿到空队列、append 不出新消息，物理上不可能
  二次渲染。本测直接验证这条不变量（第二次 drain 必然为空），即 _persist_pending_task_events_now
  的去重正确性（该 helper 只是 load→drain-into-messages→save 的薄封装）。

依赖真实 Redis db=7（本机 Flops 用户池）；用一次性 uuid 会话键，跑完即清，不碰真实会话。
"""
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
    uid = "steven"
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

        # 队列已被原子清空
        assert r.llen(key) == 0, "drain 后队列必须为空（原子出队 = 去重根基）"

        # ── 去重幂等：第二次 drain（模拟随后 SPAWN 的 run entry-drain）→ 空 → 不二次渲染 ──
        messages2 = []
        drained2 = _drain_pending_task_events_into_messages(uid, cid, messages2)
        assert len(drained2) == 0, "第二次 drain 必须为空（已被入队即写 drain 掉）"
        assert len(messages2) == 0, "不得二次渲染出任何消息"
    finally:
        r.delete(key)


def test_empty_queue_drain_is_noop():
    """空队列 drain 不产生消息（SPAWN 的 run 在 A 已写后 entry-drain 的常态）。"""
    r = _mk_redis()
    redis_clients.redis_client_user = r
    uid = "steven"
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
