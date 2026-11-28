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

from agent.conversation_system import compress, context_policy, context_usage as cu, flops_runner
from agent.conversation_system.data import context_policy as persistence
from agent.conversation_system.data import compaction_diagnostics
from agent.conversation_system.data import run_boundary
from agent.conversation_system.data import hybrid_store
from agent.conversation_system.flops_database import FlopsDatabase
from agent.conversation_system.flops_session import FlopsSession
from agent.llm_system import request_capture, request_log
from flops_agent import Runtime
from flops_agent.crypto import encrypt_with_transport_pub
from flops_agent.engine import stable_compaction as stable
from flops_agent.engine.compaction import CompactionPolicy, ProjectionConfig
from flops_agent.seams.database import sync_session
from infra.sqlite import get_conn


def test_meta_get_exposes_public_usage_without_loading_messages_or_writing(manual_env, monkeypatch):
    async def go():
        cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        compact = await manual_env.post_compact(cid)
        assert compact.status_code == 200 and compact.json()["compacted"] is True
        detail = await manual_env.get_conv(cid)
        assert detail.status_code == 200
        expected = detail.json()["context_usage"]
        before = get_conn().execute(
            "SELECT meta_json FROM conversations WHERE id=? AND user_id=?",
            (cid, manual_env.uid),
        ).fetchone()[0]

        def reject_message_load(*_args, **_kwargs):
            raise AssertionError("meta endpoint must not load message payloads")

        monkeypatch.setattr(hybrid_store, "get_conv_messages", reject_message_load)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manual_env.server.app), base_url="http://test",
        ) as client:
            response = await client.get(
                f"/api/conversations/{cid}/meta",
                headers={"Authorization": f"Bearer {manual_env.token}"},
            )
        assert response.status_code == 200
        payload = response.json()
        assert "messages" not in payload and "messages_window" not in payload
        assert "context_usage_snapshot" not in payload
        for field in ("basis", "reason", "current_tokens", "history_boundary", "last_input", "window"):
            assert payload["context_usage"][field] == expected[field]
        after = get_conn().execute(
            "SELECT meta_json FROM conversations WHERE id=? AND user_id=?",
            (cid, manual_env.uid),
        ).fetchone()[0]
        assert after == before

    asyncio.run(go())


def test_extreme_mode_uses_authoritative_boundary_and_request_status(manual_env):
    async def go():
        cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        session = manual_env.rt.load_session_sync(cid, owner_id=manual_env.uid)
        assert session is not None
        raw_before = deepcopy(manual_env.db.load_messages(cid, owner_id=manual_env.uid))
        boundary = next(i for i in range(len(session.messages) - 10, len(session.messages))
                        if session.messages[i].get("role") == "user")
        run_boundary.record(
            user_id=manual_env.uid, conversation_id=cid, run_id="synthetic-latest-run",
            messages=session.messages, start_exclusive_end=boundary,
            trigger_kind="background_trigger",
        )
        client_id = str(uuid4())
        response = await manual_env.post_compact(cid, body={
            "mode": "extreme_latest_run", "client_request_id": client_id,
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["compacted"] is True
        assert data["mode"] == "extreme_latest_run"
        assert data["request_id"] == f"manual-compact-{client_id}"
        state, active = persistence.load(manual_env.uid, cid)
        assert state is not None and active is not None
        assert state["tail_start"] == active.covers_exclusive_end == boundary
        assert state["reason"] == "manual_extreme_compaction"
        task = compaction_diagnostics.list_tasks(cid)[0]
        details = json.loads(task["diagnostics_json"])
        assert details["boundary_run_id"] == "synthetic-latest-run"
        assert details["budget"]["exact_tail_start"] == boundary
        assert details["budget"]["candidate"]["total_tokens"] == state["committed_tokens"]
        assert "code" not in details
        assert manual_env.db.load_messages(cid, owner_id=manual_env.uid) == raw_before

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manual_env.server.app), base_url="http://test"
        ) as client:
            status = await client.get(
                f"/api/conversations/{cid}/compact",
                params={"request_id": data["request_id"]},
                headers={"Authorization": f"Bearer {manual_env.token}"},
            )
            unsupported = await client.post(
                f"/api/conversations/{cid}/compact",
                json={"mode": "unknown"},
                headers={"Authorization": f"Bearer {manual_env.token}"},
            )
        assert status.json()["status"] == "compacted"
        assert status.headers["x-flops-compaction-modes"] == "standard,extreme_latest_run"
        assert unsupported.status_code == 422
        assert unsupported.json()["code"] == "unsupported_compaction_mode"

    asyncio.run(go())



