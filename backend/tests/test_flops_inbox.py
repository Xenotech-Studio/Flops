"""FlopsInbox：回合外输入按框架 Inbox 协议投递。

钉两件事：**两个边界各给什么**（间隔点给任务事件 + 穿插条，收束点只给穿插条——
任务事件在收束点走 _turn_end 自己的优先级判定），以及**返回顺序**（任务事件在前，
因为它们先入队；合并进框架前这条靠 observed_at 插位表达，现在靠顺序）。
用真实 Redis db=7 队列 + 一次性 uuid 会话键，跑完即清。
"""
import asyncio
import os
import sys
import uuid
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from redis import Redis  # noqa: E402

from infra import redis_clients  # noqa: E402
from agent.conversation_system.inbox import FlopsInbox  # noqa: E402
from agent.conversation_system.store import (  # noqa: E402
    pending_task_events_key, pending_user_injection_key, push_pending_task_event, push_user_injection,
)

UID = "inbox_test_user"


def _redis():
    r = Redis(db=7, decode_responses=True)
    redis_clients.redis_client_user = r      # FlopsInbox 经模块级句柄取 Redis
    return r


def _session(cid):
    return SN(owner_id=UID, session_id=cid)


def _cleanup(r, cid):
    r.delete(pending_task_events_key(UID, cid), pending_user_injection_key(UID, cid))


def test_step_boundary_gives_events_then_injections():
    r = _redis()
    cid = f"inbox_{uuid.uuid4().hex[:10]}"
    try:
        push_pending_task_event(r, UID, cid, {"task_id": "t1", "description": "跑测试", "status": "exited",
                                              "exit_code": 0, "observed_at": "2026-01-01T00:00:00"})
        push_user_injection(r, UID, cid, {"content": "顺手看下这个"})
        got = asyncio.run(FlopsInbox().poll(_session(cid), "step"))
        assert [m.get("kind") for m in got] == ["task_event", None], "任务事件必须排在穿插条之前"
        assert got[0]["isMeta"] is True and got[0]["role"] == "user" and got[0]["arrival"] == "injection"
        assert got[0]["task_event"]["task_id"] == "t1" and "跑测试" in got[0]["content"]
        assert got[1] == {"role": "user", "content": "顺手看下这个", "arrival": "injection"}
        # Poll is a recoverable peek: until persistence acknowledges it, replay
        # returns the same identity (ordinary user injection retains its contract).
        replay = asyncio.run(FlopsInbox().poll(_session(cid), "step"))
        assert len(replay) == 1 and replay[0]["_msg_id"] == got[0]["_msg_id"]
    finally:
        _cleanup(r, cid)
    print("test_step_boundary_gives_events_then_injections OK")


def test_turn_boundary_leaves_task_events_alone():
    """收束点只给穿插条：任务事件在那里由 _turn_end 自己按「穿插优先」的次序决定，
    提前 drain 会把那个优先级抹掉。"""
    r = _redis()
    cid = f"inbox_{uuid.uuid4().hex[:10]}"
    try:
        push_pending_task_event(r, UID, cid, {"task_id": "t2", "description": "构建", "status": "exited", "exit_code": 0})
        push_user_injection(r, UID, cid, {"content": "先看这条"})
        got = asyncio.run(FlopsInbox().poll(_session(cid), "turn"))
        assert [m["content"] for m in got] == ["先看这条"]
        assert int(r.llen(pending_task_events_key(UID, cid)) or 0) == 1, "任务事件仍留在队列里"
    finally:
        _cleanup(r, cid)
    print("test_turn_boundary_leaves_task_events_alone OK")


def test_empty_queues_and_bad_session_are_quiet():
    r = _redis()
    cid = f"inbox_{uuid.uuid4().hex[:10]}"
    try:
        assert asyncio.run(FlopsInbox().poll(_session(cid), "step")) == []
        assert asyncio.run(FlopsInbox().poll(_session(cid), "turn")) == []
        assert asyncio.run(FlopsInbox().poll(SN(owner_id="", session_id=cid), "step")) == []
        assert asyncio.run(FlopsInbox().poll(SN(owner_id=UID, session_id=""), "step")) == []
    finally:
        _cleanup(r, cid)
    print("test_empty_queues_and_bad_session_are_quiet OK")


if __name__ == "__main__":
    test_step_boundary_gives_events_then_injections()
    test_turn_boundary_leaves_task_events_alone()
    test_empty_queues_and_bad_session_are_quiet()
