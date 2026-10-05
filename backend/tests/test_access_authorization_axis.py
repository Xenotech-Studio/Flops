"""跨对话访问返回里的「授权时机」轴（``authorization``）—— 歧义消除回归。

**起因（真实误判）**：agent 读一个无钥的加密对话 → 触发授权 → 用户点允许 → 返回
``{"grade": "A", "access": "authorized_persisted", ...}``，于是 agent 把它读成"我本来就有权限、
没触发授权"。字面没错：``/access/decision`` 批准时会**同时**①存一次性 keystash 凭据
②把目标 K_conv 持久化进发起方 meta 的 authorized_conversations；而读闸顺序里"已记住凭证"（档 A-3）
在"一次性凭据"（档 B）之前 → 续起重跑必然命中 A-3，与"历史早就授权过"返回**完全一致**。

修法 = 拆轴。``grade``（钥在不在手上）/``access``（凭证来源）保持原语义不动，新增正交字段：

    authorization ∈ {not_required, pre_existing, just_granted}

本文件覆盖用户点名的五种情形各自可区分：刚授权完 / 历史已授权 / 自建子对话 / 明文 / 一次性凭据，
外加续起收口处盖章、发消息路径、订阅工具判别字段、K_agent 轴映射、两轴合并优先级。

Run: ``python3 -m pytest backend/tests/test_access_authorization_axis.py -q``
"""
import asyncio
import json
import os
import sys
import uuid
from typing import Any, Dict, List, Optional, Tuple

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_BACKEND)
sys.path.insert(0, _BACKEND)
sys.path.insert(0, _ROOT)

import server  # noqa: E402
from redis import Redis  # noqa: E402
from infra import redis_clients  # noqa: E402
from agent.conversation_system.interrupt_helpers import (  # noqa: E402
    resolve_pending_interaction,
    conv_access_req_key,
)

r = Redis(db=7, decode_responses=True)
redis_clients.redis_client_user = r
server.redis_client_user = r

UID = "steven"
KEY = b"K" * 32
#: _read_conversation_with_kconv 的替身返回（本文件只验字段语义，不验真读取）
CONTENT: Dict[str, Any] = {"conversation_id": "x", "title": "目标标题", "message_count": 6667,
                           "returned": 2, "messages": []}


def _cid() -> str:
    return "test_" + uuid.uuid4().hex


def _mk_conv(cid: str, **meta: Any) -> None:
    base: Dict[str, Any] = {"encrypted": False, "title": f"t-{cid[:6]}"}
    base.update(meta)
    r.set(f"conversation:{UID}:{cid}", json.dumps(base))


def _cleanup(*cids: str) -> None:
    for c in cids:
        r.delete(f"conversation:{UID}:{c}")


class _Patched:
    """按名替换 server 模块属性，退出时还原（同 test_conversation_subscription 的做法）。"""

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


class _FakeKeystash:
    """只实现 take/peek/put：构造"一次性凭据在不在"。"""

    def __init__(self, store: Optional[Dict[str, bytes]] = None):
        self.store: Dict[str, bytes] = dict(store or {})
        self.taken: List[str] = []

    def take(self, name: str) -> Optional[bytes]:
        self.taken.append(name)
        return self.store.pop(name, None)

    def peek(self, name: str) -> Optional[bytes]:
        return self.store.get(name)

    def put(self, name: str, val: bytes, ttl: int = 0) -> bool:
        self.store[name] = val
        return True


def _read(requester: str, target: str, *, resume: bool = False) -> Dict[str, Any]:
    out = asyncio.run(server._flops_read_conversation_or_authorize(
        user_id=UID, requester_conversation_id=requester, target=target,
        limit=2, resume_no_new_request=resume,
    ))
    assert isinstance(out, dict)
    return out


# ════════════════════════ 五种情形各自可区分 ════════════════════════

