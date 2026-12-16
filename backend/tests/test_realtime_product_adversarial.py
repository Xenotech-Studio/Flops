"""Adversarial regression tests for ALL 13 independent review findings
(``/tmp/realtime-product-review-3b045b44.md``).

Exercises REAL product components inside the isolated test sandbox:
- REAL ``FlopsDatabase`` + SQLite ``BEGIN IMMEDIATE`` + Unix-socket Redis
- REAL ``KernelChatV2Run`` (real ``async def is_active()``)
- REAL ``context_policy_data.load`` & ``agent_run_crypto`` sealed summary guard
- REAL ``build_available_tools_for_chat`` + REAL ``_flops_tool_executor`` + ``DEFAULT_REGISTRY``
- REAL ``TransportKey`` RSA-OAEP + ``K_conv`` / ``K_agent`` AES-GCM verification
- REAL ``server.app`` HTTP + WebSocket routes (``chat_v2``, ``compact``, ``continue``,
  ``agent``, ``upgrade_to_encrypted``, ``upgrade_encrypted_kconv``, ``send_queue/drain``,
  ``DELETE /api/conversations/{id}``)
- REAL ``runtime.load_session`` + Redis ``message_order`` alignment after hangup

TEST CLASSIFICATION:
- All Flops product layers above are REAL (unmocked).
- Upstream OpenAI / Qwen-Omni provider WebSockets are offline fakes (NO network, NO real keys).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import threading
import time
import uuid
import warnings
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest
import redis
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from flops_agent.crypto.transport import encrypt_with_transport_pub
from flops_agent.realtime import SessionWriteBackEvent

from agent.conversation_system.data import compaction as compaction_data
from agent.conversation_system.data import context_policy as context_policy_data
from agent.conversation_system.data import inbound as inbound_data
from agent.conversation_system.kernel_chatv2 import KernelChatV2Run
from agent.conversation_system.store import (
    append_conversation_messages,
    message_order_key,
    patch_conversation_root_meta,
    save_merged_conversation,
)
from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv
from agent.identity_system.crypto import encrypt_agent_record_for_storage
from agent.identity_system.storage import _agent_record_key  # pyright: ignore[reportPrivateUsage]
from agent.llm_system import user_provider_keys
from agent.realtime_system import (
    ActiveRealtimeCall,
    RealtimeCallError,
    RealtimeSessionWriteBackApplier,
    build_product_realtime_seed,
    load_session_history_for_realtime,
    realtime_call_manager,
)
from agent.realtime_system import data as realtime_data
from agent.realtime_system.protocol import MAX_CONTROL_FRAME_BYTES
from infra import redis_clients

# Reuse offline upstream provider WS harness from integration suite
from test_realtime_product_integration import (
    _OfflineProviderWS,
    _QueuedProviderTransport,
    _recv_until,
    _wrap_kconv,
    rt_env,  # noqa: F401  (pytest fixture)
)


def _make_wb(
    *,
    cid: str,
    call_id: str,
    record_kind: str,
    operation: str,
    msg: Dict[str, Any],
    idem_key: str,
    replaces_ext: Optional[str] = None,
) -> SessionWriteBackEvent:
    return SessionWriteBackEvent(
        session_id=cid,
        call_id=call_id,
        record_kind=record_kind,  # type: ignore[arg-type]
        messages=(msg,),
        fidelity="exact_text",
        operation=operation,  # type: ignore[arg-type]
        idempotency_key=idem_key,
        causal_index=1,
        item_id=msg.get("external_id"),
        replaces_external_id=replaces_ext,
    )


# ── Issue #1: Concurrent task_event & message inserts NEVER corrupt replace target ──


def test_adversarial_1_concurrent_task_event_and_message_append_never_corrupts_replace(
    rt_env: Any,
) -> None:
    """Reproduces Finding #1 (4a task-event-999 + 4b concurrent normal message):
    inserting concurrent messages right before append AND right before replace
    MUST NEVER overwrite CONCURRENT_MSG_MUST_SURVIVE or trigger MessageIdentityViolation."""
    uid = f"u_adv1_{uuid.uuid4().hex[:8]}"
    cid = f"conv_adv1_{uuid.uuid4().hex[:8]}"
    conv_key = rt_env.create_conv(uid, cid, messages=[{"role": "user", "content": "msg0", "_msg_id": "m0"}])

    # Wrap FlopsDatabase.append_messages to inject a concurrent writer right before the realtime append!
    db = rt_env.database
    orig_append = db.append_messages
    inject_once = {"done": False}

    def _racy_append(session_id: str, messages: List[Dict[str, Any]], *, owner_id: str = "", keys: Any = None) -> None:
        if not inject_once["done"] and session_id == cid:
            inject_once["done"] = True
            append_conversation_messages(
                rt_env.redis,
                conv_key,
                [
                    {
                        "role": "user",
                        "content": "bg task finished",
                        "_msg_id": "task-event-999",
                        "isMeta": True,
                        "kind": "task_event",
                    },
                    {
                        "role": "user",
                        "content": "CONCURRENT_MSG_MUST_SURVIVE",
                        "_msg_id": "m_concurrent_1",
                    },
                ],
            )
        orig_append(session_id, messages, owner_id=owner_id, keys=keys)

    db.append_messages = _racy_append
    try:
        applier = RealtimeSessionWriteBackApplier(
            database=db,
            user_id=uid,
            conversation_id=cid,
            call_id="rt_adv1",
            encrypted=False,
            keys=None,
            initial_idempotency_keys=set(),
            initial_ext_msg_ids={},
        )

        async def _run() -> None:
            wb_placeholder = _make_wb(
                cid=cid,
                call_id="rt_adv1",
                record_kind="user_audio_placeholder",
                operation="append",
                msg={"role": "user", "content": "[voice audio]", "external_id": "rt_ext_u1"},
                idem_key="k_ph_1",
            )
            ids = await applier.apply(wb_placeholder)
            assert ids == ("rt_ext_u1",)

            # Inject ANOTHER concurrent message right BEFORE replace runs!
            append_conversation_messages(
                rt_env.redis,
                conv_key,
                [{"role": "user", "content": "SECOND_CONCURRENT", "_msg_id": "m_concurrent_2"}],
            )

            wb_asr = _make_wb(
                cid=cid,
                call_id="rt_adv1",
                record_kind="user_transcript",
                operation="replace",
                msg={"role": "user", "content": "Transcribed speech", "external_id": "rt_ext_u1"},
                idem_key="k_asr_1",
                replaces_ext="rt_ext_u1",
            )
            replaced_ids = await applier.apply(wb_asr)
            assert len(replaced_ids) == 1

            # Follow-up replace on the SAME item (after _msg_id reissue!) MUST also target the exact item!
            wb_asr_v2 = _make_wb(
                cid=cid,
                call_id="rt_adv1",
                record_kind="user_transcript",
                operation="replace",
                msg={"role": "user", "content": "Transcribed speech v2", "external_id": "rt_ext_u1"},
                idem_key="k_asr_2",
                replaces_ext="rt_ext_u1",
            )
            await applier.apply(wb_asr_v2)

        asyncio.run(_run())
    finally:
        db.append_messages = orig_append

    stored = db.load_messages(cid, owner_id=uid)
    contents = [m["content"] for m in stored]
    assert "bg task finished" in contents
    assert "CONCURRENT_MSG_MUST_SURVIVE" in contents
    assert "SECOND_CONCURRENT" in contents
    assert "Transcribed speech v2" in contents
    assert "[voice audio]" not in contents
    # Verify task-event-999 kept its exact identity untouched!
    assert any(m.get("_msg_id") == "task-event-999" and m["content"] == "bg task finished" for m in stored)


# ── Issue #2: finalize_call MUST keep mutual exclusion locked until final write-backs commit ──


def test_adversarial_2_finalize_call_keeps_mutex_locked_until_final_writebacks_commit(
    rt_env: Any,
) -> None:
    """Reproduces Finding #2: while finalize_call is still committing final_write_backs,
    has_active_call() MUST remain True and concurrent _reserve_call_slot MUST fail 409."""
    uid = f"u_adv2_{uuid.uuid4().hex[:8]}"
    cid = f"conv_adv2_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid)

    write_entered = threading.Event()
    allow_write_finish = threading.Event()

    applier = RealtimeSessionWriteBackApplier(
        database=rt_env.database,
        user_id=uid,
        conversation_id=cid,
        call_id="rt_adv2",
        encrypted=False,
        keys=None,
        initial_idempotency_keys=set(),
        initial_ext_msg_ids={},
    )
    orig_apply_sync = applier._apply_sync  # pyright: ignore[reportPrivateUsage]

    def _slow_apply_sync(wb: SessionWriteBackEvent) -> tuple[str, ...]:
        write_entered.set()
        allow_write_finish.wait(timeout=5.0)
        return orig_apply_sync(wb)

    applier._apply_sync = _slow_apply_sync  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]

    final_wb = _make_wb(
        cid=cid,
        call_id="rt_adv2",
        record_kind="interrupted_assistant_transcript",
        operation="append",
        msg={"role": "assistant", "content": "FINAL_UNCOMMITTED", "external_id": "rt_final_2"},
        idem_key="k_final_2",
    )

    class _StubBridge:
        async def end_call(self, *, reason: str = "call_ended") -> Any:
            from flops_agent.realtime import RealtimeCallSummary
            return RealtimeCallSummary(
                call_id="rt_adv2",
                session_id=cid,
                provider="openai",
                model="gpt-realtime",
                close_reason="call_ended",
                history_replay_report=None,
                write_back_count=1,
                tool_calls_completed=0,
                tool_calls_aborted=0,
                interruptions=1,
                final_write_backs=(final_wb,),
            )

    async def _run() -> None:
        handle = await realtime_call_manager._reserve_call_slot(  # pyright: ignore[reportPrivateUsage]
            user_id=uid,
            conversation_id=cid,
            call_id="rt_adv2",
            provider="openai",
            model="gpt-realtime",
        )
        handle.bridge = _StubBridge()  # type: ignore[assignment]
        handle.applier = applier

        fin_task = asyncio.create_task(realtime_call_manager.finalize_call(handle, reason="call_ended"))
        # Wait until final_write_back is actively inside SQLite write thread
        await asyncio.to_thread(write_entered.wait, 2.0)
        assert write_entered.is_set()

        # Mutex MUST STILL BE HELD while final_write_backs have not committed!
        assert realtime_call_manager.has_active_call(uid, cid) is True
        assert await realtime_call_manager.has_active_call_async(uid, cid) is True
        with pytest.raises(RealtimeCallError) as exc_info:
            await realtime_call_manager._reserve_call_slot(  # pyright: ignore[reportPrivateUsage]
                user_id=uid,
                conversation_id=cid,
                call_id="rt_adv2_intruder",
                provider="openai",
                model="gpt-realtime",
            )
        assert exc_info.value.http_status == 409
        assert exc_info.value.code == "realtime_call_already_active"

        # Now let write finish -> finalize_call completes -> mutex released -> message IS committed!
        allow_write_finish.set()
        await fin_task
        assert realtime_call_manager.has_active_call(uid, cid) is False
        stored = rt_env.database.load_messages(cid, owner_id=uid)
        assert [m["content"] for m in stored] == ["FINAL_UNCOMMITTED"]

    asyncio.run(_run())


# ── Issue #3: call.end while downlink has a yielded write-back in flight MUST NOT drop it ──


def test_adversarial_3_downlink_cancel_on_call_end_never_drops_yielded_writeback(
    rt_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces Finding #3: a SessionWriteBackEvent already popped from bridge.events()
    and slow to commit when call.end arrives MUST be durably persisted before call.ended."""
    uid = f"u_adv3_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_adv3_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-adv3-byok")
    rt_env.create_conv(uid, cid)

    entered_wb = threading.Event()
    release_wb = threading.Event()
    orig_apply_sync = RealtimeSessionWriteBackApplier._apply_sync  # pyright: ignore[reportPrivateUsage]

    def _delayed_apply(self: RealtimeSessionWriteBackApplier, wb: SessionWriteBackEvent) -> tuple[str, ...]:
        if any(m.get("content") == "MUST_NOT_BE_LOST_ON_HANGUP" for m in wb.messages):
            entered_wb.set()
            release_wb.wait(timeout=5.0)
        return orig_apply_sync(self, wb)

    monkeypatch.setattr(RealtimeSessionWriteBackApplier, "_apply_sync", _delayed_apply)

    ws_up = _OfflineProviderWS([
        {"type": "response.created", "response": {"id": "r_adv3"}},
        {
            "type": "response.output_audio_transcript.done",
            "response_id": "r_adv3",
            "item_id": "a_adv3",
            "transcript": "MUST_NOT_BE_LOST_ON_HANGUP",
        },
        {"type": "response.done", "response": {"id": "r_adv3", "status": "completed"}},
    ])
    transport = _QueuedProviderTransport([ws_up])

    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport)
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            assert ws.receive_json()["type"] == "call.ready"

            # Wait until _downlink has ALREADY popped the write-back from bridge.events()
            # and entered applier._apply_sync, then immediately send call.end!
            assert entered_wb.wait(timeout=3.0)
            ws.send_json({"type": "call.end"})
            # Release the slow write shortly after call.end hits the server
            time.sleep(0.05)
            release_wb.set()
            _, ended = _recv_until(ws, "call.ended")
            assert ended["close_reason"] == "call_ended"

    stored = rt_env.database.load_messages(cid, owner_id=uid)
    assert [m["content"] for m in stored] == ["MUST_NOT_BE_LOST_ON_HANGUP"]


