from concurrent.futures import ThreadPoolExecutor
from sqlite3 import OperationalError
from uuid import uuid4

import pytest
import redis
from fastapi.testclient import TestClient


@pytest.fixture
def archive_api(monkeypatch, pytestconfig):
    import server
    from infra import redis_clients

    with redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=1) as backing:
        assert backing.ping()
        monkeypatch.setattr(server, "redis_client_user", backing)
        monkeypatch.setattr(redis_clients, "redis_client_user", backing)
        monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
        yield server, backing


def test_conversation_archive_roundtrip_and_concurrent_updates(archive_api, monkeypatch):
    server, backing = archive_api

    def login():
        user_id, token = str(uuid4()), uuid4().hex
        backing.setex(f"access_token_lookup:{token}", 120, user_id)
        backing.setex(f"access_token:{user_id}:{token}", 120, "synthetic")
        return user_id, {"Authorization": f"Bearer {token}"}

    owner, owner_auth = login()
    _, other_auth = login()
    first, second = str(uuid4()), str(uuid4())
    for conv_id in (first, second):
        server.hybrid_store.save_conversation({
            "id": conv_id, "user_id": owner, "title": "Archived fixture",
            "meta": {"flowtask_project_id": "archive-project"},
        })

    route = "/api/user/conversation-archives"
    empty = {"conversation_ids": [], "epoch": "0", "seq": 0}

    def archive(conv_id, auth=owner_auth):
        return client.put(f"{route}/{conv_id}", headers=auth, json={"archived": True})

    client = TestClient(server.app)
    try:
        assert client.get(route).status_code == 401
        assert client.get(route, headers=owner_auth).json() == empty
        assert client.put(f"{route}/{first}", headers=owner_auth, json={"archived": "true"}).status_code == 422
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(archive, (first, second)))
        assert all(response.status_code == 200 for response in responses)
        state = client.get(route, headers=owner_auth).json()
        assert state["seq"] == 2 and state["epoch"] != "0"
        assert set(state["conversation_ids"]) == {first, second}
        assert all(response.json()["epoch"] == state["epoch"] for response in responses)
        assert archive(first).json() == state
        cards = client.post("/api/conversations/by_ids", headers=owner_auth, json={"ids": [first]}).json()
        assert cards[0]["flowtask_project_id"] == "archive-project"
        assert client.get(route, headers=other_auth).json() == empty
        assert archive(first, other_auth).status_code == 404
        assert client.put(f"{route}/{first}", headers=other_auth, json={"archived": False}).json() == empty
        restored = {"conversation_ids": [second], "epoch": state["epoch"], "seq": 3}
        assert client.put(f"{route}/{first}", headers=owner_auth, json={"archived": False}).json() == restored
        assert client.put(f"{route}/{first}", headers=owner_auth, json={"archived": False}).json() == restored
        # A failed canonical delete leaves membership and its revision intact.
        def unavailable(*args, **kwargs):
            raise OperationalError("synthetic SQLite failure")

        with monkeypatch.context() as fault:
            fault.setattr(server.hybrid_store, "delete_conversation", unavailable)
            with pytest.raises(OperationalError, match="synthetic SQLite failure"):
                client.delete(f"/api/conversations/{second}", headers=owner_auth)
        assert client.get(route, headers=owner_auth).json() == restored
        # No legacy Redis root is required to delete the canonical owned row.
        assert client.delete(f"/api/conversations/{second}", headers=owner_auth).status_code == 200
        assert client.get(route, headers=owner_auth).json() == {**restored, "conversation_ids": [], "seq": 4}
        assert archive(second).status_code == 404
    finally:
        client.close()


def test_conversation_archive_atomic_snapshot_and_idempotent_op_id(archive_api):
    """Prove Option A backend guarantees:
    1. Single-transaction atomic write+snapshot under real concurrent writers.
    2. Optional op_id idempotency: delayed duplicate / manual retry NEVER overwrites a newer
       concurrent write from another device.
    3. Read-only GET ?op_id=... accurately distinguishes not_found vs applied, scoped per user.
    4. Old clients omitting op_id receive exact 3-key backward-compatible frames.
    """
    server, backing = archive_api

    def login():
        user_id, token = str(uuid4()), uuid4().hex
        backing.setex(f"access_token_lookup:{token}", 120, user_id)
        backing.setex(f"access_token:{user_id}:{token}", 120, "synthetic")
        return user_id, {"Authorization": f"Bearer {token}"}

    owner, owner_auth = login()
    _, other_auth = login()
    c1, c2, c3 = str(uuid4()), str(uuid4()), str(uuid4())
    for cid in (c1, c2, c3):
        server.hybrid_store.save_conversation({
            "id": cid, "user_id": owner, "title": "Encrypted fixture",
            "meta": {"flowtask_project_id": "proj-1"},
        })

    route = "/api/user/conversation-archives"
    client = TestClient(server.app)
    try:
        # 1. Old-client compatibility: omitting op_id returns exact 3 keys without op_status.
        old_put = client.put(f"{route}/{c1}", headers=owner_auth, json={"archived": True})
        assert old_put.status_code == 200
        assert set(old_put.json().keys()) == {"conversation_ids", "epoch", "seq"}
        old_get = client.get(route, headers=owner_auth)
        assert old_get.status_code == 200
        assert set(old_get.json().keys()) == {"conversation_ids", "epoch", "seq"}

        # 2. Querying an unrecorded op_id returns status=not_found alongside authoritative snapshot.
        missing = client.get(f"{route}?op_id=op-delayed-1", headers=owner_auth)
        assert missing.status_code == 200
        missing_body = missing.json()
        assert missing_body["conversation_ids"] == [c1]
        assert missing_body["op_status"] == {
            "op_id": "op-delayed-1",
            "status": "not_found",
            "retention_seconds": 86400,
            "retention_max_ops": 200,
        }

        # 3. Unarchive with op_id commits atomically and records op_status=applied (replayed=False).
        unarch = client.put(
            f"{route}/{c1}",
            headers=owner_auth,
            json={"archived": False, "op_id": "op-delayed-1"},
        )
        assert unarch.status_code == 200
        unarch_body = unarch.json()
        assert unarch_body["conversation_ids"] == []
        assert unarch_body["op_status"]["status"] == "applied"
        assert unarch_body["op_status"]["replayed"] is False
        assert unarch_body["op_status"]["seq"] == unarch_body["seq"]

        # 4. Concurrent Device 2 re-archives c1 with a new op_id -> seq advances!
        rearch = client.put(
            f"{route}/{c1}",
            headers=owner_auth,
            json={"archived": True, "op_id": "op-device-2"},
        )
        assert rearch.status_code == 200
        rearch_body = rearch.json()
        assert rearch_body["conversation_ids"] == [c1]
        assert rearch_body["seq"] == unarch_body["seq"] + 1

        # 5. Delayed original PUT / manual retry with SAME op_id="op-delayed-1" (archived=False):
        #    MUST be an idempotent replay that DOES NOT overwrite Device 2's archived=True!
        replay = client.put(
            f"{route}/{c1}",
            headers=owner_auth,
            json={"archived": False, "op_id": "op-delayed-1"},
        )
        assert replay.status_code == 200
        replay_body = replay.json()
        assert replay_body["conversation_ids"] == [c1], "idempotent replay must not overwrite Device 2"
        assert replay_body["seq"] == rearch_body["seq"]
        assert replay_body["op_status"]["status"] == "applied"
        assert replay_body["op_status"]["replayed"] is True
        assert replay_body["op_status"]["seq"] == unarch_body["seq"]

        # 6. Read-only GET ?op_id=op-delayed-1 reports applied at its original seq + current snapshot.
        check = client.get(f"{route}?op_id=op-delayed-1", headers=owner_auth).json()
        assert check["conversation_ids"] == [c1]
        assert check["seq"] == rearch_body["seq"]
        assert check["op_status"] == {
            "op_id": "op-delayed-1",
            "status": "applied",
            "conversation_id": c1,
            "archived": False,
            "epoch": unarch_body["epoch"],
            "seq": unarch_body["seq"],
            "retention_seconds": 86400,
            "retention_max_ops": 200,
        }

        # 7. Cross-account isolation: another user querying owner's op_id sees not_found.
        other_check = client.get(f"{route}?op_id=op-delayed-1", headers=other_auth).json()
        assert other_check["conversation_ids"] == []
        assert other_check["op_status"] == {
            "op_id": "op-delayed-1",
            "status": "not_found",
            "retention_seconds": 86400,
            "retention_max_ops": 200,
        }

        # 8. Validation: reusing op_id with mismatched target or action -> 422; blank/oversized op_id -> 422.
        assert client.put(
            f"{route}/{c1}", headers=owner_auth, json={"archived": True, "op_id": "op-delayed-1"},
        ).status_code == 422
        assert client.put(
            f"{route}/{c2}", headers=owner_auth, json={"archived": False, "op_id": "op-delayed-1"},
        ).status_code == 422
        assert client.put(
            f"{route}/{c2}", headers=owner_auth, json={"archived": True, "op_id": "   "},
        ).status_code == 422
        assert client.get(f"{route}?op_id={'x' * 129}", headers=owner_auth).status_code == 422

        # 9. Real concurrent SQLite transactions: archive c2, c3 and flip c1 concurrently ->
        #    every single response snapshot matches its exact committed seq without split-tx anomaly.
        def run_op(args):
            cid, flag, oid = args
            return client.put(f"{route}/{cid}", headers=owner_auth, json={"archived": flag, "op_id": oid})

        with ThreadPoolExecutor(max_workers=4) as pool:
            resps = list(pool.map(run_op, [
                (c2, True, "op-conc-1"),
                (c3, True, "op-conc-2"),
                (c2, True, "op-conc-1"),  # duplicate concurrent replay of same op_id!
                (c1, False, "op-conc-3"),
            ]))
        assert all(r.status_code == 200 for r in resps)
        final = client.get(route, headers=owner_auth).json()
        assert set(final["conversation_ids"]) == {c2, c3}
        # Only 3 distinct mutations actually changed membership (c2+, c3+, c1-), NOT 4!
        assert final["seq"] == rearch_body["seq"] + 3
        # For each non-replayed response, the returned snapshot's seq matches op_status.seq
        # and reflects the exact requested membership at commit time.
        for r in resps:
            body = r.json()
            if not body["op_status"]["replayed"]:
                assert body["seq"] == body["op_status"]["seq"]
                assert (body["op_status"]["conversation_id"] in body["conversation_ids"]) == body["op_status"]["archived"]

        # 10. Deleting c2 cascades in SQLite; archiving deleted c2 returns 404 and does NOT record op_id.
        assert client.delete(f"/api/conversations/{c2}", headers=owner_auth).status_code == 200
        assert client.put(
            f"{route}/{c2}", headers=owner_auth, json={"archived": True, "op_id": "op-after-del"},
        ).status_code == 404
        assert client.get(f"{route}?op_id=op-after-del", headers=owner_auth).json()["op_status"]["status"] == "not_found"
    finally:
        client.close()


