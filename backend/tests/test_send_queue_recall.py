"""Real backend tests for atomic interjection recall, concurrency, auth, crypto, refresh, and prefs."""
from __future__ import annotations

import asyncio
import base64
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from flops_agent.crypto.aes import aes_gcm_encrypt
from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk

from agent.conversation_system.data import conversation as conv_data
from agent.conversation_system.data import inbound
from agent.conversation_system import durable_input
from agent.conversation_system.message_crypto import decrypt_message_for_use
from infra.sqlite import get_conn
from test_protected_recommendation_normal_send import _setup_test_server


def _multimodal_payload() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    message = [
        {"type": "text", "text": "Keep original text and attachments"},
        {"type": "image_url", "image_url": {"url": "https://cdn.example.test/img-1.png"}},
        {
            "type": "flops_attachment",
            "url": "https://cdn.example.test/spec.pdf",
            "filename": "spec.pdf",
            "mime_type": "application/pdf",
        },
    ]
    refs = [
        {
            "key": "doc-1",
            "kind": "browser_tab_full",
            "title": "Design Spec",
            "mention_text": "@Design Spec",
            "source": {"window_id": "dev-1:spec", "url": "https://example.test/spec"},
        }
    ]
    return message, refs


@pytest.mark.parametrize("encrypted", [False, True])
def test_recall_roundtrip_refresh_duplicates_and_bidirectional_conversion(monkeypatch, encrypted):
    """Pending -> Inject -> Refresh -> Recall -> Duplicate Recall -> Refresh -> Re-inject -> Consumed -> Reject Recall."""
    uid = f"synthetic-recall-roundtrip-{encrypted}"
    key = b"k" * 32 if encrypted else None
    message_parts, refs = _multimodal_payload()

    async def exercise():
        output_started = asyncio.Event()
        allow_finish = asyncio.Event()
        second_turn_seen = asyncio.Event()
        prompts: list[str] = []

        class Model:
            def __init__(self) -> None:
                self.calls = 0

            async def acompletion(self, **request):
                self.calls += 1
                call_no = self.calls
                prompt = json.dumps(request.get("messages", []), ensure_ascii=False)
                prompts.append(prompt)
                if "Keep original text and attachments" in prompt:
                    second_turn_seen.set()

                async def stream():
                    # Emit visible text immediately so pre-output steer is disabled and the
                    # injection sits undelivered until this step finishes at turn-end.
                    yield TextStreamChunk(f"Part {call_no}")
                    output_started.set()
                    if call_no == 1:
                        await allow_finish.wait()
                    yield FinishStreamChunk("stop", {})

                return stream()

        server, _backing = _setup_test_server(monkeypatch, uid, Model())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app),
            base_url="http://testserver",
        ) as client:
            enc = (
                {
                    "encrypted": True,
                    "k_conv_blob": base64.b64encode(aes_gcm_encrypt(key, b"u" * 32)).decode("ascii"),
                }
                if key
                else {}
            )
            conv = await client.post("/api/conversations", json=enc)
            conv.raise_for_status()
            cid = conv.json()["id"]
            api = f"/api/conversations/{cid}"
            wire = {"k_conv_wire": server._wrap_kconv_wire(key)} if key else {}

            chat = asyncio.create_task(
                client.post(
                    f"{api}/chat_v2",
                    json={"message": "Start long reply", "client_msg_id": "seed-1", **wire},
                )
            )
            try:
                await asyncio.wait_for(output_started.wait(), 15)

                # 1. Enqueue as pending (arrival=trigger) with text + image + file + ref
                mid = "recall-item-1"
                enq = await client.post(
                    f"{api}/send_queue",
                    json={"message": message_parts, "client_msg_id": mid, "flops_refs": refs, **wire},
                )
                enq.raise_for_status()

                # 2. Convert pending -> immediate interjection
                inj = await client.post(f"{api}/send_queue/{mid}/inject")
                inj.raise_for_status()
                assert inj.json()["ok"] is True

                # 3. Client refresh before recall sees arrival='injection' with full encrypted/plain payload
                refreshed_inj = await client.get(f"{api}/send_queue")
                refreshed_inj.raise_for_status()
                items_inj = refreshed_inj.json()["items"]
                assert len(items_inj) == 1
                assert items_inj[0]["id"] == mid
                assert items_inj[0]["arrival"] == "injection"
                if key:
                    assert "Keep original text and attachments" not in refreshed_inj.text
                    dec_item = decrypt_message_for_use(items_inj[0], key)
                else:
                    dec_item = items_inj[0]
                expected_content = message_parts[:2]
                assert dec_item["content"] == expected_content
                assert any(a.get("filename") == "spec.pdf" for a in dec_item["metadata"]["flops_attachments"])
                assert dec_item["metadata"]["flops_refs"][0]["source"]["url"] == "https://example.test/spec"

                # 4. Recall to pending (arrival='injection' -> 'trigger')
                recalled = await client.post(f"{api}/send_queue/{mid}/uninject")
                assert recalled.status_code == 200
                rec_body = recalled.json()
                assert rec_body["ok"] is True
                assert rec_body["recalled"] is True
                assert rec_body["already_pending"] is False
                assert rec_body["protocol"] == 2
                assert rec_body["receipt"]["state"] == "pending"
                assert rec_body["item"]["arrival"] == "trigger"
                if key:
                    assert "Keep original text and attachments" not in recalled.text
                    # Verify SQLite never retained plaintext
                    row = get_conn().execute(
                        "SELECT payload, encrypted FROM conversation_inbound WHERE conversation_id=? AND client_msg_id=?",
                        (cid, mid),
                    ).fetchone()
                    assert row["encrypted"] == 1
                    assert "Keep original text and attachments" not in row["payload"]

                # 5. Duplicate recall request is idempotent, never duplicates queue rows
                dup = await client.post(f"{api}/send_queue/{mid}/uninject")
                assert dup.status_code == 200
                dup_body = dup.json()
                assert dup_body["ok"] is True
                assert dup_body["recalled"] is False
                assert dup_body["already_pending"] is True

                # 6. Client refresh after recall shows single item with arrival='trigger' and preserved payload
                refreshed_pending = await client.get(f"{api}/send_queue")
                refreshed_pending.raise_for_status()
                items_pending = refreshed_pending.json()["items"]
                assert len(items_pending) == 1
                assert items_pending[0]["id"] == mid
                assert items_pending[0]["arrival"] == "trigger"
                dec_pending = decrypt_message_for_use(items_pending[0], key) if key else items_pending[0]
                assert dec_pending["content"] == expected_content
                assert any(a.get("filename") == "spec.pdf" for a in dec_pending["metadata"]["flops_attachments"])
                assert dec_pending["metadata"]["flops_refs"][0]["source"]["url"] == "https://example.test/spec"

                # 7. Bidirectional conversion: Pending -> Interject again, then let agent consume it
                inj2 = await client.post(f"{api}/send_queue/{mid}/inject")
                inj2.raise_for_status()
                assert inj2.json()["ok"] is True

                allow_finish.set()
                await asyncio.wait_for(second_turn_seen.wait(), 15)
            finally:
                allow_finish.set()
                live_resp = await asyncio.wait_for(chat, 20)
            live_resp.raise_for_status()

            # 8. Already consumed -> recall MUST be rejected with 409 and receipt.state == 'delivered'
            rejected = await client.post(f"{api}/send_queue/{mid}/uninject")
            assert rejected.status_code == 409
            rej_body = rejected.json()
            assert rej_body["ok"] is False
            assert rej_body["recalled"] is False
            assert rej_body["reason"] == "already_consumed"
            assert rej_body["receipt"]["state"] == "delivered"
            assert rej_body["receipt"]["client_msg_id"] == mid

            # 9. Queue is empty and history contains the message EXACTLY ONCE with all attachments/refs intact
            final_queue = await client.get(f"{api}/send_queue")
            assert final_queue.json()["items"] == []
            history = await client.get(api, params={"mark_read": False})
            history.raise_for_status()
            messages = history.json()["messages"]
            if key:
                messages = [decrypt_message_for_use(m, key) for m in messages]
            matched = [
                m
                for m in messages
                if (m.get("metadata") or {}).get("client_msg_id") == mid and not m.get("isMeta")
            ]
            assert len(matched) == 1
            assert matched[0]["arrival"] == "injection"
            assert matched[0]["content"] == expected_content
            assert any(a.get("filename") == "spec.pdf" for a in matched[0]["metadata"]["flops_attachments"])

    asyncio.run(exercise())