def test_extreme_diagnostics_record_boundary_budget_before_summary(manual_env, monkeypatch):
    cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
    session = manual_env.rt.load_session_sync(cid, owner_id=manual_env.uid)
    assert session is not None
    boundary = next(i for i in range(len(session.messages) - 10, len(session.messages))
                    if session.messages[i].get("role") == "user")
    run_boundary.record(
        user_id=manual_env.uid, conversation_id=cid, run_id="synthetic-budget-boundary",
        messages=session.messages, start_exclusive_end=boundary, trigger_kind="background_trigger",
    )
    monkeypatch.setattr(compress, "context_wire_safe_tokens", lambda _: 1)
    response = asyncio.run(manual_env.post_compact(cid, body={"mode": "extreme_latest_run"}))
    assert response.json()["code"] == "extreme_fixed_and_run_budget_unattainable"
    task, = compaction_diagnostics.list_tasks(cid)
    assert task["model_calls"] == 0
    details = json.loads(task["diagnostics_json"])
    assert details["stage"] == "plan"
    assert details["boundary_run_id"] == "synthetic-budget-boundary"
    budget = details["budget"]
    assert budget["selected_total_without_summary_tokens"] == (
        budget["fixed_overhead_tokens"] + budget["selected_tail_wire_tokens"])
    assert budget["selected_total_without_summary_tokens"] > budget["send_safety_tokens"] == 1
    assert "candidate" not in budget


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

    async def get_compact_status(cid: str, *, auth_token: str = token) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            return await client.get(
                f"/api/conversations/{cid}/compact",
                headers={"Authorization": f"Bearer {auth_token}"},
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
        get_compact_status=get_compact_status,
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

        status_resp = await manual_env.get_compact_status(cid)
        assert status_resp.status_code == 200
        assert status_resp.headers.get("cache-control") == "no-store"
        status_data = status_resp.json()
        assert status_data["status"] == "compacted"
        assert status_data["current_generation"] == 1
        assert status_data["current_active_context_summary_id"] == data["active_context_summary_id"]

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


def test_committed_compaction_survives_display_assembly_failure(manual_env, monkeypatch):
    async def go():
        cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        raw_before = deepcopy(manual_env.db.load_messages(cid, owner_id=manual_env.uid))

        def fail_display_projection(*_args, **_kwargs):
            raise RuntimeError("synthetic display-only projection failure")

        monkeypatch.setattr(
            flops_runner,
            "build_context_projection_l1_for_api",
            fail_display_projection,
        )
        response = await manual_env.post_compact(cid)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["ok"] is True
        assert data["compacted"] is True
        assert data["status"] == "compacted"
        assert data["generation"] == 1
        assert data["display_data_complete"] is False
        assert "context_projection_l1" not in data
        assert "context_usage" not in data

        state, active = persistence.load(manual_env.uid, cid)
        assert state is not None and state["generation"] == 1
        assert active is not None and active.id == data["active_context_summary_id"]
        assert manual_env.db.load_messages(cid, owner_id=manual_env.uid) == raw_before

        status_response = await manual_env.get_compact_status(cid)
        assert status_response.status_code == 200
        status_data = status_response.json()
        assert status_data["status"] == "compacted"
        assert status_data["current_generation"] == 1
        assert status_data["current_active_context_summary_id"] == active.id

        # A genuine compaction rejection still bypasses display enrichment and remains a failure.
        rejected_cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        monkeypatch.setattr(
            compress,
            "call_context_summary",
            lambda _prompt, _model: "English-only summary. " * 60,
        )
        rejected = await manual_env.post_compact(rejected_cid)
        assert rejected.status_code == 422
        rejected_data = rejected.json()
        assert rejected_data["ok"] is False
        assert rejected_data["compacted"] is False
        assert rejected_data["code"] == "quality_gate"
        assert "display_data_complete" not in rejected_data
        rejected_state, rejected_active = persistence.load(manual_env.uid, rejected_cid)
        assert rejected_state is not None and rejected_state["generation"] == 0
        assert rejected_active is None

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
        foreign_status = await manual_env.get_compact_status(cid, auth_token=manual_env.other_token)
        assert foreign_status.status_code == 404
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

        # A durable running row without a live worker (for example after a
        # process interruption) is explicit unknown, never fake completion.
        stale_cid, _ = manual_env.make_conv(messages=_synthetic_history(4))
        compaction_diagnostics.start_task(
            task_id="ct-stale-manual",
            conversation_id=stale_cid,
            request_id="stale-request",
            trigger_kind="manual",
            trigger_reason="manual_compaction",
            model=manual_env.model,
            started_at=1.0,
        )
        stale_status = (await manual_env.get_compact_status(stale_cid)).json()
        assert stale_status["status"] == "unknown"
        assert stale_status["code"] == "compaction_status_unknown"

        conflict_cid, _ = manual_env.make_conv(messages=_synthetic_history(4))
        compaction_diagnostics.finish_task(
            task_id="ct-finished-conflict",
            conversation_id=conflict_cid,
            request_id="conflict-request",
            trigger_kind="manual",
            trigger_reason="manual_compaction",
            model=manual_env.model,
            started_at=1.0,
            finished_at=2.0,
            outcome="failure",
            failure_reason="compaction_in_progress",
            initial_overflow=False,
            model_calls=0,
            segmented_calls=0,
            split_events=0,
            max_depth=0,
        )
        conflict_status = (await manual_env.get_compact_status(conflict_cid)).json()
        assert conflict_status["status"] == "failed"
        assert conflict_status["code"] == "compaction_conflict_finished"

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

        # A freshly mounted client recovers the server-side running state.
        running_resp = await manual_env.get_compact_status(cid)
        assert running_resp.status_code == 200
        running_json = running_resp.json()
        assert running_json == {
            "ok": True,
            "compacted": False,
            "status": "running",
            "code": "compaction_in_progress",
            "message": "正在压缩当前对话上下文…",
            "conversation_id": cid,
        }

        # Duplicate request while first is inflight must immediately return 409 compaction_in_progress.
        dup_resp = await manual_env.post_compact(cid)
        assert dup_resp.status_code == 409
        dup_json = dup_resp.json()
        assert dup_json["compacted"] is False
        assert dup_json["code"] == "compaction_in_progress"

        still_running = await manual_env.get_compact_status(cid)
        assert still_running.json()["status"] == "running"

        release.set()
        first_resp = await first_task
        assert first_resp.status_code == 200
        assert first_resp.json()["compacted"] is True
        assert first_resp.json()["generation"] == 1
        terminal = await manual_env.get_compact_status(cid)
        terminal_json = terminal.json()
        assert terminal_json["status"] == "compacted"
        assert terminal_json["current_generation"] == 1
        assert terminal_json["finished_at"] >= terminal_json["started_at"]
        assert len(manual_env.calls) == 1
        tasks = compaction_diagnostics.list_tasks(cid)
        assert len(tasks) == 1  # duplicate HTTP request never became a second logical summary task
        assert tasks[0]["outcome"] == "success"

    asyncio.run(go())


def test_failures_and_overflow_never_advance_generation_or_fake_success(manual_env, monkeypatch):
    async def go():
        original_summary = compress.call_context_summary

        # 1) The legacy 80K/ configured character cap is no longer a local refusal.
        large_messages = _synthetic_history(18, tool_chars=20_000)
        large_messages[0]["content"] = json.dumps(
            {"中文": "必须完整保留" * 18_000, "english": "keep-this-json-field-" * 6_000},
            ensure_ascii=False,
        )
        large_cid, _ = manual_env.make_conv(messages=large_messages)
        tight_policy = CompactionPolicy(
            enabled=True,
            verbatim_min_tail_tokens_abs=4_000,
            reserved_tail_messages=10,
            max_transcript_chars=500,
            quality_gate_enabled=True,
        )
        monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), tight_policy))
        r1 = await manual_env.post_compact(large_cid)
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert b1["ok"] is True and b1["compacted"] is True
        assert b1["generation"] == 1
        assert len(manual_env.calls) == 1
        assert len(manual_env.calls[-1][0]) > 80_000
        direct_task = compaction_diagnostics.list_tasks(large_cid)
        assert len(direct_task) == 1
        assert direct_task[0]["outcome"] == "success"
        assert direct_task[0]["initial_overflow"] == 0
        assert direct_task[0]["model_calls"] == 1

        # Restore normal transcript budget.
        monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), manual_env.policy))

        # 2) An explicit provider overflow retries as earlier-half then later-half under one task row.
        split_cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        attempts: list[str] = []

        def overflow_then_summarize(prompt: str, mid: str) -> str:
            attempts.append(prompt)
            if len(attempts) == 1:
                raise RuntimeError("InvalidRequestError: context_length_exceeded — maximum context length is 32768 tokens")
            return original_summary(prompt, mid)

        monkeypatch.setattr(compress, "call_context_summary", overflow_then_summarize)
        r2 = await manual_env.post_compact(split_cid)
        assert r2.status_code == 200, r2.text
        b2 = r2.json()
        assert b2["ok"] is True and b2["compacted"] is True
        assert b2["generation"] == 1
        assert len(attempts) == 3
        split_task = compaction_diagnostics.list_tasks(split_cid)
        assert len(split_task) == 1
        assert split_task[0]["outcome"] == "success"
        assert split_task[0]["initial_overflow"] == 1
        assert split_task[0]["model_calls"] == 3
        assert split_task[0]["segmented_calls"] == 2
        assert split_task[0]["split_events"] == 1

        # 3) A later segment failure discards the in-memory intermediate summary and never commits.
        failed_split_cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        raw_before = deepcopy(manual_env.db.load_messages(failed_split_cid, owner_id=manual_env.uid))
        failed_attempts = 0

        def fail_later_segment(prompt: str, mid: str) -> str:
            nonlocal failed_attempts
            failed_attempts += 1
            if failed_attempts == 1:
                raise RuntimeError("context_length_exceeded")
            if failed_attempts == 3:
                raise RuntimeError("summary request timeout")
            return original_summary(prompt, mid)

        monkeypatch.setattr(compress, "call_context_summary", fail_later_segment)
        failed_split = await manual_env.post_compact(failed_split_cid)
        assert failed_split.status_code == 502, (failed_attempts, failed_split.text)
        assert failed_split.json()["code"] == "provider_timeout"
        state, active = persistence.load(manual_env.uid, failed_split_cid)
        assert state is not None and state["generation"] == 0 and active is None
        assert manual_env.db.load_messages(failed_split_cid, owner_id=manual_env.uid) == raw_before
        failed_task = compaction_diagnostics.list_tasks(failed_split_cid)
        assert len(failed_task) == 1
        assert failed_task[0]["outcome"] == "failure"
        assert failed_task[0]["initial_overflow"] == 1
        assert failed_task[0]["model_calls"] == 3
        failed_status = (await manual_env.get_compact_status(failed_split_cid)).json()
        assert failed_status["status"] == "failed"
        assert failed_status["code"] == "provider_timeout"
        assert "超时" in failed_status["message"]
        assert failed_status["finished_at"] >= failed_status["started_at"]

        # 4) A 429 is not an overflow and must not fan out into segmented calls.
        rate_cid, _ = manual_env.make_conv(messages=_synthetic_history(18))

        def raise_rate_limit(_prompt: str, _mid: str) -> str:
            raise RuntimeError("HTTP 429: rate limit exceeded")

        monkeypatch.setattr(compress, "call_context_summary", raise_rate_limit)
        r3 = await manual_env.post_compact(rate_cid)
        assert r3.status_code == 502
        b3 = r3.json()
        assert b3["code"] == "provider_rate_limit"
        state, active = persistence.load(manual_env.uid, rate_cid)
        assert state is not None and state["generation"] == 0 and active is None
        rate_task = compaction_diagnostics.list_tasks(rate_cid)
        assert len(rate_task) == 1
        assert rate_task[0]["outcome"] == "failure"
        assert rate_task[0]["failure_reason"] == "provider_rate_limit"
        assert rate_task[0]["model_calls"] == 1
        assert rate_task[0]["segmented_calls"] == 0

        # 5) Quality gate rejection leaves the generation and canonical history unchanged.
        quality_cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        monkeypatch.setattr(compress, "call_context_summary", lambda _p, _m: "English summary only. " * 60)
        r4 = await manual_env.post_compact(quality_cid)
        assert r4.status_code == 422
        b4 = r4.json()
        assert b4["ok"] is False and b4["compacted"] is False
        assert b4["code"] == "quality_gate"
        assert b4["generation"] == 0
        state, active = persistence.load(manual_env.uid, quality_cid)
        assert state is not None and state["generation"] == 0 and active is None

        # Diagnostic schema is deliberately content-free.
        quality_tasks = compaction_diagnostics.list_tasks(quality_cid)
        assert len(quality_tasks) == 1
        columns = set(quality_tasks[0])
        assert not columns & {"prompt", "body", "messages", "summary", "summary_text", "api_key", "token"}

    asyncio.run(go())


