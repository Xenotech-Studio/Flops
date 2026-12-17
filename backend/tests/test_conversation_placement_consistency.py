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


def _read_raw_sqlite_conv_row(conv_id: str):
    from infra.sqlite import get_conn

    return get_conn().execute(
        "SELECT meta_json, encrypted, title_ciphertext, k_conv_blob, updated_at FROM conversations WHERE id = ?",
        (conv_id,),
    ).fetchone()


def _set_raw_sqlite_meta_json(conv_id: str, raw_value: str | None) -> None:
    from infra.sqlite import transaction

    with transaction(immediate=True) as conn:
        conn.execute("UPDATE conversations SET meta_json = ? WHERE id = ?", (raw_value, conv_id))


def test_placement_and_folder_delete_fail_closed_on_malformed_or_non_object_meta_json(placement_api):
    """Malformed or non-object SQLite meta_json MUST fail closed with explicit HTTP 500,
    roll back without overwriting raw meta_json or encrypted columns, leave Redis untouched,
    and refuse to silently overwrite or delete in folder soft/hard delete."""
    from agent.conversation_system.store import (
        add_conversation_to_flowtask_folder,
        load_flowtask_folder,
    )

    server, backing = placement_api
    user_id, auth = _login(backing)
    p1 = f"proj-{uuid4().hex[:8]}"
    p2 = f"proj-{uuid4().hex[:8]}"

    client = TestClient(server.app)
    try:
        f1 = client.post(
            f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Corrupt Guard"}
        ).json()["folder"]["id"]

        bad_cases = [
            ("{corrupt-not-json", "conversation meta unreadable"),
            ("", "conversation meta unreadable"),
            ('{"encrypted": true, "title_ciphertext": "secret-ct"', "conversation meta unreadable"),
            ("[1, 2, 3]", "conversation meta invalid"),
            ('"just-a-string"', "conversation meta invalid"),
            ("123", "conversation meta invalid"),
            ("true", "conversation meta invalid"),
            ("null", "conversation meta invalid"),
        ]

        for idx, (corrupt_raw, expected_detail) in enumerate(bad_cases):
            cid = str(uuid4())
            _seed_conversation(
                server,
                backing,
                user_id,
                cid,
                project_id=p1,
                folder_id=f1,
                extra_meta={"encrypted": True, "title_ciphertext": f"ct-{idx}", "keep_me": "precious"},
            )
            # Mark promoted encrypted columns explicitly too
            from infra.sqlite import transaction as _tx

            with _tx(immediate=True) as conn:
                conn.execute(
                    "UPDATE conversations SET encrypted = 1, title_ciphertext = ?, k_conv_blob = ? WHERE id = ?",
                    (f"ct-col-{idx}", f"kblob-{idx}", cid),
                )
            _set_raw_sqlite_meta_json(cid, corrupt_raw)
            add_conversation_to_flowtask_folder(backing, user_id, f1, cid)
            redis_before = _get_redis_meta(backing, user_id, cid)
            row_before = dict(_read_raw_sqlite_conv_row(cid))

            # 1. POST /placement fails closed with HTTP 500 and preserves exact raw SQLite & Redis state
            r_place = client.post(
                f"/api/conversations/{cid}/placement",
                headers=auth,
                json={"flowtask_project_id": p2},
            )
            assert r_place.status_code == 500, (corrupt_raw, r_place.status_code, r_place.text)
            assert r_place.json()["detail"] == expected_detail
            assert dict(_read_raw_sqlite_conv_row(cid)) == row_before
            assert _get_redis_meta(backing, user_id, cid) == redis_before
            assert cid not in _project_members(backing, user_id, p2)

            # 2. POST /flowtask_project fails closed identically
            r_proj = client.post(
                f"/api/conversations/{cid}/flowtask_project",
                headers=auth,
                json={"flowtask_project_id": p2},
            )
            assert r_proj.status_code == 500, (corrupt_raw, r_proj.status_code, r_proj.text)
            assert r_proj.json()["detail"] == expected_detail
            assert dict(_read_raw_sqlite_conv_row(cid)) == row_before
            assert _get_redis_meta(backing, user_id, cid) == redis_before

            # 3. Soft folder delete fails closed — does NOT overwrite meta_json and keeps folder intact
            r_soft = client.delete(f"/api/flowtask/folders/{f1}", headers=auth)
            assert r_soft.status_code == 500, (corrupt_raw, r_soft.status_code, r_soft.text)
            assert r_soft.json()["detail"] == expected_detail
            assert dict(_read_raw_sqlite_conv_row(cid)) == row_before
            assert _get_redis_meta(backing, user_id, cid) == redis_before
            assert load_flowtask_folder(backing, user_id, f1) is not None

            # 4. Hard folder delete fails closed — NEVER blindly deletes conversation, keeps folder intact
            r_hard = client.delete(f"/api/flowtask/folders/{f1}?hard=true", headers=auth)
            assert r_hard.status_code == 500, (corrupt_raw, r_hard.status_code, r_hard.text)
            assert r_hard.json()["detail"] == expected_detail
            assert dict(_read_raw_sqlite_conv_row(cid)) == row_before
            assert _get_redis_meta(backing, user_id, cid) == redis_before
            assert load_flowtask_folder(backing, user_id, f1) is not None

            # Clean up reverse index for next case
            from agent.conversation_system.store import remove_conversation_from_flowtask_folder

            remove_conversation_from_flowtask_folder(backing, user_id, f1, cid)

        # 5. Legitimate SQL NULL meta_json (brand-new/empty-meta conversation) STILL succeeds cleanly
        c_null = str(uuid4())
        _seed_conversation(server, backing, user_id, c_null)
        _set_raw_sqlite_meta_json(c_null, None)
        assert _read_raw_sqlite_conv_row(c_null)["meta_json"] is None
        r_null = client.post(
            f"/api/conversations/{c_null}/placement",
            headers=auth,
            json={"flowtask_project_id": p1},
        )
        assert r_null.status_code == 200, r_null.text
        assert r_null.json() == {"flowtask_project_id": p1, "flowtask_folder_id": None}
        assert _get_conv_from_list(client, auth, c_null)["flowtask_project_id"] == p1
    finally:
        client.close()