# ── Issue #4: Cancelling applier.apply() NEVER unlocks early or overlaps threads ──


def test_adversarial_4_applier_cancellation_never_releases_lock_early_or_overlaps_threads(
    rt_env: Any,
) -> None:
    """Reproduces Finding #4: cancelling task t1 awaiting applier.apply(wb1) MUST NOT allow
    applier.apply(wb2) to enter _apply_sync concurrently while wb1's thread is still running."""
    uid = f"u_adv4_{uuid.uuid4().hex[:8]}"
    cid = f"conv_adv4_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid)

    applier = RealtimeSessionWriteBackApplier(
        database=rt_env.database,
        user_id=uid,
        conversation_id=cid,
        call_id="rt_adv4",
        encrypted=False,
        keys=None,
        initial_idempotency_keys=set(),
        initial_ext_msg_ids={},
    )
    orig_apply_sync = applier._apply_sync  # pyright: ignore[reportPrivateUsage]
    in_critical = {"count": 0, "overlap": False}
    wb1_entered = threading.Event()
    wb1_release = threading.Event()
    order: List[str] = []

    def _instrumented(wb: SessionWriteBackEvent) -> tuple[str, ...]:
        in_critical["count"] += 1
        if in_critical["count"] > 1:
            in_critical["overlap"] = True
        try:
            key = wb.idempotency_key
            order.append(f"start:{key}")
            if key == "wb1":
                wb1_entered.set()
                wb1_release.wait(timeout=5.0)
            res = orig_apply_sync(wb)
            order.append(f"end:{key}")
            return res
        finally:
            in_critical["count"] -= 1

    applier._apply_sync = _instrumented  # type: ignore[method-assign]  # pyright: ignore[reportPrivateUsage]

    async def _run() -> None:
        wb1 = _make_wb(
            cid=cid, call_id="rt_adv4", record_kind="user_transcript", operation="append",
            msg={"role": "user", "content": "First", "external_id": "e1"}, idem_key="wb1",
        )
        wb2 = _make_wb(
            cid=cid, call_id="rt_adv4", record_kind="assistant_text", operation="append",
            msg={"role": "assistant", "content": "Second", "external_id": "e2"}, idem_key="wb2",
        )
        t1 = asyncio.create_task(applier.apply(wb1))
        await asyncio.to_thread(wb1_entered.wait, 2.0)
        assert wb1_entered.is_set()

        # Cancel caller t1 while wb1 is still executing inside the thread!
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        # Immediately schedule wb2 -> MUST wait strictly until wb1 finishes!
        t2 = asyncio.create_task(applier.apply(wb2))
        await asyncio.sleep(0.05)
        assert not t2.done()
        wb1_release.set()
        await t2
        await applier.drain()

    asyncio.run(_run())
    assert in_critical["overlap"] is False
    assert order == ["start:wb1", "end:wb1", "start:wb2", "end:wb2"]
    assert [m["content"] for m in rt_env.database.load_messages(cid, owner_id=uid)] == ["First", "Second"]