def test_conversation_archive_delayed_first_put_eviction_and_zero_epoch_race(archive_api):
    """Real FastAPI isolated SQLite transaction proofs for reviewer exact sequences:
    1.先 not_found -> 别端两次操作(含旧客户端及同状态写入) -> 迟到首次 PUT: blocked by expected_item_rev (409).
    2. 201+ receipts eviction -> op_id pruned (not_found) -> replay STILL blocked by expected_item_rev (409).
    3. Fresh 0/0 concurrent GET + successful first-archive PUT -> new_epoch/1 atomic convergence.
    """
    server, backing = archive_api

    def login():
        user_id, token = str(uuid4()), uuid4().hex
        backing.setex(f"access_token_lookup:{token}", 120, user_id)
        backing.setex(f"access_token:{user_id}:{token}", 120, "synthetic")
        return user_id, {"Authorization": f"Bearer {token}"}

    owner, owner_auth = login()
    fresh_owner, fresh_auth = login()
    c1, c2, c3, c_fresh = str(uuid4()), str(uuid4()), str(uuid4()), str(uuid4())
    for cid in (c1, c2, c3):
        server.hybrid_store.save_conversation({
            "id": cid, "user_id": owner, "title": "Fixture",
            "meta": {"flowtask_project_id": "proj-1"},
        })
    server.hybrid_store.save_conversation({
        "id": c_fresh, "user_id": fresh_owner, "title": "Fresh 0/0",
        "meta": {},
    })

    route = "/api/user/conversation-archives"
    client = TestClient(server.app)
    try:
        # --- Sequence 1: not_found -> 2 ops on Device 2 (old client + same-state write) -> delayed FIRST PUT ---
        # Initial archive c1 (item_rev -> 1)
        r0 = client.put(f"{route}/{c1}", headers=owner_auth, json={"archived": True, "op_id": "op-init-c1", "expected_item_rev": 0})
        assert r0.status_code == 200
        assert r0.json()["item_rev"] == 1
        assert r0.json()["item_revs"][c1] == 1

        # Client 1 intends PUT(c1, archived=False, op_id="op-late-first", expected_item_rev=1) which is delayed!
        # First query returns not_found:
        chk_missing = client.get(f"{route}?op_id=op-late-first", headers=owner_auth)
        assert chk_missing.status_code == 200
        assert chk_missing.json()["op_status"]["status"] == "not_found"
        assert chk_missing.json()["item_revs"][c1] == 1

        # Device 2 (old client omitting op_id & expected_item_rev) performs TWO ops on c1: unarchive then re-archive!
        d2_unarch = client.put(f"{route}/{c1}", headers=owner_auth, json={"archived": False})
        assert d2_unarch.status_code == 200
        assert set(d2_unarch.json().keys()) == {"conversation_ids", "epoch", "seq"}  # old-client compat intact!
        d2_rearch = client.put(f"{route}/{c1}", headers=owner_auth, json={"archived": True})
        assert d2_rearch.status_code == 200

        # Verify same-state write ALSO increments item_rev (rev 3 -> 4)!
        before_same_state = client.get(f"{route}?include_item_revs=1", headers=owner_auth).json()
        assert before_same_state["item_revs"][c1] == 3
        d2_same_state = client.put(f"{route}/{c1}", headers=owner_auth, json={"archived": True})
        assert d2_same_state.status_code == 200
        after_same_state = client.get(f"{route}?include_item_revs=1", headers=owner_auth).json()
        assert after_same_state["item_revs"][c1] == 4, "same-state write MUST increment per-conversation item_rev"

        # Unrelated op on c2 MUST NOT affect c1's item_rev!
        r_c2 = client.put(f"{route}/{c2}", headers=owner_auth, json={"archived": True, "op_id": "op-c2-init", "expected_item_rev": 0})
        assert r_c2.status_code == 200
        assert r_c2.json()["item_revs"][c1] == 4
        assert r_c2.json()["item_revs"][c2] == 1

        # Now Client 1's DELAYED FIRST PUT (expected_item_rev=1) finally arrives -> MUST be rejected with 409!
        late_first = client.put(
            f"{route}/{c1}",
            headers=owner_auth,
            json={"archived": False, "op_id": "op-late-first", "expected_item_rev": 1},
        )
        assert late_first.status_code == 409
        detail = late_first.json()["detail"]
        assert detail["code"] == "archive_item_rev_conflict"
        assert detail["expected_item_rev"] == 1
        assert detail["current_item_rev"] == 4
        assert c1 in detail["snapshot"]["conversation_ids"], "delayed first PUT MUST NOT overwrite Device 2"
        # And op-late-first was NOT recorded as applied!
        assert client.get(f"{route}?op_id=op-late-first", headers=owner_auth).json()["op_status"]["status"] == "not_found"

        # Same-state write alone (without flip) ALSO blocks a delayed PUT with older expected_item_rev!
        # c2 is currently archived at item_rev=1; Device 2 writes same-state archived=True (item_rev -> 2):
        assert client.put(f"{route}/{c2}", headers=owner_auth, json={"archived": True}).status_code == 200
        late_after_same_state = client.put(
            f"{route}/{c2}",
            headers=owner_auth,
            json={"archived": False, "op_id": "op-late-same-state", "expected_item_rev": 1},
        )
        assert late_after_same_state.status_code == 409
        assert c2 in late_after_same_state.json()["detail"]["snapshot"]["conversation_ids"]

        # --- Sequence 2: 201+ receipts eviction -> op_id pruned -> replay STILL blocked by expected_item_rev (409)! ---
        # Unarchive c2 at current rev=2 with op_id="op-will-evict" (rev -> 3)
        r_ev1 = client.put(
            f"{route}/{c2}",
            headers=owner_auth,
            json={"archived": False, "op_id": "op-will-evict", "expected_item_rev": 2},
        )
        assert r_ev1.status_code == 200
        assert r_ev1.json()["item_rev"] == 3
        # Device 2 re-archives c2 (rev -> 4)
        assert client.put(f"{route}/{c2}", headers=owner_auth, json={"archived": True}).status_code == 200
        # Perform 201 ops on c3 to evict "op-will-evict" past MAX_OPS_PER_USER=200!
        for i in range(201):
            resp = client.put(
                f"{route}/{c3}",
                headers=owner_auth,
                json={"archived": (i % 2 == 0), "op_id": f"op-fill-{i}"},
            )
            assert resp.status_code == 200
        # Confirm "op-will-evict" is genuinely evicted from conversation_archive_ops!
        ev_check = client.get(f"{route}?op_id=op-will-evict", headers=owner_auth).json()
        assert ev_check["op_status"]["status"] == "not_found"
        # Replay the evicted PUT (expected_item_rev=2) -> STILL rejected 409, c2 stays archived!
        ev_replay = client.put(
            f"{route}/{c2}",
            headers=owner_auth,
            json={"archived": False, "op_id": "op-will-evict", "expected_item_rev": 2},
        )
        assert ev_replay.status_code == 409
        assert c2 in ev_replay.json()["detail"]["snapshot"]["conversation_ids"]

        # Invalid expected_item_rev validation -> 422
        assert client.put(
            f"{route}/{c1}", headers=owner_auth, json={"archived": True, "expected_item_rev": -1},
        ).status_code == 422
        assert client.put(
            f"{route}/{c1}", headers=owner_auth, json={"archived": True, "expected_item_rev": True},
        ).status_code == 422

        # --- Sequence 3: Fresh 0/0 concurrent GET + successful first-archive PUT -> new_epoch/1 ---
        init_fresh = client.get(f"{route}?include_item_revs=1", headers=fresh_auth).json()
        assert init_fresh == {
            "conversation_ids": [],
            "epoch": "0",
            "seq": 0,
            "cas_supported": True,
            "cas_gate_mode": "enforced",
            "item_revs": {},
        }

        def do_get():
            return client.get(f"{route}?include_item_revs=1", headers=fresh_auth)

        def do_put():
            return client.put(
                f"{route}/{c_fresh}",
                headers=fresh_auth,
                json={"archived": True, "op_id": "op-fresh-1", "expected_item_rev": 0},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_get = pool.submit(do_get)
            f_put = pool.submit(do_put)
            r_get = f_get.result()
            r_put = f_put.result()
        assert r_get.status_code == 200
        assert r_put.status_code == 200
        put_body = r_put.json()
        assert put_body["epoch"] != "0" and put_body["seq"] == 1
        assert put_body["conversation_ids"] == [c_fresh]
        assert put_body["item_rev"] == 1
        final_fresh = client.get(f"{route}?op_id=op-fresh-1", headers=fresh_auth).json()
        assert final_fresh["epoch"] == put_body["epoch"] and final_fresh["seq"] == 1
        assert final_fresh["op_status"]["status"] == "applied"
    finally:
        client.close()


def test_conversation_archive_delete_recreate_ttl_expiry_and_deploy_gate(archive_api, monkeypatch):
    """Real FastAPI + isolated SQLite adversarial regressions:
    1. Delete + recreate same conversation ID NEVER reuses `item_rev` (both never-archived rev=0 and archived rev>0).
    2. Receipt TTL expiry (>24h) enforced on BOTH GET and PUT; expired replay with stale expected_item_rev blocked 409 even with 0 intervening writes; same-state writes advance item_rev.
    3. Verifiable deploy gate:
       - Upgrading an existing DB defaults fail-closed to `draining` (cas_supported=False, omits item_revs, conditional PUT -> 503).
       - After draining all old write nodes (`confirm_old_writers_drained()`), gate becomes `enforced` and conditional PUT succeeds.
       - An un-drained old write node mutating `conversation_archives` directly trips `legacy_writer_detected` (sticky against env override!) and advances item_rev.
       - Legitimate `DELETE /api/conversations/{id}` cascade NEVER false-positives `legacy_writer_detected`.
    """
    server, backing = archive_api
    from agent.conversation_system.data import archives as archive_store
    from infra.sqlite import transaction

    def login():
        user_id, token = str(uuid4()), uuid4().hex
        backing.setex(f"access_token_lookup:{token}", 120, user_id)
        backing.setex(f"access_token:{user_id}:{token}", 120, "synthetic")
        return user_id, {"Authorization": f"Bearer {token}"}

    def make_conv(uid: str, cid: str | None = None) -> str:
        conv_id = cid or str(uuid4())
        server.hybrid_store.save_conversation({
            "id": conv_id,
            "user_id": uid,
            "title": "Adv Fixture",
            "meta": {},
        })
        return conv_id

    owner_id, owner_auth = login()
    route = "/api/user/conversation-archives"
    client = TestClient(server.app)

    try:
        # === 1A. Delete + recreate NEVER-ARCHIVED conversation (rev=0 -> delete bumps to 1 -> recreate stays 1) ===
        c_never = f"conv-recreate-never-{uuid4().hex[:8]}"
        make_conv(owner_id, c_never)
        snap0 = client.get(f"{route}?include_item_revs=1", headers=owner_auth).json()
        assert snap0["cas_supported"] is True
        assert snap0["cas_gate_mode"] == "enforced"
        assert snap0["item_revs"].get(c_never, 0) == 0

        # Real HTTP DELETE /api/conversations/{id}
        del_resp = client.delete(f"/api/conversations/{c_never}", headers=owner_auth)
        assert del_resp.status_code == 200
        # Legitimate DELETE cascade MUST NOT trip legacy_writer_detected!
        assert archive_store.get_cas_gate_status()["mode"] == "enforced"

        # Recreate conversation with the EXACT SAME ID
        make_conv(owner_id, c_never)
        snap_after_recreate = client.get(f"{route}?include_item_revs=1", headers=owner_auth).json()
        assert snap_after_recreate["item_revs"][c_never] == 1, "delete+recreate MUST NOT reset item_rev to 0"

        # Delayed PUT from BEFORE deletion (expected_item_rev=0) MUST fail with 409!
        stale_before_del = client.put(
            f"{route}/{c_never}",
            headers=owner_auth,
            json={"archived": True, "op_id": "op-stale-before-del-0", "expected_item_rev": 0},
        )
        assert stale_before_del.status_code == 409
        assert c_never not in stale_before_del.json()["detail"]["snapshot"]["conversation_ids"]

        # Fresh client using recreated rev=1 succeeds (rev -> 2)
        fresh_recreate_put = client.put(
            f"{route}/{c_never}",
            headers=owner_auth,
            json={"archived": True, "op_id": "op-after-recreate-1", "expected_item_rev": 1},
        )
        assert fresh_recreate_put.status_code == 200
        assert fresh_recreate_put.json()["item_rev"] == 2

        # === 1B. Delete + recreate PREVIOUSLY-ARCHIVED conversation (rev=2 -> delete bumps to 3) ===
        assert client.delete(f"/api/conversations/{c_never}", headers=owner_auth).status_code == 200
        # Legitimate cascade delete of an archived conversation MUST NOT trip legacy_writer_detected!
        assert archive_store.get_cas_gate_status()["mode"] == "enforced"

        make_conv(owner_id, c_never)
        snap_re2 = client.get(f"{route}?include_item_revs=1", headers=owner_auth).json()
        assert snap_re2["item_revs"][c_never] == 3
        for stale_rev in (0, 1, 2):
            r_stale = client.put(
                f"{route}/{c_never}",
                headers=owner_auth,
                json={"archived": True, "op_id": f"op-stale-{stale_rev}", "expected_item_rev": stale_rev},
            )
            assert r_stale.status_code == 409
        r_ok3 = client.put(
            f"{route}/{c_never}",
            headers=owner_auth,
            json={"archived": True, "op_id": "op-fresh-rev3", "expected_item_rev": 3},
        )
        assert r_ok3.status_code == 200
        assert r_ok3.json()["item_rev"] == 4

        # === 2. Receipt TTL expiry (>24h) + same-state write ===
        c_ttl = make_conv(owner_id)
        r_ttl = client.put(
            f"{route}/{c_ttl}",
            headers=owner_auth,
            json={"archived": True, "op_id": "op-will-expire", "expected_item_rev": 0},
        )
        assert r_ttl.status_code == 200 and r_ttl.json()["item_rev"] == 1

        # Age op-will-expire past OP_TTL_SECONDS (24h) with ZERO intervening writes!
        with transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE conversation_archive_ops SET created_at = created_at - ? WHERE user_id = ? AND op_id = ?",
                (archive_store.OP_TTL_SECONDS + 60.0, owner_id, "op-will-expire"),
            )
        # GET ?op_id=op-will-expire MUST return not_found immediately (exact read-side TTL)
        exp_get = client.get(f"{route}?op_id=op-will-expire", headers=owner_auth).json()
        assert exp_get["op_status"]["status"] == "not_found"
        # Expired replay with stale expected_item_rev=0 MUST fail 409 even with 0 intervening writes!
        exp_replay = client.put(
            f"{route}/{c_ttl}",
            headers=owner_auth,
            json={"archived": True, "op_id": "op-will-expire", "expected_item_rev": 0},
        )
        assert exp_replay.status_code == 409

        # Same-state write (archived=True when already archived) advances item_rev 1 -> 2
        r_same = client.put(
            f"{route}/{c_ttl}",
            headers=owner_auth,
            json={"archived": True, "op_id": "op-same-state", "expected_item_rev": 1},
        )
        assert r_same.status_code == 200
        assert r_same.json()["item_rev"] == 2
        assert r_same.json()["op_status"]["op_id"] == "op-same-state"
        assert r_same.json()["op_status"]["archived"] is True

        # === 3. Verifiable Deploy Gate & Mixed Old/New Write-Node Detection ===
        # 3A. Simulate upgrading an existing DB (has conversation_archive_revisions rows, gate row absent yet)
        with transaction(immediate=True) as conn:
            conn.execute("DELETE FROM conversation_archive_writer_gate")
        monkeypatch.delenv(archive_store.CAS_GATE_ENV_VAR, raising=False)
        get_draining = client.get(f"{route}?include_item_revs=1", headers=owner_auth).json()
        assert get_draining["cas_supported"] is False
        assert get_draining["cas_gate_mode"] == "draining"
        assert "item_revs" not in get_draining, "draining gate MUST NOT advertise item_revs"

        # Conditional CAS PUT MUST be rejected with 503 while draining!
        put_while_draining = client.put(
            f"{route}/{c_ttl}",
            headers=owner_auth,
            json={"archived": False, "op_id": "op-while-draining", "expected_item_rev": 2},
        )
        assert put_while_draining.status_code == 503
        assert put_while_draining.json()["detail"]["code"] == "archive_cas_gate_not_enforced"
        assert put_while_draining.json()["detail"]["cas_gate_mode"] == "draining"

        # 3B. Blind enable without positive evidence MUST be rejected and stay in draining!
        with pytest.raises(archive_store.ArchiveCasGateVerificationError):
            archive_store.confirm_old_writers_drained(
                operator="ops-tester",
                change_id="chg-reject-1",
                verified_nodes=[],
                drain_evidence="",
            )
        assert archive_store.get_cas_gate_status()["mode"] == "draining"
        rejected_audit = archive_store.read_gate_audit(limit=5)
        assert rejected_audit and rejected_audit[0]["outcome"] == "rejected"

        # Operator drains all old write nodes -> supplies positive evidence -> gate transitions to enforced!
        gate_after_drain = archive_store.confirm_old_writers_drained(
            operator="ops-tester",
            change_id="chg-enable-1",
            verified_nodes=[{
                "node": "http://127.0.0.1:9994",
                "cas_code_present": True,
                "old_writers_stopped": True,
                "in_flight_drained": True,
            }],
            drain_evidence="all old workers stopped; shard lock verified; 30s in-flight drain complete",
        )
        assert gate_after_drain["mode"] == "enforced" and gate_after_drain["cas_supported"] is True
        get_enforced = client.get(f"{route}?include_item_revs=1", headers=owner_auth).json()
        assert get_enforced["cas_supported"] is True and get_enforced["cas_gate_mode"] == "enforced"
        assert get_enforced["item_revs"][c_ttl] == 2

        # 3C. Rogue un-drained old write node writes directly to conversation_archives (without active_v2_tx=1):
        # passive SQLite trigger MUST BOTH advance item_rev AND trip mode='legacy_writer_detected'!
        with transaction(immediate=True) as conn:
            conn.execute(
                "DELETE FROM conversation_archives WHERE conversation_id = ? AND user_id = ?",
                (c_ttl, owner_id),
            )
        # Even if env var tries to force enforced, sticky legacy_writer_detected MUST stay fail-closed!
        monkeypatch.setenv(archive_store.CAS_GATE_ENV_VAR, "enforced")
        gate_tripped = archive_store.get_cas_gate_status()
        assert gate_tripped["mode"] == "legacy_writer_detected"
        assert gate_tripped["cas_supported"] is False
        assert gate_tripped["legacy_writer_detected_at"] is not None

        get_tripped = client.get(f"{route}?include_item_revs=1", headers=owner_auth).json()
        assert get_tripped["cas_supported"] is False
        assert get_tripped["cas_gate_mode"] == "legacy_writer_detected"
        assert "item_revs" not in get_tripped

        put_tripped = client.put(
            f"{route}/{c_ttl}",
            headers=owner_auth,
            json={"archived": True, "op_id": "op-after-rogue", "expected_item_rev": 2},
        )
        assert put_tripped.status_code == 503
        assert put_tripped.json()["detail"]["cas_gate_mode"] == "legacy_writer_detected"

        # Without allow_legacy_reset=True, enabling MUST be rejected while sticky legacy_writer_detected is active!
        monkeypatch.delenv(archive_store.CAS_GATE_ENV_VAR, raising=False)
        with pytest.raises(archive_store.ArchiveCasGateVerificationError):
            archive_store.confirm_old_writers_drained(
                operator="ops-tester",
                change_id="chg-reset-denied",
                verified_nodes=[{
                    "node": "http://127.0.0.1:9994",
                    "cas_code_present": True,
                    "old_writers_stopped": True,
                    "in_flight_drained": True,
                }],
                drain_evidence="attempted without explicit legacy reset",
            )
        assert archive_store.get_cas_gate_status()["mode"] == "legacy_writer_detected"

        # After draining the rogue node and explicitly confirming drained with allow_legacy_reset=True, rev was bumped 2 -> 3 by trigger!
        archive_store.confirm_old_writers_drained(
            operator="ops-tester",
            change_id="chg-reset-ok",
            verified_nodes=[{
                "node": "http://127.0.0.1:9994",
                "cas_code_present": True,
                "old_writers_stopped": True,
                "in_flight_drained": True,
            }],
            drain_evidence="rogue old writer killed and drained; re-verified",
            allow_legacy_reset=True,
        )
        get_recovered = client.get(f"{route}?include_item_revs=1", headers=owner_auth).json()
        assert get_recovered["cas_supported"] is True
        assert get_recovered["item_revs"][c_ttl] == 3
        # Stale expected_item_rev=2 from before rogue old-node write is rejected 409!
        assert client.put(
            f"{route}/{c_ttl}",
            headers=owner_auth,
            json={"archived": True, "op_id": "op-stale-after-rogue", "expected_item_rev": 2},
        ).status_code == 409
    finally:
        client.close()


