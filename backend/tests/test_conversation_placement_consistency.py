import json
from concurrent.futures import ThreadPoolExecutor
from sqlite3 import OperationalError
from uuid import uuid4

import pytest
import redis
from fastapi.testclient import TestClient


@pytest.fixture
def placement_api(monkeypatch, pytestconfig):
    import server
    from infra import redis_clients

    with redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=1) as backing:
        assert backing.ping()
        monkeypatch.setattr(server, "redis_client_user", backing)
        monkeypatch.setattr(redis_clients, "redis_client_user", backing)
        monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
        yield server, backing


def _login(backing):
    user_id, token = str(uuid4()), uuid4().hex
    backing.setex(f"access_token_lookup:{token}", 120, user_id)
    backing.setex(f"access_token:{user_id}:{token}", 120, "synthetic")
    return user_id, {"Authorization": f"Bearer {token}"}


def _seed_conversation(
    server,
    backing,
    user_id: str,
    conv_id: str,
    *,
    title: str = "Placement fixture",
    project_id: str | None = None,
    folder_id: str | None = None,
    seed_sqlite: bool = True,
    seed_redis: bool = True,
    extra_meta: dict | None = None,
):
    meta = dict(extra_meta or {})
    if project_id is not None:
        meta["flowtask_project_id"] = project_id
    if folder_id is not None:
        meta["flowtask_folder_id"] = folder_id
    updated_at = "2026-06-01T12:00:00Z"
    if seed_sqlite:
        server.hybrid_store.save_conversation({
            "id": conv_id,
            "user_id": user_id,
            "title": title,
            "updated_at": updated_at,
            "meta": dict(meta),
        })
    if seed_redis:
        redis_payload = {
            "id": conv_id,
            "user_id": user_id,
            "title": title,
            "updated_at": updated_at,
            **meta,
        }
        backing.set(f"conversation:{user_id}:{conv_id}", json.dumps(redis_payload, ensure_ascii=False))
        backing.sadd(f"conversations:{user_id}", conv_id)


def _get_conv_from_list(client: TestClient, auth: dict, conv_id: str, params: dict | None = None):
    resp = client.get("/api/conversations", headers=auth, params=params or {})
    assert resp.status_code == 200, resp.text
    for item in resp.json():
        if item.get("id") == conv_id:
            return item
    return None


def _get_redis_meta(backing, user_id: str, conv_id: str):
    raw = backing.get(f"conversation:{user_id}:{conv_id}")
    if raw is None:
        return None
    return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))


def _project_members(backing, user_id: str, project_id: str) -> set[str]:
    from agent.conversation_system.store import flowtask_project_conversations_key

    raw_members = backing.smembers(flowtask_project_conversations_key(user_id, project_id)) or set()
    return {m.decode("utf-8") if isinstance(m, bytes) else str(m) for m in raw_members}