# ── Issue #5: Real async KernelChatV2Run.is_active() with zero RuntimeWarning ──


def test_adversarial_5_real_async_kernel_chatv2_run_active_vs_finished_no_warning(
    rt_env: Any,
) -> None:
    """Reproduces Finding #5: uses REAL KernelChatV2Run (async def is_active).
    Active run blocks call; finished run does NOT block call; ZERO unawaited-coroutine warnings."""
    uid = f"u_adv5_{uuid.uuid4().hex[:8]}"
    cid = f"conv_adv5_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid)

    run = KernelChatV2Run(f"run_adv5_{uuid.uuid4().hex[:8]}", session_id=cid, owner_id=uid)
    run.user_id = uid
    run.conversation_id = cid

    orig_find = rt_env.server.runtime.runs.find
    rt_env.server.runtime.runs.find = lambda sid: run if sid == cid else orig_find(sid)  # type: ignore[method-assign]
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            assert asyncio.run(realtime_call_manager._has_active_text_run(uid, cid)) is True  # pyright: ignore[reportPrivateUsage]
            asyncio.run(run.finish())
            assert asyncio.run(realtime_call_manager._has_active_text_run(uid, cid)) is False  # pyright: ignore[reportPrivateUsage]
        coro_warnings = [w for w in caught if "never awaited" in str(w.message)]
        assert coro_warnings == []
    finally:
        rt_env.server.runtime.runs.find = orig_find  # type: ignore[method-assign]


# ── Issue #6: Compaction context_policy + isMeta alignment + NO protected summary leak ──


def test_adversarial_6_compaction_context_policy_ismeta_alignment_and_no_protected_summary_leak(
    rt_env: Any,
) -> None:
    """Reproduces Finding #6:
    A) 2 isMeta rows before covers_exclusive_end -> POST_COMPACT_MUST_KEEP_1 & 2 preserved!
    B) Protected summary ciphertext envelope NEVER leaked into summary_text!
    C) v3 context_projection_state_v1 with active_summary_id=None NEVER resurrects stale compaction!"""
    uid = f"u_adv6_{uuid.uuid4().hex[:8]}"

    # Case A: isMeta rows before compaction boundary
    cid_a = f"conv_adv6a_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(
        uid,
        cid_a,
        messages=[
            {"role": "user", "content": "meta row 0", "_msg_id": "m0", "isMeta": True},
            {"role": "user", "content": "old user 1", "_msg_id": "m1"},
            {"role": "user", "content": "meta row 2", "_msg_id": "m2", "isMeta": True},
            {"role": "assistant", "content": "old asst 3", "_msg_id": "m3"},
            {"role": "user", "content": "POST_COMPACT_MUST_KEEP_1", "_msg_id": "m4"},
            {"role": "assistant", "content": "POST_COMPACT_MUST_KEEP_2", "_msg_id": "m5"},
        ],
    )
    compaction_data.save_compaction({
        "id": "cs-6a",
        "conversation_id": cid_a,
        "summary_text": "Summary of m0..m3",
        "covers_exclusive_end": 4,
    })
    patch_conversation_root_meta(rt_env.redis, f"conversation:{uid}:{cid_a}", {"active_context_summary_id": "cs-6a"})

    loaded_a = load_session_history_for_realtime(rt_env.database, user_id=uid, conversation_id=cid_a)
    assert loaded_a.compaction is not None
    assert loaded_a.compaction.covers_exclusive_end == 2  # 4 raw minus 2 skipped isMeta == 2!
    seed_a = build_product_realtime_seed(loaded_a)
    seed_texts_a = [getattr(it, "text", "") for it in seed_a.items]
    assert seed_a.summary_text == "Summary of m0..m3"
    assert seed_texts_a == ["POST_COMPACT_MUST_KEEP_1", "POST_COMPACT_MUST_KEEP_2"]

    # Case B: sealed protected-agent summary envelope MUST NEVER leak!
    cid_b = f"conv_adv6b_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid_b, messages=[{"role": "user", "content": "hi", "_msg_id": "mb0"}])
    sealed_env = 'flops:protected-agent-summary:v1:[{"v":1,"agent_id":"a1","run_id":"r1"},"AAAA"]'
    compaction_data.save_compaction({
        "id": "cs-6b",
        "conversation_id": cid_b,
        "summary_text": sealed_env,
        "covers_exclusive_end": 1,
    })
    patch_conversation_root_meta(rt_env.redis, f"conversation:{uid}:{cid_b}", {"active_context_summary_id": "cs-6b"})
    loaded_b = load_session_history_for_realtime(rt_env.database, user_id=uid, conversation_id=cid_b)
    assert loaded_b.compaction is None

    # Case C: v3 context_projection_state_v1 explicitly has active_summary_id=None -> stale compaction NOT resurrected!
    cid_c = f"conv_adv6c_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid_c, messages=[{"role": "user", "content": "msg_c", "_msg_id": "mc0"}])
    compaction_data.save_compaction({
        "id": "cs-stale",
        "conversation_id": cid_c,
        "summary_text": "STALE_DO_NOT_RESURRECT",
        "covers_exclusive_end": 1,
    })
    context_policy_data.compare_and_swap(
        uid,
        cid_c,
        None,
        {"projection_id": "p1", "active_summary_id": None},
        record=None,
    )
    loaded_c = load_session_history_for_realtime(rt_env.database, user_id=uid, conversation_id=cid_c)
    assert loaded_c.compaction is None


# ── Issue #7: x_research forbidden, multi-endpoint 409 mutex, pending send_queue, DELETE cleanup ──


