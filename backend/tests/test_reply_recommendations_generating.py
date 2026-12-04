"""Tests for server-side in-flight reply recommendation generating state."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest
import redis

from agent.conversation_system import protected_reply, reply_recommendations
from agent.conversation_system.data import completions
from agent.identity_system.storage import _agent_record_key
from flops_agent.entities.contracts import FinishStreamChunk, ToolCallStreamChunk
from infra import sqlite


def _seed_conv(
    backing: Any,
    uid: str,
    cid: str,
    *,
    encrypted: bool = False,
    bound_agent_id: str | None = None,
    binding_rev: str = "bind-1",
    key_rev: str = "key-1",
) -> None:
    conn = sqlite.get_conn()
    now = time.time()
    meta: dict[str, Any] = {
        "id": cid,
        "user_id": uid,
        "encrypted": encrypted,
    }
    if bound_agent_id:
        backing.set(
            _agent_record_key(uid, bound_agent_id),
            json.dumps({
                "encrypted": True,
                "k_agent_blob": f"synthetic-blob-{key_rev}",
                "key_revision": key_rev,
                "created_at": "synthetic",
            }),
        )
        meta["bound_agent_id"] = bound_agent_id
        meta["agent_binding_revision"] = binding_rev
    conn.execute(
        "INSERT INTO conversations(id, user_id, title, encrypted, meta_json, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
        (cid, uid, "synthetic-title", int(encrypted), json.dumps(meta), now, now),
    )
    backing.set(f"conversation:{uid}:{cid}", json.dumps(meta))


def _seed_tail_turn(uid: str, cid: str, rid: str, mid: str) -> int:
    completions.init_schema()
    conn = sqlite.get_conn()
    now = time.time()
    conn.execute(
        """INSERT INTO messages(
               msg_id, conversation_id, user_id, role, content, content_ciphertext,
               run_id, msg_index, created_at, is_meta, is_canonical
           ) VALUES(?,?,?,?,?,?,?,?,?,?,1)""",
        (mid, cid, uid, "assistant", "Synthetic assistant reply", None, rid, 1, now, 0),
    )
    completions.capture(uid, cid, rid, "stop")
    ver = conn.execute(
        "SELECT COALESCE(version,0) FROM completion_message_versions WHERE conversation_id=? AND msg_id=?",
        (cid, mid),
    ).fetchone()
    return int(ver[0]) if ver else 0


class _BlockingLLM:
    def __init__(self, *, mode: str = "ready") -> None:
        self.mode = mode
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def acompletion(self, **_kwargs: Any) -> Any:
        llm = self

        async def _stream() -> Any:
            llm.started.set()
            await llm.release.wait()
            if llm.mode == "fail":
                raise RuntimeError("upstream boom")
            if llm.mode == "invalid":
                yield FinishStreamChunk("stop", {})
                return
            args = json.dumps({"common_ids": ["next_steps"], "custom_reply": "补充边界测试"}, ensure_ascii=False)
            yield ToolCallStreamChunk(
                index=0, id="call_1", name=reply_recommendations.TOOL_NAME, arguments_delta=args,
            )
            yield FinishStreamChunk("tool_calls", {})

        return _stream()


def _sample_main_request() -> dict[str, Any]:
    return {
        "messages": [
            {"role": "user", "content": "帮我检查一下日志"},
        ],
        "tools": [reply_recommendations.TOOL_SCHEMA],
    }


@pytest.mark.asyncio
async def test_reply_recommendation_generating_lifecycle_ready_fail_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing = redis.Redis(db=7)
    uid = "synthetic-user-gen"
    notifications: list[tuple[str, str, bool]] = []

    async def _notify(u: str, c: str, prot: bool) -> None:
        notifications.append((u, c, prot))

    monkeypatch.setattr(reply_recommendations, "notify_ready", _notify)

    # 1. Happy path: generating -> ready
    cid1, rid1, mid1 = "synthetic-conv-gen-ready", "run-ready-1", "msg-ready-1"
    _seed_conv(backing, uid, cid1, encrypted=False)
    ver1 = _seed_tail_turn(uid, cid1, rid1, mid1)
    assert reply_recommendations.get_status_result(backing, uid, cid1) is None

    llm1 = _BlockingLLM(mode="ready")
    reply_recommendations.schedule(
        llm1, backing, uid, cid1, rid1, mid1, False, None,
        _sample_main_request(), {"role": "assistant", "content": "日志已检查完成"},
        "synthetic-model", 0,
    )
    await asyncio.wait_for(llm1.started.wait(), timeout=2.0)

    # Start notification fired; get_result stays None (compat), get_status_result reports generating
    assert (uid, cid1, False) in notifications
    assert reply_recommendations.get_result(backing, uid, cid1) is None
    status = reply_recommendations.get_status_result(backing, uid, cid1)
    assert status == {
        "status": "generating",
        "conversation_id": cid1,
        "run_id": rid1,
        "assistant_msg_id": mid1,
        "message_version": ver1,
    }

    # If a new active run starts, get_status_result fails closed to None immediately
    orig_meta = backing.get(f"conversation:{uid}:{cid1}")
    assert orig_meta is not None
    backing.set(f"conversation:{uid}:{cid1}", json.dumps({
        "id": cid1, "user_id": uid, "encrypted": False, "active_chat_v2_run_id": "new-run",
    }))
    assert reply_recommendations.get_status_result(backing, uid, cid1) is None
    backing.set(f"conversation:{uid}:{cid1}", orig_meta)
    assert reply_recommendations.get_status_result(backing, uid, cid1) == status

    llm1.release.set()
    task1 = reply_recommendations._tasks.get((uid, cid1, rid1))
    if task1 is not None:
        await asyncio.wait_for(task1, timeout=2.0)

    final_res = reply_recommendations.get_status_result(backing, uid, cid1)
    assert final_res is not None
    assert final_res.get("status") is None
    assert "补充边界测试" in final_res["options"]
    assert final_res["persistent"] is True
    assert notifications.count((uid, cid1, False)) == 2

    # 2. Failure path: generating -> clears to None + terminal notify
    cid2, rid2, mid2 = "synthetic-conv-gen-fail", "run-fail-1", "msg-fail-1"
    _seed_conv(backing, uid, cid2, encrypted=False)
    _seed_tail_turn(uid, cid2, rid2, mid2)
    llm2 = _BlockingLLM(mode="fail")
    reply_recommendations.schedule(
        llm2, backing, uid, cid2, rid2, mid2, False, None,
        _sample_main_request(), {"role": "assistant", "content": "完成"},
        "synthetic-model", 0,
    )
    await asyncio.wait_for(llm2.started.wait(), timeout=2.0)
    gen2 = reply_recommendations.get_status_result(backing, uid, cid2)
    assert gen2 is not None and gen2["status"] == "generating"

    llm2.release.set()
    task2 = reply_recommendations._tasks.get((uid, cid2, rid2))
    if task2 is not None:
        await asyncio.wait_for(task2, timeout=2.0)

    assert reply_recommendations.get_status_result(backing, uid, cid2) is None
    assert notifications.count((uid, cid2, False)) == 2

    # 3. Cancelled path: generating -> clears to None + terminal notify still fires
    cid3, rid3, mid3 = "synthetic-conv-gen-cancel", "run-cancel-1", "msg-cancel-1"
    _seed_conv(backing, uid, cid3, encrypted=False)
    _seed_tail_turn(uid, cid3, rid3, mid3)
    llm3 = _BlockingLLM(mode="ready")
    reply_recommendations.schedule(
        llm3, backing, uid, cid3, rid3, mid3, False, None,
        _sample_main_request(), {"role": "assistant", "content": "完成"},
        "synthetic-model", 0,
    )
    await asyncio.wait_for(llm3.started.wait(), timeout=2.0)
    gen3 = reply_recommendations.get_status_result(backing, uid, cid3)
    assert gen3 is not None and gen3["status"] == "generating"

    task3 = reply_recommendations._tasks[(uid, cid3, rid3)]
    task3.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task3

    assert reply_recommendations.get_status_result(backing, uid, cid3) is None
    assert notifications.count((uid, cid3, False)) == 2


@pytest.mark.asyncio
async def test_protected_snapshot_exposes_generating_only_while_inflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing = redis.Redis(db=7)
    uid = "synthetic-user-prot-gen"
    cid = "synthetic-conv-prot-gen"
    rid = "run-prot-gen-1"
    mid = "msg-prot-gen-1"
    aid = "synthetic-agent-enc-1"
    agent_key = os.urandom(32)

    _seed_conv(backing, uid, cid, encrypted=False, bound_agent_id=aid, binding_rev="bind-1", key_rev="rev-1")
    _seed_tail_turn(uid, cid, rid, mid)
    binding = protected_reply.binding(backing, uid, cid)
    assert binding is not None, f"binding_state={protected_reply.binding_state(backing, uid, cid)}"

    with tempfile.TemporaryDirectory() as td:
        store = protected_reply.ProtectedReplyStore(Path(td) / "prot.sqlite")
        monkeypatch.setattr(protected_reply, "store", lambda: store)

        notifications: list[tuple[str, str, bool]] = []

        async def _notify(u: str, c: str, prot: bool) -> None:
            notifications.append((u, c, prot))

        monkeypatch.setattr(reply_recommendations, "notify_ready", _notify)

        # Idle before generation: no generating flag
        idle_snap = protected_reply.read_snapshot(backing, uid, cid, include_history=True)
        assert idle_snap.get("offer") is None
        assert "generating" not in idle_snap

        llm = _BlockingLLM(mode="ready")
        reply_recommendations.schedule(
            llm, backing, uid, cid, rid, mid, False, None,
            _sample_main_request(), {"role": "assistant", "content": "受保护任务已完成"},
            "synthetic-model", 0,
            agent_binding=binding,
            agent_key=agent_key,
        )
        await asyncio.wait_for(llm.started.wait(), timeout=2.0)

        # While in-flight: protected snapshot exposes generating=True; ordinary status endpoint stays None
        live_snap = protected_reply.read_snapshot(backing, uid, cid, include_history=True)
        assert live_snap.get("offer") is None
        assert live_snap.get("generating") is True
        assert reply_recommendations.get_status_result(backing, uid, cid) is None
        assert (uid, cid, True) in notifications

        llm.release.set()
        task = reply_recommendations._tasks.get((uid, cid, rid))
        if task is not None:
            await asyncio.wait_for(task, timeout=2.0)

        done_snap = protected_reply.read_snapshot(backing, uid, cid, include_history=True)
        assert done_snap.get("offer") is not None
        assert "generating" not in done_snap
        assert notifications.count((uid, cid, True)) == 2

        # Protected generation cancelled mid-flight: clears generating immediately and still notifies
        cid_cancel = "synthetic-conv-prot-gen-cancel"
        rid_cancel = "run-prot-gen-cancel-1"
        mid_cancel = "msg-prot-gen-cancel-1"
        _seed_conv(backing, uid, cid_cancel, encrypted=False, bound_agent_id=aid, binding_rev="bind-2", key_rev="rev-1")
        _seed_tail_turn(uid, cid_cancel, rid_cancel, mid_cancel)
        binding_cancel = protected_reply.binding(backing, uid, cid_cancel)
        assert binding_cancel is not None

        llm_cancel = _BlockingLLM(mode="ready")
        reply_recommendations.schedule(
            llm_cancel, backing, uid, cid_cancel, rid_cancel, mid_cancel, False, None,
            _sample_main_request(), {"role": "assistant", "content": "受保护任务待取消"},
            "synthetic-model", 0,
            agent_binding=binding_cancel,
            agent_key=agent_key,
        )
        await asyncio.wait_for(llm_cancel.started.wait(), timeout=2.0)
        assert protected_reply.read_snapshot(backing, uid, cid_cancel, include_history=True).get("generating") is True

        task_cancel = reply_recommendations._tasks[(uid, cid_cancel, rid_cancel)]
        task_cancel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_cancel

        cancelled_snap = protected_reply.read_snapshot(backing, uid, cid_cancel, include_history=True)
        assert cancelled_snap.get("offer") is None
        assert "generating" not in cancelled_snap
        assert notifications.count((uid, cid_cancel, True)) == 2
