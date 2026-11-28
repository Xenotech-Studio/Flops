from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient

from subsystems.auth_system import code_store
from subsystems.auth_system.api import register_auth_verify_routes
from subsystems.auth_system.data import user_mutation as accounts
from subsystems.auth_system.user_mirror import publish_pending_contacts


def test_verified_routes_use_sql_ownership_when_redis_mirror_is_stale(pytestconfig):
    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=12)
    suffix = uuid4().hex
    uid = "sqlite-auth-" + suffix
    original = suffix + "@example.invalid"
    replacement = "new-" + original
    accounts.init_schema()
    app = FastAPI()
    app.state.redis_user = r
    register_auth_verify_routes(
        app, notifier=object(), get_current_user_id=lambda: uid,
        sms_notifier=object(), sqlite_accounts=True,
    )

    with TestClient(app) as client:
        token = code_store.store_token(r, original)
        response = client.post("/api/auth/register", json={
            "id": uid, "email": original, "password": "synthetic-password", "verify_token": token,
        })
        assert response.status_code == 200, response.json()
        assert "password" not in response.json()["user"]
        r.delete(code_store.EMAIL_INDEX_PREFIX + original)
        token = code_store.store_token(r, original)
        duplicate = client.post("/api/auth/register", json={
            "id": uid + "-duplicate", "email": original,
            "password": "synthetic-password", "verify_token": token,
        })
        assert duplicate.status_code == 400
        token = code_store.store_token(r, replacement)
        bound = client.post("/api/auth/bind_email", json={"email": replacement, "verify_token": token})
        assert bound.status_code == 200, bound.json()
        phone = "+8619900000000"
        token = code_store.store_token(r, phone, ch=code_store.CHANNEL_PHONE)
        phone_response = client.post("/api/auth/bind_phone", json={
            "phone": "199 0000 0000", "verify_token": token,
        })
        assert phone_response.status_code == 200, phone_response.json()
        assert accounts.contact_owner("phone", phone) == uid
        assert code_store.get_phone_owner(r, phone) == uid

    assert accounts.read_user_revision(uid).profile["email"] == replacement
    assert accounts.contact_owner("email", original) is None
    assert accounts.contact_owner("email", replacement) == uid
    assert code_store.get_owner(r, replacement) == uid


def test_contact_race_and_durable_publication(pytestconfig):
    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=12)
    accounts.init_schema()
    suffix = uuid4().hex
    email = suffix + "@example.invalid"
    barrier = Barrier(2, timeout=5)

    def claim(uid):
        barrier.wait()
        try:
            accounts.mutate_user(uid, "create", lambda _: {"id": uid, "email": email},
                                 verified_contact=("email", email, None))
        except accounts.ContactConflict:
            return None
        return uid

    with ThreadPoolExecutor(max_workers=2) as executor:
        winners = [uid for uid in executor.map(claim, (suffix + "-a", suffix + "-b")) if uid]
    assert len(winners) == 1
    assert not r.exists(code_store.EMAIL_INDEX_PREFIX + email)
    with pytest.raises(redis.ConnectionError):
        class UnavailableRedis:
            def pipeline(self):
                raise redis.ConnectionError("synthetic unavailable Redis")

        publish_pending_contacts(UnavailableRedis())
    assert accounts.contact_owner("email", email) == winners[0]
    assert publish_pending_contacts(r) >= 1
    assert code_store.get_owner(r, email) == winners[0]

    accounts.mutate_user(winners[0], "delete", lambda _: None)
    assert accounts.contact_owner("email", email) == winners[0]


def test_srp_login_uses_sql_and_old_challenge_cannot_issue_token(pytestconfig):
    from srptools import SRPClientSession
    from subsystems.auth_system.session_store import SQLiteSessionStore
    from subsystems.user_system import srp_helper
    from subsystems.user_system.srp_apis import register_srp_apis

    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=12)
    uid = "srp-" + uuid4().hex
    salt = srp_helper.generate_salt_hex()
    password = srp_helper.derive_srp_password("synthetic-password", salt)
    verifier = srp_helper.compute_verifier(uid, password, salt)
    accounts.init_schema()
    accounts.mutate_user(uid, "create", lambda _: {"id": uid, "srp_salt": salt, "srp_verifier": verifier})

    def issue(client, user_id, device):
        client.set(f"access_token:{user_id}:synthetic", device)
        return "synthetic"

    store = SQLiteSessionStore(redis_provider=lambda: r, issue_token=issue, resolve_token=lambda *_: None)
    app = FastAPI()
    register_srp_apis(app, store=store)

    def prepare_proof(client):
        challenge = client.post("/api/srp/login/challenge", json={"id": uid}).json()
        srp = SRPClientSession(srp_helper._make_context(uid, password))
        srp.process(challenge["B"], challenge["salt"])
        proof = srp.key_proof.decode() if isinstance(srp.key_proof, bytes) else srp.key_proof
        return {"session_id": challenge["session_id"], "A": srp.public, "M1": proof}

    with TestClient(app) as client:
        proof = prepare_proof(client)
        assert client.post("/api/srp/login/proof", json=proof).status_code == 200
        r.delete(f"access_token:{uid}:synthetic")
        expired = prepare_proof(client)
        accounts.mutate_user(uid, "update", lambda profile: {**profile, "srp_verifier": "unused"})
        assert client.post("/api/srp/login/proof", json=expired).status_code == 403
        assert not r.exists(f"access_token:{uid}:synthetic")