def test_automatic_and_cancelled_compactions_share_mechanism_and_task_denominator(manual_env, monkeypatch):
    # Automatic path: lower only the synthetic test trigger so it enters the same worker.
    auto_policy = CompactionPolicy(
        enabled=True,
        max_window_fraction=0.04,
        min_window_fraction=0.02,
        verbatim_min_tail_tokens_abs=2_000,
        reserved_tail_messages=10,
        quality_gate_enabled=True,
    )
    monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), auto_policy))
    auto_cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
    auto_result = compress._run_compaction_worker_sync(
        redis_client=manual_env.r,
        redis_key=f"conversation:{manual_env.uid}:{auto_cid}",
        main_model_id=manual_env.model,
        primary_system_l1_chars=0,
        tools_schema_l1_chars=0,
        request_id="synthetic-auto",
    )
    assert auto_result.startswith("ok:")
    auto_tasks = compaction_diagnostics.list_tasks(auto_cid)
    assert len(auto_tasks) == 1
    assert auto_tasks[0]["trigger_kind"] == "automatic"
    assert auto_tasks[0]["trigger_reason"] == "context_threshold"

    # Cancellation propagates and records one failed logical task without a CAS commit.
    monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), manual_env.policy))
    cancel_cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
    conv = compress.load_merged_conversation(
        manual_env.r, f"conversation:{manual_env.uid}:{cancel_cid}"
    )
    assert conv is not None

    def cancel_summary(_prompt: str, _model: str) -> str:
        raise asyncio.CancelledError()

    monkeypatch.setattr(compress, "call_context_summary", cancel_summary)
    with pytest.raises(asyncio.CancelledError):
        context_policy.compact(
            conv,
            user_id=manual_env.uid,
            conversation_id=cancel_cid,
            redis_key=f"conversation:{manual_env.uid}:{cancel_cid}",
            main_model_id=manual_env.model,
            request_id="synthetic-cancel",
            fixed_overhead_tokens=0,
            force=True,
            trigger_reason="manual_compaction",
        )
    state, active = persistence.load(manual_env.uid, cancel_cid)
    assert state is not None and state["generation"] == 0 and active is None
    cancel_tasks = compaction_diagnostics.list_tasks(cancel_cid)
    assert len(cancel_tasks) == 1
    assert cancel_tasks[0]["outcome"] == "failure"
    assert cancel_tasks[0]["failure_reason"] == "cancelled"
    assert cancel_tasks[0]["model_calls"] == 1