def test_archive_cas_gate_cli_end_to_end_isolated_db(archive_api, monkeypatch, capsys):
    """End-to-end verification of scripts/archive_cas_gate.py strictly on an isolated test DB + loopback server.

    Covers:
    - Read-only `status`, audited `drain` & `rollback`
    - Rejects old write node omitting `cas_gate_mode` (stays draining)
    - `--dry-run` does not mutate DB
    - Post-enablement 200/409 failure auto-reverts gate back to `draining` with `reverted` audit row
    - Successful `enable` verifies 200 + 409 on real FastAPI route, records `applied` audit row,
      and NEVER leaks Bearer probe token into stdout, stderr, or SQLite audit JSON
    - `rollback` closes conditional writes (draining -> 503) BEFORE starting any old binary.
    """
    import http.server
    import importlib.util
    import json
    import threading
    from pathlib import Path
    import uvicorn

    server, backing = archive_api
    from agent.conversation_system.data import archives as archive_store
    from infra import sqlite as infra_sqlite

    cli_path = Path(__file__).resolve().parents[2] / "scripts" / "archive_cas_gate.py"
    spec = importlib.util.spec_from_file_location("archive_cas_gate_cli", cli_path)
    assert spec is not None and spec.loader is not None
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    db_path = str(infra_sqlite.DB_PATH.resolve())
    probe_user = str(uuid4())
    secret_token = f"super-secret-probe-tok-{uuid4().hex}"
    backing.setex(f"access_token_lookup:{secret_token}", 120, probe_user)
    backing.setex(f"access_token:{probe_user}:{secret_token}", 120, "synthetic")
    probe_conv = f"probe-conv-{uuid4().hex[:8]}"
    server.hybrid_store.save_conversation({
        "id": probe_conv,
        "user_id": probe_user,
        "title": "CLI Gate Probe",
        "meta": {},
    })
    monkeypatch.setenv("FLOPS_ARCHIVE_PROBE_TOKEN", secret_token)

    # Start real FastAPI app on an ephemeral loopback port
    import socket as _sock
    with _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        real_port = s.getsockname()[1]

    uv_config = uvicorn.Config(server.app, host="127.0.0.1", port=real_port, log_level="warning", lifespan="off")
    uv_server = uvicorn.Server(uv_config)
    uv_thread = threading.Thread(target=uv_server.run, daemon=True)
    uv_thread.start()
    for _ in range(80):
        if uv_server.started:
            break
        import time as _t
        _t.sleep(0.05)
    assert uv_server.started, "isolated uvicorn loopback failed to start"

    # Start a simulated OLD write node (omits cas_gate_mode / cas_supported)
    class OldNodeHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps({"conversation_ids": [], "epoch": "0", "seq": 0}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            return

    old_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OldNodeHandler)
    old_port = old_httpd.server_address[1]
    old_thread = threading.Thread(target=old_httpd.serve_forever, daemon=True)
    old_thread.start()

    real_url = f"http://127.0.0.1:{real_port}"
    old_url = f"http://127.0.0.1:{old_port}"

    def run_cli(argv: list[str]) -> tuple[int, dict]:
        rc = cli.main(argv)
        captured = capsys.readouterr()
        assert secret_token not in captured.out, "probe token leaked to stdout!"
        assert secret_token not in captured.err, "probe token leaked to stderr!"
        return rc, json.loads(captured.out)

    try:
        # 1. Put gate in draining first (pre-deploy pause)
        rc, out = run_cli([
            "drain", "--db", db_path, "--operator", "alice", "--change-id", "CHG-100",
            "--reason", "pre-cutover pause",
        ])
        assert rc == 0 and out["gate"]["mode"] == "draining"

        # 2. Read-only status
        rc, st = run_cli(["status", "--db", db_path])
        assert rc == 0 and st["effective_mode"] == "draining" and st["schema"]["ok"] is True

        # 3. Enable against OLD node MUST fail at pre_node_probe and stay in draining!
        rc, fail_old = run_cli([
            "enable", "--db", db_path, "--operator", "alice", "--change-id", "CHG-101",
            "--drain-evidence", "checked", "--node", old_url,
            "--probe-conv-id", probe_conv, "--allow-no-local-holders",
        ])
        assert rc == 1 and fail_old["stage"] == "pre_node_probe"
        assert archive_store.get_cas_gate_status()["mode"] == "draining"

        # 3B. Unaccounted local process holding the isolated SQLite DB MUST block enable (stays draining)!
        import os as _os
        import subprocess as _sp
        import sys as _sys
        holder_proc = _sp.Popen(
            [_sys.executable, "-c", "import sqlite3, sys, time; c = sqlite3.connect(sys.argv[1]); c.execute('SELECT 1').fetchall(); print('OPEN', flush=True); time.sleep(30)", db_path],
            stdout=_sp.PIPE,
            text=True,
        )
        try:
            assert holder_proc.stdout is not None
            assert holder_proc.stdout.readline().strip() == "OPEN"
            rc, fail_holder = run_cli([
                "enable", "--db", db_path, "--operator", "alice", "--change-id", "CHG-101B",
                "--drain-evidence", "checked", "--node", real_url,
                "--probe-conv-id", probe_conv,
            ])
            assert rc == 1 and fail_holder["stage"] == "local_holder_check"
            assert any(h["pid"] == holder_proc.pid and h["ppid"] == _os.getpid() for h in fail_holder["unaccounted_holders"])
            assert archive_store.get_cas_gate_status()["mode"] == "draining"
        finally:
            holder_proc.terminate()
            holder_proc.wait(timeout=5)

        # 4. --dry-run against real new node passes pre-checks WITHOUT mutating DB!
        rc, dry = run_cli([
            "enable", "--dry-run", "--db", db_path, "--operator", "alice", "--change-id", "CHG-102",
            "--drain-evidence", "old workers stopped; 30s drain complete",
            "--node", real_url, "--probe-conv-id", probe_conv, "--allow-no-local-holders",
        ])
        assert rc == 0 and dry["dry_run"] is True, f"dry-run failed: {dry}"
        assert archive_store.get_cas_gate_status()["mode"] == "draining"

        # 5. Post-enablement 200/409 probe failure (non-owned/non-existent probe conv fails PUT 200->item_rev=0)
        # MUST auto-revert gate back to draining with outcome='reverted'!
        rc, fail_post = run_cli([
            "enable", "--db", db_path, "--operator", "alice", "--change-id", "CHG-103",
            "--drain-evidence", "old workers stopped; 30s drain complete",
            "--node", real_url, "--probe-conv-id", "non-existent-conv-id", "--allow-no-local-holders",
        ])
        assert rc == 1 and fail_post["stage"] == "post_enable_200_409_probe"
        assert fail_post["reverted_to_draining"] is True
        assert archive_store.get_cas_gate_status()["mode"] == "draining"
        audits = archive_store.read_gate_audit(limit=5)
        assert audits[0]["action"] == "enable_revert" and audits[0]["outcome"] == "reverted"

        # 6. Full successful enable against real new FastAPI node (verifies GET 200 + PUT 200 + stale PUT 409!)
        rc, ok_en = run_cli([
            "enable", "--db", db_path, "--operator", "alice", "--change-id", "CHG-104",
            "--drain-evidence", "all old workers stopped; shard lock verified; 30s drain complete",
            "--node", real_url, "--probe-conv-id", probe_conv, "--allow-no-local-holders",
        ])
        assert rc == 0 and ok_en["ok"] is True
        assert ok_en["gate"]["mode"] == "enforced"
        assert ok_en["post_checks"][0]["post_put_409_verified"] is True
        assert archive_store.get_cas_gate_status()["mode"] == "enforced"

        # Confirm ZERO secrets in SQLite audit table!
        all_audits = archive_store.read_gate_audit(limit=20)
        assert secret_token not in json.dumps(all_audits)

        # 7. Rollback closes conditional writes FIRST (mode -> draining -> conditional PUT returns 503!)
        rc, rb = run_cli([
            "rollback", "--db", db_path, "--operator", "alice", "--change-id", "CHG-105",
            "--reason", "pre-rollback close conditional writes",
        ])
        assert rc == 0 and rb["action"] == "rollback_drain"
        assert rb["gate"]["mode"] == "draining"
        assert archive_store.get_cas_gate_status()["mode"] == "draining"

        st_503, body_503, _ = cli._http_json(
            "PUT",
            f"{real_url}/api/user/conversation-archives/{probe_conv}",
            bearer_token=secret_token,
            payload={"archived": True, "op_id": "op-after-rollback", "expected_item_rev": 1},
        )
        assert st_503 == 503
        assert isinstance(body_503, dict) and body_503["detail"]["code"] == "archive_cas_gate_not_enforced"
    finally:
        uv_server.should_exit = True
        old_httpd.shutdown()
        old_httpd.server_close()
        uv_thread.join(timeout=5)
        old_thread.join(timeout=5)