def test_atomic_race_between_recall_and_consume_never_both_win(monkeypatch):
    """Real multi-threaded SQLite BEGIN IMMEDIATE race: either recall wins OR deliver wins, never both."""
    uid = "synthetic-race-user"
    cid = "synthetic-race-conv"
    conv_data.save_conversation({"id": cid, "user_id": uid, "title": "race", "encrypted": False})

    class FakeRedis:
        def __init__(self) -> None:
            self.kv: dict[str, str] = {f"conversation:{uid}:{cid}": json.dumps({"id": cid, "user_id": uid, "encrypted": False})}
            self.lists: dict[str, list[str]] = {}

        def get(self, k: str):
            return self.kv.get(k)

        def llen(self, k: str):
            return len(self.lists.get(k, []))

        def lrange(self, k: str, start: int, end: int):
            arr = self.lists.get(k, [])
            return arr[start : (None if end == -1 else end + 1)]

        def pipeline(self, transaction: bool = True):
            redis = self

            class Pipe:
                def __init__(self) -> None:
                    self.ops: list[Any] = []

                def delete(self, *keys: str):
                    self.ops.append(("delete", keys))

                def rpush(self, k: str, *vals: str):
                    self.ops.append(("rpush", k, vals))

                def set(self, k: str, v: str):
                    self.ops.append(("set", k, v))

                def execute(self):
                    for op in self.ops:
                        if op[0] == "delete":
                            for k in op[1]:
                                redis.kv.pop(k, None)
                                redis.lists.pop(k, None)
                        elif op[0] == "rpush":
                            redis.lists.setdefault(op[1], []).extend(op[2])
                        elif op[0] == "set":
                            redis.kv[op[1]] = op[2]

            return Pipe()

    class DummySession:
        def __init__(self, msgs: list[dict[str, Any]]) -> None:
            self.messages = msgs
            self.meta: dict[str, Any] = {}

    fake_redis = FakeRedis()
    recall_wins = 0
    deliver_wins = 0

    for idx in range(25):
        mid = f"race-msg-{idx}"
        msg_payload = {"role": "user", "content": f"hello {idx}", "metadata": {}, "arrival": "trigger"}
        durable_input.receive(uid, cid, mid, msg_payload, key=None)
        assert inbound.request_injection(uid, cid, mid) is True
        # Snapshot the item BEFORE racing (simulating FlopsInbox.poll() having already seen arrival='injection')
        item = inbound.next_input(uid, cid, client_msg_id=mid)
        assert item is not None

        # Load current canonical history for deliver()'s head-state check
        rows = get_conn().execute(
            "SELECT msg_id FROM messages WHERE conversation_id=? AND user_id=? AND is_canonical=1 ORDER BY msg_index",
            (cid, uid),
        ).fetchall()
        session = DummySession([{"_msg_id": r["msg_id"]} for r in rows])
        barrier = threading.Barrier(2)

        def do_recall() -> dict[str, Any]:
            barrier.wait()
            return inbound.recall_injection(uid, cid, mid)

        def do_deliver() -> list[dict[str, Any]]:
            barrier.wait()
            return durable_input.deliver(
                item,
                session=session,
                key=None,
                redis=fake_redis,
                run_id=f"run-{idx}",
                expected_arrival="injection",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_recall = pool.submit(do_recall)
            f_deliver = pool.submit(do_deliver)
            res_recall = f_recall.result()
            res_deliver = f_deliver.result()

        did_recall = bool(res_recall.get("recalled"))
        did_deliver = len(res_deliver) > 0
        # STRICT MUTUAL EXCLUSION: exactly one of recall or deliver wins!
        assert did_recall != did_deliver, f"iter={idx} recall={res_recall} deliver={res_deliver}"

        rec = inbound.get(uid, cid, mid)
        assert rec is not None
        if did_recall:
            recall_wins += 1
            assert rec["state"] == "pending"
            assert rec["message_id"] is None
            # Confirm NOT in messages table
            count = get_conn().execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND metadata_json LIKE ?",
                (cid, f'%{mid}%'),
            ).fetchone()[0]
            assert count == 0
            # Re-check pending item has arrival='trigger' and cannot be delivered as injection
            pending_row = inbound.next_input(uid, cid, client_msg_id=mid)
            assert pending_row is not None
            assert pending_row["payload"]["arrival"] == "trigger"
            assert (
                durable_input.deliver(
                    pending_row,
                    session=session,
                    key=None,
                    redis=fake_redis,
                    run_id=f"run-after-{idx}",
                    expected_arrival="injection",
                )
                == []
            )
            # Clean up pending row by cancelling so next iteration starts cleanly
            assert inbound.cancel(uid, cid, mid) is True
        else:
            deliver_wins += 1
            assert res_recall["status"] == 409
            assert res_recall["reason"] == "already_consumed"
            assert rec["state"] == "delivered"
            assert rec["message_id"] is not None
            # Confirm in messages table EXACTLY ONCE
            count = get_conn().execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND msg_id=?",
                (cid, rec["message_id"]),
            ).fetchone()[0]
            assert count == 1
            # Repeat deliver cannot double-deliver
            assert (
                durable_input.deliver(
                    item,
                    session=session,
                    key=None,
                    redis=fake_redis,
                    run_id=f"run-dup-{idx}",
                    expected_arrival="injection",
                )
                == []
            )

    assert recall_wins + deliver_wins == 25