def test_provider_overflow_forced_compaction_has_one_content_free_task_row(manual_env, monkeypatch):
    async def go():
        cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        raw_before = deepcopy(manual_env.db.load_messages(cid, owner_id=manual_env.uid))
        outcome = await compress.run_forced_compaction_exclusive(
            user_id=manual_env.uid,
            conversation_id=cid,
            redis_client=manual_env.r,
            redis_key=f"conversation:{manual_env.uid}:{cid}",
            main_model_id=manual_env.model,
            request_id="synthetic-provider-overflow",
            trigger_reason="provider_context_overflow",
        )
        assert outcome.startswith("ok:")
        assert manual_env.db.load_messages(cid, owner_id=manual_env.uid) == raw_before
        tasks = compaction_diagnostics.list_tasks(cid)
        assert len(tasks) == 1
        task = tasks[0]
        assert task["trigger_kind"] == "automatic"
        assert task["trigger_reason"] == "provider_context_overflow"
        assert task["outcome"] == "success" and task["model_calls"] == 1
        assert not set(task) & {
            "prompt", "body", "messages", "summary", "summary_text", "api_key", "token",
        }

        rejected_cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
        monkeypatch.setattr(compress, "call_context_summary", lambda _p, _m: "too short")
        rejected = await compress.run_forced_compaction_exclusive(
            user_id=manual_env.uid,
            conversation_id=rejected_cid,
            redis_client=manual_env.r,
            redis_key=f"conversation:{manual_env.uid}:{rejected_cid}",
            main_model_id=manual_env.model,
            request_id="synthetic-provider-overflow-rejected",
            trigger_reason="provider_context_overflow",
        )
        assert rejected == "skip:empty_summary"
        rejected_tasks = compaction_diagnostics.list_tasks(rejected_cid)
        assert len(rejected_tasks) == 1
        assert rejected_tasks[0]["outcome"] == "failure"
        assert rejected_tasks[0]["failure_reason"] == "empty_summary"

    asyncio.run(go())