def test_conversation_archive_owner_change_does_not_trip_legacy_guard(archive_api):
    """Owner transfer on an archived conversation must NOT falsely trip legacy_writer_detected,
    while a genuine legacy-writer DELETE on conversation_archives must still trip and fail-closed.
    Also verifies legacy BEFORE UPDATE owner-change trigger is upgraded cleanly during drain confirm.
    """
    server, backing = archive_api
    from agent.conversation_system.data import archives as archive_store
    from infra.sqlite import transaction

    user_a = str(uuid4())
    user_b = str(uuid4())
    tok_a = f"tok-{uuid4().hex}"
    tok_b = f"tok-{uuid4().hex}"
    backing.setex(f"access_token_lookup:{tok_a}", 120, user_a)
    backing.setex(f"access_token:{user_a}:{tok_a}", 120, "owner-change-test")
    backing.setex(f"access_token_lookup:{tok_b}", 120, user_b)
    backing.setex(f"access_token:{user_b}:{tok_b}", 120, "owner-change-test")
    auth_a = {"Authorization": f"Bearer {tok_a}"}
    auth_b = {"Authorization": f"Bearer {tok_b}"}
    route = "/api/user/conversation-archives"

    c_owned = f"conv-owner-{uuid4().hex[:8]}"
    server.hybrid_store.save_conversation({"id": c_owned, "user_id": user_a, "title": "Owner test", "meta": {}})

    client = TestClient(server.app)
    try:
        # 1. Simulate an existing DB that still has the legacy BEFORE UPDATE trigger while draining,
        # then verify confirm_old_writers_drained() upgrades it cleanly to AFTER UPDATE and enables enforced.
        with transaction(immediate=True) as conn:
            conn.execute("DROP TRIGGER IF EXISTS conversation_archive_owner_change")
            conn.execute(
                """
                CREATE TRIGGER conversation_archive_owner_change
                BEFORE UPDATE OF user_id ON conversations
                WHEN OLD.user_id <> NEW.user_id
                BEGIN
                    DELETE FROM conversation_archives WHERE conversation_id = OLD.id;
                END
                """
            )
        archive_store.set_cas_gate_draining(
            operator="ops-tester",
            change_id="chg-owner-trig-1",
            reason="simulate pre-upgrade drain",
        )
        archive_store.confirm_old_writers_drained(
            operator="ops-tester",
            change_id="chg-owner-trig-2",
            verified_nodes=[{
                "node": "http://127.0.0.1:9994",
                "cas_code_present": True,
                "old_writers_stopped": True,
                "in_flight_drained": True,
            }],
            drain_evidence="single worker verified",
            allow_legacy_reset=True,
        )
        audits = archive_store.read_gate_audit(limit=1)
        assert audits and audits[0]["evidence"].get("owner_change_trigger_upgraded") is True

        # 2. Archive c_owned under user_a now that gate is enforced
        r1 = client.put(
            f"{route}/{c_owned}",
            headers=auth_a,
            json={"archived": True, "op_id": "op-owner-1", "expected_item_rev": 0},
        )
        assert r1.status_code == 200 and r1.json()["item_rev"] == 1
        assert archive_store.get_cas_gate_status()["mode"] == "enforced"

        # 3. Transfer ownership user_a -> user_b: archive row removed, item_rev bumped for both users,
        # and gate MUST remain enforced (NOT falsely tripped to legacy_writer_detected!).
        with transaction(immediate=True) as conn:
            conn.execute("UPDATE conversations SET user_id = ? WHERE id = ?", (user_b, c_owned))

        assert archive_store.get_cas_gate_status()["mode"] == "enforced"
        snap_a = client.get(f"{route}?include_item_revs=1", headers=auth_a).json()
        snap_b = client.get(f"{route}?include_item_revs=1", headers=auth_b).json()
        assert snap_a["cas_supported"] is True and c_owned not in snap_a["conversation_ids"]
        assert snap_b["cas_supported"] is True and snap_b["item_revs"][c_owned] == 1

        # New owner user_b can still perform conditional archive PUT using current item_rev=1
        r_b = client.put(
            f"{route}/{c_owned}",
            headers=auth_b,
            json={"archived": True, "op_id": "op-owner-b-1", "expected_item_rev": 1},
        )
        assert r_b.status_code == 200 and r_b.json()["item_rev"] == 2

        # 4. Genuine rogue legacy-writer DELETE (same owner, active_v2_tx=0) STILL trips legacy_writer_detected!
        with transaction(immediate=True) as conn:
            conn.execute(
                "DELETE FROM conversation_archives WHERE conversation_id = ? AND user_id = ?",
                (c_owned, user_b),
            )
        assert archive_store.get_cas_gate_status()["mode"] == "legacy_writer_detected"
        r_blocked = client.put(
            f"{route}/{c_owned}",
            headers=auth_b,
            json={"archived": True, "op_id": "op-owner-b-blocked", "expected_item_rev": 2},
        )
        assert r_blocked.status_code == 503
        assert r_blocked.json()["detail"]["cas_gate_mode"] == "legacy_writer_detected"
    finally:
        client.close()


