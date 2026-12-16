"""等待用户回应（chat_v2_awaiting_user / conversation_awaiting_user）真实集成与并发故障回归测试。"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import types
from typing import Any, Dict, List, Optional

import pytest
import redis
from fastapi.testclient import TestClient

import server
from agent.conversation_system import agent_run_crypto as arc
from agent.conversation_system import flops_runner
from agent.conversation_system import interrupt_helpers as ih
from agent.conversation_system import store as conv_store
from agent.conversation_system.protected_reply import RunAuthorization
from agent.tools.sensitive import decision as sens_dec
from agent.tools.sensitive.review import _get_ask_user_question_key, _get_sensitive_review_key
from infra import redis_clients
from infra.sqlite import get_conn


USER_ID = "u_awaiting_test"


def _reset_isolated_stores(r: Any) -> None:
    r.flushdb()
    conn = get_conn()
    conn.execute("DELETE FROM conversations WHERE user_id = ?", (USER_ID,))
    conn.commit()


def _seed_conv(
    redis_client: Any,
    cid: str,
    *,
    title: str = "Test Conv",
    messages: Optional[List[Dict[str, Any]]] = None,
    pending_user_interaction: Optional[Dict[str, Any]] = None,
    unread: bool = False,
    encrypted: bool = False,
    extra_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    msgs = list(messages if messages is not None else [{"role": "user", "content": "hi", "_msg_id": "m1"}])
    now = "2026-12-16T00:00:00+00:00"
    doc: Dict[str, Any] = {
        "id": cid,
        "user_id": USER_ID,
        "title": title,
        "encrypted": encrypted,
        "messages": msgs,
        "message_count": len(msgs),
        "created_at": now,
        "updated_at": now,
    }
    if pending_user_interaction is not None:
        doc["pending_user_interaction"] = pending_user_interaction
    if unread:
        doc["chat_v2_unread"] = True
    if extra_meta:
        doc.update(extra_meta)
    if encrypted:
        from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv

        tok = set_active_kconv(os.urandom(32))
        try:
            conv_store.save_merged_conversation(redis_client, f"conversation:{USER_ID}:{cid}", doc)
        finally:
            clear_active_kconv(tok)
    else:
        conv_store.save_merged_conversation(redis_client, f"conversation:{USER_ID}:{cid}", doc)
    redis_client.sadd(f"conversations:{USER_ID}", cid)
    return doc


@pytest.fixture
def awaiting_env(monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config):
    sock = getattr(pytestconfig, "_flops_test_redis_socket")
    with redis.Redis(unix_socket_path=sock, db=7, decode_responses=True) as r:
        _reset_isolated_stores(r)
        monkeypatch.setattr(server, "redis_client_user", r)
        monkeypatch.setattr(redis_clients, "redis_client_user", r)
        monkeypatch.setattr(server, "SUSPEND_RESUME_USER_INPUT", True)
        monkeypatch.setattr(flops_runner, "SUSPEND_RESUME_USER_INPUT", True)
        monkeypatch.setattr(server, "_chatv2_shutdown_event", None)

        store = server._RedisConversationStore(r)
        run_store = server.ChatV2RunStore(r)
        db = server.FlopsDatabase(r, merge_root_meta=server._merge_conv_meta_from_redis_meta_key)
        monkeypatch.setattr(server, "_conversation_store", store)
        monkeypatch.setattr(server, "_chatv2_store", run_store)
        monkeypatch.setattr(server, "_kernel_database", db)
        monkeypatch.setattr(server.runtime, "database", db)
        monkeypatch.setattr(server.runtime, "run_store", run_store)
        flops_runner.set_conversation_store(store)
        flops_runner.set_awaiting_user_notifier(server._inbox_sse_notify_conversation_awaiting_user)

        # 认证覆盖（避免依赖真实 JWT）
        server.app.dependency_overrides[server.get_current_user_id] = lambda: USER_ID
        client = TestClient(server.app)
        try:
            yield client, r
        finally:
            server.app.dependency_overrides.pop(server.get_current_user_id, None)
            _reset_isolated_stores(r)


def _capture_inbox_events(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []

    async def _fake_broadcast(user_id: str, line: str) -> None:
        if line.startswith("data: "):
            events.append({"user_id": user_id, **json.loads(line[6:].strip())})

    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", _fake_broadcast)
    return events


def test_four_structured_kinds_exclusions_and_open_does_not_clear(awaiting_env: Any, monkeypatch: pytest.MonkeyPatch):
    client, r = awaiting_env
    events = _capture_inbox_events(monkeypatch)

    # 1. sensitive_review (suspended)
    _seed_conv(
        r,
        "c_sr",
        unread=True,
        pending_user_interaction={
            "kind": "sensitive_review",
            "review_id": "rev_1",
            "tool_call_id": "tc1",
            "tool_name": "local_exec_command",
            "msg_count_at_suspend": 1,
        },
    )
    r.set(
        _get_sensitive_review_key(USER_ID, "c_sr", "rev_1"),
        json.dumps({"review_id": "rev_1", "status": "pending", "command": "rm -rf /tmp/x"}),
        ex=600,
    )

    # 2. ask_user_question (suspended)
    _seed_conv(
        r,
        "c_ask",
        pending_user_interaction={
            "kind": "ask_user_question",
            "tool_call_id": "tc2",
            "tool_name": "ask_user_question",
            "msg_count_at_suspend": 1,
        },
    )
    r.set(
        _get_ask_user_question_key(USER_ID, "c_ask"),
        json.dumps({"status": "pending", "questions": [{"header": "Q", "question": "Pick?"}]}),
        ex=600,
    )

    # 3. titles_authorization (suspended)
    _seed_conv(
        r,
        "c_titles",
        pending_user_interaction={
            "kind": "titles_authorization",
            "titles_request_id": "treq_1",
            "tool_call_id": "tc3",
            "msg_count_at_suspend": 1,
        },
    )
    r.set(
        ih.conv_titles_req_key(USER_ID, "treq_1"),
        json.dumps({"status": "pending", "requester_conversation_id": "c_titles", "target_ids": ["c_x"]}),
        ex=600,
    )

    # 4. conversation_access (suspended)
    _seed_conv(
        r,
        "c_access",
        pending_user_interaction={
            "kind": "conversation_access",
            "access_request_id": "areq_1",
            "tool_call_id": "tc4",
            "msg_count_at_suspend": 1,
        },
    )
    r.set(
        ih.conv_access_req_key(USER_ID, "areq_1"),
        json.dumps({
            "status": "pending",
            "requester_conversation_id": "c_access",
            "target_conversation_id": "c_target",
        }),
        ex=600,
    )

    # 5. running bridged ask_user_question (inflight, no suspended marker)
    _seed_conv(r, "c_bridged")
    server._chatv2_store.create_run("run_br", USER_ID, "c_bridged")
    r.set(
        _get_ask_user_question_key(USER_ID, "c_bridged"),
        json.dumps({"status": "pending", "run_id": "run_br", "created_at": "2026-12-16T00:00:01+00:00"}),
        ex=600,
    )
    ih.set_inflight_awaiting(
        r, USER_ID, "c_bridged", kind="ask_user_question", run_id="run_br", created_at="2026-12-16T00:00:01+00:00"
    )

    # 6. 排除普通文本提问 + 可选 reply_recommendations
    _seed_conv(
        r,
        "c_plain",
        messages=[
            {"role": "user", "content": "hi", "_msg_id": "m1"},
            {
                "role": "assistant",
                "content": "你想吃什么？",
                "_msg_id": "m2",
                "metadata": {"reply_recommendations": ["火锅", "拉面"]},
            },
        ],
    )

    resp = client.get("/api/conversations")
    assert resp.status_code == 200
    by_id = {c["id"]: c for c in resp.json()}
    assert by_id["c_sr"]["chat_v2_awaiting_user"] is True
    assert by_id["c_ask"]["chat_v2_awaiting_user"] is True
    assert by_id["c_titles"]["chat_v2_awaiting_user"] is True
    assert by_id["c_access"]["chat_v2_awaiting_user"] is True
    assert by_id["c_bridged"]["chat_v2_awaiting_user"] is True
    assert by_id["c_plain"]["chat_v2_awaiting_user"] is False

    # 打开会话（默认 mark_read=true）会清 chat_v2_unread，但绝不清 chat_v2_awaiting_user！
    detail = client.get("/api/conversations/c_sr")
    assert detail.status_code == 200
    assert detail.json()["chat_v2_awaiting_user"] is True
    meta_resp = client.get("/api/conversations/c_sr/meta")
    assert meta_resp.status_code == 200
    assert meta_resp.json()["chat_v2_awaiting_user"] is True
    meta_bridged = client.get("/api/conversations/c_bridged/meta")
    assert meta_bridged.status_code == 200
    assert meta_bridged.json()["chat_v2_awaiting_user"] is True

    after_open = {c["id"]: c for c in client.get("/api/conversations").json()}
    assert after_open["c_sr"]["chat_v2_unread"] is False
    assert after_open["c_sr"]["chat_v2_awaiting_user"] is True

    # 批准后清除 awaiting 并广播 resolved
    monkeypatch.setattr(server, "_spawn_user_interaction_resume_run", lambda *a, **kw: asyncio.sleep(0))
    dec = client.post("/api/conversations/c_sr/safety/decision", json={"review_id": "rev_1", "decision": "reject"})
    assert dec.status_code == 200
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_sr"
        and e.get("awaiting") is False
        and e.get("reason") == "resolved"
        for e in events
    )
    after_dec = {c["id"]: c for c in client.get("/api/conversations").json()}
    assert after_dec["c_sr"]["chat_v2_awaiting_user"] is False


def test_p1_1_transient_redis_mget_error_preserves_inflight_and_no_false_expired(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    client, r = awaiting_env
    _seed_conv(r, "c_live")
    server._chatv2_store.create_run("run_1", USER_ID, "c_live")
    aq_key = _get_ask_user_question_key(USER_ID, "c_live")
    r.set(aq_key, json.dumps({"status": "pending", "run_id": "run_1", "created_at": "t1"}), ex=600)
    ih.set_inflight_awaiting(r, USER_ID, "c_live", kind="ask_user_question", run_id="run_1", created_at="t1")

    orig_mget = r.mget

    def _boom_mget(keys: Any) -> Any:
        # 仅在查底层交互键时抛瞬态 Redis 异常
        if any("ask_user_question:" in str(k) for k in keys):
            raise ConnectionError("transient redis blip")
        return orig_mget(keys)

    monkeypatch.setattr(r, "mget", _boom_mget)

    # 1) raise_on_error=False：不得把异常当空结果删除活跃 inflight
    res_soft = ih.resolve_awaiting_user_for_conversations(
        r,
        USER_ID,
        suspended_candidates={},
        get_sensitive_review_key=_get_sensitive_review_key,
        get_ask_user_question_key=_get_ask_user_question_key,
        raise_on_error=False,
    )
    assert res_soft == {}
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_live") is not None

    # 2) raise_on_error=True：向上抛出以区分「未知」而非空集合
    with pytest.raises(ConnectionError):
        ih.resolve_awaiting_user_for_conversations(
            r,
            USER_ID,
            suspended_candidates={},
            get_sensitive_review_key=_get_sensitive_review_key,
            get_ask_user_question_key=_get_ask_user_question_key,
            raise_on_error=True,
        )
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_live") is not None

    # 3) 真实 SSE 周期对账遇到瞬态 MGET 失败：绝不广播 expired，且不删除 inflight
    monkeypatch.setattr(r, "mget", orig_mget)
    monkeypatch.setattr(server, "_INBOX_CLOUD_RECONCILE_SECONDS", 0.05)

    mget_calls = {"n": 0}

    def _flaky_mget(keys: Any) -> Any:
        if any("ask_user_question:" in str(k) for k in keys):
            mget_calls["n"] += 1
            if mget_calls["n"] >= 2:
                raise ConnectionError("transient reconcile blip")
        return orig_mget(keys)

    monkeypatch.setattr(r, "mget", _flaky_mget)

    async def _collect_reconcile_frames() -> List[Dict[str, Any]]:
        shutdown = asyncio.Event()
        monkeypatch.setattr(server, "_chatv2_shutdown_event", shutdown)
        resp = await server.conversations_inbox_stream(user_id=USER_ID)
        frames: List[Dict[str, Any]] = []

        async def _stop_later() -> None:
            await asyncio.sleep(0.18)
            shutdown.set()

        stopper = asyncio.create_task(_stop_later())
        try:
            async for chunk in resp.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                for line in text.splitlines():
                    if line.startswith("data: "):
                        frames.append(json.loads(line[6:]))
        finally:
            await stopper
        return frames

    frames = asyncio.run(_collect_reconcile_frames())
    snap_frames = [f for f in frames if f.get("type") == "inbox_snapshot"]
    assert snap_frames and snap_frames[0]["awaiting_user"] == {"c_live": True}
    assert mget_calls["n"] >= 2
    assert not any(
        f.get("type") == "conversation_awaiting_user" and f.get("awaiting") is False
        for f in frames
    )
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_live") is not None


def test_p1_2_incomplete_inbox_snapshot_emits_null_and_recovers(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    _client, r = awaiting_env
    _seed_conv(r, "c_recover")
    server._chatv2_store.create_run("r1", USER_ID, "c_recover")
    r.set(
        _get_ask_user_question_key(USER_ID, "c_recover"),
        json.dumps({"status": "pending", "run_id": "r1", "created_at": "t1"}),
        ex=600,
    )
    ih.set_inflight_awaiting(r, USER_ID, "c_recover", kind="ask_user_question", run_id="r1", created_at="t1")

    orig_mget = r.mget
    state = {"fail_first": True}

    def _fail_once(keys: Any) -> Any:
        if state["fail_first"] and any("ask_user_question:" in str(k) for k in keys):
            state["fail_first"] = False
            raise ConnectionError("redis temporarily down")
        return orig_mget(keys)

    monkeypatch.setattr(r, "mget", _fail_once)
    monkeypatch.setattr(server, "_INBOX_CLOUD_RECONCILE_SECONDS", 0.05)

    async def _run_stream() -> List[Dict[str, Any]]:
        shutdown = asyncio.Event()
        monkeypatch.setattr(server, "_chatv2_shutdown_event", shutdown)
        resp = await server.conversations_inbox_stream(user_id=USER_ID)
        frames: List[Dict[str, Any]] = []

        async def _stop_later() -> None:
            await asyncio.sleep(0.18)
            shutdown.set()

        stopper = asyncio.create_task(_stop_later())
        try:
            async for chunk in resp.body_iterator:
                text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                for line in text.splitlines():
                    if line.startswith("data: "):
                        frames.append(json.loads(line[6:]))
        finally:
            await stopper
        return frames

    frames = asyncio.run(_run_stream())
    snaps = [f for f in frames if f.get("type") == "inbox_snapshot"]
    assert len(snaps) >= 2
    # 首帧不完整：awaiting_user 必须是 None（JSON null），绝不是 {}
    assert snaps[0]["awaiting_user"] is None
    # base_incomplete 触发重拉后恢复为完整快照
    assert snaps[1]["awaiting_user"] == {"c_recover": True}


def test_p1_3_regenerate_and_continue_agent_clear_pending_interaction(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    client, r = awaiting_env
    events = _capture_inbox_events(monkeypatch)

    # 1) regenerate 路径
    _seed_conv(
        r,
        "c_regen",
        messages=[
            {"role": "user", "content": "run cmd", "_msg_id": "m1"},
            {"role": "assistant", "content": "calling tool", "_msg_id": "m2"},
        ],
        pending_user_interaction={
            "kind": "sensitive_review",
            "review_id": "rev_regen",
            "tool_call_id": "tc_regen",
            "msg_count_at_suspend": 2,
        },
    )
    sr_key = _get_sensitive_review_key(USER_ID, "c_regen", "rev_regen")
    r.set(sr_key, json.dumps({"review_id": "rev_regen", "status": "pending", "command": "rm x"}), ex=600)

    # 验证初始为 awaiting=True
    assert client.get("/api/conversations/c_regen/meta").json()["chat_v2_awaiting_user"] is True

    # 触发真实 _clear_superseded_pending_interaction + _chat_stream regenerate 集成
    session = asyncio.run(server.runtime.load_session("c_regen", owner_id=USER_ID))
    assert session is not None
    # 模拟 _chat_stream regenerate 回滚后调用
    cleared_marker = asyncio.run(
        server._clear_superseded_pending_interaction(
            USER_ID, "c_regen", reason="superseded_by_regenerate", session=session,
        )
    )
    assert cleared_marker is not None and cleared_marker["review_id"] == "rev_regen"
    assert "pending_user_interaction" not in session.meta
    assert r.get(sr_key) is None
    assert client.get("/api/conversations/c_regen/meta").json()["chat_v2_awaiting_user"] is False

    # 同时通过真实 /api/chat?regenerate=true 校验端到端经过 _chat_stream regenerate 分支
    _seed_conv(
        r,
        "c_regen_http",
        messages=[
            {"role": "user", "content": "first prompt", "_msg_id": "u1"},
            {"role": "assistant", "content": "partial", "_msg_id": "a1"},
        ],
        pending_user_interaction={
            "kind": "ask_user_question",
            "tool_call_id": "tc_aq",
            "created_at": "2026-12-16T00:00:00+00:00",
            "msg_count_at_suspend": 2,
        },
    )
    aq_key = _get_ask_user_question_key(USER_ID, "c_regen_http")
    r.set(aq_key, json.dumps({"status": "pending", "created_at": "2026-12-16T00:00:00+00:00"}), ex=600)

    # 阻断真实 LLM 执行，只验证 _chat_stream 进入 regenerate 并在 run 启动前清掉旧挂起
    async def _noop_spawn(*args: Any, **kwargs: Any) -> Any:
        return None

    monkeypatch.setattr(server, "_chat_v2_spawn_run", _noop_spawn, raising=False)
    res_regen = client.post(
        "/api/conversations/c_regen_http/chat_v2",
        json={"regenerate": True},
    )
    assert res_regen.status_code != 400, res_regen.text
    assert r.get(aq_key) is None
    assert server._get_pending_user_interaction(USER_ID, "c_regen_http") is None
    assert client.get("/api/conversations/c_regen_http/meta").json()["chat_v2_awaiting_user"] is False
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_regen_http"
        and e.get("awaiting") is False
        and e.get("reason") == "superseded"
        for e in events
    )

    # 2) continue_agent 路径（真实 /api/conversations/{cid}/chat_v2 continue_agent=true）
    _seed_conv(
        r,
        "c_cont_http",
        messages=[
            {"role": "user", "content": "go", "_msg_id": "u1"},
            {"role": "assistant", "content": "stopped " + flops_runner.CHAT_INTERRUPT_MARK, "_msg_id": "a1"},
        ],
        pending_user_interaction={
            "kind": "sensitive_review",
            "review_id": "rev_cont",
            "tool_call_id": "tc_cont",
            "msg_count_at_suspend": 2,
        },
    )
    sr_cont = _get_sensitive_review_key(USER_ID, "c_cont_http", "rev_cont")
    r.set(sr_cont, json.dumps({"review_id": "rev_cont", "status": "pending"}), ex=600)
    assert client.get("/api/conversations/c_cont_http/meta").json()["chat_v2_awaiting_user"] is True

    res_cont = client.post(
        "/api/conversations/c_cont_http/chat_v2",
        json={"continue_agent": True},
    )
    assert res_cont.status_code != 400, res_cont.text
    assert r.get(sr_cont) is None
    assert server._get_pending_user_interaction(USER_ID, "c_cont_http") is None
    assert client.get("/api/conversations/c_cont_http/meta").json()["chat_v2_awaiting_user"] is False
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_cont_http"
        and e.get("awaiting") is False
        and e.get("reason") == "superseded"
        for e in events
    )

    # 3) _on_session_run_cleared 清理同 run_id 的 inflight 并广播 awaiting=False
    _seed_conv(r, "c_run_end")
    r.set(_get_ask_user_question_key(USER_ID, "c_run_end"), json.dumps({"status": "answered"}), ex=600)
    ih.set_inflight_awaiting(r, USER_ID, "c_run_end", kind="ask_user_question", run_id="run_end_1")

    async def _trigger_run_cleared() -> None:
        sess = types.SimpleNamespace(owner_id=USER_ID, session_id="c_run_end")
        server._on_session_run_cleared(sess, "run_end_1", "finished")
        await asyncio.sleep(0.02)

    asyncio.run(_trigger_run_cleared())
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_run_end") is None
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_run_end"
        and e.get("awaiting") is False
        for e in events
    )


def test_p2_5_stale_404_does_not_clear_concurrent_active_wait(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    client, r = awaiting_env
    events = _capture_inbox_events(monkeypatch)
    _seed_conv(r, "c_race")

    # 活跃等待是 rev_new（blocking sensitive_review）
    server._chatv2_store.create_run("run_2", USER_ID, "c_race")
    rev_new_key = _get_sensitive_review_key(USER_ID, "c_race", "rev_new")
    r.set(rev_new_key, json.dumps({"review_id": "rev_new", "status": "pending", "run_id": "run_2"}), ex=600)
    ih.set_inflight_awaiting(
        r, USER_ID, "c_race", kind="sensitive_review", review_id="rev_new", run_id="run_2", created_at="t2"
    )

    # 1) 旧 review_id 迟到请求返回 404，但绝不能删掉 rev_new 的 inflight，也不得发 awaiting=False
    r_stale = client.post(
        "/api/conversations/c_race/safety/decision",
        json={"review_id": "rev_old_expired", "decision": "approve"},
    )
    assert r_stale.status_code == 404
    raw_inf = r.hget(ih.inflight_awaiting_key(USER_ID), "c_race")
    assert raw_inf is not None and json.loads(raw_inf)["review_id"] == "rev_new"
    assert not any(
        e.get("type") == "conversation_awaiting_user" and e.get("conversation_id") == "c_race"
        for e in events
    )

    # 2) 旧 ask/answer 迟到请求返回 404，同样绝不能误删活跃的 sensitive_review
    r_ask_404 = client.post(
        "/api/conversations/c_race/ask/answer",
        json={"answers": [{"question": "Q", "answer": "A"}]},
    )
    assert r_ask_404.status_code == 404
    raw_inf2 = r.hget(ih.inflight_awaiting_key(USER_ID), "c_race")
    assert raw_inf2 is not None and json.loads(raw_inf2)["review_id"] == "rev_new"
    assert not any(
        e.get("type") == "conversation_awaiting_user" and e.get("conversation_id") == "c_race"
        for e in events
    )


def test_p2_6_atomic_inflight_and_block_wait_ownership_concurrency(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    _client, r = awaiting_env
    events = _capture_inbox_events(monkeypatch)
    _seed_conv(r, "c_conc")

    # 1) 并发 TOCTOU：旧 run_1 尝试清 inflight 时新 run_2 已接管，绝不能误删 run_2
    ih.set_inflight_awaiting(
        r, USER_ID, "c_conc", kind="ask_user_question", run_id="run_1", created_at="t1"
    )
    ih.set_inflight_awaiting(
        r, USER_ID, "c_conc", kind="ask_user_question", run_id="run_2", created_at="t2"
    )
    assert ih.clear_inflight_awaiting(
        r, USER_ID, "c_conc", run_id="run_1", kind="ask_user_question", created_at="t1"
    ) is False
    cur = json.loads(r.hget(ih.inflight_awaiting_key(USER_ID), "c_conc"))
    assert cur["run_id"] == "run_2"

    # 多线程竞争：一方不断覆写 run_new，另一方并发用 run_old 清，run_new 永不被误删
    errors: List[Exception] = []

    def _writer() -> None:
        try:
            for i in range(40):
                ih.set_inflight_awaiting(
                    r, USER_ID, "c_conc", kind="ask_user_question", run_id="run_2", created_at=f"t2_{i}"
                )
        except Exception as exc:
            errors.append(exc)

    def _stale_cleaner() -> None:
        try:
            for _ in range(40):
                removed = ih.clear_inflight_awaiting(
                    r, USER_ID, "c_conc", run_id="run_1", kind="ask_user_question"
                )
                assert removed is False
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_writer)
    t2 = threading.Thread(target=_stale_cleaner)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert not errors
    assert json.loads(r.hget(ih.inflight_awaiting_key(USER_ID), "c_conc"))["run_id"] == "run_2"

    # 2) 真实 FlopsRunner._block_wait("ask")：旧 run_1 超时退出时，新 run_2 已写新 ask key 与新 inflight
    # 旧 run_1 绝不能删掉 run_2 的 ask key，也绝不能清 run_2 的 inflight 或发 awaiting=False！
    aq_key = _get_ask_user_question_key(USER_ID, "c_conc")
    r.set(aq_key, json.dumps({"status": "pending", "run_id": "run_2", "created_at": "t2"}), ex=600)
    ih.set_inflight_awaiting(
        r, USER_ID, "c_conc", kind="ask_user_question", run_id="run_2", created_at="t2"
    )

    dummy_runner = types.SimpleNamespace(
        user_id=USER_ID,
        conversation_id="c_conc",
        chat_run_id="run_1",
        aq_created_at="t1",
        ask_poll=None,
        ask_timeout=0.01,
        ask_poll_interval=0.01,
        ask_timeout_result={"success": False, "status": "timeout"},
    )

    async def _run_stale_wait() -> None:
        async for _frame, _res in flops_runner.FlopsRunner._block_wait(dummy_runner, "ask"):  # type: ignore[arg-type]
            pass
        await asyncio.sleep(0.02)

    asyncio.run(_run_stale_wait())
    # run_2 的 ask key 和 inflight 必须完整保留！
    assert json.loads(r.get(aq_key))["run_id"] == "run_2"
    assert json.loads(r.hget(ih.inflight_awaiting_key(USER_ID), "c_conc"))["run_id"] == "run_2"
    # 3) WATCH/MULTI/EXEC 回退路径（当测试替身不支持 EVAL 时仍保持原子身份校验）
    class _NoEvalProxy:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def eval(self, *_a: Any, **_kw: Any) -> Any:
            raise NotImplementedError("lua disabled")

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    no_eval_r = _NoEvalProxy(r)
    assert ih.clear_inflight_awaiting(
        no_eval_r, USER_ID, "c_conc", run_id="run_1", kind="ask_user_question"
    ) is False
    assert ih.delete_pending_interaction_key_if_owned(
        no_eval_r, aq_key, expected_run_id="run_1"
    ) is False
    assert ih.delete_pending_interaction_key_if_owned(
        no_eval_r, aq_key, expected_run_id="run_2", expected_created_at="t2"
    ) is True
    assert r.get(aq_key) is None
    assert ih.clear_inflight_awaiting(
        no_eval_r, USER_ID, "c_conc", run_id="run_2", kind="ask_user_question", created_at="t2"
    ) is True
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_conc") is None


def test_p2_7_blocking_sensitive_review_timeout_cleans_key_and_emits_expired(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    _client, r = awaiting_env
    events = _capture_inbox_events(monkeypatch)
    monkeypatch.setattr(server, "SUSPEND_RESUME_USER_INPUT", False)
    monkeypatch.setattr(flops_runner, "SUSPEND_RESUME_USER_INPUT", False)

    _seed_conv(r, "c_block_sr")
    rev_id = "rev_block_timeout"
    sr_key = _get_sensitive_review_key(USER_ID, "c_block_sr", rev_id)
    r.set(
        sr_key,
        json.dumps({"review_id": rev_id, "status": "pending", "run_id": "run_blk", "created_at": "ts_blk"}),
        ex=600,
    )
    ih.set_inflight_awaiting(
        r, USER_ID, "c_block_sr", kind="sensitive_review", review_id=rev_id, run_id="run_blk", created_at="ts_blk"
    )

    async def _fake_safety_poll() -> Dict[str, Any]:
        # 复现真实 _safety_poll 返回 _sens_dec.timeout_result(...)（review_status="timeout"）
        return sens_dec.timeout_result({"decision": "need_confirm_after_warning"})

    dummy_runner = types.SimpleNamespace(
        user_id=USER_ID,
        conversation_id="c_block_sr",
        chat_run_id="run_blk",
        safety_review_id=rev_id,
        safety_review_created_at="ts_blk",
        safety_poll=_fake_safety_poll,
        safety_timeout=5.0,
        safety_poll_interval=0.01,
    )

    async def _drive_wait() -> None:
        async for _frame, _res in flops_runner.FlopsRunner._block_wait(dummy_runner, "safety"):  # type: ignore[arg-type]
            pass
        await asyncio.sleep(0.02)

    asyncio.run(_drive_wait())

    # 1) 底层 pending key 被原子清理（无 420s 幽灵等待态）
    assert r.get(sr_key) is None
    # 2) inflight 清理
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_block_sr") is None
    # 3) 广播 reason 必须是 "expired"，绝不是 "resolved"
    matching = [
        e for e in events
        if e.get("type") == "conversation_awaiting_user" and e.get("conversation_id") == "c_block_sr"
    ]
    assert len(matching) == 1
    assert matching[0]["awaiting"] is False
    assert matching[0]["reason"] == "expired"


def test_p2_8_cascade_delete_and_cold_recovery_and_sealed_encrypted_interactions(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    client, r = awaiting_env
    events = _capture_inbox_events(monkeypatch)

    # 1) 级联删除父会话 + 未升级加密子会话：父子均清理 inflight 且均广播 deleted
    _seed_conv(r, "c_parent", encrypted=True)
    _seed_conv(
        r,
        "c_child",
        encrypted=True,
        extra_meta={"k_conv_parent": "c_parent", "k_conv_source": "parent_meta"},
    )
    r.sadd(server.subagent_children_index_key(USER_ID, "c_parent"), "c_child")
    ih.set_inflight_awaiting(r, USER_ID, "c_parent", kind="ask_user_question", run_id="rp")
    ih.set_inflight_awaiting(r, USER_ID, "c_child", kind="ask_user_question", run_id="rc")

    del_resp = client.delete("/api/conversations/c_parent?cascade=true")
    assert del_resp.status_code == 200
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_parent") is None
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_child") is None
    deleted_ids = {
        e["conversation_id"]
        for e in events
        if e.get("type") == "conversation_awaiting_user"
        and e.get("awaiting") is False
        and e.get("reason") == "deleted"
    }
    assert {"c_parent", "c_child"}.issubset(deleted_ids)

    # 2) 冷恢复（Redis 根 key 被驱逐，仅 SQLite 留存 pending_user_interaction + Redis 底层交互 key 仍在）
    _seed_conv(
        r,
        "c_cold",
        pending_user_interaction={
            "kind": "ask_user_question",
            "tool_call_id": "tc_cold",
            "msg_count_at_suspend": 1,
        },
    )
    r.set(_get_ask_user_question_key(USER_ID, "c_cold"), json.dumps({"status": "pending"}), ex=600)
    # 模拟 Redis 根 key 驱逐
    r.delete(f"conversation:{USER_ID}:c_cold")
    snap = server._compute_awaiting_user_snapshot(USER_ID, include_sqlite_fallback=True, raise_on_error=True)
    assert snap.get("c_cold") is True

    # 3) 加密对话封包（seal_interaction）：无明文密钥下仍可准确判定四类等待态且零明文泄漏
    monkeypatch.setattr(RunAuthorization, "authorized", lambda self, _r: True)
    scope = arc.AgentRunCrypto(
        RunAuthorization(USER_ID, "c_enc_all", ("agent_1", 1, 1)),
        "run_enc",
        os.urandom(32),
    )

    secret_q = "TOP_SECRET_QUESTION_999"
    secret_cmd = "TOP_SECRET_COMMAND_888"

    sealed_aq_marker = arc.seal_interaction(
        {"kind": "ask_user_question", "tool_call_id": "tc_ea", "questions": [{"question": secret_q}], "msg_count_at_suspend": 1},
        "suspend",
        scope,
    )
    sealed_aq_rec = arc.seal_interaction(
        {"status": "pending", "run_id": "run_enc", "questions": [{"question": secret_q}], "created_at": "t_enc"},
        "questions",
        scope,
    )
    assert secret_q not in json.dumps(sealed_aq_marker)
    assert secret_q not in json.dumps(sealed_aq_rec)

    sealed_titles_marker = arc.seal_interaction(
        {"kind": "titles_authorization", "titles_request_id": "tr_enc", "tool_call_id": "tc_et", "secret_note": "S_TITLE", "msg_count_at_suspend": 1},
        "suspend",
        scope,
    )
    assert sealed_titles_marker["titles_request_id"] == "tr_enc"
    assert "S_TITLE" not in json.dumps(sealed_titles_marker)

    sealed_access_marker = arc.seal_interaction(
        {"kind": "conversation_access", "access_request_id": "ar_enc", "tool_call_id": "tc_ec", "secret_note": "S_ACCESS", "msg_count_at_suspend": 1},
        "suspend",
        scope,
    )
    assert sealed_access_marker["access_request_id"] == "ar_enc"
    assert "S_ACCESS" not in json.dumps(sealed_access_marker)

    sealed_sr_rec = arc.seal_interaction(
        {"status": "pending", "review_id": "rev_enc", "run_id": "run_enc", "command": secret_cmd},
        "review:rev_enc",
        scope,
    )
    assert secret_cmd not in json.dumps(sealed_sr_rec)

    _seed_conv(r, "c_enc_aq", encrypted=True, pending_user_interaction=sealed_aq_marker)
    r.set(_get_ask_user_question_key(USER_ID, "c_enc_aq"), json.dumps(sealed_aq_rec), ex=600)

    _seed_conv(r, "c_enc_titles", encrypted=True, pending_user_interaction=sealed_titles_marker)
    r.set(ih.conv_titles_req_key(USER_ID, "tr_enc"), json.dumps({"status": "pending"}), ex=600)

    _seed_conv(r, "c_enc_access", encrypted=True, pending_user_interaction=sealed_access_marker)
    r.set(ih.conv_access_req_key(USER_ID, "ar_enc"), json.dumps({"status": "pending"}), ex=600)

    _seed_conv(r, "c_enc_sr", encrypted=True)
    server._chatv2_store.create_run("run_enc", USER_ID, "c_enc_sr")
    r.set(_get_sensitive_review_key(USER_ID, "c_enc_sr", "rev_enc"), json.dumps(sealed_sr_rec), ex=600)
    ih.set_inflight_awaiting(r, USER_ID, "c_enc_sr", kind="sensitive_review", review_id="rev_enc", run_id="run_enc")

    # 在完全无 K_conv / K_agent 上下文下查询列表与 meta
    enc_resp = client.get("/api/conversations")
    assert enc_resp.status_code == 200
    raw_text = enc_resp.text
    assert secret_q not in raw_text
    assert secret_cmd not in raw_text
    enc_by_id = {c["id"]: c for c in enc_resp.json()}
    assert enc_by_id["c_enc_aq"]["chat_v2_awaiting_user"] is True
    assert enc_by_id["c_enc_titles"]["chat_v2_awaiting_user"] is True
    assert enc_by_id["c_enc_access"]["chat_v2_awaiting_user"] is True
    assert enc_by_id["c_enc_sr"]["chat_v2_awaiting_user"] is True
    # 加密封包的 ask/sr 的 GET /meta 同样返回 chat_v2_awaiting_user=True 且零明文泄漏
    meta_enc_aq = client.get("/api/conversations/c_enc_aq/meta")
    assert meta_enc_aq.status_code == 200
    assert meta_enc_aq.json()["chat_v2_awaiting_user"] is True
    assert secret_q not in meta_enc_aq.text


def test_dead_run_inflight_self_heal_and_transient_liveness_error_protection(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    """P1-1 二轮复验核心回归：
    - 进程崩溃 / 死 run 的 inflight_awaiting（桥接 ask / 阻塞 safety）必须自愈回收，不留 40 分钟幽灵图标；
    - Redis 瞬断导致 run 判活未知（None）时，绝不可误删活跃 inflight，也不得在 SSE 中误报 expired。
    """
    client, r = awaiting_env
    _seed_conv(r, "c_dead_br")
    aq_key = _get_ask_user_question_key(USER_ID, "c_dead_br")
    r.set(aq_key, json.dumps({"status": "pending", "run_id": "run_dead_1", "created_at": "t_d1"}), ex=2400)
    ih.set_inflight_awaiting(
        r, USER_ID, "c_dead_br", kind="ask_user_question", run_id="run_dead_1", created_at="t_d1"
    )

    # 1) 活 run 时四处一致返回 True
    server._chatv2_store.create_run("run_dead_1", USER_ID, "c_dead_br")
    assert {c["id"]: c["chat_v2_awaiting_user"] for c in client.get("/api/conversations").json()}["c_dead_br"] is True
    assert client.get("/api/conversations/c_dead_br/meta").json()["chat_v2_awaiting_user"] is True
    assert client.get("/api/conversations/c_dead_br").json()["chat_v2_awaiting_user"] is True

    # 2) Redis 瞬断导致 run 判活抛异常 → 状态未知（None），绝不删 inflight 与底层键！
    orig_get_meta = server._chatv2_store.get_meta
    monkeypatch.setattr(server._chatv2_store, "get_meta", lambda _rid: (_ for _ in ()).throw(ConnectionError("redis blip")))
    assert server._chat_v2_run_is_live_checked("run_dead_1") is None
    assert server._is_conversation_awaiting_user_checked(USER_ID, "c_dead_br") is None
    with pytest.raises(RuntimeError):
        server._compute_awaiting_user_snapshot(USER_ID, raise_on_error=True)
    # 软模式（列表）同样绝不误删 inflight 或底层 ask 键
    assert server._compute_awaiting_user_snapshot(USER_ID, raise_on_error=False) == {}
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_dead_br") is not None
    assert r.get(aq_key) is not None

    # 3) 恢复 Redis，但 run 已死（mark_finished("failed") / SIGKILL 崩溃）→ 自动回收 inflight 与孤儿 ask 键
    monkeypatch.setattr(server._chatv2_store, "get_meta", orig_get_meta)
    server._chatv2_store.mark_finished("run_dead_1", "failed")
    assert server._chat_v2_run_is_live_checked("run_dead_1") is False

    by_id = {c["id"]: c["chat_v2_awaiting_user"] for c in client.get("/api/conversations").json()}
    assert by_id["c_dead_br"] is False
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_dead_br") is None
    assert r.get(aq_key) is None
    assert client.get("/api/conversations/c_dead_br/meta").json()["chat_v2_awaiting_user"] is False
    assert client.get("/api/conversations/c_dead_br").json()["chat_v2_awaiting_user"] is False

    # 4) 进程重启标记 interrupted_by_reload 同样视为阻塞协程已死并自愈回收
    server._chatv2_store.create_run("run_reload_1", USER_ID, "c_dead_br")
    r.hset("chatv2:run:run_reload_1:meta", "status", "interrupted_by_reload")
    r.set(aq_key, json.dumps({"status": "pending", "run_id": "run_reload_1", "created_at": "t_r1"}), ex=2400)
    ih.set_inflight_awaiting(
        r, USER_ID, "c_dead_br", kind="ask_user_question", run_id="run_reload_1", created_at="t_r1"
    )
    assert server._compute_awaiting_user_snapshot(USER_ID, raise_on_error=True) == {}
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_dead_br") is None
    assert r.get(aq_key) is None


def test_real_cancel_endpoint_clears_active_and_dead_orphan_inflight(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    client, r = awaiting_env
    events = _capture_inbox_events(monkeypatch)
    _seed_conv(r, "c_cancel_live")
    server._chatv2_store.create_run("run_cancel_1", USER_ID, "c_cancel_live")
    r.set(
        _get_ask_user_question_key(USER_ID, "c_cancel_live"),
        json.dumps({"status": "pending", "run_id": "run_cancel_1", "created_at": "tc1"}),
        ex=600,
    )
    ih.set_inflight_awaiting(
        r, USER_ID, "c_cancel_live", kind="ask_user_question", run_id="run_cancel_1", created_at="tc1"
    )

    async def _fake_cancel_exec(_u: str, _c: str) -> int:
        return 0

    async def _fake_abort_live(_u: str, _c: str, set_cancel_signal: bool = True) -> Dict[str, Any]:
        server._chatv2_store.mark_finished("run_cancel_1", "stopped")
        return {"stopped": True, "run_id": "run_cancel_1", "had_in_process_run": True}

    monkeypatch.setattr(server, "_executor_cancel_inflight_for_conversation", _fake_cancel_exec)
    monkeypatch.setattr(server, "_chat_v2_abort_active_run", _fake_abort_live)

    resp = client.post("/api/conversations/c_cancel_live/cancel", json={})
    assert resp.status_code == 200
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_cancel_live") is None
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_cancel_live"
        and e.get("awaiting") is False
        and e.get("reason") == "cancelled"
        for e in events
    )

    # 无 active run_id 时（例如指针已被清，但残留死 run inflight 孤儿），真实 /cancel 同样自愈并广播 cancelled
    events.clear()
    _seed_conv(r, "c_cancel_orphan")
    r.set(
        _get_ask_user_question_key(USER_ID, "c_cancel_orphan"),
        json.dumps({"status": "pending", "run_id": "run_dead_orphan", "created_at": "to1"}),
        ex=600,
    )
    ih.set_inflight_awaiting(
        r, USER_ID, "c_cancel_orphan", kind="ask_user_question", run_id="run_dead_orphan", created_at="to1"
    )

    async def _fake_abort_none(_u: str, _c: str, set_cancel_signal: bool = True) -> Dict[str, Any]:
        return {"stopped": False, "run_id": None, "had_in_process_run": False}

    monkeypatch.setattr(server, "_chat_v2_abort_active_run", _fake_abort_none)
    resp2 = client.post("/api/conversations/c_cancel_orphan/cancel", json={})
    assert resp2.status_code == 200
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_cancel_orphan") is None
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_cancel_orphan"
        and e.get("awaiting") is False
        and e.get("reason") == "cancelled"
        for e in events
    )

    # 孤儿探查 hget 遇到 Redis 瞬断：绝不抛 500，也绝不误广播 awaiting=False（未知不伪称已清除）
    events.clear()
    _seed_conv(r, "c_cancel_hget_err")
    ih.set_inflight_awaiting(
        r, USER_ID, "c_cancel_hget_err", kind="ask_user_question", run_id="run_maybe_live", created_at="te1"
    )
    orig_hget = r.hget

    def _flaky_hget(k: Any, f: Any) -> Any:
        if str(k) == ih.inflight_awaiting_key(USER_ID) and str(f) == "c_cancel_hget_err":
            raise ConnectionError("simulated transient redis drop on cancel orphan hget")
        return orig_hget(k, f)

    monkeypatch.setattr(r, "hget", _flaky_hget)
    resp3 = client.post("/api/conversations/c_cancel_hget_err/cancel", json={})
    assert resp3.status_code == 200
    assert resp3.json()["ok"] is True
    assert not any(
        e.get("type") == "conversation_awaiting_user" and e.get("conversation_id") == "c_cancel_hget_err"
        for e in events
    )
    monkeypatch.setattr(r, "hget", orig_hget)
    assert r.hget(ih.inflight_awaiting_key(USER_ID), "c_cancel_hget_err") is not None


def test_new_user_message_and_send_queue_supersede_clear_pending_interaction(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    client, r = awaiting_env
    events = _capture_inbox_events(monkeypatch)

    # 1) 普通新用户消息 POST /chat_v2（走 else 分支）清除未答挂起确认并广播 superseded
    _seed_conv(
        r,
        "c_new_msg",
        messages=[{"role": "user", "content": "hi", "_msg_id": "u1"}],
        pending_user_interaction={
            "kind": "ask_user_question",
            "tool_call_id": "tc_nm",
            "created_at": "2026-12-16T00:00:00+00:00",
            "msg_count_at_suspend": 1,
        },
    )
    aq_nm = _get_ask_user_question_key(USER_ID, "c_new_msg")
    r.set(aq_nm, json.dumps({"status": "pending", "created_at": "2026-12-16T00:00:00+00:00"}), ex=600)
    assert client.get("/api/conversations/c_new_msg/meta").json()["chat_v2_awaiting_user"] is True

    async def _noop_spawn(*args: Any, **kwargs: Any) -> Any:
        return None

    monkeypatch.setattr(server, "_chat_v2_spawn_run", _noop_spawn, raising=False)
    # 走内部自调用直入 _chat_stream（或通过 chat_v2 普通消息），验证新消息作废旧挂起
    res = client.post(
        "/api/conversations/c_new_msg/chat_v2",
        json={"message": "skip that question, do something else"},
    )
    assert res.status_code != 400, res.text
    # 注意外部 chat_v2 可能入队 send_queue 并异步触发 drain；若走 send_queue，这里手动推进 drain 校验全链路
    from agent.conversation_system.data import inbound as _inbound

    if _inbound.pending(USER_ID, "c_new_msg"):
        async def _fake_chat_stream(*_a: Any, **_kw: Any) -> Any:
            return None

        monkeypatch.setattr(server, "_chat_stream", _fake_chat_stream)
        asyncio.run(server._spawn_send_queue_drain_run_unlocked(USER_ID, "c_new_msg"))

    assert r.get(aq_nm) is None
    assert server._get_pending_user_interaction(USER_ID, "c_new_msg") is None
    assert client.get("/api/conversations/c_new_msg/meta").json()["chat_v2_awaiting_user"] is False
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_new_msg"
        and e.get("awaiting") is False
        and e.get("reason") == "superseded"
        for e in events
    )


def test_abandoned_msg_count_and_cold_recovery_parity_across_list_detail_meta_and_snapshot(
    awaiting_env: Any
):
    """P2 #2 回归：列表、inbox_snapshot、GET 详情、GET /meta 在「已放弃」和「SQLite 冷恢复」下四处完全一致。"""
    client, r = awaiting_env

    # 场景 A：msg_count(3) > msg_count_at_suspend(1) → 已放弃，四处必须全为 False，且不投影过期确认卡
    _seed_conv(
        r,
        "c_abandoned",
        messages=[
            {"role": "user", "content": "1", "_msg_id": "m1"},
            {"role": "assistant", "content": "2", "_msg_id": "m2"},
            {"role": "user", "content": "3", "_msg_id": "m3"},
        ],
        pending_user_interaction={
            "kind": "sensitive_review",
            "review_id": "rev_ab",
            "tool_call_id": "tc_ab",
            "msg_count_at_suspend": 1,
        },
    )
    r.set(
        _get_sensitive_review_key(USER_ID, "c_abandoned", "rev_ab"),
        json.dumps({"review_id": "rev_ab", "status": "pending", "command": "rm /tmp/old"}),
        ex=600,
    )

    list_by_id = {c["id"]: c for c in client.get("/api/conversations").json()}
    snap = server._compute_awaiting_user_snapshot(USER_ID, raise_on_error=True)
    detail_ab = client.get("/api/conversations/c_abandoned").json()
    meta_ab = client.get("/api/conversations/c_abandoned/meta").json()

    assert list_by_id["c_abandoned"]["chat_v2_awaiting_user"] is False
    assert snap.get("c_abandoned") is None
    assert detail_ab["chat_v2_awaiting_user"] is False
    assert "pending_safety_review" not in detail_ab
    assert meta_ab["chat_v2_awaiting_user"] is False
    assert "pending_safety_review" not in meta_ab
    assert server._is_conversation_awaiting_user_checked(USER_ID, "c_abandoned") is False

    # 场景 B：SQLite 冷恢复（Redis 根键被驱逐，SQLite 留存 pending_user_interaction + Redis 底层键仍 pending）
    _seed_conv(
        r,
        "c_cold_parity",
        messages=[{"role": "user", "content": "only one", "_msg_id": "m1"}],
        pending_user_interaction={
            "kind": "ask_user_question",
            "tool_call_id": "tc_cp",
            "msg_count_at_suspend": 1,
        },
    )
    r.set(
        _get_ask_user_question_key(USER_ID, "c_cold_parity"),
        json.dumps({"status": "pending", "questions": [{"header": "H", "question": "Q?"}]}),
        ex=600,
    )
    # 模拟 Redis 根键被驱逐（SQLite 行与底层 ask key 均完好）
    r.delete(f"conversation:{USER_ID}:c_cold_parity")

    list_cold = {c["id"]: c for c in client.get("/api/conversations").json()}
    snap_cold = server._compute_awaiting_user_snapshot(USER_ID, raise_on_error=True)
    checked_cold = server._is_conversation_awaiting_user_checked(USER_ID, "c_cold_parity")
    meta_cold = client.get("/api/conversations/c_cold_parity/meta").json()
    # 重删根键再测 GET 全量（避免 meta 读回填掩盖冷恢复）
    r.delete(f"conversation:{USER_ID}:c_cold_parity")
    detail_cold = client.get("/api/conversations/c_cold_parity").json()

    assert list_cold["c_cold_parity"]["chat_v2_awaiting_user"] is True
    assert snap_cold.get("c_cold_parity") is True
    assert checked_cold is True
    assert meta_cold["chat_v2_awaiting_user"] is True
    assert detail_cold["chat_v2_awaiting_user"] is True