def test_context_overflow_classifier_requires_explicit_provider_evidence():
    from agent.llm_system.responses_backend import ResponsesUpstreamError

    assert context_policy._is_explicit_context_overflow(
        ResponsesUpstreamError(502, "Codex: context_length_exceeded")
    )

    class StructuredProviderError(RuntimeError):
        status_code = 400
        body = {"error": {"type": "invalid_request_error", "code": "context_window_exceeded"}}

    assert context_policy._is_explicit_context_overflow(StructuredProviderError("request rejected"))
    assert not context_policy._is_explicit_context_overflow(
        ResponsesUpstreamError(400, "invalid_request_error")
    )
    assert not context_policy._is_explicit_context_overflow(
        ResponsesUpstreamError(429, "context_length_exceeded")
    )
    assert not context_policy._is_explicit_context_overflow(
        ResponsesUpstreamError(500, "context_length_exceeded")
    )
    assert not context_policy._is_explicit_context_overflow(
        ResponsesUpstreamError(413, "request entity too large")
    )
    assert not context_policy._is_explicit_context_overflow(
        RuntimeError("network connection closed while reading context window documentation")
    )


def test_diagnostic_write_failure_never_blocks_compaction(manual_env, monkeypatch):
    cid, _ = manual_env.make_conv(messages=_synthetic_history(18))

    def fail_diagnostic(**_kwargs):
        raise OSError("synthetic diagnostics unavailable")

    monkeypatch.setattr(compaction_diagnostics, "start_task", fail_diagnostic)
    monkeypatch.setattr(compaction_diagnostics, "finish_task", fail_diagnostic)

    async def go():
        response = await manual_env.post_compact(cid)
        assert response.status_code == 200, response.text
        assert response.json()["compacted"] is True
        state, active = persistence.load(manual_env.uid, cid)
        assert state is not None and state["generation"] == 1 and active is not None

    asyncio.run(go())


def test_provider_overflow_activity_tracks_actual_worker_and_clears_on_failure(manual_env, monkeypatch):
    from agent.conversation_system.flops_runner import FlopsRunner

    async def go():
        cid, _ = manual_env.make_conv(messages=_synthetic_history(16))
        redis_key = f"conversation:{manual_env.uid}:{cid}"
        started = asyncio.Event()
        release = asyncio.Event()
        active_frame = asyncio.Event()
        idle_frame = asyncio.Event()
        frames = []
        loop = asyncio.get_running_loop()

        def fail_summary(_prompt, _model):
            loop.call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=5)
            raise RuntimeError("fixture summary failure")

        async def capture(event):
            frame = json.loads(manual_env.server.to_sse(event).removeprefix("data: "))
            frames.append(frame)
            (active_frame if frame["running"] else idle_frame).set()

        monkeypatch.setattr(compress, "call_context_summary", fail_summary)
        runner = object.__new__(FlopsRunner)
        runner.conv_key = redis_key
        runner.emit = capture
        runner._compaction_activity_visible = False
        runner._compaction_activity_task = asyncio.create_task(runner._watch_compaction_activity())
        task = asyncio.create_task(compress.run_forced_compaction_exclusive(
            user_id=manual_env.uid,
            conversation_id=cid,
            redis_client=manual_env.r,
            redis_key=redis_key,
            main_model_id=manual_env.model,
            request_id="fixture-overflow",
            trigger_reason="provider_context_overflow",
        ))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            await asyncio.wait_for(active_frame.wait(), timeout=3)
            assert frames[0] == {"type": "context_compaction_activity", "running": True}
            status = (await manual_env.get_compact_status(cid)).json()
            assert status["status"] == "running"
            assert status["trigger_kind"] == "automatic"
        finally:
            release.set()
            try:
                assert (await task).startswith("skip:")
                await asyncio.wait_for(idle_frame.wait(), timeout=3)
            finally:
                await runner._stop_compaction_activity()
        assert frames[-1] == {"type": "context_compaction_activity", "running": False}

    asyncio.run(go())