def test_conversation_archive_unpins_cross_device_failures_and_races(archive_api, monkeypatch):
    """Verify archive + pin coordination end-to-end:
    1. Archiving an unpinned conversation does NOT touch/initialize Redis pins or bump pin seq.
    2. Archiving a pinned (+ collapsed) conversation atomically unpins & uncollapses it,
       returns authoritative `pins` + `unpinned=True`, and broadcasts `conversation_pins` SSE.
    3. Restoring an archived conversation NEVER auto-pins it.
    4. Archive rejections (404 / 409 CAS / 503 CAS gate / 422) leave Redis pins untouched.
    5. Pre-commit Redis outage returns 503 `archive_unpin_unavailable` (`archived_committed=False`)
       with ZERO SQLite mutation.
    6. Post-commit Redis unpin failure returns 503 `archive_unpin_failed` (`archived_committed=True`,
       authoritative `snapshot`), NEVER falsely returns 200; retry after recovery completes unpin.
    7. Idempotent `op_id` replay of an earlier archive does NOT unpin a later re-opened/re-pinned conv.
    8. Real concurrent archive + pin mutations converge cleanly without resurrection or lost pins.
    """
    import asyncio
    import json
    import httpx
    from redis.exceptions import ConnectionError as RedisConnectionError
    from agent.conversation_system.data import archives as archive_store

    server, backing = archive_api
    # Ensure CAS gate is enforced even if an earlier test tripped legacy_writer_detected.
    archive_store.confirm_old_writers_drained(
        operator="test",
        change_id="chg-unpin-test-setup",
        verified_nodes=[{
            "node": "test", "cas_code_present": True,
            "old_writers_stopped": True, "in_flight_drained": True,
        }],
        drain_evidence="test setup reset",
        allow_legacy_reset=True,
    )
    user_id, token = str(uuid4()), uuid4().hex
    backing.setex(f"access_token_lookup:{token}", 120, user_id)
    backing.setex(f"access_token:{user_id}:{token}", 120, "synthetic")
    auth = {"Authorization": f"Bearer {token}"}

    c_unpinned, c_pinned, c_keep, c_fail_pre, c_fail_post, c_race_a, c_race_b = [
        str(uuid4()) for _ in range(7)
    ]
    for cid in (c_unpinned, c_pinned, c_keep, c_fail_pre, c_fail_post, c_race_a, c_race_b):
        server.hybrid_store.save_conversation({
            "id": cid, "user_id": user_id, "title": f"Fixture {cid[:6]}",
            "meta": {},
        })
        backing.set(f"conversation:{user_id}:{cid}", json.dumps({"id": cid, "user_id": user_id}))
        backing.sadd(f"conversations:{user_id}", cid)

    archive_route = "/api/user/conversation-archives"
    pins_route = "/api/user/conversation-pins"
    client = TestClient(server.app)
    try:
        # 1. Uninitialized pins: archiving an unpinned conversation MUST NOT initialize pins.
        assert client.get(pins_route, headers=auth).json() == {
            "conversation_ids": [], "seq": 0, "initialized": False,
        }
        r_unpin_init = client.put(
            f"{archive_route}/{c_unpinned}",
            headers=auth,
            json={"archived": True, "op_id": "op-unpinned-1", "expected_item_rev": 0},
        )
        assert r_unpin_init.status_code == 200
        b_unpin_init = r_unpin_init.json()
        assert b_unpin_init["unpinned"] is False
        assert b_unpin_init["pins"] == {"conversation_ids": [], "seq": 0, "initialized": False}
        assert client.get(pins_route, headers=auth).json() == {
            "conversation_ids": [], "seq": 0, "initialized": False,
        }

        # Initialize pins with c_keep, c_pinned (collapsed), c_fail_pre, c_fail_post
        r_pin = client.post(
            pins_route,
            headers=auth,
            json={"operations": [
                {"op": "add", "id": c_keep},
                {"op": "add", "id": c_pinned},
                {"op": "set_collapsed", "id": c_pinned, "collapsed": True},
                {"op": "add", "id": c_fail_pre},
                {"op": "add", "id": c_fail_post},
            ]},
        )
        assert r_pin.status_code == 200
        pins_before = r_pin.json()
        assert pins_before["conversation_ids"] == [c_keep, c_pinned, c_fail_pre, c_fail_post]
        assert pins_before["collapsed_ids"] == [c_pinned]

        # 2. Archiving c_pinned unpins & uncollapses it, preserves other pins, and broadcasts SSE.
        async def verify_sse_unpin_and_restore():
            shutdown = asyncio.Event()
            monkeypatch.setattr(server, "_chatv2_shutdown_event", shutdown)
            path = "/api/conversations/inbox/stream"
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app), base_url="http://test",
            ) as ac:
                messages: asyncio.Queue = asyncio.Queue()
                disconnected = asyncio.Event()
                scope = {
                    "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                    "method": "GET", "path": path, "query_string": b"",
                    "headers": [(b"authorization", auth["Authorization"].encode())],
                }

                async def receive():
                    await disconnected.wait()
                    return {"type": "http.disconnect"}

                task = asyncio.create_task(server.app(scope, receive, messages.put))
                try:
                    assert (await asyncio.wait_for(messages.get(), 3))["status"] == 200

                    async def next_ev():
                        frame = await asyncio.wait_for(messages.get(), 3)
                        return json.loads(frame["body"].removeprefix(b"data: "))

                    assert (await next_ev())["type"] == "inbox_snapshot"
                    assert (await next_ev())["type"] == "conversation_pins"
                    assert (await next_ev())["type"] == "conversation_archives"

                    resp = await ac.put(
                        f"{archive_route}/{c_pinned}",
                        headers=auth,
                        json={"archived": True, "op_id": "op-pin-arch-1", "expected_item_rev": 0},
                    )
                    assert resp.status_code == 200
                    body = resp.json()
                    assert body["unpinned"] is True
                    assert c_pinned in body["conversation_ids"]
                    assert body["pins"]["conversation_ids"] == [c_keep, c_fail_pre, c_fail_post]
                    assert body["pins"]["collapsed_ids"] == []
                    assert body["pins"]["seq"] == pins_before["seq"] + 1

                    # Collect both SSE broadcasts (order between pin broadcast and archive wakeup may vary)
                    seen_types = {}
                    for _ in range(2):
                        ev = await next_ev()
                        seen_types[ev["type"]] = ev
                    assert "conversation_pins" in seen_types
                    assert "conversation_archives" in seen_types
                    assert seen_types["conversation_pins"]["conversation_ids"] == [c_keep, c_fail_pre, c_fail_post]
                    assert seen_types["conversation_pins"]["collapsed_ids"] == []
                    assert c_pinned in seen_types["conversation_archives"]["conversation_ids"]

                    # 3. Restore archived conversation MUST NOT auto-pin or emit conversation_pins!
                    restore_resp = await ac.put(
                        f"{archive_route}/{c_pinned}",
                        headers=auth,
                        json={"archived": False, "op_id": "op-pin-restore-1", "expected_item_rev": 1},
                    )
                    assert restore_resp.status_code == 200
                    restore_body = restore_resp.json()
                    assert c_pinned not in restore_body["conversation_ids"]
                    assert "unpinned" not in restore_body
                    ev_restore = await next_ev()
                    assert ev_restore["type"] == "conversation_archives"
                    assert c_pinned not in ev_restore["conversation_ids"]
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(messages.get(), 0.15)
                finally:
                    shutdown.set()
                    disconnected.set()
                    await asyncio.wait_for(task, 3)

        asyncio.run(verify_sse_unpin_and_restore())
        pins_after_restore = client.get(pins_route, headers=auth).json()
        assert pins_after_restore["conversation_ids"] == [c_keep, c_fail_pre, c_fail_post]
        assert pins_after_restore["seq"] == pins_before["seq"] + 1

        # 4. Archive rejections (409 CAS conflict, 404, 503 CAS gate) MUST leave pins untouched!
        r_409 = client.put(
            f"{archive_route}/{c_keep}",
            headers=auth,
            json={"archived": True, "op_id": "op-409-1", "expected_item_rev": 999},
        )
        assert r_409.status_code == 409
        assert client.get(pins_route, headers=auth).json() == pins_after_restore

        archive_store.set_cas_gate_draining(operator="test", change_id="chg-pin-gate")
        try:
            r_gate = client.put(
                f"{archive_route}/{c_keep}",
                headers=auth,
                json={"archived": True, "op_id": "op-gate-1", "expected_item_rev": 0},
            )
            assert r_gate.status_code == 503
            assert r_gate.json()["detail"]["code"] == "archive_cas_gate_not_enforced"
            assert client.get(pins_route, headers=auth).json() == pins_after_restore
        finally:
            archive_store.confirm_old_writers_drained(
                operator="test",
                change_id="chg-pin-gate-re-enable",
                verified_nodes=[{
                    "node": "test", "cas_code_present": True,
                    "old_writers_stopped": True, "in_flight_drained": True,
                }],
                drain_evidence="test re-enable",
            )

        # 5. Pre-commit Redis outage -> 503 archive_unpin_unavailable, archived_committed=False,
        #    neither SQLite archive nor Redis pins mutated!
        def fail_read_pins(*_args, **_kwargs):
            raise RedisConnectionError("synthetic redis outage before commit")

        with monkeypatch.context() as fault:
            fault.setattr(server, "read_pins", fail_read_pins)
            r_pre = client.put(
                f"{archive_route}/{c_fail_pre}",
                headers=auth,
                json={"archived": True, "op_id": "op-pre-fail-1", "expected_item_rev": 0},
            )
        assert r_pre.status_code == 503
        pre_detail = r_pre.json()["detail"]
        assert pre_detail["code"] == "archive_unpin_unavailable"
        assert pre_detail["archived_committed"] is False
        assert pre_detail["unpinned"] is False
        assert c_fail_pre not in client.get(archive_route, headers=auth).json()["conversation_ids"]
        assert c_fail_pre in client.get(pins_route, headers=auth).json()["conversation_ids"]

        # 6. Post-commit Redis unpin failure -> 503 archive_unpin_failed, archived_committed=True,
        #    includes authoritative archive snapshot, NEVER returns 200 falsely!
        def fail_remove_pin(*_args, **_kwargs):
            raise RedisConnectionError("synthetic redis failure after sqlite commit")

        with monkeypatch.context() as fault:
            fault.setattr(server, "remove_pin_if_present", fail_remove_pin)
            r_post = client.put(
                f"{archive_route}/{c_fail_post}",
                headers=auth,
                json={"archived": True, "op_id": "op-post-fail-1", "expected_item_rev": 0},
            )
        assert r_post.status_code == 503
        post_detail = r_post.json()["detail"]
        assert post_detail["code"] == "archive_unpin_failed"
        assert post_detail["archived_committed"] is True
        assert post_detail["unpinned"] is False
        assert c_fail_post in post_detail["snapshot"]["conversation_ids"]
        assert post_detail["snapshot"]["item_rev"] == 1
        assert c_fail_post in client.get(pins_route, headers=auth).json()["conversation_ids"]

        # Retry with a fresh op_id & updated item_rev=1 once Redis recovers -> cleanly finishes unpin!
        r_retry = client.put(
            f"{archive_route}/{c_fail_post}",
            headers=auth,
            json={"archived": True, "op_id": "op-post-retry-2", "expected_item_rev": 1},
        )
        assert r_retry.status_code == 200
        assert r_retry.json()["unpinned"] is True
        assert c_fail_post not in client.get(pins_route, headers=auth).json()["conversation_ids"]

        # 7. Idempotent op_id replay of an earlier archive MUST NOT unpin a later re-pinned conv!
        assert client.post(
            pins_route, headers=auth, json={"operations": [{"op": "add", "id": c_pinned}]},
        ).status_code == 200
        assert c_pinned in client.get(pins_route, headers=auth).json()["conversation_ids"]
        r_replay = client.put(
            f"{archive_route}/{c_pinned}",
            headers=auth,
            json={"archived": True, "op_id": "op-pin-arch-1", "expected_item_rev": 0},
        )
        assert r_replay.status_code == 200
        assert r_replay.json()["op_status"]["replayed"] is True
        assert r_replay.json()["unpinned"] is False
        assert c_pinned in client.get(pins_route, headers=auth).json()["conversation_ids"]

        # 8. Real concurrent archive + pin mutations (move/collapse/archive) converge cleanly.
        assert client.post(
            pins_route,
            headers=auth,
            json={"operations": [{"op": "add", "id": c_race_a}, {"op": "add", "id": c_race_b}]},
        ).status_code == 200
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_arch_a = pool.submit(
                client.put, f"{archive_route}/{c_race_a}",
                headers=auth, json={"archived": True, "op_id": "op-race-a", "expected_item_rev": 0},
            )
            f_arch_b = pool.submit(
                client.put, f"{archive_route}/{c_race_b}",
                headers=auth, json={"archived": True, "op_id": "op-race-b", "expected_item_rev": 0},
            )
            f_collapse_a = pool.submit(
                client.post, pins_route,
                headers=auth, json={"operations": [{"op": "set_collapsed", "id": c_race_a, "collapsed": True}]},
            )
            f_move_b = pool.submit(
                client.post, pins_route,
                headers=auth, json={"operations": [{"op": "move", "id": c_race_b, "start": True}]},
            )
            for fut in (f_arch_a, f_arch_b, f_collapse_a, f_move_b):
                assert fut.result().status_code == 200
        final_archives = client.get(archive_route, headers=auth).json()
        final_pins = client.get(pins_route, headers=auth).json()
        assert c_race_a in final_archives["conversation_ids"]
        assert c_race_b in final_archives["conversation_ids"]
        assert c_race_a not in final_pins["conversation_ids"]
        assert c_race_b not in final_pins["conversation_ids"]
        assert c_race_a not in final_pins.get("collapsed_ids", [])
        assert c_keep in final_pins["conversation_ids"]
    finally:
        client.close()