def test_folder_hard_delete_controlled_interleaving_atomic_safety(placement_api, monkeypatch):
    """Deterministic barrier-controlled interleaving tests proving DELETE /folders/{fid}?hard=true
    cannot mistakenly delete a conversation concurrently moved out of the folder (neither in SQLite
    nor in legacy Redis-only mode), nor allow a false-200 placement during post-SQLite Redis cleanup."""
    import threading
    from agent.conversation_system.data import conversation as conv_dao
    from agent.conversation_system.data import hybrid_store
    from agent.conversation_system import store as conv_store
    from agent.tools.flowtask import api as flowtask_api

    server, backing = placement_api
    user_id, auth = _login(backing)
    p1 = f"proj-{uuid4().hex[:8]}"

    client = TestClient(server.app)
    try:
        # ---- Interleaving 1: Move commits between member scan and conditional hard delete ----
        f1 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Race F1"}).json()["folder"]["id"]
        f2 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Safe F2"}).json()["folder"]["id"]
        cid1 = str(uuid4())
        _seed_conversation(server, backing, user_id, cid1, project_id=p1, folder_id=f1)
        conv_store.add_conversation_to_flowtask_folder(backing, user_id, f1, cid1)

        delete_entered = threading.Event()
        move_done = threading.Event()
        orig_del_in_folder = flowtask_api.delete_conversation_in_folder

        def paused_del_in_folder(r, uid, cid, expected_fid, **kwargs):
            if cid == cid1 and expected_fid == f1:
                delete_entered.set()
                assert move_done.wait(timeout=5.0), "move thread timed out"
            return orig_del_in_folder(r, uid, cid, expected_fid, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(flowtask_api, "delete_conversation_in_folder", paused_del_in_folder)
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut_del = pool.submit(client.delete, f"/api/flowtask/folders/{f1}?hard=true", headers=auth)
                assert delete_entered.wait(timeout=5.0), "hard delete did not reach hook"
                # While hard delete is paused right before deleting cid1, move cid1 to f2!
                r_move = client.post(
                    f"/api/conversations/{cid1}/placement",
                    headers=auth,
                    json={"flowtask_project_id": p1, "flowtask_folder_id": f2},
                )
                assert r_move.status_code == 200, r_move.text
                assert r_move.json() == {"flowtask_project_id": p1, "flowtask_folder_id": f2}
                move_done.set()
                r_del = fut_del.result(timeout=5.0)

        assert r_del.status_code == 200, r_del.text
        assert r_del.json()["conversations_deleted"] == 0
        # cid1 MUST survive 100% intact in both SQLite (GET /api/conversations) and Redis!
        surv1 = _get_conv_from_list(client, auth, cid1)
        assert surv1 is not None and surv1["flowtask_folder_id"] == f2 and surv1["flowtask_project_id"] == p1
        assert _get_redis_meta(backing, user_id, cid1)["flowtask_folder_id"] == f2

        # ---- Interleaving 2: Reverse order — hard delete commits SQLite DELETE first, paused
        #      BEFORE Redis cleanup; concurrent POST /placement during [T1, T2] MUST return 404 (not false 200)! ----
        f3 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Race F3"}).json()["folder"]["id"]
        cid2 = str(uuid4())
        _seed_conversation(server, backing, user_id, cid2, project_id=p1, folder_id=f3)
        conv_store.add_conversation_to_flowtask_folder(backing, user_id, f3, cid2)

        after_sql_del = threading.Event()
        placement_checked = threading.Event()
        orig_cleanup_caches = hybrid_store.cleanup_deleted_conversation_caches

        def paused_cleanup_caches(conv_id, uid, **kwargs):
            if conv_id == cid2:
                # SQLite DELETE has committed; Redis root key conversation:{uid}:{cid2} still exists right now!
                assert _get_redis_meta(backing, user_id, cid2) is not None
                after_sql_del.set()
                assert placement_checked.wait(timeout=5.0), "placement thread timed out"
            return orig_cleanup_caches(conv_id, uid, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(hybrid_store, "cleanup_deleted_conversation_caches", paused_cleanup_caches)
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut_del2 = pool.submit(client.delete, f"/api/flowtask/folders/{f3}?hard=true", headers=auth)
                assert after_sql_del.wait(timeout=5.0), "hard delete did not reach post-SQLite hook"
                # Concurrent move arrives right between SQLite COMMIT and Redis DEL -> MUST get 404!
                r_late_move = client.post(
                    f"/api/conversations/{cid2}/placement",
                    headers=auth,
                    json={"flowtask_project_id": p1, "flowtask_folder_id": f2},
                )
                assert r_late_move.status_code == 404, r_late_move.text
                placement_checked.set()
                r_del2 = fut_del2.result(timeout=5.0)

        assert r_del2.status_code == 200, r_del2.text
        assert r_del2.json()["conversations_deleted"] == 1
        assert _get_conv_from_list(client, auth, cid2) is None
        assert _get_redis_meta(backing, user_id, cid2) is None

        # ---- Interleaving 3: Legacy Redis-only conversation — concurrent move trips WATCH in hard delete ----
        f4 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Legacy Race F4"}).json()["folder"]["id"]
        cid_legacy = str(uuid4())
        _seed_conversation(
            server, backing, user_id, cid_legacy, project_id=p1, folder_id=f4, seed_sqlite=False, seed_redis=True
        )
        conv_store.add_conversation_to_flowtask_folder(backing, user_id, f4, cid_legacy)

        legacy_watched = threading.Event()
        legacy_moved = threading.Event()
        orig_pipeline = backing.pipeline
        injected_once = {"done": False}

        class _WatchBarrierPipeline:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def multi(self):
                if not injected_once["done"]:
                    injected_once["done"] = True
                    legacy_watched.set()
                    assert legacy_moved.wait(timeout=5.0), "legacy move timed out"
                return self._inner.multi()

        def wrapped_pipeline(*args, **kwargs):
            pipe = orig_pipeline(*args, **kwargs)
            return _WatchBarrierPipeline(pipe) if not injected_once["done"] else pipe

        with monkeypatch.context() as mp:
            mp.setattr(backing, "pipeline", wrapped_pipeline)
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut_del_leg = pool.submit(client.delete, f"/api/flowtask/folders/{f4}?hard=true", headers=auth)
                assert legacy_watched.wait(timeout=5.0), "legacy WATCH did not reach barrier"
                # Move cid_legacy out of f4 -> f2 in Redis while hard delete holds WATCH!
                r_leg_move = client.post(
                    f"/api/conversations/{cid_legacy}/placement",
                    headers=auth,
                    json={"flowtask_project_id": p1, "flowtask_folder_id": f2},
                )
                assert r_leg_move.status_code == 200, r_leg_move.text
                legacy_moved.set()
                r_del_leg = fut_del_leg.result(timeout=5.0)

        assert r_del_leg.status_code == 200, r_del_leg.text
        assert r_del_leg.json()["conversations_deleted"] == 0
        # Legacy conversation MUST survive in Redis under f2!
        assert _get_redis_meta(backing, user_id, cid_legacy)["flowtask_folder_id"] == f2
        assert conv_dao.get_conversation(cid_legacy) is None

        # ---- Fault boundary: SQLite error during hard delete aborts BEFORE deleting Redis or folder ----
        f5 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "SQL Fault F5"}).json()["folder"]["id"]
        cid_fault = str(uuid4())
        _seed_conversation(server, backing, user_id, cid_fault, project_id=p1, folder_id=f5)
        conv_store.add_conversation_to_flowtask_folder(backing, user_id, f5, cid_fault)

        def sql_del_boom(*args, **kwargs):
            raise OperationalError("synthetic sqlite hard-delete failure")

        with monkeypatch.context() as mp:
            mp.setattr(conv_dao, "delete_conversation_if_in_folder", sql_del_boom)
            with pytest.raises(OperationalError, match="synthetic sqlite hard-delete failure"):
                client.delete(f"/api/flowtask/folders/{f5}?hard=true", headers=auth)

        # Both SQLite conversation, Redis root key, and folder f5 stay intact!
        assert _get_conv_from_list(client, auth, cid_fault)["flowtask_folder_id"] == f5
        assert _get_redis_meta(backing, user_id, cid_fault)["flowtask_folder_id"] == f5
        assert conv_store.load_flowtask_folder(backing, user_id, f5) is not None

        # ---- Interleaving 4: Live SQLite BEGIN IMMEDIATE write-lock contention ----
        # Thread B holds the SQLite write lock inside update_conversation_placement (not yet committed)
        # while Thread A enters DELETE /folders/f6?hard=true and blocks on BEGIN IMMEDIATE.
        # Once Thread B commits moving cid_lock from f6 -> f2, Thread A acquires the lock, observes f2 != f6,
        # and refuses to delete cid_lock!
        f6 = client.post(f"/api/flowtask/projects/{p1}/folders", headers=auth, json={"name": "Lock Race F6"}).json()["folder"]["id"]
        cid_lock = str(uuid4())
        _seed_conversation(server, backing, user_id, cid_lock, project_id=p1, folder_id=f6)
        conv_store.add_conversation_to_flowtask_folder(backing, user_id, f6, cid_lock)

        move_holding_lock = threading.Event()
        delete_about_to_lock = threading.Event()
        orig_parse_strict = conv_dao._parse_meta_json_strict
        orig_del_api = flowtask_api.delete_conversation_in_folder
        held_once = {"done": False}

        def holding_parse_strict(raw_val):
            parsed = orig_parse_strict(raw_val)
            # Only pause inside Thread B's BEGIN IMMEDIATE transaction when updating cid_lock
            if (
                not held_once["done"]
                and isinstance(parsed, dict)
                and parsed.get("flowtask_folder_id") == f6
                and threading.current_thread().name != "MainThread"
            ):
                from infra.sqlite import get_conn

                if get_conn().in_transaction:
                    held_once["done"] = True
                    move_holding_lock.set()
                    assert delete_about_to_lock.wait(timeout=5.0), "delete thread did not reach lock"
                    # Give Thread A a moment to enter BEGIN IMMEDIATE and contend on the real SQLite write lock
                    threading.Event().wait(0.05)
            return parsed

        def signal_before_del(r, uid, conv_id, expected_fid, **kwargs):
            if conv_id == cid_lock and expected_fid == f6:
                delete_about_to_lock.set()
            return orig_del_api(r, uid, conv_id, expected_fid, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(conv_dao, "_parse_meta_json_strict", holding_parse_strict)
            mp.setattr(flowtask_api, "delete_conversation_in_folder", signal_before_del)
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_move_lock = pool.submit(
                    client.post,
                    f"/api/conversations/{cid_lock}/placement",
                    headers=auth,
                    json={"flowtask_project_id": p1, "flowtask_folder_id": f2},
                )
                assert move_holding_lock.wait(timeout=5.0), "move thread did not acquire SQLite write lock"
                fut_del_lock = pool.submit(
                    client.delete,
                    f"/api/flowtask/folders/{f6}?hard=true",
                    headers=auth,
                )
                r_move_lock = fut_move_lock.result(timeout=5.0)
                r_del_lock = fut_del_lock.result(timeout=5.0)

        assert r_move_lock.status_code == 200, r_move_lock.text
        assert r_del_lock.status_code == 200, r_del_lock.text
        assert r_del_lock.json()["conversations_deleted"] == 0
        surv_lock = _get_conv_from_list(client, auth, cid_lock)
        assert surv_lock is not None and surv_lock["flowtask_folder_id"] == f2
        assert _get_redis_meta(backing, user_id, cid_lock)["flowtask_folder_id"] == f2
    finally:
        client.close()