def test_real_staging_triggers_and_all_four_http_decision_endpoints(
    awaiting_env: Any, monkeypatch: pytest.MonkeyPatch
):
    """覆盖真实 staging 触发函数（stage_ask_user_question / stage_authorization_suspend /
    on_interaction_requested / stage_safety_review）与四类完整 HTTP 决策端点解决闭环。"""
    client, r = awaiting_env
    events = _capture_inbox_events(monkeypatch)
    monkeypatch.setattr(server, "_spawn_user_interaction_resume_run", lambda *a, **kw: asyncio.sleep(0))

    # 1) 真实 stage_ask_user_question（运行中桥接原地等待）+ POST /ask/answer 闭环
    _seed_conv(r, "c_stage_aq")
    server._chatv2_store.create_run("run_stage_aq", USER_ID, "c_stage_aq")

    async def _run_stage_aq() -> None:
        runner_stub = types.SimpleNamespace(
            user_id=USER_ID,
            conversation_id="c_stage_aq",
            chat_run_id="run_stage_aq",
            aq_questions=None,
            aq_created_at="",
            aq_events=[],
        )
        flops_runner.stage_ask_user_question(
            runner_stub,  # type: ignore[arg-type]
            0,
            [{"header": "Lang", "question": "Pick", "options": [{"label": "Py"}]}],
        )
        await asyncio.sleep(0.02)

    asyncio.run(_run_stage_aq())
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_stage_aq"
        and e.get("awaiting") is True
        and e.get("kind") == "ask_user_question"
        for e in events
    )
    assert client.get("/api/conversations/c_stage_aq/meta").json()["chat_v2_awaiting_user"] is True

    ans_resp = client.post(
        "/api/conversations/c_stage_aq/ask/answer",
        json={"answers": [{"header": "Lang", "question": "Pick", "answer": "Py"}]},
    )
    assert ans_resp.status_code == 200
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_stage_aq"
        and e.get("awaiting") is False
        and e.get("reason") == "resolved"
        for e in events
    )
    assert client.get("/api/conversations/c_stage_aq/meta").json()["chat_v2_awaiting_user"] is False

    # 2) 真实 stage_authorization_suspend + POST /access/titles_decision & POST /access/decision 闭环
    _seed_conv(r, "c_stage_titles")
    r.set(
        ih.conv_titles_req_key(USER_ID, "tr_live_1"),
        json.dumps({
            "status": "pending",
            "requester_conversation_id": "c_stage_titles",
            "target_ids": ["c_t1"],
            "base_conversations": [],
        }),
        ex=600,
    )

    async def _run_stage_auth() -> None:
        session = await server.runtime.load_session("c_stage_titles", owner_id=USER_ID)
        assert session is not None

        async def _noop_trunc(_tcid: str) -> None:
            return None

        runner_stub = types.SimpleNamespace(
            user_id=USER_ID,
            conversation_id="c_stage_titles",
            chat_run_id="run_tr_1",
            request_id="req_tr_1",
            runtime=server.runtime,
            session=session,
            _memory_snapshot=None,
            _bound_thinking_selection=lambda: None,
            _persist_suspend_truncation=_noop_trunc,
        )
        await flops_runner.stage_authorization_suspend(
            runner_stub,  # type: ignore[arg-type]
            0,
            [{"id": "tc_tr_1"}],
            {
                "kind": "titles_authorization",
                "titles_request_id": "tr_live_1",
                "tool_call_id": "tc_tr_1",
                "msg_count_at_suspend": 1,
            },
        )
        await asyncio.sleep(0.02)

    asyncio.run(_run_stage_auth())
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_stage_titles"
        and e.get("awaiting") is True
        and e.get("kind") == "titles_authorization"
        for e in events
    )
    assert client.get("/api/conversations/c_stage_titles/meta").json()["chat_v2_awaiting_user"] is True

    t_resp = client.post(
        "/api/conversations/c_stage_titles/access/titles_decision",
        json={"request_id": "tr_live_1", "decision": "reject"},
    )
    assert t_resp.status_code == 200
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_stage_titles"
        and e.get("awaiting") is False
        and e.get("kind") == "titles_authorization"
        and e.get("reason") == "resolved"
        for e in events
    )
    assert client.get("/api/conversations/c_stage_titles/meta").json()["chat_v2_awaiting_user"] is False

    # 3) conversation_access POST /access/decision 闭环
    _seed_conv(
        r,
        "c_stage_acc",
        pending_user_interaction={
            "kind": "conversation_access",
            "access_request_id": "ar_live_1",
            "tool_call_id": "tc_ar_1",
            "msg_count_at_suspend": 1,
        },
    )
    r.set(
        ih.conv_access_req_key(USER_ID, "ar_live_1"),
        json.dumps({
            "status": "pending",
            "requester_conversation_id": "c_stage_acc",
            "target_conversation_id": "c_other",
        }),
        ex=600,
    )
    assert client.get("/api/conversations/c_stage_acc/meta").json()["chat_v2_awaiting_user"] is True
    a_resp = client.post(
        "/api/conversations/c_stage_acc/access/decision",
        json={"request_id": "ar_live_1", "decision": "reject"},
    )
    assert a_resp.status_code == 200
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_stage_acc"
        and e.get("awaiting") is False
        and e.get("kind") == "conversation_access"
        and e.get("reason") == "resolved"
        for e in events
    )
    assert client.get("/api/conversations/c_stage_acc/meta").json()["chat_v2_awaiting_user"] is False

    # 4) 真实 POST /safety/decision 闭环（含 suspended sensitive_review）
    _seed_conv(
        r,
        "c_stage_sr",
        pending_user_interaction={
            "kind": "sensitive_review",
            "review_id": "rev_live_4",
            "tool_call_id": "tc_sr_4",
            "msg_count_at_suspend": 1,
        },
    )
    r.set(
        _get_sensitive_review_key(USER_ID, "c_stage_sr", "rev_live_4"),
        json.dumps({"review_id": "rev_live_4", "status": "pending", "command": "rm -rf /tmp/x"}),
        ex=600,
    )
    assert client.get("/api/conversations/c_stage_sr/meta").json()["chat_v2_awaiting_user"] is True
    sr_resp = client.post(
        "/api/conversations/c_stage_sr/safety/decision",
        json={"review_id": "rev_live_4", "decision": "reject"},
    )
    assert sr_resp.status_code == 200
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_stage_sr"
        and e.get("awaiting") is False
        and e.get("kind") == "sensitive_review"
        and e.get("reason") == "resolved"
        for e in events
    )
    assert client.get("/api/conversations/c_stage_sr/meta").json()["chat_v2_awaiting_user"] is False

    # 5) 真实 on_interaction_requested（挂起态选择题 staging）
    _seed_conv(r, "c_stage_on_req")
    events.clear()

    async def _run_on_req() -> None:
        stub = types.SimpleNamespace(
            user_id=USER_ID,
            conversation_id="c_stage_on_req",
            chat_run_id="run_on_req",
            _memory_snapshot=None,
            aq_questions=None,
            aq_created_at="",
        )
        req_obj = types.SimpleNamespace(
            kind="ask_user_question",
            payload={"questions": [{"header": "Q", "question": "Pick one?"}]},
        )
        await flops_runner.FlopsRunner.on_interaction_requested(stub, req_obj, None, 0)  # type: ignore[arg-type]
        await asyncio.sleep(0.02)

    asyncio.run(_run_on_req())
    assert any(
        e.get("type") == "conversation_awaiting_user"
        and e.get("conversation_id") == "c_stage_on_req"
        and e.get("awaiting") is True
        and e.get("kind") == "ask_user_question"
        and e.get("reason") == "suspended"
        for e in events
    )

    # 6) 404 分支遇到瞬态 Redis 异常（checked 返回 None）时，绝不误广播 awaiting=False
    events.clear()
    monkeypatch.setattr(server, "_is_conversation_awaiting_user_checked", lambda _u, _c: None)
    r404 = client.post(
        "/api/conversations/c_stage_acc/ask/answer",
        json={"answers": [{"question": "Q", "answer": "A"}]},
    )
    assert r404.status_code == 404
    assert not any(e.get("type") == "conversation_awaiting_user" for e in events)

    # 7) Lua cjson.null 防护：JSON 字段显式为 null 时不崩溃且严格按身份比对
    r.hset(
        ih.inflight_awaiting_key(USER_ID),
        "c_null_guard",
        json.dumps({"kind": "ask_user_question", "run_id": None, "review_id": None}),
    )
    assert ih.clear_inflight_awaiting(r, USER_ID, "c_null_guard", review_id="rev_other") is False
    assert ih.clear_inflight_awaiting(r, USER_ID, "c_null_guard", kind="ask_user_question") is True
    null_key = _get_ask_user_question_key(USER_ID, "c_null_guard")
    r.set(null_key, json.dumps({"status": None, "run_id": None, "created_at": None}), ex=60)
    assert ih.delete_pending_interaction_key_if_owned(r, null_key, expected_run_id="run_other") is False
    r.set(null_key, json.dumps({"status": "pending", "run_id": None, "created_at": None}), ex=60)
    assert ih.delete_pending_interaction_key_if_owned(r, null_key, expected_run_id="run_any") is True
    assert r.get(null_key) is None

