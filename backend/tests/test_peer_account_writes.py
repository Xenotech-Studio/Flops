import asyncio
import os
from pathlib import Path
import threading
from uuid import uuid4

import httpx
import pytest
import redis
from fastapi import FastAPI, HTTPException

from infra import sqlite
from subsystems.auth_system.data import user as projections, user_mutation as accounts
from subsystems.auth_system.peer_accounts import AccountPeer, account_peer_router
from subsystems.auth_system.session_store import SQLiteSessionStore
from subsystems.auth_system.user_mirror import replay_user_mirror
from subsystems.auth_system.user_rollback import RollbackImageMismatch, verify_rollback_image


def test_service_credentials_and_before_delete_order(pytestconfig):
    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=12)
    uid = "peer-" + uuid4().hex
    accounts.init_schema()
    store = SQLiteSessionStore(redis_provider=lambda: r, issue_token=lambda *_: "", resolve_token=lambda *_: None)
    calls = []
    permit_cleanup = False
    secret = uuid4().hex

    def before_delete(user_id):
        assert user_id == uid
        assert accounts.read_user_revision(uid).profile is not None
        assert r.exists(f"user:{uid}")
        if not permit_cleanup:
            raise HTTPException(status_code=503, detail="Synthetic cleanup failure")
        calls.append(user_id)

    app = FastAPI()
    app.include_router(account_peer_router(store, {"gitdoc": AccountPeer(secret, before_delete)}))

    async def exercise():
        nonlocal permit_cleanup
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            path = "/internal/account-writes/gitdoc"
            body = {"user_id": uid, "fields": {"id": uid, "nickname": "Peer user"}}
            assert (await c.post(path + "/upsert", json=body)).status_code == 403
            assert accounts.read_user_revision(uid).profile is None
            headers = {"Authorization": "Bearer " + secret}
            assert (await c.post(path + "/upsert", headers=headers, json=body)).status_code == 200
            stale = {"user_id": uid, "profile": {"id": uid, "nickname": "Stale"}, "expected_revision": 0}
            assert (await c.post(path + "/replace", headers=headers, json=stale)).status_code == 409
            denied = await c.post(path + "/delete", headers=headers, json={"user_id": uid})
            assert denied.status_code == 503
            assert accounts.read_user_revision(uid).profile is not None
            assert r.exists(f"user:{uid}")
            permit_cleanup = True
            assert (await c.post(path + "/delete", headers=headers, json={"user_id": uid})).status_code == 200
    asyncio.run(exercise())
    assert calls == [uid]
    assert not r.exists(f"user:{uid}")
    assert r.exists(f"user_deleted:{uid}")


def test_rollback_after_writes_uses_live_mirror_without_restoring_sessions(pytestconfig, monkeypatch):
    # The rollback gate checks the entire catalog, so give the rehearsal its own stores.
    path = Path(os.environ["FLOPS_TEST_ROOT"]) / (uuid4().hex + ".sqlite")
    monkeypatch.setattr(sqlite, "DB_PATH", path)
    monkeypatch.setattr(sqlite, "_local", threading.local())
    monkeypatch.setattr(projections, "_schema_ready", False)
    projections.init_schema()
    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=15)
    uid = "rollback-" + uuid4().hex
    accounts.init_schema()
    assert verify_rollback_image(r) == 0
    token = f"access_token:{uid}:still-live"
    revoked = f"access_token:{uid}:revoked"
    r.set(token, "current-device", ex=60)
    r.set(revoked, "previous-device", ex=60)
    r.delete(revoked)
    email = uid + "@example.invalid"
    accounts.mutate_user(uid, "create", lambda _: {"id": uid, "email": email},
                         verified_contact=("email", email, None))
    with pytest.raises(RollbackImageMismatch):
        verify_rollback_image(r)
    replay_user_mirror(r)
    assert verify_rollback_image(r) == 1
    accounts.mutate_user(uid, "delete", lambda _: None)
    replay_user_mirror(r)
    assert verify_rollback_image(r) == 1
    assert r.exists(token)
    assert 0 < r.ttl(token) <= 60
    assert not r.exists(revoked)
    assert r.exists(f"user_deleted:{uid}")

    r.set("user:unreconciled", "{}")
    with pytest.raises(RollbackImageMismatch):
        verify_rollback_image(r)
