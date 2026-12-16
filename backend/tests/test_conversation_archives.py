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
        assert missing_body["op_status"] == {"op_id": "op-delayed-1", "status": "not_found"}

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
        }

        # 7. Cross-account isolation: another user querying owner's op_id sees not_found.
        other_check = client.get(f"{route}?op_id=op-delayed-1", headers=other_auth).json()
        assert other_check["conversation_ids"] == []
        assert other_check["op_status"] == {"op_id": "op-delayed-1", "status": "not_found"}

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