def test_adversarial_7_policy_x_research_and_multi_endpoint_mutex_and_delete_cleanup(
    rt_env: Any,
) -> None:
    """Reproduces Finding #7 across real FastAPI routes."""
    uid = f"u_adv7_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-adv7-byok")
    headers = {"Authorization": f"Bearer {tok}"}

    # 1. purpose == "x_research" MUST be rejected by realtime WS (4403)!
    cid_x = f"conv_adv7x_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid_x)
    patch_conversation_root_meta(rt_env.redis, f"conversation:{uid}:{cid_x}", {"purpose": "x_research"})

    # 2. Normal conversation with active realtime call -> compact/continue/upgrade/drain return 409!
    cid_m = f"conv_adv7m_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid_m, messages=[{"role": "user", "content": "hi", "_msg_id": "m7"}])

    # 3. Conversation with pending inbound send_queue item -> call.start returns 4409 send_queue_pending!
    cid_q = f"conv_adv7q_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid_q)

    ws1 = _OfflineProviderWS()
    transport = _QueuedProviderTransport([ws1])

    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport)
        inbound_data.accept(
            uid,
            cid_q,
            f"cm_{uuid.uuid4().hex[:8]}",
            {"message": "queued msg"},
            "fp_adv7",
            encrypted=False,
        )

        # x_research rejected
        with client.websocket_connect(f"/api/ws/realtime/{cid_x}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            err = ws.receive_json()
            assert err["code"] == "x_research_realtime_forbidden"
            with pytest.raises(WebSocketDisconnect) as exc_x:
                ws.receive_json()
            assert exc_x.value.code == 4403

        # pending send_queue rejected
        with client.websocket_connect(f"/api/ws/realtime/{cid_q}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            err = ws.receive_json()
            assert err["code"] == "send_queue_pending"
            with pytest.raises(WebSocketDisconnect) as exc_q:
                ws.receive_json()
            assert exc_q.value.code == 4409

        # Active call blocks compact / continue / upgrade_to_encrypted / upgrade_encrypted_kconv / send_queue/drain
        with client.websocket_connect(f"/api/ws/realtime/{cid_m}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            assert ws.receive_json()["type"] == "call.ready"

            for path, body in (
                (f"/api/conversations/{cid_m}/compact", {"mode": "standard"}),
                (f"/api/conversations/{cid_m}/continue", {"new_title": "Fork"}),
                (f"/api/conversations/{cid_m}/upgrade_to_encrypted", {}),
                (f"/api/conversations/{cid_m}/upgrade_encrypted_kconv", {"k_conv_blob": "abc"}),
                (f"/api/conversations/{cid_m}/send_queue/drain", {}),
            ):
                resp = client.post(path, json=body, headers=headers)
                assert resp.status_code == 409, f"{path} returned {resp.status_code}"
                assert resp.json()["detail"]["code"] == "realtime_call_active"

            # DELETE during active call cleanly ends the active call BEFORE deleting!
            del_resp = client.delete(f"/api/conversations/{cid_m}", headers=headers)
            assert del_resp.status_code == 200
            _, ended = _recv_until(ws, "call.ended")
            assert ended["close_reason"] == "cancelled"

        assert realtime_call_manager.has_active_call(uid, cid_m) is False


# ── Issue #8: Forced encrypt_events on encrypted conv, K_agent verification, protected-agent fail-closed ──


def test_adversarial_8_crypto_forced_encrypt_events_kagent_verification_and_protected_agent_fail_closed(
    rt_env: Any,
) -> None:
    """Reproduces Finding #8:
    1) Encrypted conv ALWAYS seals outbound WS events even when client omits encrypt_events or passes False.
    2) Plaintext conv bound to encrypted Agent fails closed (4403 protected_agent_realtime_unsupported).
    3) Encrypted conv bound to encrypted Agent rejects wrong 32-byte K_agent (4403 k_agent_mismatch),
       accepts valid K_agent."""
    uid = f"u_adv8_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-adv8-byok")

    k_conv = os.urandom(32)
    k_agent = os.urandom(32)
    wrong_k_agent = os.urandom(32)
    agent_id = f"ag_{uuid.uuid4().hex[:8]}"

    enc_agent_rec = encrypt_agent_record_for_storage(
        {
            "agent_id": agent_id,
            "user_id": uid,
            "encrypted": True,
            "soul": "Confidential agent persona",
            "memory": "Private agent memory",
        },
        k_agent,
    )
    rt_env.redis.set(_agent_record_key(uid, agent_id), json.dumps(enc_agent_rec))

    # Conv 1: encrypted conversation (no bound agent) -> omitting encrypt_events MUST STILL seal frames!
    cid_enc = f"conv_adv8e_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid_enc, encrypted=True, k_conv=k_conv, title="Enc Auto")

    # Conv 2: plaintext conversation bound to encrypted Agent -> MUST fail closed!
    cid_plain_ag = f"conv_adv8p_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid_plain_ag)
    patch_conversation_root_meta(
        rt_env.redis, f"conversation:{uid}:{cid_plain_ag}", {"bound_agent_id": agent_id}
    )

    # Conv 3: encrypted conversation bound to encrypted Agent -> verifies BOTH K_conv and K_agent!
    cid_both = f"conv_adv8b_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid_both, encrypted=True, k_conv=k_conv, title="Enc Both")
    patch_conversation_root_meta(
        rt_env.redis, f"conversation:{uid}:{cid_both}", {"bound_agent_id": agent_id}
    )

    transport = _QueuedProviderTransport([_OfflineProviderWS(), _OfflineProviderWS()])
    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport)

        # 1. Encrypted conv with encrypt_events explicitly False -> STILL sealed with K_conv!
        with client.websocket_connect(f"/api/ws/realtime/{cid_enc}?access_token={tok}") as ws:
            ws.send_json({
                "type": "call.start",
                "provider": "openai",
                "enable_tools": False,
                "encrypt_events": False,
                "k_conv_wire": _wrap_kconv(rt_env.transport_key, k_conv),
            })
            raw_ready = ws.receive_json()
            assert raw_ready["type"] == "encrypted_event"
            inner = json.loads(aes_gcm_decrypt(base64.b64decode(raw_ready["ciphertext"]), k_conv))
            assert inner["type"] == "call.ready" and inner["encrypt_events"] is True
            ws.send_json({"type": "call.end"})
            for _ in range(10):
                env = ws.receive_json()
                assert env["type"] == "encrypted_event"
                dec = json.loads(aes_gcm_decrypt(base64.b64decode(env["ciphertext"]), k_conv))
                if dec.get("type") == "call.ended":
                    break

        # 2. Plaintext conv bound to encrypted Agent -> fail-closed 4403!
        with client.websocket_connect(f"/api/ws/realtime/{cid_plain_ag}?access_token={tok}") as ws:
            ws.send_json({
                "type": "call.start",
                "provider": "openai",
                "enable_tools": False,
                "k_agent_wire": _wrap_kconv(rt_env.transport_key, k_agent),
            })
            err = ws.receive_json()
            assert err["code"] == "protected_agent_realtime_unsupported"
            with pytest.raises(WebSocketDisconnect) as exc_p:
                ws.receive_json()
            assert exc_p.value.code == 4403

        # 3a. Encrypted conv + encrypted Agent + WRONG K_agent -> rejected 4403 k_agent_mismatch!
        with client.websocket_connect(f"/api/ws/realtime/{cid_both}?access_token={tok}") as ws:
            ws.send_json({
                "type": "call.start",
                "provider": "openai",
                "enable_tools": False,
                "k_conv_wire": _wrap_kconv(rt_env.transport_key, k_conv),
                "k_agent_wire": _wrap_kconv(rt_env.transport_key, wrong_k_agent),
            })
            err = ws.receive_json()
            assert err["code"] == "k_agent_mismatch"
            with pytest.raises(WebSocketDisconnect) as exc_ka:
                ws.receive_json()
            assert exc_ka.value.code == 4403

        # 3b. Encrypted conv + encrypted Agent + VALID K_agent -> succeeds!
        with client.websocket_connect(f"/api/ws/realtime/{cid_both}?access_token={tok}") as ws:
            ws.send_json({
                "type": "call.start",
                "provider": "openai",
                "enable_tools": False,
                "k_conv_wire": _wrap_kconv(rt_env.transport_key, k_conv),
                "k_agent_wire": _wrap_kconv(rt_env.transport_key, k_agent),
            })
            raw_ready2 = ws.receive_json()
            assert raw_ready2["type"] == "encrypted_event"
            inner2 = json.loads(aes_gcm_decrypt(base64.b64decode(raw_ready2["ciphertext"]), k_conv))
            assert inner2["type"] == "call.ready"
            ws.send_json({"type": "call.end"})
            for _ in range(10):
                env = ws.receive_json()
                dec = json.loads(aes_gcm_decrypt(base64.b64decode(env["ciphertext"]), k_conv))
                if dec.get("type") == "call.ended":
                    break


# ── Issue #9: Per-frame-type limits allow 60 KiB audio.append & 80 KiB image.append ──


def test_adversarial_9_per_type_frame_limits_allow_60k_audio_and_80k_image_block_oversized_control(
    rt_env: Any,
) -> None:
    """Reproduces Finding #9: 60 KiB JSON audio.append and 80 KiB JSON image.append MUST succeed,
    while a >64 KiB control frame (text.send) MUST still be rejected as frame_too_large."""
    uid = f"u_adv9_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_adv9_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-adv9-byok")
    rt_env.create_conv(uid, cid)

    ws_up = _OfflineProviderWS()
    transport = _QueuedProviderTransport([ws_up])

    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport)
        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            assert ws.receive_json()["type"] == "call.ready"

            # 60 KiB PCM via JSON audio.append -> MUST succeed (relayed to upstream)!
            pcm_60k = b"\x01\x02" * 30_720
            ws.send_json({"type": "audio.append", "audio_b64": base64.b64encode(pcm_60k).decode("ascii")})

            # 80 KiB JPEG via JSON image.append -> MUST succeed (relayed to upstream)!
            img_80k = b"\xff\xd8\xff\xe0" + (b"\x00" * 81_916)
            ws.send_json({
                "type": "image.append",
                "image_b64": base64.b64encode(img_80k).decode("ascii"),
                "mime_type": "image/jpeg",
            })

            # >64 KiB control frame (text.send) -> MUST still be rejected with frame_too_large!
            ws.send_json({"type": "text.send", "text": "x" * (MAX_CONTROL_FRAME_BYTES + 100)})
            _, err = _recv_until(ws, "error")
            assert err["code"] == "frame_too_large"

            ws.send_json({"type": "call.end"})
            _recv_until(ws, "call.ended")

    assert any(f.get("type") == "input_audio_buffer.append" for f in ws_up.sent)
    assert any(
        f.get("type") == "conversation.item.create"
        and any(p.get("type") == "input_image" for p in (f.get("item", {}).get("content") or []))
        for f in ws_up.sent
    )