def test_admin_create_and_list_with_sqlite_authority(pytestconfig, monkeypatch):
    from types import SimpleNamespace

    from subsystems.admin_system import api as admin
    from subsystems.user_system import srp_helper

    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=12)
    prefix = "admin-sql-" + uuid4().hex
    operator = prefix + "-operator"
    uid = prefix + "-target"
    accounts.init_schema()
    accounts.mutate_user(operator, "create", lambda _: {"id": operator})
    monkeypatch.setattr(admin, "redis_client_user", r)
    monkeypatch.setattr(admin, "ADMIN_USER_IDS", (operator,), raising=False)
    monkeypatch.setattr(admin, "_current_user_id_impl", lambda **_: operator)
    monkeypatch.setattr(admin, "srp_helper", srp_helper, raising=False)
    monkeypatch.setattr(admin, "envelope", SimpleNamespace(encrypt_envelope=lambda _: "synthetic-envelope"),
                        raising=False)
    app = FastAPI()
    app.state.sqlite_accounts = True
    app.include_router(admin.router)
    with TestClient(app) as client:
        payload = {"id": uid, "password": "synthetic-password"}
        created = client.post("/api/admin/users", json=payload)
        assert created.status_code == 200, created.json()
        assert "srp_verifier" not in created.json()["user"]
        assert client.post("/api/admin/users", json=payload).status_code == 409
        r.delete(f"user:{uid}")
        listed = client.get("/api/admin/users", params={"filter_column": "id", "filter_value": uid})
        assert listed.status_code == 200, listed.json()
        assert uid in str(listed.json())
    assert accounts.read_user_revision(uid).profile["password_envelope"] == "synthetic-envelope"


def test_recovery_keeps_existing_envelopes_and_revokes_live_redis_session(pytestconfig):
    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=12)
    suffix = uuid4().hex
    uid = "recovery-sql-" + suffix
    email = suffix + "@example.invalid"
    accounts.init_schema()
    accounts.mutate_user(uid, "create", lambda _: {
        "id": uid, "email": email, "srp_salt": "old", "k_user_envelope": "keep",
        "k_user_recovery_blob": "keep-recovery",
    }, verified_contact=("email", email, None))
    session = f"access_token:{uid}:{suffix}"
    lookup = f"access_token_lookup:{suffix}"
    r.set(session, "test device", ex=60)
    r.set(lookup, uid, ex=60)
    app = FastAPI()
    app.state.redis_user = r
    register_auth_verify_routes(app, notifier=object(), get_current_user_id=lambda: uid, sqlite_accounts=True)
    with TestClient(app) as client:
        response = client.post("/api/auth/recovery/complete", json={
            "email": email, "recovery_token": code_store.store_token(r, email),
            "srp_salt": "new", "srp_verifier": "new", "password_envelope": "new",
            "k_user_blob": "new-wrapped-key",
        })
        assert response.status_code == 200, response.json()
    profile = accounts.read_user_revision(uid).profile
    assert profile["srp_salt"] == "new"
    assert profile["k_user_envelope"] == "keep"
    assert profile["k_user_recovery_blob"] == "keep-recovery"
    assert not r.exists(session, lookup)