@pytest.mark.parametrize(("summary", "code", "reason", "field", "expected"), [
    ("", "empty_summary", "empty_summary_segment", "summary_chars", 0),
    ("诊" * 79, "too_short", "empty_summary", "minimum_chars", 80),
    ("诊" * 799, "too_short", "quality_gate", "minimum_chars", 800),
    ("negative-control English only " * 80, "language_shift", "quality_gate", "cjk_drop_threshold", 0.25),
])
def test_manual_quality_diagnostics(manual_env, monkeypatch, caplog, summary, code, reason, field, expected):
    cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
    monkeypatch.setattr(compress, "call_context_summary", lambda _p, _m: summary)
    asyncio.run(manual_env.post_compact(cid))
    task, = compaction_diagnostics.list_tasks(cid)
    assert task["failure_reason"] == reason
    raw = task["diagnostics_json"]
    details = json.loads(raw)
    assert details["code"] == code
    assert details["fold" if not summary else "quality"][field] == expected
    assert "candidate" not in details["budget"]
    assert details["budget"]["current"]["total_tokens"] > details["budget"]["selected_tail_wire_tokens"]
    assert "negative-control" not in raw + caplog.text
    assert "context_compaction_result" in caplog.text
    state, active = persistence.load(manual_env.uid, cid)
    assert state is not None and state["generation"] == 0 and active is None


@pytest.mark.parametrize("quality_enabled", [True, False])
def test_repeated_summary_commits_with_replacement_budget(manual_env, monkeypatch, caplog, quality_enabled):
    cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
    before = deepcopy(manual_env.db.load_messages(cid, owner_id=manual_env.uid))
    line = "合成摘要保留原始历史并核对压缩代际预算。" * 30
    raw = "\n".join([line] * 4)
    placeholder = "（repeat：“合成摘要保留原始历史并核对压缩...”）"
    expected = "\n".join([line, line, placeholder, placeholder])
    monkeypatch.setattr(compress, "call_context_summary", lambda _p, _m: raw)
    monkeypatch.setattr(compress, "quality_gate_enabled", lambda: quality_enabled)

    response = asyncio.run(manual_env.post_compact(cid))
    assert response.status_code == 200, response.text
    state, active = persistence.load(manual_env.uid, cid)
    assert state is not None and state["generation"] == 1 and active is not None
    assert active.summary_text == expected
    task, = compaction_diagnostics.list_tasks(cid)
    budget = json.loads(task["diagnostics_json"])["budget"]["candidate"]
    config, _ = compress.context_policy_config()
    assert budget["summary_content_tokens"] == config.estimate_tokens(stable.SUMMARY_SYSTEM_TAG + expected)
    assert budget["summary_content_tokens"] < config.estimate_tokens(stable.SUMMARY_SYSTEM_TAG + raw)
    assert budget["total_tokens"] == state["committed_tokens"]
    assert manual_env.db.load_messages(cid, owner_id=manual_env.uid) == before
    assert placeholder not in task["diagnostics_json"] + caplog.text
    assert line not in task["diagnostics_json"] + caplog.text


@pytest.mark.parametrize("worker", [True, False])
def test_legacy_compaction_commits_replaced_summary(manual_env, monkeypatch, worker):
    cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
    redis_key = f"conversation:{manual_env.uid}:{cid}"
    conv = compress.load_merged_conversation(manual_env.r, redis_key)
    assert conv is not None
    before = deepcopy(conv["messages"])
    line = "合成摘要保留原始历史并核对压缩代际预算。" * 30
    raw = "\n".join([line] * 3)
    expected = "\n".join([line, line, "（repeat：“合成摘要保留原始历史并核对压缩...”）"])
    monkeypatch.setattr(context_policy, "ENABLED", False)
    monkeypatch.setattr(compress, "_plan_new_compaction", lambda *_a, **_k: {"new_until": 20, "prev_text": ""})
    monkeypatch.setattr(compress, "_call_summary_llm", lambda _p, _m: raw)
    records = []
    monkeypatch.setattr(
        compress, "append_compaction_record_and_set_active",
        lambda *_a, record, **_k: records.append(record) or True,
    )

    if worker:
        result = compress._run_compaction_worker_sync(
            redis_client=manual_env.r, redis_key=redis_key, main_model_id=manual_env.model,
            primary_system_l1_chars=0, tools_schema_l1_chars=0, request_id="synthetic-legacy",
            trigger_reason="manual_test",
        )
        assert result.startswith("ok:")
    else:
        _, success = compress.maybe_compress_and_update_conversation(
            conv, redis_client=manual_env.r, redis_key=redis_key, main_model_id=manual_env.model,
        )
        assert success
    record, = records
    assert record["summary_text"] == expected
    assert conv["messages"] == before