def test_plaintext_own_is_not_required():
    """① 明文自有对话 → 从来不需要授权。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=False)
    try:
        with _Patched(_read_conversation_with_kconv=lambda *x, **k: dict(CONTENT)):
            out = _read(a, b)
        assert out["access"] == "plaintext_own"
        assert out["authorization"] == server.AUTHZ_NOT_REQUIRED
        assert "不需要用户授权" in out["note"]
    finally:
        _cleanup(a, b)


def test_own_subagent_child_is_not_required():
    """② 本对话自 spawn 的加密子对话（父镜像 key）→ 从来不需要授权。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=True)
    try:
        with _Patched(
            _get_encrypted_child_kconv=lambda *x, **k: KEY,
            _read_conversation_with_kconv=lambda *x, **k: dict(CONTENT),
        ):
            out = _read(a, b)
        assert out["access"] == "own_subagent_child"
        assert out["authorization"] == server.AUTHZ_NOT_REQUIRED
    finally:
        _cleanup(a, b)


def test_persisted_without_resume_is_pre_existing():
    """③ 历史已授权（非续起）→ pre_existing：用的是以前记住的凭证，这次没打扰用户。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=True)
    try:
        with _Patched(
            _get_encrypted_child_kconv=lambda *x, **k: None,
            _read_authorized_conversation_kconv=lambda *x, **k: KEY,
            _read_conversation_with_kconv=lambda *x, **k: dict(CONTENT),
        ):
            out = _read(a, b)
        assert out["access"] == "authorized_persisted"
        assert out["authorization"] == server.AUTHZ_PRE_EXISTING
        assert "此前" in out["note"]
    finally:
        _cleanup(a, b)


def test_persisted_with_resume_is_just_granted():
    """④ **刚授权完**（续起重跑）→ just_granted。

    这是本次 bug 的正中靶心：grade/access 与情形③字面完全一样，只有 authorization 分得开。
    """
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=True)
    try:
        with _Patched(
            _get_encrypted_child_kconv=lambda *x, **k: None,
            _read_authorized_conversation_kconv=lambda *x, **k: KEY,
            _read_conversation_with_kconv=lambda *x, **k: dict(CONTENT),
        ):
            just = _read(a, b, resume=True)
            pre = _read(a, b, resume=False)
        # 旧的两个判据字段**无法**区分 —— 正是误判的根源，钉住这个事实
        assert just["grade"] == pre["grade"] == "A"
        assert just["access"] == pre["access"] == "authorized_persisted"
        # 新轴能区分
        assert just["authorization"] == server.AUTHZ_JUST_GRANTED
        assert pre["authorization"] == server.AUTHZ_PRE_EXISTING
        assert "刚刚" in just["note"] and "不是你本来就有权" not in pre["note"]
    finally:
        _cleanup(a, b)


def test_one_time_grant_is_just_granted():
    """⑤ 一次性凭据命中 → just_granted（keystash 凭据只由决策端点写、600s、take 即删）。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=True)
    ks = _FakeKeystash({f"kconv:access:{a}:{b}": KEY})
    try:
        with _Patched(
            _get_encrypted_child_kconv=lambda *x, **k: None,
            _read_authorized_conversation_kconv=lambda *x, **k: None,
            _keystash=ks,
            _read_conversation_with_kconv=lambda *x, **k: dict(CONTENT),
        ):
            out = _read(a, b)
        assert out["grade"] == "B" and out["access"] == "authorized_once"
        assert out["authorization"] == server.AUTHZ_JUST_GRANTED
        assert "一次性授权读取" in out["note"], "一次性语义的原有提示不能被新句子吃掉"
    finally:
        _cleanup(a, b)


