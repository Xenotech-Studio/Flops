"""方案 (a) drain 按时间序插位 单测。

_drain_pending_task_events_into_messages 现在不再一律 append：若 messages 末尾是本轮新加的真实用户
消息、且事件 observed_at 早于该消息时间戳（或缺失，保守视为更早），则把事件插到该用户消息**之前**，
修正挂起/穿插场景的次序颠倒（完成明明早于新消息，却排在其后）。事件间相对顺序保持。

用真实 Redis db=7 队列 + 一次性 uuid 会话键，跑完即清。
"""
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from redis import Redis

from infra import redis_clients
from agent.conversation_system.store import push_pending_task_event, pending_task_events_key
from agent.conversation_system.task_events import _drain_pending_task_events_into_messages


def _r():
    return Redis(db=7, decode_responses=True)


def _user_msg(text, ts):
    return {"role": "user", "content": text, "metadata": {"timestamp": ts}}


def _suspended_assistant():
    return {"role": "assistant", "content": "", "tool_calls": [{"id": "tc_danger", "function": {"name": "local_exec_command"}}]}


def _kinds(messages):
    return [(m.get("role"), m.get("kind") or ("tool_calls" if m.get("tool_calls") else "text"), m.get("content", "")[:12]) for m in messages]


def test_insert_before_newer_user_message_multi_preserves_order():
    r = _r(); redis_clients.redis_client_user = r
    uid = "steven"; cid = "test_" + uuid.uuid4().hex
    try:
        # 挂起态：末尾是刚发的真实用户消息「如何」(12:00)，前面是挂起 assistant
        messages = [_suspended_assistant(), _user_msg("如何", "2026-09-01T12:00:00")]
        # 两条完成事件，observed_at 都早于「如何」，且彼此有序
        push_pending_task_event(r, uid, cid, {"kind": "subagent_done", "title": "build A", "observed_at": "2026-09-01T11:00:00"})
        push_pending_task_event(r, uid, cid, {"kind": "wechat_message", "session_name": "群", "text": "hi", "observed_at": "2026-09-01T11:30:00"})
        drained = _drain_pending_task_events_into_messages(uid, cid, messages, arrival="injection")
        assert len(drained) == 2
        # 期望：[assistant(挂起), task_event(A), task_event(wechat), user(如何)]
        assert messages[0].get("tool_calls"), "挂起 assistant 仍在原位（resume 按 id 扫描不受影响）"
        assert messages[1]["kind"] == "task_event" and messages[1]["task_event"]["title"] == "build A"
        assert messages[2]["kind"] == "task_event" and messages[2]["task_event"]["kind"] == "wechat_message"
        assert messages[3]["role"] == "user" and messages[3]["content"] == "如何" and not messages[3].get("isMeta")
        print("  order:", _kinds(messages))
    finally:
        r.delete(pending_task_events_key(uid, cid))


def test_missing_observed_at_inserts_before():
    r = _r(); redis_clients.redis_client_user = r
    uid = "steven"; cid = "test_" + uuid.uuid4().hex
    try:
        messages = [_user_msg("继续", "2026-09-01T12:00:00")]
        push_pending_task_event(r, uid, cid, {"kind": "subagent_done", "title": "no-ts"})  # 无 observed_at
        _drain_pending_task_events_into_messages(uid, cid, messages)
        # 缺 observed_at → 保守视为更早（先入队）→ 插到用户消息之前
        assert messages[0]["kind"] == "task_event" and messages[1]["content"] == "继续"
    finally:
        r.delete(pending_task_events_key(uid, cid))


def test_event_newer_than_user_message_appends():
    r = _r(); redis_clients.redis_client_user = r
    uid = "steven"; cid = "test_" + uuid.uuid4().hex
    try:
        messages = [_user_msg("早消息", "2026-09-01T10:00:00")]
        push_pending_task_event(r, uid, cid, {"kind": "subagent_done", "title": "later", "observed_at": "2026-09-01T13:00:00"})
        _drain_pending_task_events_into_messages(uid, cid, messages)
        # 事件晚于用户消息 → append（理论上不该发生，但兜底正确）
        assert messages[0]["content"] == "早消息" and messages[1]["kind"] == "task_event"
    finally:
        r.delete(pending_task_events_key(uid, cid))


def test_trailing_non_user_appends():
    r = _r(); redis_clients.redis_client_user = r
    uid = "steven"; cid = "test_" + uuid.uuid4().hex
    try:
        # 背景 trigger / 工具循环边界：末尾不是真实用户消息 → append
        messages = [{"role": "assistant", "content": "干活中"}]
        push_pending_task_event(r, uid, cid, {"kind": "subagent_done", "title": "x", "observed_at": "2026-09-01T11:00:00"})
        _drain_pending_task_events_into_messages(uid, cid, messages)
        assert messages[0]["content"] == "干活中" and messages[1]["kind"] == "task_event"
    finally:
        r.delete(pending_task_events_key(uid, cid))


def test_trailing_isMeta_task_event_not_treated_as_new_user():
    r = _r(); redis_clients.redis_client_user = r
    uid = "steven"; cid = "test_" + uuid.uuid4().hex
    try:
        # 末尾是上一条 isMeta task_event（非真实用户消息）→ 新事件 append 在其后（保序）
        messages = [
            _suspended_assistant(),
            {"role": "user", "content": "[已完成]", "isMeta": True, "kind": "task_event", "task_event": {"kind": "subagent_done"}},
        ]
        push_pending_task_event(r, uid, cid, {"kind": "subagent_done", "title": "new", "observed_at": "2026-09-01T11:00:00"})
        _drain_pending_task_events_into_messages(uid, cid, messages)
        assert messages[-1]["kind"] == "task_event" and messages[-1]["task_event"]["title"] == "new"
    finally:
        r.delete(pending_task_events_key(uid, cid))


if __name__ == "__main__":
    for fn in [
        test_insert_before_newer_user_message_multi_preserves_order,
        test_missing_observed_at_inserts_before,
        test_event_newer_than_user_message_appends,
        test_trailing_non_user_appends,
        test_trailing_isMeta_task_event_not_treated_as_new_user,
    ]:
        fn(); print("PASS", fn.__name__)
    print("ALL PASS")