def test_reconciled_import_can_rollback_and_replay_without_copying_sessions(pytestconfig):
    from infra.sqlite import transaction
    from subsystems.auth_system.data.user_import import (
        ApprovedArchive, ApprovedContact, ApprovedProfile, import_approved_accounts,
    )
    from subsystems.auth_system.user_mirror import publish_user_revision

    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=12)
    uid = "account-import-" + uuid4().hex
    email = uid + "@example.invalid"
    profile = ApprovedProfile(uid, None, {"id": uid, "email": email, "k_user_envelope": "approved"})
    reservation = ApprovedContact("email", email, None, uid)
    session = f"access_token:{uid}:live"
    r.set(session, "existing device", ex=60)
    accounts.init_schema()

    with pytest.raises(accounts.ContactConflict):
        import_approved_accounts([profile], [ApprovedContact("email", email, "unexpected", uid)])
    assert accounts.read_user_revision(uid).profile is None
    with pytest.raises(RuntimeError, match="rehearsal rollback"):
        with transaction(immediate=True):
            import_approved_accounts([profile], [reservation])
            raise RuntimeError("rehearsal rollback")
    assert accounts.read_user_revision(uid).profile is None
    assert accounts.contact_owner("email", email) is None
    assert not r.exists(f"user:{uid}")

    archived_uid = uid + "-deleted"
    archive = ApprovedArchive(archived_uid, None, {"id": archived_uid, "nickname": "historical"})
    import_approved_accounts([profile], [reservation], [archive])
    assert accounts.read_user_revision(archived_uid).profile is None
    assert publish_user_revision(r, accounts.read_user_revision(archived_uid))
    assert r.exists(f"user_deleted:{archived_uid}")
    assert not r.exists(f"user:{archived_uid}")
    assert publish_user_revision(r, accounts.read_user_revision(uid))
    assert publish_pending_contacts(r) >= 1
    assert code_store.get_owner(r, email) == uid
    assert r.get(session) == b"existing device"
    assert 0 < r.ttl(session) <= 60


def test_legacy_profile_login_and_delete_use_sqlite(pytestconfig):
    from subsystems.auth_system.session_store import SQLiteSessionStore
    from subsystems.user_system.user_apis import (
        get_user_id_from_token, issue_or_reuse_access_token, register_user_apis,
    )

    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=12)
    uid = "legacy-profile-" + uuid4().hex
    accounts.init_schema()
    accounts.mutate_user(uid, "create", lambda _: {"id": uid, "password": "old-test-password"})
    store = SQLiteSessionStore(
        redis_provider=lambda: r,
        issue_token=issue_or_reuse_access_token,
        resolve_token=get_user_id_from_token,
    )
    app = FastAPI()
    app.state.redis_user = r
    register_user_apis(
        app, register_redis_init=False, profile_store=store, session_store_cls=SQLiteSessionStore,
        file_to_url=lambda *args, **kwargs: "",
    )
    with TestClient(app) as client:
        assert client.get(f"/api/user/{uid}").status_code == 200
        assert client.post("/api/user", json={"id": uid, "nickname": "Synthetic"}).status_code == 200
        assert client.post("/api/change_user_password", json={
            "id": uid, "old_password": "old-test-password", "password": "new-test-password",
        }).status_code == 200
        previous = client.post("/api/login", json={"id": uid, "password": "old-test-password"})
        assert previous.status_code == 400
        current = client.post("/api/login", json={"id": uid, "password": "new-test-password"})
        assert current.status_code == 200
        token = current.json()["access_token"]
        assert r.exists(f"access_token:{uid}:{token}")
        assert client.post("/api/delete_user", json={"id": uid}).status_code == 200
        assert client.get(f"/api/user/{uid}").status_code == 404
        assert r.exists(f"user_deleted:{uid}")
        assert r.exists(f"access_token:{uid}:{token}")
        assert client.post("/api/user", json={"id": uid, "nickname": "Recreated"}).status_code == 200
        assert r.exists(f"user_deleted:{uid}")


def test_redis6_split_identities_keep_legacy_reads_and_block_writes(pytestconfig):
    socket = pytestconfig._flops_test_redis_socket
    r = redis.Redis(unix_socket_path=socket, db=12)
    suffix = uuid4().hex
    password = "synthetic-" + suffix
    reader_name = "profile-reader-" + suffix
    business_name = "business-writer-" + suffix
    profile_key = "user:acl-" + suffix
    business_key = "business:acl-" + suffix
    r.set(profile_key, "synthetic profile")
    r.acl_setuser(reader_name, enabled=True, passwords=["+" + password],
                  commands=["+select", "+get"], keys=["user:*"])
    r.acl_setuser(business_name, enabled=True, passwords=["+" + password],
                  commands=["+select", "+get", "+set", "+del", "+multi", "+exec"], keys=["business:*"])
    with redis.Redis(unix_socket_path=socket, db=12, username=reader_name, password=password) as reader:
        assert reader.get(profile_key) == b"synthetic profile"
        with pytest.raises(redis.exceptions.NoPermissionError):
            reader.set(profile_key, "drift")
    with redis.Redis(unix_socket_path=socket, db=12, username=business_name, password=password) as business:
        assert business.set(business_key, "business update")
        with pytest.raises(redis.exceptions.NoPermissionError):
            business.set(profile_key, "drift")
        with pytest.raises(redis.exceptions.NoPermissionError):
            with business.pipeline() as pipe:
                pipe.delete(profile_key)
                pipe.execute()
    assert r.get(profile_key) == b"synthetic profile"
