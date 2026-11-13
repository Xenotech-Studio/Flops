"""对话订阅（多对多）+ 原生 subagent 通知开关 的单测。

覆盖：
  · store 层双向索引（增删幂等、自订阅拒绝、purge 清两侧）
  · fan-out：A、C 同时订阅 B → B 落幕两者都被通知；原生 spawner 去重；还在忙时不播；订阅方已删自清
  · 工具层：订阅明文对话直通、重复订阅幂等、退订后不再通知但**凭证一律不动**、list
  · 原生档：子对话 meta 的 subagent_track 仍是原生通知唯一开关；subagent_stop 现在会把它关掉
用真实 Redis(db=7) 一次性键；唤醒/推事件 monkeypatch 捕获。
"""
import asyncio
import json
import os
import sys
import uuid
from typing import Any, Dict, List, Tuple

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ROOT)

import server
from redis import Redis
from infra import redis_clients
from agent.conversation_system.store import (
    add_conversation_subscription,
    remove_conversation_subscription,
    get_conversation_subscribers,
    get_conversation_subscriptions,
    is_conversation_subscribed,
    purge_conversation_subscriptions,
    conversation_subscribers_key,
    conversation_subscriptions_key,
)
from agent.tools.registry import ToolContext

r = Redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r
server.redis_client_user = r

UID = "test-conversation-subscription"


def _cid() -> str:
    return "test_" + uuid.uuid4().hex


def _mk_conv(cid: str, **meta: Any) -> None:
    base: Dict[str, Any] = {"encrypted": False, "title": f"t-{cid[:6]}"}
    base.update(meta)
    r.set(f"conversation:{UID}:{cid}", json.dumps(base))


def _cleanup(*cids: str) -> None:
    for c in cids:
        r.delete(
            f"conversation:{UID}:{c}",
            conversation_subscribers_key(UID, c),
            conversation_subscriptions_key(UID, c),
        )


class _Patched:
    def __init__(self, **attrs: Any):
        self.attrs = attrs
        self.orig: Dict[str, Any] = {}

    def __enter__(self):
        for k, v in self.attrs.items():
            self.orig[k] = getattr(server, k)
            setattr(server, k, v)
        return self

    def __exit__(self, *a: Any):
        for k, v in self.orig.items():
            setattr(server, k, v)


def _capture_notify():
    """捕获 push_pending_task_event + _wake_spawner_for_subagent。"""
    pushed: List[Tuple[str, Dict[str, Any]]] = []
    woken: List[str] = []

    def _push(_r: Any, _u: str, conv: str, payload: Dict[str, Any]) -> None:
        pushed.append((conv, dict(payload)))

    async def _wake(user_id: str, conv: str, **kw: Any) -> None:
        woken.append(conv)

    return pushed, woken, _Patched(
        push_pending_task_event=_push, _wake_spawner_for_subagent=_wake
    )


# ── store 层 ────────────────────────────────────────────────────────────────

def test_store_bidirectional_and_idempotent():
    a, b = _cid(), _cid()
    try:
        assert add_conversation_subscription(r, UID, a, b) is True
        assert add_conversation_subscription(r, UID, a, b) is False, "重复订阅应幂等返回 False"
        assert get_conversation_subscribers(r, UID, b) == [a], "反向索引"
        assert get_conversation_subscriptions(r, UID, a) == [b], "正向索引"
        assert is_conversation_subscribed(r, UID, a, b) is True
        assert remove_conversation_subscription(r, UID, a, b) is True
        assert remove_conversation_subscription(r, UID, a, b) is False
        assert get_conversation_subscribers(r, UID, b) == []
        assert get_conversation_subscriptions(r, UID, a) == []
    finally:
        _cleanup(a, b)


def test_store_rejects_self_subscribe():
    a = _cid()
    try:
        assert add_conversation_subscription(r, UID, a, a) is False
        assert get_conversation_subscribers(r, UID, a) == []
    finally:
        _cleanup(a)


def test_store_purge_clears_both_sides():
    a, b, c = _cid(), _cid(), _cid()
    try:
        add_conversation_subscription(r, UID, a, b)   # a 订 b
        add_conversation_subscription(r, UID, c, a)   # c 订 a
        purge_conversation_subscriptions(r, UID, a)   # 删 a
        assert get_conversation_subscribers(r, UID, b) == [], "a 订 b 的痕迹要从 b 的反向索引消失"
        assert get_conversation_subscriptions(r, UID, c) == [], "c 订 a 的痕迹要从 c 的正向索引消失"
    finally:
        _cleanup(a, b, c)


# ── fan-out ────────────────────────────────────────────────────────────────