def test_placement_post_to_get_read_after_write_consistency(placement_api):
    """POST /placement and POST /flowtask_project immediately reflect in GET /api/conversations,
    POST /api/conversations/by_ids, Redis root key, and reverse indices while preserving updated_at."""
    from agent.conversation_system.store import list_conversation_ids_in_flowtask_folder

    server, backing = placement_api
    user_id, auth = _login(backing)
    cid = str(uuid4())
    p1 = f"proj-{uuid4().hex[:8]}"
    p2 = f"proj-{uuid4().hex[:8]}"
    _seed_conversation(server, backing, user_id, cid)

    client = TestClient(server.app)
    try:
        f1 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Folder 1"}).json()["folder"]["id"]
        f2 = client.post(f"/api/flowtask/projects/{p2}/folders", headers=auth, json={"name": "Folder 2"}).json()["folder"]["id"]

        before = _get_conv_from_list(client, auth, cid)
        assert before is not None
        orig_updated_at = before.get("updated_at")

        # 1. Move into p1 (root, no folder)
        r1 = client.post(f"/api/conversations/{cid}/placement", headers=auth, json={"flowtask_project_id": p1})
        assert r1.status_code == 200, r1.text
        assert r1.json() == {"flowtask_project_id": p1, "flowtask_folder_id": None}

        item = _get_conv_from_list(client, auth, cid)
        assert item is not None
        assert item["flowtask_project_id"] == p1
        assert item["flowtask_folder_id"] is None
        assert item["updated_at"] == orig_updated_at
        assert _get_conv_from_list(client, auth, cid, {"flowtask_project_id": p1}) is not None
        by_ids = client.post("/api/conversations/by_ids", headers=auth, json={"ids": [cid]}).json()
        assert by_ids[0]["flowtask_project_id"] == p1
        assert _get_redis_meta(backing, user_id, cid)["flowtask_project_id"] == p1
        assert cid in _project_members(backing, user_id, p1)

        # 2. Move into folder f1 (omitting flowtask_project_id inherits p1)
        r2 = client.post(f"/api/conversations/{cid}/placement", headers=auth, json={"flowtask_folder_id": f1})
        assert r2.status_code == 200, r2.text
        assert r2.json() == {"flowtask_project_id": p1, "flowtask_folder_id": f1}

        item = _get_conv_from_list(client, auth, cid)
        assert item["flowtask_project_id"] == p1
        assert item["flowtask_folder_id"] == f1
        assert _get_conv_from_list(client, auth, cid, {"flowtask_folder_id": f1}) is not None
        assert _get_redis_meta(backing, user_id, cid)["flowtask_folder_id"] == f1
        assert cid in list_conversation_ids_in_flowtask_folder(backing, user_id, f1)

        # 3. Move to p2 omitting folder -> invariant auto-clears f1
        r3 = client.post(f"/api/conversations/{cid}/placement", headers=auth, json={"flowtask_project_id": p2})
        assert r3.status_code == 200, r3.text
        assert r3.json() == {"flowtask_project_id": p2, "flowtask_folder_id": None}

        item = _get_conv_from_list(client, auth, cid)
        assert item["flowtask_project_id"] == p2
        assert item["flowtask_folder_id"] is None
        assert _get_redis_meta(backing, user_id, cid).get("flowtask_folder_id") is None
        assert cid not in _project_members(backing, user_id, p1)
        assert cid in _project_members(backing, user_id, p2)
        assert cid not in list_conversation_ids_in_flowtask_folder(backing, user_id, f1)

        # 4. Move to (p2, f2) then use legacy POST /flowtask_project to switch back to p1 -> clears f2 in SQLite + Redis
        r4 = client.post(
            f"/api/conversations/{cid}/placement",
            headers=auth,
            json={"flowtask_project_id": p2, "flowtask_folder_id": f2},
        )
        assert r4.status_code == 200, r4.text
        assert r4.json() == {"flowtask_project_id": p2, "flowtask_folder_id": f2}

        r5 = client.post(
            f"/api/conversations/{cid}/flowtask_project",
            headers=auth,
            json={"flowtask_project_id": p1},
        )
        assert r5.status_code == 200, r5.text
        assert r5.json() == {"flowtask_project_id": p1}
        item = _get_conv_from_list(client, auth, cid)
        assert item["flowtask_project_id"] == p1
        assert item["flowtask_folder_id"] is None
        assert _get_redis_meta(backing, user_id, cid)["flowtask_project_id"] == p1
        assert _get_redis_meta(backing, user_id, cid).get("flowtask_folder_id") is None
        assert cid not in list_conversation_ids_in_flowtask_folder(backing, user_id, f2)

        # 5. Unassign back to Recent (null)
        r6 = client.post(f"/api/conversations/{cid}/placement", headers=auth, json={"flowtask_project_id": None})
        assert r6.status_code == 200, r6.text
        assert r6.json() == {"flowtask_project_id": None, "flowtask_folder_id": None}
        item = _get_conv_from_list(client, auth, cid)
        assert item["flowtask_project_id"] is None
        assert item["flowtask_folder_id"] is None
        assert _get_redis_meta(backing, user_id, cid).get("flowtask_project_id") is None
        assert cid not in _project_members(backing, user_id, p1)
    finally:
        client.close()