def test_concurrent_duplicate_recalls_only_transition_once():
    """Multiple concurrent recall requests on the same undelivered injection must transition at most once."""
    uid = "synthetic-dup-recall-user"
    cid = "synthetic-dup-recall-conv"
    conv_data.save_conversation({"id": cid, "user_id": uid, "title": "dup", "encrypted": False})
    mid = "dup-recall-1"
    durable_input.receive(uid, cid, mid, {"role": "user", "content": "once", "metadata": {}, "arrival": "trigger"}, key=None)
    assert inbound.request_injection(uid, cid, mid) is True

    barrier = threading.Barrier(6)

    def worker() -> dict[str, Any]:
        barrier.wait()
        return inbound.recall_injection(uid, cid, mid)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: worker(), range(6)))

    recalled_count = sum(1 for r in results if r["recalled"] is True)
    already_pending_count = sum(1 for r in results if r["already_pending"] is True)
    assert recalled_count == 1
    assert already_pending_count == 5
    assert all(r["status"] == 200 and r["ok"] is True for r in results)
    pending_items = inbound.pending(uid, cid)
    assert len(pending_items) == 1
    assert pending_items[0]["id"] == mid
    assert pending_items[0]["arrival"] == "trigger"


def test_recall_auth_and_cross_user_isolation(monkeypatch):
    """Unauthenticated gets 401; User B cannot recall or inspect User A's injection."""
    user_a = "synthetic-auth-owner"
    user_b = "synthetic-auth-other"

    output_started = asyncio.Event()
    allow_finish = asyncio.Event()

    class HoldingModel:
        async def acompletion(self, **request):
            async def stream():
                yield TextStreamChunk("working...")
                output_started.set()
                await allow_finish.wait()
                yield FinishStreamChunk("stop", {})
            return stream()

    async def exercise():
        server, _backing = _setup_test_server(monkeypatch, user_a, HoldingModel())
        current = {"uid": user_a}
        orig_override = server.app.dependency_overrides.get(server.get_current_user_id)
        server.app.dependency_overrides[server.get_current_user_id] = lambda: current["uid"]
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app),
                base_url="http://testserver",
            ) as client:
                # Create conversation as User A and start a real active run
                conv_a = await client.post("/api/conversations", json={})
                conv_a.raise_for_status()
                cid_a = conv_a.json()["id"]
                chat = asyncio.create_task(
                    client.post(
                        f"/api/conversations/{cid_a}/chat_v2",
                        json={"message": "Hold open", "client_msg_id": "auth-seed-1"},
                    )
                )
                try:
                    await asyncio.wait_for(output_started.wait(), 15)
                    mid = "secret-inj-1"
                    enq = await client.post(
                        f"/api/conversations/{cid_a}/send_queue",
                        json={"message": "Owner secret", "client_msg_id": mid},
                    )
                    enq.raise_for_status()
                    inj = await client.post(f"/api/conversations/{cid_a}/send_queue/{mid}/inject")
                    inj.raise_for_status()

                    # Switch to User B: cannot recall User A's message on cid_a
                    current["uid"] = user_b
                    conv_b = await client.post("/api/conversations", json={})
                    conv_b.raise_for_status()
                    cid_b = conv_b.json()["id"]

                    r_cross_conv = await client.post(f"/api/conversations/{cid_a}/send_queue/{mid}/uninject")
                    assert r_cross_conv.status_code == 404
                    assert r_cross_conv.json()["recalled"] is False
                    assert r_cross_conv.json()["item"] is None

                    r_own_conv = await client.post(f"/api/conversations/{cid_b}/send_queue/{mid}/uninject")
                    assert r_own_conv.status_code == 404
                    assert r_own_conv.json()["recalled"] is False

                    # Remove override -> unauthenticated request MUST be rejected (401)
                    server.app.dependency_overrides.pop(server.get_current_user_id, None)
                    r_unauth = await client.post(f"/api/conversations/{cid_a}/send_queue/{mid}/uninject")
                    assert r_unauth.status_code == 401

                    # Verify User A's row is completely untouched (still arrival='injection')
                    server.app.dependency_overrides[server.get_current_user_id] = lambda: user_a
                    owner_q = await client.get(f"/api/conversations/{cid_a}/send_queue")
                    assert owner_q.status_code == 200
                    items = owner_q.json()["items"]
                    assert len(items) == 1
                    assert items[0]["arrival"] == "injection"
                finally:
                    server.app.dependency_overrides[server.get_current_user_id] = lambda: user_a
                    allow_finish.set()
                    await asyncio.wait_for(chat, 20)
        finally:
            if orig_override is not None:
                server.app.dependency_overrides[server.get_current_user_id] = orig_override
            else:
                server.app.dependency_overrides.pop(server.get_current_user_id, None)

    asyncio.run(exercise())