def test_fanout_notifies_all_subscribers():
    """A、C 都订阅 B → B 落幕两者都被通知（多对多核心用例）。"""
    a, c, b = _cid(), _cid(), _cid()
    _mk_conv(a); _mk_conv(c); _mk_conv(b)
    add_conversation_subscription(r, UID, a, b)
    add_conversation_subscription(r, UID, c, b)
    pushed, woken, patch = _capture_notify()
    try:
        with patch:
            n = asyncio.run(server._conversation_subscribers_fanout(UID, b, "done"))
        assert n == 2, f"应通知 2 个订阅者，实际 {n}"
        assert sorted(x[0] for x in pushed) == sorted([a, c])
        assert sorted(woken) == sorted([a, c]), "两个订阅者都要被唤醒"
        kinds = {x[1].get("kind") for x in pushed}
        assert kinds == {"conversation_activity"}
        assert all(x[1].get("source_conversation_id") == b for x in pushed)
    finally:
        _cleanup(a, c, b)


def test_fanout_skips_native_spawner_no_double_notify():
    """原生 spawner 已被 finalize 通知过 → fan-out 跳过它，不重复。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b)
    add_conversation_subscription(r, UID, a, b)
    pushed, woken, patch = _capture_notify()
    try:
        with patch:
            n = asyncio.run(server._conversation_subscribers_fanout(UID, b, "done", skip=a))
        assert n == 0 and pushed == [] and woken == [], "已通知过的 spawner 不应再收一遍"
    finally:
        _cleanup(a, b)


def test_fanout_defers_while_still_busy():
    """目标还有活跃 run → 本次不播，等真闲下来那次落幕（与原生同口径）。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, active_chat_v2_run_id="run-1")
    add_conversation_subscription(r, UID, a, b)
    pushed, woken, patch = _capture_notify()
    try:
        with patch:
            n = asyncio.run(server._conversation_subscribers_fanout(UID, b, "done"))
        assert n == 0 and pushed == [], "还在忙时不应播报"
    finally:
        _cleanup(a, b)


def test_fanout_prunes_deleted_subscriber():
    """订阅方对话已删 → 通知跳过并顺手清掉悬空订阅。"""
    ghost, b = _cid(), _cid()
    _mk_conv(b)  # 故意不建 ghost
    add_conversation_subscription(r, UID, ghost, b)
    pushed, woken, patch = _capture_notify()
    try:
        with patch:
            n = asyncio.run(server._conversation_subscribers_fanout(UID, b, "done"))
        assert n == 0 and pushed == []
        assert get_conversation_subscribers(r, UID, b) == [], "悬空订阅应被自清"
    finally:
        _cleanup(ghost, b)


def test_fanout_noop_without_subscribers():
    b = _cid()
    _mk_conv(b)
    pushed, woken, patch = _capture_notify()
    try:
        with patch:
            n = asyncio.run(server._conversation_subscribers_fanout(UID, b, "done"))
        assert n == 0 and pushed == []
    finally:
        _cleanup(b)


# ── 工具层 ──────────────────────────────────────────────────────────────────

def _ctx(conv: str) -> ToolContext:
    return ToolContext(
        user_id=UID, conversation_id=conv,
        function_name="conversation_subscription", tool_domains=["/tools/subagent"],
    )


def _call(conv: str, **args: Any) -> Dict[str, Any]:
    return asyncio.run(server._u_conversation_subscription(args, _ctx(conv)))