def test_folder_delete_soft_and_hard_consistency(placement_api):
    """DELETE /api/flowtask/folders/{fid} updates SQLite + Redis consistently in both soft and hard modes,
    handles cold-evicted SQLite rows, and ignores stale reverse-index pointers for moved conversations."""
    from agent.conversation_system.store import add_conversation_to_flowtask_folder

    server, backing = placement_api
    user_id, auth = _login(backing)
    p1 = f"proj-{uuid4().hex[:8]}"

    c_warm = str(uuid4())
    c_cold = str(uuid4())
    c_moved = str(uuid4())
    c_hard = str(uuid4())
    c_protected = str(uuid4())

    client = TestClient(server.app)
    try:
        f1 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Soft Del"}).json()["folder"]["id"]
        f2 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Hard Del"}).json()["folder"]["id"]
        f3 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Safe Keep"}).json()["folder"]["id"]

        _seed_conversation(server, backing, user_id, c_warm, project_id=p1, folder_id=f1)
        add_conversation_to_flowtask_folder(backing, user_id, f1, c_warm)

        # Cold-evicted SQLite row with no Redis root key and no Redis reverse-index entry
        _seed_conversation(server, backing, user_id, c_cold, project_id=p1, folder_id=f1, seed_redis=False)

        # c_moved is actually in f3, but has a stale reverse-index entry in f1
        _seed_conversation(server, backing, user_id, c_moved, project_id=p1, folder_id=f3)
        add_conversation_to_flowtask_folder(backing, user_id, f1, c_moved)

        # Soft delete f1
        r_soft = client.delete(f"/api/flowtask/folders/{f1}", headers=auth)
        assert r_soft.status_code == 200, r_soft.text
        body_soft = r_soft.json()
        assert body_soft["hard"] is False
        assert body_soft["conversations_cleared"] == 2
        assert body_soft["conversations_deleted"] == 0

        # Both warm and cold conversations are cleared in SQLite GET /api/conversations, keeping project p1
        assert _get_conv_from_list(client, auth, c_warm)["flowtask_folder_id"] is None
        assert _get_conv_from_list(client, auth, c_warm)["flowtask_project_id"] == p1
        assert _get_redis_meta(backing, user_id, c_warm).get("flowtask_folder_id") is None
        assert _get_conv_from_list(client, auth, c_cold)["flowtask_folder_id"] is None
        assert _get_conv_from_list(client, auth, c_cold)["flowtask_project_id"] == p1
        assert _get_redis_meta(backing, user_id, c_cold) is None  # never resurrected into Redis

        # c_moved keeps f3 untouched!
        assert _get_conv_from_list(client, auth, c_moved)["flowtask_folder_id"] == f3

        # Hard delete f2: c_hard belongs to f2, c_protected belongs to f3 with stale f2 index
        _seed_conversation(server, backing, user_id, c_hard, project_id=p1, folder_id=f2)
        add_conversation_to_flowtask_folder(backing, user_id, f2, c_hard)
        _seed_conversation(server, backing, user_id, c_protected, project_id=p1, folder_id=f3)
        add_conversation_to_flowtask_folder(backing, user_id, f2, c_protected)

        r_hard = client.delete(f"/api/flowtask/folders/{f2}?hard=true", headers=auth)
        assert r_hard.status_code == 200, r_hard.text
        body_hard = r_hard.json()
        assert body_hard["hard"] is True
        assert body_hard["conversations_deleted"] == 1

        # c_hard is gone from both SQLite (GET /api/conversations) and Redis
        assert _get_conv_from_list(client, auth, c_hard) is None
        assert _get_redis_meta(backing, user_id, c_hard) is None
        # c_protected is still alive in f3!
        prot = _get_conv_from_list(client, auth, c_protected)
        assert prot is not None and prot["flowtask_folder_id"] == f3
    finally:
        client.close()


def test_placement_concurrent_updates_converge_without_split_brain(placement_api):
    """Concurrent POST /placement calls on the same conversation converge SQLite, Redis root key,
    and Redis reverse indices to one identical final (project_id, folder_id)."""
    from agent.conversation_system.store import list_conversation_ids_in_flowtask_folder

    server, backing = placement_api
    user_id, auth = _login(backing)
    cid = str(uuid4())
    projects = [f"proj-{i}-{uuid4().hex[:6]}" for i in range(4)]
    _seed_conversation(server, backing, user_id, cid)

    client = TestClient(server.app)
    try:
        folders = {}
        for p in projects:
            folders[p] = client.post(
                f"/api/flowtask/projects/{p}/folders", headers=auth, json={"name": f"Folder {p}"}
            ).json()["folder"]["id"]

        targets = [
            {"flowtask_project_id": projects[0], "flowtask_folder_id": folders[projects[0]]},
            {"flowtask_project_id": projects[1], "flowtask_folder_id": None},
            {"flowtask_project_id": projects[2], "flowtask_folder_id": folders[projects[2]]},
            {"flowtask_project_id": projects[3], "flowtask_folder_id": folders[projects[3]]},
            {"flowtask_project_id": None},
            {"flowtask_project_id": projects[1], "flowtask_folder_id": folders[projects[1]]},
            {"flowtask_project_id": projects[0], "flowtask_folder_id": None},
            {"flowtask_project_id": projects[2], "flowtask_folder_id": folders[projects[2]]},
        ]

        def send_req(payload):
            return client.post(f"/api/conversations/{cid}/placement", headers=auth, json=payload)

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(send_req, targets))
        assert all(resp.status_code == 200 for resp in responses)

        # Authoritative SQLite (via GET /api/conversations) and Redis root key must match identically
        sql_item = _get_conv_from_list(client, auth, cid)
        assert sql_item is not None
        final_pid = sql_item["flowtask_project_id"]
        final_fid = sql_item["flowtask_folder_id"]

        redis_meta = _get_redis_meta(backing, user_id, cid)
        assert redis_meta is not None
        assert redis_meta.get("flowtask_project_id") == final_pid
        assert redis_meta.get("flowtask_folder_id") == final_fid

        # Reverse indices must match final state with zero dangling memberships
        for p in projects:
            members = _project_members(backing, user_id, p)
            if p == final_pid:
                assert cid in members
            else:
                assert cid not in members
            f_members = list_conversation_ids_in_flowtask_folder(backing, user_id, folders[p])
            if folders[p] == final_fid:
                assert cid in f_members
            else:
                assert cid not in f_members
    finally:
        client.close()