def test_automatic_refusal_records_origin_with_capture_disabled(manual_env, monkeypatch, caplog):
    from types import SimpleNamespace
    from agent.llm_system import request_capture

    cid, _ = manual_env.make_conv(messages=_synthetic_history(18))
    redis_key = f"conversation:{manual_env.uid}:{cid}"
    runner = SimpleNamespace(user_id=manual_env.uid, conversation_id=cid, chat_run_id="synthetic-run", step=4)
    monkeypatch.setattr(request_capture, "owner_control", lambda _: None)
    monkeypatch.setattr(compress, "context_wire_safe_tokens", lambda _: 1)
    conv = compress.load_merged_conversation(manual_env.r, redis_key)
    assert conv is not None
    context_policy.ensure(manual_env.uid, cid, conv, manual_env.model, 0)

    @request_capture.capture_compaction_schedule
    async def preflight(_runner):
        return await compress.schedule_async_compaction_if_idle(
            user_id=manual_env.uid, conversation_id=cid, redis_client=manual_env.r,
            redis_key=redis_key, main_model_id=manual_env.model, request_id="synthetic-preflight",
            conversation_hint=conv, primary_system_l1_tokens=73, tools_schema_l1_tokens=91,
        )

    policy = CompactionPolicy(enabled=True, max_window_fraction=0.04,
                             min_window_fraction=0.02, reserved_tail_messages=10)
    monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), policy))
    assert asyncio.run(preflight(runner)) == "not_needed"
    report = next(json.loads(r.message.split("context_compaction_result ", 1)[1])
                  for r in caplog.records if r.message.startswith("context_compaction_result "))
    assert (report["run_id"], report["step"], report["request_id"]) == ("synthetic-run", 5, "synthetic-preflight")
    assert report["code"] == "recent_tail_exceeds_send_safety"
    budget = report["budget"]
    assert budget["fixed_overhead_tokens"] == 73 + 91
    assert budget["recent_total_without_summary_tokens"] > budget["send_safety_tokens"] == 1
    assert compaction_diagnostics.list_tasks(cid) == []