def test_tool_subscribe_plaintext_direct():
    """订阅明文对话 → 无需授权直通。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b)
    try:
        out = _call(a, action="subscribe", target_conversation_id=b)
        assert out.get("success") is True and out.get("subscribed") is True
        assert out.get("access") == "plaintext_own"
        assert is_conversation_subscribed(r, UID, a, b) is True
        # 幂等
        out2 = _call(a, action="subscribe", target_conversation_id=b)
        assert out2.get("already_subscribed") is True
    finally:
        _cleanup(a, b)


def test_tool_rejects_self_and_missing_target():
    a = _cid()
    _mk_conv(a)
    try:
        assert _call(a, action="subscribe", target_conversation_id=a).get("success") is False
        assert _call(a, action="subscribe", target_conversation_id="nope_" + uuid.uuid4().hex).get("success") is False
        assert _call(a, action="bogus").get("success") is False
    finally:
        _cleanup(a)


def test_tool_unsubscribe_keeps_credentials_and_silences_native():
    """退订：关系删除 + 原生 track 关掉，但**凭证字段一个都不能动**。"""
    a, b = _cid(), _cid()
    _mk_conv(a)
    # b 是 a 自己 spawn 的加密子对话：带原生 spawner 指针 + notify，且父 meta 有凭证镜像
    _mk_conv(b, encrypted=True, subagent_kind="flops",
             subagent_spawner_conversation_id=a, subagent_track="notify")
    r.set(f"conversation:{UID}:{a}", json.dumps({
        "encrypted": True, "title": "parent",
        "subagent_children_ciphertext": "CIPHERTEXT-SENTINEL",
        "authorized_conversations_ciphertext": "AUTH-SENTINEL",
    }))
    add_conversation_subscription(r, UID, a, b)
    try:
        out = _call(a, action="unsubscribe", target_conversation_id=b)
        assert out.get("success") is True
        assert out.get("removed_subscription") is True
        assert out.get("native_notify_disabled") is True, "原生 track 应被关掉"
        assert out.get("credentials_retained") is True
        assert is_conversation_subscribed(r, UID, a, b) is False
        # 原生开关确实落到子 meta
        bm = json.loads(r.get(f"conversation:{UID}:{b}"))
        assert bm.get("subagent_track") == "none"
        assert bm.get("subagent_spawner_conversation_id") == a, "spawner 指针不该被抹"
        # 凭证原封不动
        am = json.loads(r.get(f"conversation:{UID}:{a}"))
        assert am.get("subagent_children_ciphertext") == "CIPHERTEXT-SENTINEL"
        assert am.get("authorized_conversations_ciphertext") == "AUTH-SENTINEL"
    finally:
        _cleanup(a, b)


def test_tool_list():
    a, b, c = _cid(), _cid(), _cid()
    _mk_conv(a); _mk_conv(b); _mk_conv(c)
    add_conversation_subscription(r, UID, a, b)  # a 订 b
    add_conversation_subscription(r, UID, c, a)  # c 订 a
    try:
        out = _call(a, action="list")
        assert out.get("success") is True
        assert [x["conversation_id"] for x in out["subscribed_to"]] == [b]
        assert [x["conversation_id"] for x in out["subscribed_by"]] == [c]
    finally:
        _cleanup(a, b, c)


def test_tool_subscribe_encrypted_without_credential_triggers_authorization():
    """订阅加密且无凭证的对话 → 复用既有授权桥，返回 needs_authorization（本轮挂起等用户）。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=True)

    async def _fake_gate(**kw: Any) -> Dict[str, Any]:
        assert kw.get("target") == b and kw.get("requester_conversation_id") == a
        return {"success": True, "grade": "B", "status": "needs_authorization",
                "request_id": "req-1", "target_conversation_id": b}

    try:
        with _Patched(_flops_read_conversation_or_authorize=_fake_gate):
            out = _call(a, action="subscribe", target_conversation_id=b, reason="要盯它")
        assert out.get("status") == "needs_authorization"
        assert out.get("action") == "subscribe"
        assert is_conversation_subscribed(r, UID, a, b) is False, "授权未落地前不该建立订阅"
    finally:
        _cleanup(a, b)


def test_tool_subscribe_encrypted_after_authorization_lands():
    """授权已拿到（网关回 success）→ 订阅落地。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=True)

    async def _fake_gate(**kw: Any) -> Dict[str, Any]:
        return {"success": True, "grade": "B", "access": "authorized_once", "messages": []}

    try:
        with _Patched(_flops_read_conversation_or_authorize=_fake_gate):
            out = _call(a, action="subscribe", target_conversation_id=b, reason="x")
        assert out.get("success") is True and out.get("subscribed") is True
        assert out.get("access") == "authorized_once"
        assert is_conversation_subscribed(r, UID, a, b) is True
    finally:
        _cleanup(a, b)


# ── 原生档回归 ──────────────────────────────────────────────────────────────

def test_native_track_still_drives_spawner_notify():
    """老路径不受影响：track=notify 的子对话落幕仍通知 spawner，并把 spawner id 返回供去重。"""
    parent, child = _cid(), _cid()
    _mk_conv(parent)
    _mk_conv(child, subagent_kind="flops", subagent_spawner_conversation_id=parent,
             subagent_track="notify", title="child")
    pushed, woken, patch = _capture_notify()
    try:
        with patch:
            notified = asyncio.run(server._flops_subagent_finalize(UID, child, "run-1", "done"))
        assert notified == parent, "finalize 应返回它通知过的 spawner"
        assert [x[0] for x in pushed] == [parent]
        assert pushed[0][1].get("kind") == "subagent_done"
        assert woken == [parent]
    finally:
        _cleanup(parent, child)


def test_native_track_none_silences():
    parent, child = _cid(), _cid()
    _mk_conv(parent)
    _mk_conv(child, subagent_kind="flops", subagent_spawner_conversation_id=parent,
             subagent_track="none")
    pushed, woken, patch = _capture_notify()
    try:
        with patch:
            notified = asyncio.run(server._flops_subagent_finalize(UID, child, "run-1", "done"))
        assert notified is None and pushed == []
    finally:
        _cleanup(parent, child)


def test_set_native_subagent_track_helper():
    child = _cid()
    _mk_conv(child, subagent_kind="flops", subagent_spawner_conversation_id="p",
             subagent_track="notify")
    try:
        assert server._set_native_subagent_track(UID, child, "none") is True
        assert json.loads(r.get(f"conversation:{UID}:{child}")).get("subagent_track") == "none"
    finally:
        _cleanup(child)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"ALL PASS ({len(fns)})")