def test_placement_validation_cross_account_and_failure_boundaries(placement_api, monkeypatch):
    """Covers invalid folder/project errors, cross-account 404 isolation, SQLite pre-commit failure
    leaving Redis untouched, and documented post-commit Redis degradation."""
    from agent.conversation_system.data import conversation as conv_dao

    server, backing = placement_api
    owner_id, owner_auth = _login(backing)
    other_id, other_auth = _login(backing)
    cid = str(uuid4())
    p1 = f"proj-{uuid4().hex[:8]}"
    p2 = f"proj-{uuid4().hex[:8]}"
    _seed_conversation(server, backing, owner_id, cid, project_id=p1)

    client = TestClient(server.app)
    try:
        f1 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=owner_auth, json={"name": "F1"}).json()["folder"]["id"]
        f2 = client.post(f"/api/flowtask/projects/{p2}/folders", headers=owner_auth, json={"name": "F2"}).json()["folder"]["id"]

        # 1. Wrong project for folder -> 400, nothing mutated
        bad_mismatch = client.post(
            f"/api/conversations/{cid}/placement",
            headers=owner_auth,
            json={"flowtask_project_id": p1, "flowtask_folder_id": f2},
        )
        assert bad_mismatch.status_code == 400
        assert _get_conv_from_list(client, owner_auth, cid)["flowtask_project_id"] == p1
        assert _get_conv_from_list(client, owner_auth, cid)["flowtask_folder_id"] is None

        # 2. Folder with null project -> 400
        bad_null_proj = client.post(
            f"/api/conversations/{cid}/placement",
            headers=owner_auth,
            json={"flowtask_project_id": None, "flowtask_folder_id": f1},
        )
        assert bad_null_proj.status_code == 400

        # 3. Missing folder -> 404
        missing_folder = client.post(
            f"/api/conversations/{cid}/placement",
            headers=owner_auth,
            json={"flowtask_project_id": p1, "flowtask_folder_id": "nonexistent-folder"},
        )
        assert missing_folder.status_code == 404

        # 4. Cross-account isolation: User B gets 404 on User A's conversation
        other_placement = client.post(
            f"/api/conversations/{cid}/placement",
            headers=other_auth,
            json={"flowtask_project_id": p2},
        )
        assert other_placement.status_code == 404
        other_proj = client.post(
            f"/api/conversations/{cid}/flowtask_project",
            headers=other_auth,
            json={"flowtask_project_id": p2},
        )
        assert other_proj.status_code == 404
        assert _get_conv_from_list(client, owner_auth, cid)["flowtask_project_id"] == p1
        assert _get_redis_meta(backing, owner_id, cid)["flowtask_project_id"] == p1

        # 5. Simulated SQLite write failure aborts BEFORE touching Redis root key or reverse indices
        def boom(*args, **kwargs):
            raise OperationalError("synthetic sqlite placement write error")

        with monkeypatch.context() as fault:
            fault.setattr(conv_dao, "update_conversation_placement", boom)
            with pytest.raises(OperationalError, match="synthetic sqlite placement write error"):
                client.post(
                    f"/api/conversations/{cid}/placement",
                    headers=owner_auth,
                    json={"flowtask_project_id": p2},
                )
        assert _get_conv_from_list(client, owner_auth, cid)["flowtask_project_id"] == p1
        assert _get_redis_meta(backing, owner_id, cid)["flowtask_project_id"] == p1
        assert cid not in _project_members(backing, owner_id, p2)

        # 6. Post-commit Redis mirror failure (no cross-store 2PC): SQLite authoritative write
        #    commits and GET /api/conversations immediately shows p2 while Redis degrades cleanly.
        orig_pipeline = backing.pipeline

        def failing_pipeline(*args, **kwargs):
            raise redis.RedisError("synthetic redis mirror failure")

        with monkeypatch.context() as fault:
            fault.setattr(backing, "pipeline", failing_pipeline)
            r_degraded = client.post(
                f"/api/conversations/{cid}/placement",
                headers=owner_auth,
                json={"flowtask_project_id": p2},
            )
        assert r_degraded.status_code == 200
        assert r_degraded.json() == {"flowtask_project_id": p2, "flowtask_folder_id": None}
        assert _get_conv_from_list(client, owner_auth, cid)["flowtask_project_id"] == p2
        # Subsequent write with healthy Redis heals the Redis mirror cleanly
        assert backing.pipeline == orig_pipeline
        r_heal = client.post(
            f"/api/conversations/{cid}/placement",
            headers=owner_auth,
            json={"flowtask_project_id": p2, "flowtask_folder_id": f2},
        )
        assert r_heal.status_code == 200
        assert _get_redis_meta(backing, owner_id, cid)["flowtask_project_id"] == p2
        assert _get_redis_meta(backing, owner_id, cid)["flowtask_folder_id"] == f2
    finally:
        client.close()