def test_all_five_cases_are_pairwise_distinguishable():
    """五种情形放一起：(access, authorization) 二元组必须两两不同。"""
    a, b = _cid(), _cid()
    _mk_conv(a)
    seen: List[Tuple[str, str]] = []
    try:
        _mk_conv(b, encrypted=False)
        with _Patched(_read_conversation_with_kconv=lambda *x, **k: dict(CONTENT)):
            o = _read(a, b); seen.append((o["access"], o["authorization"]))
        _mk_conv(b, encrypted=True)
        with _Patched(_get_encrypted_child_kconv=lambda *x, **k: KEY,
                      _read_conversation_with_kconv=lambda *x, **k: dict(CONTENT)):
            o = _read(a, b); seen.append((o["access"], o["authorization"]))
        with _Patched(_get_encrypted_child_kconv=lambda *x, **k: None,
                      _read_authorized_conversation_kconv=lambda *x, **k: KEY,
                      _read_conversation_with_kconv=lambda *x, **k: dict(CONTENT)):
            o = _read(a, b, resume=False); seen.append((o["access"], o["authorization"]))
            o = _read(a, b, resume=True); seen.append((o["access"], o["authorization"]))
        with _Patched(_get_encrypted_child_kconv=lambda *x, **k: None,
                      _read_authorized_conversation_kconv=lambda *x, **k: None,
                      _keystash=_FakeKeystash({f"kconv:access:{a}:{b}": KEY}),
                      _read_conversation_with_kconv=lambda *x, **k: dict(CONTENT)):
            o = _read(a, b); seen.append((o["access"], o["authorization"]))
    finally:
        _cleanup(a, b)
    assert len(set(seen)) == 5, f"五种情形必须两两可分，实际只有 {len(set(seen))} 种: {seen}"


def test_authorization_values_are_closed_set():
    """取值闭合：只有三个，且 note 表一一对应（防以后随手加值不配文案）。"""
    vals = {server.AUTHZ_NOT_REQUIRED, server.AUTHZ_PRE_EXISTING, server.AUTHZ_JUST_GRANTED}
    assert vals == {"not_required", "pre_existing", "just_granted"}
    assert set(server._AUTHZ_NOTE) == vals
    assert all(server._authz_note(v) for v in vals)
    assert server._authz_note("不存在的值") == ""


# ════════════════════════ 两轴合并 / K_agent 轴 ════════════════════════

def test_authz_strongest_prefers_user_involvement():
    """一次调用要两把钥时取"用户参与度最高"：just_granted > pre_existing > not_required。"""
    NR, PE, JG = server.AUTHZ_NOT_REQUIRED, server.AUTHZ_PRE_EXISTING, server.AUTHZ_JUST_GRANTED
    assert server._authz_strongest(NR, NR) == NR
    assert server._authz_strongest(NR, PE) == PE
    assert server._authz_strongest(PE, JG) == JG, "K_conv 以前记住的 + K_agent 本次刚批 → 算刚授权"
    assert server._authz_strongest(JG, NR) == JG
    assert server._authz_strongest() == NR


def test_kagent_status_maps_to_authorization():
    """K_agent 梯度的四个命中闸位各自映射到正确的授权时机。"""
    m = server._kagent_authz
    assert m("not_needed") == server.AUTHZ_NOT_REQUIRED
    assert m("resolved_same_agent") == server.AUTHZ_NOT_REQUIRED, "同 agent 复用没有用户参与"
    assert m("resolved_target_stash") == server.AUTHZ_NOT_REQUIRED, "目标自己的寄存钥不是授权"
    assert m("resolved_pre_existing") == server.AUTHZ_PRE_EXISTING
    assert m("resolved_just_granted") == server.AUTHZ_JUST_GRANTED
    # 细化后不再有裸 "resolved"；未知值保守回落 not_required（不会把"没授权"说成"刚授权"）
    assert m("resolved") == server.AUTHZ_NOT_REQUIRED


# ════════════════════════ 续起收口处盖章（覆盖所有被重跑的工具） ════════════════════════