@pytest.mark.parametrize(("case", "encrypted", "capture_status", "code"), [
    ("short", True, "encrypted", "too_short"),
    ("extreme", True, "encrypted", "too_short"),
    ("language", True, "encrypted", "language_shift"),
    ("cas", True, "encrypted", "concurrent_generation"),
    ("budget", True, "encrypted", "post_compaction_send_safety_exceeded"),
    ("late_missing_key", True, "missing_conversation_key", "too_short"),
    ("incomplete", True, "encrypted", "summary_incomplete"),
    ("empty", True, "no_candidate", "empty_summary"),
    ("provider_error", True, "no_candidate", "provider_rate_limit"),
    ("missing_key", True, "missing_conversation_key", "missing_conversation_key"),
    ("encrypt_error", True, "encryption_failed", "too_short"),
    ("log_error", True, "log_write_failed", "too_short"),
    ("short", False, "conversation_has_no_key", "too_short"),
    ("success", True, None, None),
])
def test_failed_summary_ciphertext(manual_env, monkeypatch, caplog, tmp_path, case, encrypted, capture_status, code):
    import subprocess
    import sys

    from agent.conversation_system.rejected_summary import decrypt_rejected_summary
    from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
    from flops_agent.crypto.aes import AesGcmError

    monkeypatch.setattr(compaction_diagnostics, "logs_dir", lambda: tmp_path)
    sink = tmp_path / "failed-compaction-summaries.jsonl"
    if case == "log_error":
        sink.write_text("")
        sink.chmod(0o644)
    cid, key = manual_env.make_conv(messages=_synthetic_history(18), encrypted=encrypted)
    marker = "合成失败摘要\n保持换行"
    candidate = marker
    if case in ("cas", "budget"):
        repeated = "这是一段用于并发提交回归的合成摘要。" * 55
        candidate = "\n".join([marker, repeated, repeated, repeated])
        if case == "cas":
            compare_and_swap = persistence.compare_and_swap
            monkeypatch.setattr(persistence, "compare_and_swap",
                                lambda *args, **kwargs: False if len(args) == 5 else compare_and_swap(*args, **kwargs))
        else:
            def refuse_budget(*_args, **_kwargs):
                raise context_policy.stable.ProjectionFailure("post_compaction_send_safety_exceeded")
            monkeypatch.setattr(context_policy.stable, "next_generation", refuse_budget)
    elif case == "language":
        candidate = ("Synthetic failure with a different language. " * 50).strip()
    if case == "encrypt_error":
        def fail_encrypt(*_args, **_kwargs):
            raise RuntimeError(marker)
        monkeypatch.setattr(context_policy, "encrypt_rejected_summary", fail_encrypt)
    if case != "success":
        def summarize(_prompt, _model):
            if case == "provider_error":
                raise RuntimeError("HTTP 429 " + marker)
            if case == "incomplete":
                raise compress.IncompleteContextSummary(candidate)
            if case == "late_missing_key":
                clear_active_kconv()
            return "" if case == "empty" else candidate
        monkeypatch.setattr(compress, "call_context_summary", summarize)

    if case == "missing_key":
        result = compress._run_compaction_worker_sync(
            redis_client=manual_env.r, redis_key=f"conversation:{manual_env.uid}:{cid}",
            main_model_id=manual_env.model, primary_system_l1_chars=0, tools_schema_l1_chars=0,
            request_id="synthetic-key-unavailable", force=True, trigger_reason="manual_compaction",
        )
        assert result == "skip:missing_conversation_key"
    elif case == "language":
        # Exercise the automatic worker with a request-scoped key.
        policy = CompactionPolicy(enabled=True, max_window_fraction=0.04, min_window_fraction=0.02,
                                  reserved_tail_messages=10)
        monkeypatch.setattr(compress, "context_policy_config", lambda: (ProjectionConfig(), policy))
        assert key is not None
        key_token = set_active_kconv(key)
        try:
            result = compress._run_compaction_worker_sync(
                redis_client=manual_env.r, redis_key=f"conversation:{manual_env.uid}:{cid}",
                main_model_id=manual_env.model, primary_system_l1_chars=0, tools_schema_l1_chars=0,
                request_id="synthetic-auto-capture",
            )
        finally:
            clear_active_kconv(key_token)
        assert result == "skip:quality_gate"
    else:
        body = {"k_conv_wire": base64.b64encode(
            encrypt_with_transport_pub(manual_env.server.TRANSPORT_KEY, key)).decode()} if key else {}
        if case == "extreme":
            assert key is not None
            session = manual_env.rt.load_session_sync(cid, owner_id=manual_env.uid, keys={"k_conv": key})
            assert session is not None
            boundary = next(i for i in range(len(session.messages) - 10, len(session.messages))
                            if session.messages[i].get("role") == "user")
            run_boundary.record(user_id=manual_env.uid, conversation_id=cid, run_id="synthetic-encrypted-boundary",
                                messages=session.messages, start_exclusive_end=boundary, trigger_kind="background_trigger")
            body["mode"] = "extreme_latest_run"
        response = asyncio.run(manual_env.post_compact(cid, body=body))
        assert response.json()["compacted"] is (case == "success")

    task, = compaction_diagnostics.list_tasks(cid)
    details = json.loads(task["diagnostics_json"])
    reports = [r.message for r in caplog.records if r.message.startswith("context_compaction_result ")]
    assert details.get("summary_capture_status") == capture_status
    if case != "success":
        assert candidate not in task["diagnostics_json"] + caplog.text
    assert "failed_summary_ciphertext" not in details
    if key:
        assert base64.b64encode(key).decode() not in caplog.text
    if case == "success":
        assert not reports and not sink.exists()
        return
    line, = reports
    report = json.loads(line.split(" ", 1)[1])
    assert report["code"] == code
    assert "failed_summary_ciphertext" not in report
    if capture_status != "encrypted":
        assert not sink.exists() or not sink.read_text()
        return

    assert sink.stat().st_mode & 0o777 == 0o600
    assert candidate not in sink.read_text()
    report = json.loads(sink.read_text())
    assert report["code"] == code and report["task_id"] == task["task_id"]
    assert key is not None
    assert base64.b64encode(key).decode() not in sink.read_text()
    bundle = {"schema_version": 1, "conv_id": cid, "user_id": manual_env.uid,
              "bound_agent_id": None, "exported_at": "2026-01-01T00:00:00Z",
              "k_conv_b64": base64.b64encode(key).decode()}
    assert decrypt_rejected_summary(report, bundle) == candidate
    if case != "short":
        return
    with pytest.raises(ValueError, match="another conversation"):
        decrypt_rejected_summary(report, {**bundle, "conv_id": "other-synthetic-conversation"})
    with pytest.raises(AesGcmError):
        decrypt_rejected_summary(report, {**bundle, "k_conv_b64": base64.b64encode(os.urandom(32)).decode()})
    with pytest.raises(AesGcmError):
        decrypt_rejected_summary({**report, "task_id": "ct-other-synthetic"}, bundle)
    with pytest.raises(ValueError, match="no K_conv"):
        decrypt_rejected_summary(report, {**bundle, "k_conv_b64": None})

    # Exercise the real v1 envelope and CLI with Redis deliberately unavailable.
    log_file = tmp_path / "failure.log"
    log_file.write_text(sink.read_text())
    blob = "flops-diag:v1:" + base64.b64encode(json.dumps(bundle).encode()).decode()
    result = subprocess.run(
        [sys.executable, "scripts/dev_decrypt_diag.py", "--failed-summary-log", str(log_file),
         "--redis-url", "redis://127.0.0.1:1/7"],
        input=blob, capture_output=True, text=True, check=True, timeout=15,
    )
    assert result.stdout == candidate
    assert result.stderr == ""
