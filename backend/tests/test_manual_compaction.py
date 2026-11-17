"""Manual immediate context compaction HTTP & atomic generation tests (isolated DB, zero live LLM calls)."""
import asyncio
import base64
from copy import deepcopy
import json
import os
import tempfile
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import redis

import config as _config

if not getattr(_config, "FLOPS_TRANSPORT_PRIVATE_KEY_PATH", None):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    _tmp_key_path = os.path.join(tempfile.gettempdir(), "manual_compact_transport_test.pem")
    _priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with open(_tmp_key_path, "wb") as _kf:
        _kf.write(
            _priv.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
    setattr(_config, "FLOPS_TRANSPORT_PRIVATE_KEY_PATH", _tmp_key_path)

if not os.environ.get("FLOPS_DAD2026_KEY_DIR"):
    from cryptography.hazmat.primitives import serialization as _ser
    from cryptography.hazmat.primitives.asymmetric import rsa as _rsa

    _dad_dir = os.path.join(tempfile.gettempdir(), "manual_compact_dad2026_keys")
    os.makedirs(_dad_dir, exist_ok=True)
    _dad_priv_path = os.path.join(_dad_dir, "dad2026_priv.pem")
    _dad_pub_path = os.path.join(_dad_dir, "dad2026_pub.pem")
    if not os.path.exists(_dad_priv_path):
        _dpriv = _rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with open(_dad_priv_path, "wb") as _df:
            _df.write(
                _dpriv.private_bytes(
                    encoding=_ser.Encoding.PEM,
                    format=_ser.PrivateFormat.PKCS8,
                    encryption_algorithm=_ser.NoEncryption(),
                )
            )
        with open(_dad_pub_path, "wb") as _pf:
            _pf.write(
                _dpriv.public_key().public_bytes(
                    encoding=_ser.Encoding.PEM,
                    format=_ser.PublicFormat.SubjectPublicKeyInfo,
                )
            )
    os.environ["FLOPS_DAD2026_KEY_DIR"] = _dad_dir

from agent.conversation_system import compress, context_policy, context_usage as cu
from agent.conversation_system.data import context_policy as persistence
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.llm_system import request_capture, request_log
from flops_agent import Runtime
from flops_agent.crypto import encrypt_with_transport_pub
from flops_agent.engine import stable_compaction as stable
from flops_agent.engine.compaction import CompactionPolicy, ProjectionConfig
from flops_agent.seams.database import sync_session


def _synthetic_history(rounds: int = 18, tool_chars: int = 2400) -> list[dict]:
    msgs: list[dict] = [
        {"role": "user", "content": "请务必保留这条关键约束：所有测试必须在隔离数据库中执行。"},
        {"role": "assistant", "content": "收到，后续步骤将严格遵守隔离数据库约束。"},
    ]
    for i in range(rounds):
        msgs.extend([
            {"role": "user", "content": f"第 {i} 轮检查请求"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": f"call-manual-{i}",
                    "type": "function",
                    "function": {"name": "synthetic_inspect", "arguments": json.dumps({"round": i})},
                }],
            },
            {
                "role": "tool",
                "tool_call_id": f"call-manual-{i}",
                "name": "synthetic_inspect",
                "content": f"工具输出-{i}：" + ("测试诊断内容" * (tool_chars // 6)),
            },
            {"role": "assistant", "content": f"第 {i} 轮检查完成，一切正常。"},
        ])
    return msgs


@pytest.fixture
def manual_env(monkeypatch):
    import server

    uid = "manual-compact-owner-" + uuid4().hex[:8]
    other_uid = "manual-compact-other-" + uuid4().hex[:8]
    token = "tok-owner-" + uuid4().hex[:8]
    other_token = "tok-other-" + uuid4().hex[:8]
    model = f"{uid}:siwc/gpt-6.1-sol"

    r = redis.Redis(decode_responses=True)
    for u, tok in ((uid, token), (other_uid, other_token)):
        r.set(f"user:{u}", json.dumps({"id": u}))
        r.set(f"access_token:{u}:{tok}", "test-device")
        r.set(f"access_token_lookup:{tok}", u)

    monkeypatch.setattr(server.app.state, "redis_user", r, raising=False)
    monkeypatch.setattr(server, "redis_client_user", r)
    monkeypatch.setattr(server, "get_conversation_model", lambda _u, conv: conv.get("model") or model)
    monkeypatch.setattr(request_log, "FLOPS_DEBUG_LLM_LOGS", False)
    monkeypatch.setattr(context_policy, "ENABLED", True)
    monkeypatch.setattr(compress, "context_compress_enabled", lambda: True)

    # Large 500K model window so ~25K tokens is ~5% (well below the 66% automatic trigger = 330K).
    window_info = {"tokens": 500_000, "source": "provider", "is_fallback": False}
    monkeypatch.setattr(cu, "model_context_window_info", lambda _mid: window_info)
    monkeypatch.setattr(compress, "model_max_input_tokens_for", lambda _mid: 500_000)

    policy = CompactionPolicy(
        enabled=True,
        max_window_fraction=0.66,
        min_window_fraction=0.33,
        verbatim_min_tail_tokens_abs=4_000,
        reserved_tail_messages=10,
        max_transcript_chars=120_000,
        quality_gate_enabled=True,
    )
    proj_cfg = ProjectionConfig()
    monkeypatch.setattr(compress, "context_policy_config", lambda: (proj_cfg, policy))

    db = FlopsDatabase(r, merge_root_meta=server._merge_conv_meta_from_redis_meta_key)
    rt = Runtime(database=db, llm=server._llm_stream_client, session_class=FlopsSession)
    monkeypatch.setattr(server, "runtime", rt)

    calls: list[tuple[str, str]] = []

    def default_summary(prompt: str, mid: str) -> str:
        calls.append((prompt, mid))
        return (
            "## Goals\n验证手动立即压缩链路，并确保新摘要可以让后续助手无缝继续当前任务。\n"
            "## Constraints / preferences\n用户明确要求：所有测试必须在隔离数据库中执行；不能读写生产 Redis，也不能发起真实模型请求。原始对话消息必须保持逐字不变，只允许新增可追溯的压缩代际记录。\n"
            "## Progress (done / in progress / blocked)\n已完成前序各轮合成检查，工具调用与回传结果均已记录。当前正在验证低于自动阈值时手动触发仍能生成摘要，同时尾部消息保留、工具调用配对和预算边界仍必须生效。\n"
            "## Key decisions\n采用代际投影与原子 CAS 提交，不改写原始历史消息。手动 force 只跳过自动百分比触发线，不跳过最小保尾、输入长度、摘要质量门或并发互斥检查。只有摘要生成与持久化均成功才能推进 generation。\n"
            "## Open questions / TODOs\n继续验证旧客户端 GET 字段兼容、上下文用量投影刷新，以及第二次手动压缩在只剩不可约简尾部时返回 noop。如果质量门、上下文溢出或存储 CAS 失败，必须显式返回失败且保持上一代状态。\n"
            "## Critical references\ncall-manual-0 起的早期检查记录已归档，各工具回复必须与发起它的 assistant tool_call 保持完整配对。活跃摘要 ID、覆盖终点和 generation 必须来自同一次原子提交。\n"
            "## Recent context\n最近轮次处于尾部逐字保留区，未被摘要替换。后续助手应先核对持久化状态与 API 响应的代际信息，再检查展示用的 context_usage 和 context_projection_l1 已按新投影重估。本次合成历史包含多轮请求、工具参数、工具结果与助手确认，所有这些记录都应通过覆盖范围和尾部起点维持可审计性。\n"
            "验收时还需比对压缩前后的消息数量、角色顺序、工具调用标识和密文字段，确认它们完全相同。展示层刷新只能消费服务端返回的新摘要标识、用量快照和投影估算，不应伪造新消息或更改用户内容。若在摘要计算期间发现对话已开始新轮运行，则展示快照不得覆盖更新的状态；若有并发压缩请求，后到请求应立即获得冲突结果。\n"
        )

    monkeypatch.setattr(compress, "call_context_summary", default_summary)

    def make_conv(*, messages: list[dict], encrypted: bool = False, owner: str = uid) -> tuple[str, bytes | None]:
        cid = "conv-manual-" + uuid4().hex[:10]
        k_conv = os.urandom(32) if encrypted else None
        meta = {
            "id": cid,
            "model": model,
            "encrypted": encrypted,
            **({"k_conv_blob": "synthetic-user-wrapped-blob"} if encrypted else {}),
        }
        db.create_session(cid, meta=meta, owner_id=owner)
        sess = rt.load_session_sync(
            cid,
            owner_id=owner,
            keys={"k_conv": k_conv} if k_conv is not None else None,
        )
        assert sess is not None
        for m in deepcopy(messages):
            sess.append(m)
        sync_session(db, sess, keys={"k_conv": k_conv} if k_conv is not None else None)
        # Seed initial usage anchor so we can verify anchor preservation & projection_changed re-estimation.
        anchor = {
            "model_id": model,
            "run_id": "seed-run",
            "request_id": "seed-req",
            "step": 1,
            "wire_fingerprint": "seed-fp",
            "wire_message_count": len(messages),
            "tools_fingerprint": "seed-tools",
            "wire_tokens": 28_000,
            "summary_id": "",
            "history_revision": 0,
            "input_tokens": 29_500,
            "observed_at": 100.0,
        }
        snap = cu.build_snapshot(
            user_id=owner,
            conversation_id=cid,
            model_id=model,
            run_id="seed-run",
            request_id="seed-req",
            step=1,
            meta={"id": cid, "model": model},
            messages=sess.messages,
            wire=sess.messages,
            tools=[],
            anchor=anchor,
        )
        db.patch_meta(cid, {cu.SNAPSHOT_KEY: snap}, owner_id=owner)
        return cid, k_conv

    async def post_compact(cid: str, *, auth_token: str = token, body: dict | None = None) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            return await client.post(
                f"/api/conversations/{cid}/compact",
                headers={"Authorization": f"Bearer {auth_token}"},
                json=body if body is not None else {},
            )

    async def get_conv(cid: str, *, auth_token: str = token) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            return await client.get(
                f"/api/conversations/{cid}?mark_read=false",
                headers={"Authorization": f"Bearer {auth_token}"},
            )

    return SimpleNamespace(
        server=server,
        uid=uid,
        other_uid=other_uid,
        token=token,
        other_token=other_token,
        model=model,
        r=r,
        db=db,
        rt=rt,
        policy=policy,
        calls=calls,
        make_conv=make_conv,
        post_compact=post_compact,
        get_conv=get_conv,
    )


def test_manual_below_threshold_compacts_preserves_messages_pairing_and_old_client_fields(manual_env, monkeypatch, tmp_path):
    class IsolatedCaptureStore:
        path = tmp_path / "absent-capture.sqlite"

    monkeypatch.setattr(request_capture, "CaptureStore", IsolatedCaptureStore)

    async def go():
        cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        raw_before = deepcopy(manual_env.db.load_messages(cid, owner_id=manual_env.uid))

        # Verify automatic compaction does NOT trigger at ~5% of the 500K window.
        sched = await compress.schedule_async_compaction_if_idle(
            user_id=manual_env.uid,
            conversation_id=cid,
            redis_client=manual_env.r,
            redis_key=f"conversation:{manual_env.uid}:{cid}",
            main_model_id=manual_env.model,
            conversation_hint={"messages": deepcopy(raw_before), "context_summaries": [], "active_context_summary_id": None},
        )
        assert sched == "not_needed"
        assert len(manual_env.calls) == 0

        resp = await manual_env.post_compact(cid)
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("cache-control") == "no-store"
        data = resp.json()
        assert data["ok"] is True
        assert data["compacted"] is True
        assert data["status"] == "compacted"
        assert data["generation"] == 1
        assert data["trigger_reason"] == "manual_compaction"
        assert isinstance(data["active_context_summary_id"], str) and data["active_context_summary_id"].startswith("cs-")
        assert len(manual_env.calls) == 1

        # Request capture was NOT auto-enabled.
        assert not IsolatedCaptureStore.path.exists()

        # SQLite atomic state + tool protocol pairing + canonical immutability.
        state, active = persistence.load(manual_env.uid, cid)
        assert state is not None and active is not None
        assert state["generation"] == 1
        assert state["reason"] == "manual_compaction"
        assert state["active_summary_id"] == active.id == data["active_context_summary_id"]
        assert state["tail_start"] == active.covers_exclusive_end == data["covers_exclusive_end"]
        assert 0 < state["tail_start"] <= len(raw_before) - manual_env.policy.reserved_tail_messages

        raw_after = manual_env.db.load_messages(cid, owner_id=manual_env.uid)
        assert raw_after == raw_before
        assert raw_after[state["tail_start"]]["role"] != "tool"

        # Old client GET compatibility + refreshed display usage.
        get_resp = await manual_env.get_conv(cid)
        assert get_resp.status_code == 200
        conv_json = get_resp.json()
        assert conv_json["active_context_summary_id"] == active.id
        assert any(s["id"] == active.id for s in conv_json["context_summaries"])
        assert conv_json["context_usage"]["basis"] == "wire_estimate"
        assert conv_json["context_usage"]["reason"] == "projection_changed"
        assert isinstance(conv_json["context_usage"]["current_tokens"], int)
        assert conv_json["context_usage"]["last_input"]["tokens"] == 29_500
        assert "context_usage_snapshot" not in conv_json
        assert conv_json["context_projection_l1"]["total_projection_tokens"] == data["context_projection_l1"]["total_projection_tokens"]

        # Second immediate manual compaction when remaining history is all inside tail floor -> noop, no LLM call.
        second = await manual_env.post_compact(cid)
        assert second.status_code == 200
        s_data = second.json()
        assert s_data["ok"] is False
        assert s_data["compacted"] is False
        assert s_data["status"] == "noop"
        assert s_data["code"] == "irreducible_tail_floor"
        assert s_data["generation"] == 1
        assert len(manual_env.calls) == 1

    asyncio.run(go())


def test_encrypted_conversation_requires_wire_and_records_accurate_capture_tag_when_opted_in(manual_env, monkeypatch):
    captured_scopes: list[dict] = []
    orig_scope = request_capture.summary_scope

    from contextlib import contextmanager

    @contextmanager
    def spy_summary_scope(**kwargs):
        captured_scopes.append(kwargs)
        with orig_scope(**kwargs):
            yield

    monkeypatch.setattr(request_capture, "summary_scope", spy_summary_scope)

    async def go():
        cid, k_conv = manual_env.make_conv(messages=_synthetic_history(16), encrypted=True)
        assert k_conv is not None
        from agent.conversation_system.data import message as message_data
        stored_before = deepcopy(message_data.list_conv_messages(cid, page_size=500))
        assert any(m.get("content_ciphertext") for m in stored_before)

        # Missing k_conv_wire -> 400, no summary call.
        bad = await manual_env.post_compact(cid, body={})
        assert bad.status_code == 400
        assert len(manual_env.calls) == 0

        # Valid wrapped k_conv_wire -> decrypts in request scope, compacts, leaves stored ciphertext untouched.
        wire = base64.b64encode(encrypt_with_transport_pub(manual_env.server.TRANSPORT_KEY, k_conv)).decode("ascii")
        ok_resp = await manual_env.post_compact(cid, body={"k_conv_wire": wire})
        assert ok_resp.status_code == 200, ok_resp.text
        body = ok_resp.json()
        assert body["compacted"] is True
        assert body["generation"] == 1
        assert len(manual_env.calls) == 1
        assert "所有测试必须在隔离数据库中执行" in manual_env.calls[0][0]
        assert message_data.list_conv_messages(cid, page_size=500) == stored_before

        assert len(captured_scopes) == 1
        trace = captured_scopes[0]["projection"]["context_policy_v1"]
        assert trace["purpose"] == "context_summary"
        assert trace["trigger_reason"] == "manual_compaction"
        assert trace["candidate_generation"] == 1
        assert captured_scopes[0]["key_envelope"] == "synthetic-user-wrapped-blob"

    asyncio.run(go())


def test_user_isolation_and_short_conversation_noop(manual_env):
    async def go():
        cid, _ = manual_env.make_conv(messages=_synthetic_history(14))
        # Another user cannot inspect or compact owner's conversation.
        foreign = await manual_env.post_compact(cid, auth_token=manual_env.other_token)
        assert foreign.status_code == 404
        assert len(manual_env.calls) == 0

        # 1-message conversation -> noop without calling summary model.
        short_cid, _ = manual_env.make_conv(messages=[{"role": "user", "content": "单条消息"}])
        short_resp = await manual_env.post_compact(short_cid)
        assert short_resp.status_code == 200
        short_data = short_resp.json()
        assert short_data["ok"] is False
        assert short_data["compacted"] is False
        assert short_data["status"] == "noop"
        assert short_data["code"] == "not_needed"
        assert len(manual_env.calls) == 0

    asyncio.run(go())


def test_active_run_conflict_and_concurrent_duplicate_requests(manual_env, monkeypatch):
    async def go():
        cid, _ = manual_env.make_conv(messages=_synthetic_history(16))

        # 1) Active chat_v2 run blocks manual compaction with 409 run_active.
        class FakeActiveRun:
            async def is_active(self) -> bool:
                return True

        async def fake_get_run(_u: str, _c: str, _r: str):
            return FakeActiveRun()

        monkeypatch.setattr(manual_env.server, "_chat_v2_get_run", fake_get_run)
        busy = await manual_env.post_compact(cid)
        assert busy.status_code == 409
        busy_json = busy.json()
        assert busy_json["compacted"] is False
        assert busy_json["code"] == "run_active"
        assert len(manual_env.calls) == 0

        # 2) Release active run; test two concurrent POST /compact requests.
        async def no_active_run(_u: str, _c: str, _r: str):
            return None

        monkeypatch.setattr(manual_env.server, "_chat_v2_get_run", no_active_run)

        entered = asyncio.Event()
        release = asyncio.Event()
        loop = asyncio.get_running_loop()
        orig_summary = compress.call_context_summary

        def slow_summary(prompt: str, mid: str) -> str:
            loop.call_soon_threadsafe(entered.set)
            fut = asyncio.run_coroutine_threadsafe(release.wait(), loop)
            fut.result(timeout=5)
            return orig_summary(prompt, mid)

        monkeypatch.setattr(compress, "call_context_summary", slow_summary)

        first_task = asyncio.create_task(manual_env.post_compact(cid))
        await asyncio.wait_for(entered.wait(), timeout=3)

        # Duplicate request while first is inflight must immediately return 409 compaction_in_progress.
        dup_resp = await manual_env.post_compact(cid)
        assert dup_resp.status_code == 409
        dup_json = dup_resp.json()
        assert dup_json["compacted"] is False
        assert dup_json["code"] == "compaction_in_progress"

        release.set()
        first_resp = await first_task
        assert first_resp.status_code == 200
        assert first_resp.json()["compacted"] is True
        assert first_resp.json()["generation"] == 1
        assert len(manual_env.calls) == 1

    asyncio.run(go())


def test_failures_and_overflow_never_advance_generation_or_fake_success(manual_env, monkeypatch):
    async def go():
        cid, _ = manual_env.make_conv(messages=_synthetic_history(18))

        # 1) Summary input budget exceeded (extreme historical transcript overflow) -> 422, no model call.
        tight_policy = CompactionPolicy(
            enabled=True,
            verbatim_min_tail_tokens_abs=4_000,
            reserved_tail_messages=10,
            max_transcript_chars=500,
            quality_gate_enabled=True,
        )
        monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), tight_policy))
        r1 = await manual_env.post_compact(cid)
        assert r1.status_code == 422
        b1 = r1.json()
        assert b1["ok"] is False and b1["compacted"] is False
        assert b1["code"] == "summary_input_budget_exceeded"
        assert b1["generation"] == 0
        assert len(manual_env.calls) == 0

        # Restore normal transcript budget.
        monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), manual_env.policy))

        # 2) Provider context_length_exceeded during summary call -> 422 summary_context_overflow, generation stays 0.
        def raise_overflow(_prompt: str, _mid: str) -> str:
            raise RuntimeError("InvalidRequestError: context_length_exceeded — maximum context length is 32768 tokens")

        monkeypatch.setattr(compress, "call_context_summary", raise_overflow)
        r2 = await manual_env.post_compact(cid)
        assert r2.status_code == 422
        b2 = r2.json()
        assert b2["ok"] is False and b2["compacted"] is False
        assert b2["code"] == "summary_context_overflow"
        assert b2["generation"] == 0
        state, active = persistence.load(manual_env.uid, cid)
        assert state is not None and state["generation"] == 0 and active is None

        # 3) Quality gate rejection (English summary for predominantly Chinese transcript) -> 422 quality_gate, generation stays 0.
        monkeypatch.setattr(compress, "call_context_summary", lambda _p, _m: "English summary only. " * 60)
        r3 = await manual_env.post_compact(cid)
        assert r3.status_code == 422
        b3 = r3.json()
        assert b3["ok"] is False and b3["compacted"] is False
        assert b3["code"] == "quality_gate"
        assert b3["generation"] == 0
        state, active = persistence.load(manual_env.uid, cid)
        assert state is not None and state["generation"] == 0 and active is None

    asyncio.run(go())