class _FakeRedis:
    def __init__(self, store: Dict[str, str]):
        self.store = store

    def get(self, k: str) -> Optional[str]:
        return self.store.get(k)

    def set(self, k: str, v: str, ex: Optional[int] = None) -> None:
        self.store[k] = v

    def delete(self, k: str) -> None:
        self.store.pop(k, None)


_RESOLVED_AT = "2026-10-05T01:30:00"


def _resume(executed: Dict[str, Any], tool_name: str = "subagent_get_session") -> Dict[str, Any]:
    marker = {"kind": "conversation_access", "tool_call_id": "call_1",
              "tool_name": tool_name, "access_request_id": "AREQ1",
              "target_conversation_id": "targetD",
              "parsed_tool_args": {"session_id": "targetD"}}
    store = {conv_access_req_key(UID, "AREQ1"): json.dumps({
        "request_id": "AREQ1", "status": "approved", "resolved_at": _RESOLVED_AT,
        "requester_conversation_id": "reqconv", "target_conversation_id": "targetD",
    }, ensure_ascii=False)}

    async def _exec(call: Any, **kw: Any) -> Dict[str, Any]:
        return dict(executed)

    out = asyncio.run(resolve_pending_interaction(
        marker, None, user_id=UID, conversation_id="reqconv",
        redis_client=_FakeRedis(store), execute_tool_fn=_exec,
        tool_domains=["/tools"], client_ip="0.0.0.0", request_id="req",
        get_sensitive_review_key=lambda u, c, rid: f"sr:{u}:{c}:{rid}",
        get_ask_user_question_key=lambda u, c: f"aq:{u}:{c}",
    ))
    assert isinstance(out, dict)
    return out


def test_resume_stamps_just_granted_even_when_tool_said_pre_existing():
    """续起收口是**唯一确定**知道"用户刚批准"的地方 → 无条件盖章，盖过工具自己的推断。

    这一条是兜底的关键：被重跑的工具（发消息 / 起子对话 / 订阅）不是每条成功路径都自己接了
    authorization，收口盖章保证它们统统带上。
    """
    out = _resume({"success": True, "grade": "A", "access": "authorized_persisted",
                   "authorization": server.AUTHZ_PRE_EXISTING, "messages": []})
    assert out["authorization"] == server.AUTHZ_JUST_GRANTED
    assert out["authorized_at"] == _RESOLVED_AT


def test_resume_stamps_tools_that_never_set_the_field():
    """发消息路径的返回（原本连 access 都没有）照样被盖上章。"""
    out = _resume({"success": True, "agent_type": "flops", "session_id": "targetD",
                   "status": "spawned"}, tool_name="subagent_continue")
    assert out["authorization"] == server.AUTHZ_JUST_GRANTED
    assert out["authorized_at"] == _RESOLVED_AT


def test_resume_agent_hint_matches_the_field():
    """agent_hint 文案必须与字段一致——指名 authorization=just_granted 并否掉"本来就有权"。"""
    out = _resume({"success": True, "grade": "A", "access": "authorized_persisted", "messages": []})
    hint = out.get("agent_hint", "")
    assert "just_granted" in hint and "authorized_at" in hint
    assert "不是你本来就有权限" in hint
    assert "不要重复发起授权" in hint


def test_resume_expired_branch_not_stamped():
    """凭据失效分支是失败路径：不该被盖成"刚授权成功"。"""
    out = _resume({"success": False, "status": "authorization_expired", "error": "失效"})
    assert "authorization" not in out, "失败路径不进 authorization 轴（status 已足够判别）"
    assert "重新调用" in out.get("agent_hint", "")


# ════════════════════════ 订阅工具：正向判别字段 ════════════════════════

def _subscribe(me: str, target: str, action: str = "subscribe", **extra: Any) -> Dict[str, Any]:
    from agent.tools.registry import ToolContext
    args: Dict[str, Any] = {"action": action, "target_conversation_id": target}
    args.update(extra)
    ctx = ToolContext(user_id=UID, conversation_id=me,
                      function_name="conversation_subscription",
                      tool_domains=["/tools/subagent"])
    out = asyncio.run(server._u_conversation_subscription(args, ctx))
    assert isinstance(out, dict)
    return out