def test_placement_cold_evicted_legacy_redis_and_encrypted_compatibility(placement_api):
    """Covers cold-evicted SQLite rows (no Redis key), legacy Redis-only rows (never resurrected
    into SQLite), and encrypted conversation metadata preservation."""
    from agent.conversation_system.data import conversation as conv_dao

    server, backing = placement_api
    user_id, auth = _login(backing)
    p1 = f"proj-{uuid4().hex[:8]}"

    c_cold = str(uuid4())
    c_legacy = str(uuid4())
    c_enc = str(uuid4())

    _seed_conversation(server, backing, user_id, c_cold, seed_sqlite=True, seed_redis=False)
    _seed_conversation(server, backing, user_id, c_legacy, seed_sqlite=False, seed_redis=True)
    _seed_conversation(
        server,
        backing,
        user_id,
        c_enc,
        seed_sqlite=True,
        seed_redis=True,
        extra_meta={"encrypted": True, "title_ciphertext": "enc-blob-v1"},
    )

    client = TestClient(server.app)
    try:
        # 1. Cold-evicted SQLite row succeeds without 404 and does NOT resurrect Redis root key
        r_cold = client.post(
            f"/api/conversations/{c_cold}/placement",
            headers=auth,
            json={"flowtask_project_id": p1},
        )
        assert r_cold.status_code == 200, r_cold.text
        assert r_cold.json() == {"flowtask_project_id": p1, "flowtask_folder_id": None}
        assert _get_conv_from_list(client, auth, c_cold)["flowtask_project_id"] == p1
        assert _get_redis_meta(backing, user_id, c_cold) is None

        # 2. Legacy Redis-only row succeeds in Redis and does NOT resurrect a SQLite row
        r_legacy = client.post(
            f"/api/conversations/{c_legacy}/placement",
            headers=auth,
            json={"flowtask_project_id": p1},
        )
        assert r_legacy.status_code == 200, r_legacy.text
        assert r_legacy.json() == {"flowtask_project_id": p1, "flowtask_folder_id": None}
        assert _get_redis_meta(backing, user_id, c_legacy)["flowtask_project_id"] == p1
        assert conv_dao.get_conversation(c_legacy) is None

        # 3. Encrypted metadata fields stay intact
        r_enc = client.post(
            f"/api/conversations/{c_enc}/placement",
            headers=auth,
            json={"flowtask_project_id": p1},
        )
        assert r_enc.status_code == 200, r_enc.text
        enc_row = conv_dao.get_conversation(c_enc)
        assert enc_row is not None
        assert enc_row["meta"]["flowtask_project_id"] == p1
        assert enc_row["meta"]["encrypted"] is True
        assert enc_row["meta"]["title_ciphertext"] == "enc-blob-v1"
        assert _get_redis_meta(backing, user_id, c_enc)["title_ciphertext"] == "enc-blob-v1"
    finally:
        client.close()