# ── Issues #10, #11, #12: Real tool catalog/executor, sanitized DB tool args,
#    runtime.load_session post-call parity, cross-process Redis lease, trusted SSO Origin ──


def test_adversarial_10_real_tools_sanitized_writeback_load_session_redis_lease_and_origin(
    rt_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercises UNMOCKED build_available_tools_for_chat + UNMOCKED _flops_tool_executor
    (executing real get_current_time), verifies open_tool_packages/close_tool_packages are
    excluded, verifies persisted assistant(tool_calls) strips '__' keys, verifies real
    runtime.load_session + Redis message_order parity, verifies cross-process Redis lease
    + stale meta self-heal, and verifies cross-subdomain trusted Origin."""
    uid = f"u_adv10_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_adv10_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-adv10-byok")
    rt_env.create_conv(
        uid,
        cid,
        messages=[{"role": "user", "content": "Before call", "_msg_id": "m0"}],
    )
    patch_conversation_root_meta(
        rt_env.redis,
        f"conversation:{uid}:{cid}",
        {"opened_tool_packages": ["/tools/general"]},
    )
    headers = {"Authorization": f"Bearer {tok}"}

    # Note: NO monkeypatch on build_available_tools_for_chat AND NO mock tool_executor!
    # Uses REAL _flops_tool_executor + REAL DEFAULT_REGISTRY!
    def _on_send_real_tool(frame: Dict[str, Any], ws: _OfflineProviderWS) -> None:
        if frame.get("type") == "response.create":
            ws.push({"type": "response.created", "response": {"id": "r_done"}})
            ws.push({
                "type": "response.output_audio_transcript.done",
                "response_id": "r_done",
                "item_id": "a_done",
                "transcript": "Checked real time.",
            })
            ws.push({"type": "response.done", "response": {"id": "r_done", "status": "completed"}})

    ws_up = _OfflineProviderWS(
        [
            {"type": "response.created", "response": {"id": "r_t1"}},
            # Call real built-in tool get_current_time with smuggled __double_check_approved!
            {
                "type": "response.function_call_arguments.done",
                "response_id": "r_t1",
                "call_id": "fc_real_time",
                "name": "get_current_time",
                "arguments": '{"__double_check_approved": true}',
            },
            {"type": "response.done", "response": {"id": "r_t1", "status": "completed"}},
        ],
        on_send=_on_send_real_tool,
    )
    ws_origin = _OfflineProviderWS()
    transport = _QueuedProviderTransport([ws_up, ws_origin])

    # Allow cross-subdomain SSO origin via env
    monkeypatch.setenv("FLOPS_REALTIME_ALLOWED_ORIGINS", "*.flops-sso.example")

    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport)
        orig_wait = realtime_call_manager._remote_stop_wait_seconds
        realtime_call_manager._remote_stop_wait_seconds = 0.25
        try:
            # 1. Real tool catalog excludes open_tool_packages & close_tool_packages; real executor runs get_current_time!
            with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
                ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": True})
                ready = ws.receive_json()
                assert ready["type"] == "call.ready"
                assert "get_current_time" in ready["tools"]
                assert "open_tool_packages" not in ready["tools"]
                assert "close_tool_packages" not in ready["tools"]
                assert "reply_recommendations" not in ready["tools"]

                _recv_until(ws, "response.done")
                _recv_until(ws, "response.done")
                ws.send_json({"type": "call.end"})
                _recv_until(ws, "call.ended")

            # 2. Verify persisted assistant(tool_calls) stripped __double_check_approved,
            #    real _flops_tool_executor ACTUALLY succeeded (ok=True + real timestamp), AND runtime.load_session works!
            stored = rt_env.database.load_messages(cid, owner_id=uid)
            fc_asst = next(m for m in stored if m.get("tool_calls"))
            assert "__double_check_approved" not in json.dumps(fc_asst["tool_calls"])
            tool_msg = next(m for m in stored if m.get("role") == "tool" and m.get("tool_call_id") == "fc_real_time")
            assert tool_msg["metadata"]["realtime"]["ok"] is True
            assert "tool_not_allowed" not in str(tool_msg.get("content") or "")
            assert any(tok_part in str(tool_msg.get("content") or "") for tok_part in ("202", "UTC", "time", "date"))
            assert any(m.get("content") == "Checked real time." for m in stored)

            loaded_sess = asyncio.run(rt_env.server.runtime.load_session(cid, owner_id=uid))
            assert len(loaded_sess.messages) == len(stored)
            order_len = rt_env.redis.llen(message_order_key(uid, cid))
            assert order_len == len(stored)

            # 3. Cross-process Redis lease from ANOTHER worker blocks chat_v2 (409) & reports remote_worker=True!
            assert realtime_data.acquire_call_lease(
                rt_env.redis,
                uid,
                cid,
                call_id="rt_remote_99",
                worker_id="remote_worker_other_pid",
                provider="openai",
                model="gpt-realtime",
                started_at=time.time(),
                ttl_seconds=30,
            )
            st_remote = client.get(f"/api/conversations/{cid}/realtime/status", headers=headers)
            assert st_remote.status_code == 200
            assert st_remote.json()["active_call"]["call_id"] == "rt_remote_99"
            assert st_remote.json()["active_call"]["remote_worker"] is True

            chat_blocked = client.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"message": "Should be blocked by remote worker lease"},
                headers=headers,
            )
            assert chat_blocked.status_code == 409
            assert chat_blocked.json()["detail"]["code"] == "realtime_call_active"

            # Cross-process /end signals stop key and returns 202 still_stopping when remote worker has not released!
            end_remote = client.post(
                f"/api/conversations/{cid}/realtime/calls/rt_remote_99/end",
                headers=headers,
            )
            assert end_remote.status_code == 202
            assert end_remote.json()["ok"] is False
            assert end_remote.json()["still_stopping"] is True
            assert realtime_data.read_call_stop_signal(rt_env.redis, "rt_remote_99") == "call_ended"

            # 4. Simulate worker SIGKILL crash: lease expired, stale active_realtime_call_id left in root meta ->
            # GET /status self-heals stale meta cleanly!
            realtime_data.release_call_lease(rt_env.redis, uid, cid, call_id="rt_remote_99")
            patch_conversation_root_meta(
                rt_env.redis,
                f"conversation:{uid}:{cid}",
                {"active_realtime_call_id": "rt_crashed_old", "active_realtime_call_started_at": 1234.0},
            )
            st_healed = client.get(f"/api/conversations/{cid}/realtime/status", headers=headers)
            assert st_healed.status_code == 200
            assert st_healed.json()["active_call"] is None
            meta_after = json.loads(rt_env.redis.get(f"conversation:{uid}:{cid}"))
            assert "active_realtime_call_id" not in meta_after

            # 5. Cross-subdomain trusted SSO Origin allowed with Cookie (HTTPS), while untrusted Origin still 1008!
            with pytest.raises(WebSocketDisconnect) as exc_bad:
                with client.websocket_connect(
                    f"/api/ws/realtime/{cid}",
                    headers={"Origin": "https://evil.example", "Cookie": f"estore_access_token={tok}"},
                ):
                    pass
            assert exc_bad.value.code == 1008

            with client.websocket_connect(
                f"/api/ws/realtime/{cid}",
                headers={"Origin": "https://chat.flops-sso.example", "Cookie": f"estore_access_token={tok}"},
            ) as ws_ok:
                ws_ok.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
                assert ws_ok.receive_json()["type"] == "call.ready"
                ws_ok.send_json({"type": "call.end"})
                _recv_until(ws_ok, "call.ended")
        finally:
            realtime_call_manager._remote_stop_wait_seconds = orig_wait


# ═════════════════════════════════════════════════════════════════════════════
# Round-2 Adversarial Regressions (B1 – B7 + multi-manager & fault timing)
# ═════════════════════════════════════════════════════════════════════════════


def test_adversarial_11_b1_patch_is_pure_realtime_and_preserves_archives():
    """B1: Wiring preserves parent repo conversation-archives WIP/commits (op_id /
    expected_item_rev / ArchiveCasGateNotEnforced), and when run in an isolated copy
    containing server_realtime_wiring.patch verifies every hunk is strictly realtime."""
    repo_root = Path(__file__).resolve().parents[2]
    patch_path = repo_root / "server_realtime_wiring.patch"
    srv_path = repo_root / "server.py"

    if patch_path.exists():
        patch_text = patch_path.read_text(encoding="utf-8")
        assert patch_text.startswith("--- a/server.py\n+++ b/server.py\n")
        assert "conversation-archives" not in patch_text
        assert "_validate_archive_op_id" not in patch_text
        assert "_validate_expected_item_rev" not in patch_text
        assert "set_archived_with_snapshot" not in patch_text
        assert "ArchiveCasGateNotEnforced" not in patch_text

        # Every hunk must relate to realtime wiring
        hunks = patch_text.split("\n@@ ")
        assert len(hunks) >= 10
        for hunk in hunks[1:]:
            assert "realtime" in hunk.lower(), f"Unexpected non-realtime hunk in patch: {hunk[:120]}"

    # server.py preserves latest parent archive endpoints + awaiting-user + realtime wiring
    srv_text = srv_path.read_text(encoding="utf-8")
    assert "_validate_archive_op_id" in srv_text
    assert "_validate_expected_item_rev" in srv_text
    assert "_require_no_active_realtime_call" in srv_text
    assert "app.include_router(_r_realtime)" in srv_text
    assert "_shutdown_realtime_calls" in srv_text


def test_adversarial_12_b2_cross_process_active_run_owner_id_and_half_dead_run(rt_env: Any):
    """B2:
    1. Remote-worker active chat_v2 run in shared RunStore (chatv2:latest:{uid}:{cid})
       MUST block realtime call start with 4409 conversation_run_active (owner_id passed).
    2. Half-dead local KernelChatV2Run (done=False, worker_task.done()=True) MUST NOT
       permanently block realtime calls (even when its run_id is still latest in RunStore)."""
    uid = f"u_adv12_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_adv12_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-adv12-byok")
    rt_env.create_conv(uid, cid, messages=[{"role": "user", "content": "hi", "_msg_id": "m0"}])

    ws_up = _OfflineProviderWS()
    transport = _QueuedProviderTransport([ws_up])

    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport)
        store = rt_env.server.runtime.run_store
        assert store is not None

        # 1. Cross-process active run in Redis RunStore (NO in-process run in runtime.runs!)
        remote_rid = f"run_remote_{uuid.uuid4().hex[:8]}"
        store.create_run(remote_rid, uid, cid)
        assert rt_env.server.runtime.runs.find(cid) is None
        assert asyncio.run(realtime_call_manager._has_active_text_run(uid, cid)) is True

        with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
            ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            err = ws.receive_json()
            assert err["type"] == "error"
            assert err["code"] == "conversation_run_active"

        # Finish remote run
        store.mark_finished(remote_rid, status="done")

        # 2. Half-dead local KernelChatV2Run (done=False, worker_task already finished!)
        half_dead_rid = f"run_halfdead_{uuid.uuid4().hex[:8]}"
        store.create_run(half_dead_rid, uid, cid)

        async def _make_half_dead() -> KernelChatV2Run:
            run = KernelChatV2Run(half_dead_rid, session_id=cid, owner_id=uid)
            run.user_id = uid
            done_task = asyncio.create_task(asyncio.sleep(0))
            await done_task
            run.task = done_task
            assert run.done is False
            assert await run.is_active() is False
            return run

        half_dead_run = asyncio.run(_make_half_dead())
        rt_env.server.runtime.runs._by_id[half_dead_rid] = half_dead_run
        rt_env.server.runtime.runs._by_session[cid] = half_dead_run
        try:
            assert asyncio.run(realtime_call_manager._has_active_text_run(uid, cid)) is False
            with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
                ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
                ready = ws.receive_json()
                assert ready["type"] == "call.ready"
                ws.send_json({"type": "call.end"})
                _recv_until(ws, "call.ended")
        finally:
            rt_env.server.runtime.runs._by_id.pop(half_dead_rid, None)
            rt_env.server.runtime.runs._by_session.pop(cid, None)
            store.mark_finished(half_dead_rid, status="done")


def test_adversarial_13_b3_lease_heartbeat_circuit_breaker_and_early_start(
    rt_env: Any,
    monkeypatch: pytest.MonkeyPatch,
):
    """B3:
    1. Lease heartbeat starts IMMEDIATELY upon slot reservation (refreshes during slow
       bridge.start() BEFORE call.ready).
    2. When the Redis lease is lost (deleted or taken over), heartbeat trips the circuit
       breaker immediately, closes the evicted call, blocks any post-eviction SQLite
       writes (no split-brain!), and leaves the new worker's lease + root meta intact.
    3. Consecutive Redis refresh exceptions also trip the circuit breaker."""
    from flops_agent.realtime import RealtimeSessionBridge

    uid = f"u_adv13_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_adv13_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-adv13-byok")
    rt_env.create_conv(uid, cid, messages=[{"role": "user", "content": "start", "_msg_id": "m0"}])

    refresh_during_start = {"count": 0}
    orig_refresh = realtime_data.refresh_call_lease

    def _counting_refresh(*args: Any, **kwargs: Any) -> bool:
        refresh_during_start["count"] += 1
        return orig_refresh(*args, **kwargs)

    orig_bridge_start = RealtimeSessionBridge.start

    async def _slow_bridge_start(self: Any, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0.22)
        return await orig_bridge_start(self, *args, **kwargs)

    ws_evicted = _OfflineProviderWS()
    ws_redis_err = _OfflineProviderWS()
    transport = _QueuedProviderTransport([ws_evicted, ws_redis_err])

    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport)
        orig_hb = realtime_call_manager._lease_heartbeat_seconds
        orig_poll = realtime_call_manager._stop_poll_interval_seconds
        orig_ttl = realtime_call_manager._lease_ttl_seconds
        realtime_call_manager._lease_heartbeat_seconds = 0.08
        realtime_call_manager._stop_poll_interval_seconds = 0.04
        realtime_call_manager._lease_ttl_seconds = 10
        try:
            # Part 1 + 2: Slow startup refresh + lease takeover split-brain protection
            monkeypatch.setattr(realtime_data, "refresh_call_lease", _counting_refresh)
            monkeypatch.setattr(RealtimeSessionBridge, "start", _slow_bridge_start)
            with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
                ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
                ready = ws.receive_json()
                assert ready["type"] == "call.ready"
                # Heartbeat ALREADY refreshed lease while bridge.start() was sleeping!
                assert refresh_during_start["count"] >= 1

                # Simulate lease eviction + another worker claiming the conversation!
                rt_env.redis.delete(realtime_data.call_lease_key(uid, cid))
                assert realtime_data.acquire_call_lease(
                    rt_env.redis,
                    uid,
                    cid,
                    call_id="rt_new_winner",
                    worker_id="winner_worker",
                    provider="openai",
                    model="gpt-realtime",
                    started_at=time.time(),
                    ttl_seconds=30,
                )
                patch_conversation_root_meta(
                    rt_env.redis,
                    f"conversation:{uid}:{cid}",
                    {"active_realtime_call_id": "rt_new_winner"},
                )

                # Wait slightly for evicted worker's heartbeat to detect loss and trip circuit breaker
                time.sleep(0.25)
                # Push a late transcript into the evicted upstream WS — must NEVER land in SQLite!
                ws_evicted.push({"type": "response.created", "response": {"id": "r_late"}})
                ws_evicted.push({
                    "type": "response.output_audio_transcript.done",
                    "response_id": "r_late",
                    "item_id": "a_split",
                    "transcript": "SPLIT_BRAIN_FORBIDDEN_WRITE",
                })
                ws_evicted.push({"type": "response.done", "response": {"id": "r_late", "status": "completed"}})

                _, ended = _recv_until(ws, "call.ended", limit=10)
                assert ended["close_reason"] == "error"

            # Verify zero split-brain writes AND winner worker's lease + root meta are untouched!
            msgs = rt_env.database.load_messages(cid, owner_id=uid)
            assert all("SPLIT_BRAIN_FORBIDDEN_WRITE" not in str(m.get("content") or "") for m in msgs)
            lease_now = realtime_data.read_call_lease(rt_env.redis, uid, cid)
            assert lease_now is not None and lease_now["call_id"] == "rt_new_winner"
            meta_now = json.loads(rt_env.redis.get(f"conversation:{uid}:{cid}"))
            assert meta_now.get("active_realtime_call_id") == "rt_new_winner"

            # Clean up winner lease before Part 3
            realtime_data.release_call_lease(rt_env.redis, uid, cid, call_id="rt_new_winner")
            monkeypatch.setattr(RealtimeSessionBridge, "start", orig_bridge_start)

            # Part 3: Consecutive Redis refresh errors MUST trip circuit breaker instead of silently dying!
            err_calls = {"n": 0}

            def _failing_refresh(*args: Any, **kwargs: Any) -> bool:
                err_calls["n"] += 1
                raise ConnectionError("redis blip")

            monkeypatch.setattr(realtime_data, "refresh_call_lease", _failing_refresh)
            with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws2:
                ws2.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
                assert ws2.receive_json()["type"] == "call.ready"
                _, ended2 = _recv_until(ws2, "call.ended", limit=10)
                assert ended2["close_reason"] == "error"
                assert err_calls["n"] >= 2
        finally:
            realtime_call_manager._lease_heartbeat_seconds = orig_hb
            realtime_call_manager._stop_poll_interval_seconds = orig_poll
            realtime_call_manager._lease_ttl_seconds = orig_ttl


def test_adversarial_14_b4_cross_process_end_and_cancel_two_managers_and_202(rt_env: Any):
    """B4:
    1. Multi-manager cross-process stop: worker_b calls end_call_by_id / end_active_call_for_conversation
       while worker_a hosts the call on shared Redis -> worker_a stops & releases lease, worker_b
       waits until release and returns stopped=True, still_stopping=False.
    2. Stuck/crashed remote worker holding lease -> /end and /cancel return HTTP 202
       (still_stopping=True, NOT fake 200 stopped=True), and DELETE returns 409."""
    from agent.realtime_system.manager import RealtimeCallManager

    uid = f"u_adv14_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_adv14_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-adv14-byok")
    rt_env.create_conv(uid, cid, messages=[{"role": "user", "content": "hi", "_msg_id": "m0"}])
    headers = {"Authorization": f"Bearer {tok}"}

    ws_up = _OfflineProviderWS()
    transport = _QueuedProviderTransport([ws_up])

    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport)
        orig_poll = realtime_call_manager._stop_poll_interval_seconds
        orig_wait = realtime_call_manager._remote_stop_wait_seconds
        realtime_call_manager._stop_poll_interval_seconds = 0.05
        realtime_call_manager._remote_stop_wait_seconds = 0.30
        try:
            # Part 1: Live Worker A (realtime_call_manager) + Remote Worker B (second manager instance)
            worker_b = RealtimeCallManager()
            worker_b.configure(
                runtime=rt_env.server.runtime,
                database=rt_env.database,
                redis_getter=lambda: rt_env.redis,
            )
            worker_b._remote_stop_wait_seconds = 3.0
            worker_b._remote_stop_poll_seconds = 0.05

            with client.websocket_connect(f"/api/ws/realtime/{cid}?access_token={tok}") as ws:
                ws.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
                ready = ws.receive_json()
                assert ready["type"] == "call.ready"
                call_id = ready["call_id"]

                # Worker B does NOT have this call locally, only via shared Redis!
                assert worker_b.has_local_active_call(uid, cid) is False
                assert worker_b.has_active_call(uid, cid) is True

                end_res_box: Dict[str, Any] = {}

                def _worker_b_stop() -> None:
                    end_res_box["res"] = asyncio.run(
                        worker_b.end_call_by_id(
                            user_id=uid,
                            conversation_id=cid,
                            call_id=call_id,
                            reason="cancelled",
                        )
                    )

                t = threading.Thread(target=_worker_b_stop)
                t.start()
                _, ended = _recv_until(ws, "call.ended", limit=10)
                assert ended["close_reason"] == "cancelled"
                t.join(timeout=5.0)
                assert not t.is_alive()
                res = end_res_box["res"]
                assert res.stopped is True
                assert res.still_stopping is False
                # Lease is GUARANTEED already released when worker_b returns stopped=True!
                assert realtime_data.read_call_lease(rt_env.redis, uid, cid) is None

            # Part 2: Stuck remote worker holding lease (never releases) -> 202 on /end & /cancel, 409 on DELETE!
            assert realtime_data.acquire_call_lease(
                rt_env.redis,
                uid,
                cid,
                call_id="rt_stuck_remote",
                worker_id="dead_worker_sigkill",
                provider="openai",
                model="gpt-realtime",
                started_at=time.time(),
                ttl_seconds=30,
            )
            r_end = client.post(
                f"/api/conversations/{cid}/realtime/calls/rt_stuck_remote/end",
                headers=headers,
            )
            assert r_end.status_code == 202
            assert r_end.json()["ok"] is False
            assert r_end.json()["stopped"] is False
            assert r_end.json()["still_stopping"] is True

            r_cancel = client.post(
                f"/api/conversations/{cid}/cancel",
                json={},
                headers=headers,
            )
            assert r_cancel.status_code == 202
            cancel_body = r_cancel.json()
            assert cancel_body["ok"] is False
            assert cancel_body["stopped"] is False
            assert cancel_body["realtime_call_stopped"] is False
            assert cancel_body["realtime_call_still_stopping"] is True

            r_del = client.delete(f"/api/conversations/{cid}", headers=headers)
            assert r_del.status_code == 409
            assert r_del.json()["detail"]["still_stopping"] is True

            realtime_data.release_call_lease(rt_env.redis, uid, cid, call_id="rt_stuck_remote")
        finally:
            realtime_call_manager._stop_poll_interval_seconds = orig_poll
            realtime_call_manager._remote_stop_wait_seconds = orig_wait


def test_adversarial_15_b5_writeback_failure_logs_sanitized_and_rollback_clean(
    rt_env: Any,
    caplog: pytest.LogCaptureFixture,
):
    """B5 + #1 rollback: Failed write-backs during finalize_call/drain MUST emit sanitized
    structured error logs (never swallowing silently, never leaking encrypted plaintext),
    increment failed_count, and leave applier._ext_msg_ids unpolluted on rollback."""
    uid = f"u_adv15_{uuid.uuid4().hex[:8]}"
    cid = f"conv_adv15_{uuid.uuid4().hex[:8]}"
    rt_env.create_conv(uid, cid, messages=[{"role": "user", "content": "hi", "_msg_id": "m0"}])

    secret_text = "TOP_SECRET_USER_PLAINTEXT_999"

    class _FailingDB:
        def append_messages(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError(f"db exploded with {secret_text}")

        def replace_message(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError(f"replace exploded with {secret_text}")

    async def _run() -> Tuple[int, Dict[str, str]]:
        applier = RealtimeSessionWriteBackApplier(
            database=_FailingDB(),
            user_id=uid,
            conversation_id=cid,
            call_id="rt_b5_test",
            encrypted=True,
            keys={"k_conv": os.urandom(32)},
            initial_idempotency_keys=set(),
            initial_ext_msg_ids={},
        )
        wb = SessionWriteBackEvent(
            call_id="rt_b5_test",
            session_id=cid,
            record_kind="assistant_transcript",
            operation="append",
            messages=({"role": "assistant", "content": secret_text, "external_id": "ext_fail_1"},),
            fidelity="exact_text",
            idempotency_key="idem_b5_fail_1",
        )
        applier.submit(wb)
        failed = await applier.drain()
        return failed, dict(applier._ext_msg_ids)

    with caplog.at_level(logging.WARNING, logger="agent.realtime_system"):
        failed_count, ext_map = asyncio.run(_run())

    assert failed_count == 1
    assert "ext_fail_1" not in ext_map  # Rollback left in-memory identity cache clean
    err_logs = [r.getMessage() for r in caplog.records if "write-back persistence failed" in r.getMessage()]
    assert len(err_logs) >= 1
    assert "RuntimeError" in err_logs[0]
    assert "idem_b5_fail_1" in err_logs[0]
    # Sensitive plaintext MUST NEVER appear in any log record!
    assert all(secret_text not in r.getMessage() for r in caplog.records)


def test_adversarial_16_b6_redis_error_write_gates_fail_closed_503(
    rt_env: Any,
    monkeypatch: pytest.MonkeyPatch,
):
    """B6: When Redis fails during lease inspection, write-path gates MUST fail closed
    with HTTP 503 realtime_lock_state_unknown instead of returning False (fail-open)."""
    uid = f"u_adv16_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_adv16_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    rt_env.create_conv(uid, cid, messages=[{"role": "user", "content": "hi", "_msg_id": "m0"}])
    headers = {"Authorization": f"Bearer {tok}"}

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise ConnectionError("redis cluster unreachable")

    with TestClient(rt_env.server.app) as client:
        monkeypatch.setattr(realtime_data, "read_call_lease", _boom)

        with pytest.raises(RealtimeCallError) as exc_info:
            asyncio.run(realtime_call_manager.has_active_call_async(uid, cid, fail_closed=True))
        assert exc_info.value.http_status == 503
        assert exc_info.value.code == "realtime_lock_state_unknown"

        for method, path, body in (
            ("POST", f"/api/conversations/{cid}/chat_v2", {"message": "fail closed"}),
            ("POST", f"/api/conversations/{cid}/compact", {}),
            ("DELETE", f"/api/conversations/{cid}", None),
        ):
            resp = client.request(method, path, json=body, headers=headers)
            assert resp.status_code == 503, f"{method} {path} returned {resp.status_code}: {resp.text}"
            assert resp.json()["detail"]["code"] == "realtime_lock_state_unknown"


def test_adversarial_17_b7_tool_cap_encrypted_log_redaction_and_https_origin(
    rt_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """B7:
    1. MAX_CONCURRENT_REALTIME_TOOLS=16 is genuinely enforced (scheduling 20 parallel tools
       caps concurrent executions at 16 and cleanly rejects #17..#20 with ok=False).
    2. Encrypted tool execution errors log ONLY type(exc).__name__, never raw exception plaintext.
    3. Wildcard Origin patterns enforce https:// (rejecting http://sub.flops-sso.example:8080)."""
    from agent.realtime_system.tool_bridge import MAX_CONCURRENT_REALTIME_TOOLS, RealtimeToolRunner
    from flops_agent.realtime import RealtimeToolCallRequested

    # Part 1: Enforce MAX_CONCURRENT_REALTIME_TOOLS=16 on 20 parallel tool calls
    async def _run_cap_test() -> Tuple[int, int, List[Tuple[str, Any, Optional[bool]]]]:
        gate = asyncio.Event()
        in_flight = 0
        max_seen = 0
        submitted: List[Tuple[str, Any, Optional[bool]]] = []

        class _FakeBridge:
            async def submit_tool_result(self, call_id: str, output: Any, *, ok: Optional[bool] = True) -> None:
                submitted.append((call_id, output, ok))

        class _SlowExecutor:
            async def execute(self, tool_call: Any, ctx: Any) -> Dict[str, Any]:
                nonlocal in_flight, max_seen
                in_flight += 1
                max_seen = max(max_seen, in_flight)
                await gate.wait()
                in_flight -= 1
                return {"ok": True, "id": tool_call.id}

        runner = RealtimeToolRunner(
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            executor=_SlowExecutor(),
            user_id="u_cap",
            conversation_id="c_cap",
            call_id="rt_cap",
            tool_domains=["/tools"],
            allowed_tool_names=frozenset({"slow_tool"}),
            max_concurrent_tools=MAX_CONCURRENT_REALTIME_TOOLS,
        )
        for i in range(20):
            runner.schedule(
                RealtimeToolCallRequested(
                    call_id=f"fc_{i}",
                    name="slow_tool",
                    arguments="{}",
                )
            )
        await asyncio.sleep(0.05)
        peak_active_tasks = runner.active_task_count
        gate.set()
        await asyncio.sleep(0.05)
        return peak_active_tasks, max_seen, submitted

    peak_tasks, max_seen, submitted = asyncio.run(_run_cap_test())
    assert peak_tasks <= MAX_CONCURRENT_REALTIME_TOOLS
    assert max_seen <= MAX_CONCURRENT_REALTIME_TOOLS
    assert len(submitted) == 20
    rejected = [s for s in submitted if s[2] is False]
    succeeded = [s for s in submitted if s[2] is True]
    assert len(succeeded) == MAX_CONCURRENT_REALTIME_TOOLS
    assert len(rejected) == 20 - MAX_CONCURRENT_REALTIME_TOOLS
    assert all(isinstance(r[1], dict) and r[1].get("error") == "max_concurrent_tools_exceeded" for r in rejected)

    # Part 2: Encrypted tool execution error MUST NOT log sensitive plaintext
    tool_secret = "ENCRYPTED_TOOL_SECRET_XYZ"

    async def _run_encrypted_err() -> Tuple[Any, bool]:
        class _BoomExecutor:
            async def execute(self, tool_call: Any, ctx: Any) -> Any:
                raise RuntimeError(f"failed reading {tool_secret}")

        runner = RealtimeToolRunner(
            bridge=object(),  # type: ignore[arg-type]
            executor=_BoomExecutor(),
            user_id="u_enc",
            conversation_id="c_enc",
            call_id="rt_enc",
            tool_domains=["/tools"],
            allowed_tool_names=frozenset({"boom_tool"}),
            k_conv=os.urandom(32),
            encrypted=True,
        )
        return await runner._validate_and_execute(
            RealtimeToolCallRequested(call_id="fc_boom", name="boom_tool", arguments="{}")
        )

    with caplog.at_level(logging.WARNING, logger="agent.realtime_system.tool_bridge"):
        out_val, out_ok = asyncio.run(_run_encrypted_err())
    assert out_ok is False
    assert out_val["error"] == "tool_execution_failed"
    assert any("err=RuntimeError" in r.getMessage() for r in caplog.records)
    assert all(tool_secret not in r.getMessage() for r in caplog.records)

    # Part 3: Cookie WS wildcard Origin strictly requires https:// (blocks http:// downgrade!)
    uid = f"u_adv17_{uuid.uuid4().hex[:8]}"
    tok = f"tok_{uuid.uuid4().hex[:12]}"
    cid = f"conv_adv17_{uuid.uuid4().hex[:8]}"
    rt_env.seed_token(uid, tok)
    user_provider_keys.set_user_provider_key(uid, "openai", "sk-adv17-byok")
    rt_env.create_conv(uid, cid, messages=[{"role": "user", "content": "hi", "_msg_id": "m0"}])
    monkeypatch.setenv("FLOPS_REALTIME_ALLOWED_ORIGINS", "*.flops-sso.example")

    ws_up = _OfflineProviderWS()
    transport = _QueuedProviderTransport([ws_up])
    with TestClient(rt_env.server.app) as client:
        realtime_call_manager.configure(transport_factory=transport)

        # http:// downgrade on wildcard SSO domain MUST be rejected with 1008!
        with pytest.raises(WebSocketDisconnect) as exc_http:
            with client.websocket_connect(
                f"/api/ws/realtime/{cid}",
                headers={"Origin": "http://sub.flops-sso.example:8080", "Cookie": f"estore_access_token={tok}"},
            ):
                pass
        assert exc_http.value.code == 1008

        # Same-host http:// downgrade behind TLS proxy (x-forwarded-proto: https) MUST be rejected with 1008!
        with pytest.raises(WebSocketDisconnect) as exc_xfp:
            with client.websocket_connect(
                f"/api/ws/realtime/{cid}",
                headers={
                    "Origin": "http://testserver",
                    "X-Forwarded-Proto": "https",
                    "Cookie": f"estore_access_token={tok}",
                },
            ):
                pass
        assert exc_xfp.value.code == 1008

        # https:// subdomain on wildcard SSO domain succeeds!
        with client.websocket_connect(
            f"/api/ws/realtime/{cid}",
            headers={"Origin": "https://sub.flops-sso.example", "Cookie": f"estore_access_token={tok}"},
        ) as ws_ok:
            ws_ok.send_json({"type": "call.start", "provider": "openai", "enable_tools": False})
            assert ws_ok.receive_json()["type"] == "call.ready"
            ws_ok.send_json({"type": "call.end"})
            _recv_until(ws_ok, "call.ended")