def test_subscribe_carries_subscription_and_authorization():
    """新建订阅 → subscription=created；明文目标 → authorization=not_required。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=False)
    try:
        out = _subscribe(a, b)
        assert out["subscription"] == "created" and out["subscribed"] is True
        assert out["access"] == "plaintext_own"
        assert out["authorization"] == server.AUTHZ_NOT_REQUIRED
        # 幂等再来一次：靠正向字段就能分辨，不必推断"某个键在不在"
        again = _subscribe(a, b)
        assert again["subscription"] == "already_active"
        assert again["subscription"] != out["subscription"]
    finally:
        from agent.conversation_system.store import (
            conversation_subscribers_key, conversation_subscriptions_key)
        r.delete(conversation_subscribers_key(UID, b), conversation_subscriptions_key(UID, a))
        _cleanup(a, b)


def test_unsubscribe_carries_subscription_discriminator():
    """退订 → subscription=removed；本来没订阅 → not_subscribed（旧 bool 字段保留不动）。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=False)
    try:
        _subscribe(a, b)
        off = _subscribe(a, b, action="unsubscribe")
        assert off["subscription"] == "removed"
        assert off["removed_subscription"] is True, "旧字段必须保留（向后兼容）"
        assert off["credentials_retained"] is True
        none = _subscribe(a, b, action="unsubscribe")
        assert none["subscription"] == "not_subscribed"
    finally:
        from agent.conversation_system.store import (
            conversation_subscribers_key, conversation_subscriptions_key)
        r.delete(conversation_subscribers_key(UID, b), conversation_subscriptions_key(UID, a))
        _cleanup(a, b)


def test_subscribe_persisted_credential_distinguishes_resume():
    """订阅加密目标且凭证已记住：续起（刚授权）与非续起（历史授权）必须可分。"""
    a, b = _cid(), _cid()
    _mk_conv(a); _mk_conv(b, encrypted=True)
    try:
        with _Patched(_get_encrypted_child_kconv=lambda *x, **k: None,
                      _read_authorized_conversation_kconv=lambda *x, **k: KEY,
                      _stash_spawner_keys_for_subagent=lambda *x, **k: False):
            pre = _subscribe(a, b)
            assert pre["authorization"] == server.AUTHZ_PRE_EXISTING
            assert pre["subscription"] == "created"
            # 清掉订阅再走续起态
            from agent.conversation_system.store import remove_conversation_subscription
            remove_conversation_subscription(r, UID, a, b)
            just = _subscribe(a, b, __resume_no_new_request=True)
            assert just["authorization"] == server.AUTHZ_JUST_GRANTED
        assert pre["access"] == just["access"] == "authorized_persisted", "旧字段仍然无法区分"
    finally:
        from agent.conversation_system.store import (
            conversation_subscribers_key, conversation_subscriptions_key)
        r.delete(conversation_subscribers_key(UID, b), conversation_subscriptions_key(UID, a))
        _cleanup(a, b)


# ════════════════════════ 旧字段零破坏 ════════════════════════

def test_legacy_fields_unchanged():
    """grade / access 的取值与条件一个没动（只是不再独自承担"有没有授权"的判断）。"""
    a, b = _cid(), _cid()
    _mk_conv(a)
    try:
        _mk_conv(b, encrypted=False)
        with _Patched(_read_conversation_with_kconv=lambda *x, **k: dict(CONTENT)):
            o = _read(a, b)
        assert (o["grade"], o["access"]) == ("A", "plaintext_own")
        # 内容字段不被新字段挤掉（**content 在判据字段之前展开）
        assert o["message_count"] == 6667 and o["title"] == "目标标题"
    finally:
        _cleanup(a, b)


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