def test_mid_generation_send_mode_preference_roundtrip_and_validation(monkeypatch):
    """Preference persists across reads, defaults absent for unselected users, rejects invalid values with 422."""
    uid = "synthetic-pref-shortcut-user"

    class DummyModel:
        async def acompletion(self, **request):
            async def stream():
                yield TextStreamChunk("ok")
                yield FinishStreamChunk("stop", {})
            return stream()

    async def exercise():
        server, _backing = _setup_test_server(monkeypatch, uid, DummyModel())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app),
            base_url="http://testserver",
        ) as client:
            # Default: unset (server does not write an implicit value; clients apply unified enter_interject default)
            r0 = await client.get("/api/user/layout-preferences")
            assert r0.status_code == 200
            assert "mid_generation_send_mode" not in r0.json()

            # Explicit enter_queue choice is persisted and survives unrelated preference updates
            rq = await client.post(
                "/api/user/layout-preferences",
                json={"mid_generation_send_mode": "enter_queue"},
            )
            assert rq.status_code == 200
            assert rq.json()["preferences"]["mid_generation_send_mode"] == "enter_queue"

            r_other = await client.post(
                "/api/user/layout-preferences",
                json={"hide_short_thinking": True},
            )
            assert r_other.status_code == 200
            assert r_other.json()["preferences"]["mid_generation_send_mode"] == "enter_queue"
            assert (await client.get("/api/user/layout-preferences")).json()["mid_generation_send_mode"] == "enter_queue"

            # Explicit enter_interject choice is persisted and survives unrelated preference updates
            r1 = await client.post(
                "/api/user/layout-preferences",
                json={"mid_generation_send_mode": "enter_interject"},
            )
            assert r1.status_code == 200
            assert r1.json()["preferences"]["mid_generation_send_mode"] == "enter_interject"

            r2 = await client.get("/api/user/layout-preferences")
            assert r2.status_code == 200
            assert r2.json()["mid_generation_send_mode"] == "enter_interject"

            # Explicit both_interject choice is persisted and survives unrelated preference updates
            r_both = await client.post(
                "/api/user/layout-preferences",
                json={"mid_generation_send_mode": "both_interject"},
            )
            assert r_both.status_code == 200
            assert r_both.json()["preferences"]["mid_generation_send_mode"] == "both_interject"

            r_other2 = await client.post(
                "/api/user/layout-preferences",
                json={"show_token_usage_in_chat": False},
            )
            assert r_other2.status_code == 200
            assert r_other2.json()["preferences"]["mid_generation_send_mode"] == "both_interject"
            assert (await client.get("/api/user/layout-preferences")).json()["mid_generation_send_mode"] == "both_interject"

            # Switch back to enter_queue
            r3 = await client.post(
                "/api/user/layout-preferences",
                json={"mid_generation_send_mode": "enter_queue"},
            )
            assert r3.status_code == 200
            assert r3.json()["preferences"]["mid_generation_send_mode"] == "enter_queue"

            # Reject invalid values without clobbering existing choice
            for bad in ("", "invalid", "both_queue", True, 123, None):
                rb = await client.post(
                    "/api/user/layout-preferences",
                    json={"mid_generation_send_mode": bad},
                )
                assert rb.status_code == 422
            assert (await client.get("/api/user/layout-preferences")).json()["mid_generation_send_mode"] == "enter_queue"

    asyncio.run(exercise())
