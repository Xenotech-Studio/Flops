import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import socket
import threading
import time
from contextlib import contextmanager
from uuid import uuid4

FLOPS = Path(__file__).resolve().parents[1]
if (FLOPS / "backend").is_dir():
    sys.path[:0] = [str(FLOPS), str(FLOPS / "backend")]

from scripts.test_sandbox import TestSandbox


@contextmanager
def isolated_http(app, *, lifespan="off"):
    import uvicorn

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, lifespan=lifespan, access_log=False, log_level="critical"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        try:
            while not server.started and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


def run(svc, root, sandbox):
    import httpx
    from redis import Redis
    from redis.exceptions import NoPermissionError
    from fastapi import FastAPI, HTTPException
    from srptools import SRPClientSession
    from urllib.parse import urlencode

    from subsystems.auth_system.data import user_mutation as accounts
    from subsystems.auth_system.peer_accounts import AccountPeer, account_peer_router
    from subsystems.auth_system.peer_config import _cleanup_callback
    from subsystems.auth_system.session_store import SQLiteSessionStore
    from subsystems.auth_system.user_rollback import verify_rollback_image
    from subsystems.user_system import srp_helper
    from subsystems.user_system.user_apis import get_user_id_from_token

    service = {"flowdoc-server":"flowdoc", "flowdriveserver":"flowdrive",
               "flowtaskserver":"flowtask", "gitdoc-server":"gitdoc"}[svc]
    share = Redis(unix_socket_path=sandbox.socket, db=7)
    accounts.init_schema()
    secret = uuid4().hex
    cleanup_secret = uuid4().hex
    cleanup_endpoint = []
    inject_cleanup_failure = service == "gitdoc"

    def cleanup(uid, revision):
        nonlocal inject_cleanup_failure
        if inject_cleanup_failure:
            inject_cleanup_failure = False
            raise RuntimeError("synthetic unavailable GitDoc cleanup")
        _cleanup_callback(cleanup_endpoint[0], cleanup_secret)(uid, revision)

    def url(path, db, principal=None, password=None):
        params = {"db": db}
        if principal:
            params.update(username=principal, password=password)
        return "unix://" + path + "?" + urlencode(params)

    def role(admin, name, keys, commands):
        password = uuid4().hex
        admin.acl_setuser(name, enabled=True, passwords=["+" + password],
                          commands=["+" + c for c in ["select", *commands]], keys=keys)
        return password

    authority_name = "account-authority"
    authority_password = role(
        share, authority_name,
        ["user:*", "users:index", "user_mirror_revision:*", "user_deleted:*",
         "access_token:*", "access_token_lookup:*"],
        ["get", "set", "exists", "keys", "ttl", "watch", "unwatch", "multi", "exec",
         "scard", "sadd", "srem", "del"],
    )
    authority = Redis.from_url(url(sandbox.socket, 7, authority_name, authority_password))
    store = SQLiteSessionStore(redis_provider=lambda: authority, issue_token=lambda *_: "",
                               resolve_token=get_user_id_from_token)
    reader_name = "profile-reader"
    reader_secret = role(share, reader_name, ["user:*"], ["get", "exists", "keys", "info"])
    sessions_name = "session-user"
    session_secret = role(share, sessions_name,
                          ["access_token:*", "access_token_lookup:*", "access_token_meta:*", "srp_challenge:*"],
                          ["get", "exists", "keys", "set", "del", "expire", "setex", "ttl",
                           "multi", "exec", "watch", "unwatch", "info"])
    biz_db = {"flowdoc":22, "flowdrive":19, "flowtask":7, "gitdoc":17}[service]
    biz_socket = sandbox.start_extra_redis(persistent=True) if service == "gitdoc" else sandbox.socket
    business = Redis(unix_socket_path=biz_socket, db=biz_db, decode_responses=service == "gitdoc")
    biz_name = 'business-writer'
    biz_secret = role(business, biz_name,
                      {"flowdoc":["doc:*"], "flowdrive":["file:*"], "flowtask":["project:*", "user_projects:*"],
                       "gitdoc":["user:*", "project:*", "user_projects:*", "account_cleanup_revision:*", "account_resource_activity:*"]}[service],
                      ["get", "exists", "set", "sadd", "sismember", "del", "scan", "keys", "info", "watch", "unwatch", "multi", "exec", "incrby"])

    if service == "gitdoc":
        business.acl_save()
    app = FastAPI()
    app.include_router(account_peer_router(store, {
        service: AccountPeer(secret, committed_cleanup=cleanup if service == "gitdoc" else None),
    }))
    with isolated_http(app) as ingress:
        os.environ.update(
            FLOPS_ACCOUNT_PEER_URL=ingress,
            FLOPS_ACCOUNT_PEER_SECRET=secret,
            GITDOC_ACCOUNT_CLEANUP_SECRET=cleanup_secret,
            FLOPS_ACCOUNT_READER_REDIS_URL=url(sandbox.socket, 7, reader_name, reader_secret),
            FLOPS_ACCOUNT_SESSION_REDIS_URL=url(sandbox.socket, 7, sessions_name, session_secret),
            FLOWBASE_DB_PATH=str(sandbox.root / "flowbase.sqlite"),
        )
        os.environ[service.upper() + "_BUSINESS_REDIS_URL"] = url(biz_socket, biz_db, biz_name, biz_secret)
        sys.path.insert(0, str(root))
        spec = importlib.util.spec_from_file_location("actual_peer_service", root / "server.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        if service == "flowdoc":
            asyncio.run(module._startup())
        if service == "gitdoc":
            module.validate_account_redis_separation()
            separate_business = module.redis_client
            try:
                module.redis_client = share
                try:
                    module.validate_account_redis_separation()
                except RuntimeError as exc:
                    assert "separate instance" in str(exc)
                else:
                    raise AssertionError("GitDoc accepted a shared Redis instance")
            finally:
                module.redis_client = separate_business

        uid = "synthetic-public-" + uuid4().hex
        salt = srp_helper.generate_salt_hex()
        derived = srp_helper.derive_srp_password("synthetic-only", salt)
        verifier = srp_helper.compute_verifier(uid, derived, salt)
        legacy = {"id":uid, "password":"synthetic-only", "srp_salt":salt,
                  "srp_verifier":verifier, "password_envelope":"isolated-envelope"}
        with isolated_http(module.app) as public:
            cleanup_endpoint.append(public + "/internal/account-resource-cleanup")
            with httpx.Client(base_url=public, trust_env=False) as client:
                response = client.post("/api/user", json=legacy)
                assert response.status_code == 200, response.status_code
                assert response.json()["user"]["password"] == legacy["password"]
                assert accounts.read_user_revision(uid).profile["password"] == legacy["password"]
                response = client.post("/api/user", json={"id":uid, "nickname":"Synthetic name"})
                assert response.status_code == 200, response.status_code
                assert accounts.read_user_revision(uid).profile["nickname"] == "Synthetic name"
                challenge = client.post("/api/srp/login/challenge", json={"id":uid})
                assert challenge.status_code == 200, challenge.status_code
                challenge = challenge.json()
                srp = SRPClientSession(srp_helper._make_context(uid, derived))
                srp.process(challenge["B"], challenge["salt"])
                proof = srp.key_proof.decode() if isinstance(srp.key_proof, bytes) else srp.key_proof
                authenticated = client.post("/api/srp/login/proof", json={
                    "session_id":challenge["session_id"], "A":srp.public, "M1":proof,
                })
                assert authenticated.status_code == 200, authenticated.status_code
                token = authenticated.json()["access_token"]
                token_key = f"access_token:{uid}:{token}"
                assert share.exists(token_key)
                old_challenge = client.post("/api/srp/login/challenge", json={"id":uid}).json()
                old_client = SRPClientSession(srp_helper._make_context(uid, derived))
                old_client.process(old_challenge["B"], old_challenge["salt"])
                old_proof = old_client.key_proof.decode() if isinstance(old_client.key_proof, bytes) else old_client.key_proof
                changed = client.post("/api/srp/change_password", headers={"Authorization":"Bearer " + token}, json={
                    "old_session_id":old_challenge["session_id"], "old_A":old_client.public, "old_M1":old_proof,
                    "salt":salt, "verifier":verifier, "envelope":"synthetic-new-envelope",
                })
                assert changed.status_code == 200, changed.status_code
                assert accounts.read_user_revision(uid).profile["password_envelope"] == "synthetic-new-envelope"
                assert "password" not in accounts.read_user_revision(uid).profile
                for connection in (module.app.state.redis_user.reader, module.app.state.redis_user.sessions):
                    try:
                        connection.set(f"user:{uid}", "must not write")
                    except Exception as exc:
                        assert type(exc).__name__ == "NoPermissionError"
                    else:
                        raise AssertionError("Account Redis role allowed a direct write")
                if service in {"flowtask", "gitdoc"}:
                    project_id = module.get_personal_project_id(uid)
                    assert business.sismember(f"user_projects:{uid}", project_id)
                if service == "gitdoc":
                    repo_id = uuid4().hex
                    repo_list = f"user:{uid}:repos"
                    repo_data = f"user:{uid}:repo:{repo_id}:meta"
                    business.set(repo_list, json.dumps([{"uuid":repo_id}]))
                    business.set(repo_data, "{}")
                    module.ensure_authed(uid, token)
                    admitted = module._repo_authority.get()
                    assert client.post("/api/delete_user", json={"id":uid}).status_code == 401
                    assert client.post("/api/delete_user", json={"id":uid}, headers={"Authorization":"Bearer invalid"}).status_code == 403
                    assert business.exists(repo_list, repo_data) == 2
                    assert accounts.read_user_revision(uid).profile is not None
                headers = {"Authorization":"Bearer " + token}
                if service == "gitdoc":
                    pending = client.post("/api/delete_user", json={"id":uid}, headers=headers)
                    assert pending.status_code == 503, pending.status_code
                    assert accounts.read_user_revision(uid).profile is None
                    assert business.exists(repo_list, repo_data) == 2
                    assert client.post("/api/user", json={"id":uid}).status_code == 409
                deleted = client.post("/api/delete_user", json={"id":uid}, headers=headers)
                assert deleted.status_code == 200, deleted.status_code
                assert accounts.read_user_revision(uid).profile is None
                assert share.exists(f"user_deleted:{uid}", token_key) == 2
                if service == "gitdoc":
                    assert not business.exists(repo_list, repo_data)
                    revision = accounts.read_user_revision(uid).revision
                    assert business.get(f"account_cleanup_revision:{uid}") == str(revision)
                    # The cleanup receipt fences a replay after the same ID is re-created.
                    assert client.post("/api/user", json={"id":uid, "nickname":"New incarnation"}).status_code == 200
                    business.set(repo_list, json.dumps([{"uuid":repo_id}]))
                    business.set(repo_data, "{}")
                    reply = client.post("/internal/account-resource-cleanup",
                                        json={"user_id":uid, "revision":revision},
                                        headers={"Authorization":"Bearer " + cleanup_secret})
                    assert reply.status_code == 200, reply.status_code
                    assert business.exists(repo_list, repo_data) == 2
                    module._repo_authority.set(admitted)
                    try:
                        module.store_repo_meta(uid, repo_id, {"should_not_write": True})
                    except HTTPException as exc:
                        assert exc.status_code == 409
                    else:
                        raise AssertionError("Previously admitted repository writer crossed the delete fence")
                    assert business.get(repo_data) == "{}"
                assert verify_rollback_image(share) == 1
                assert share.ttl(token_key) > 0
    # Reopen the original Redis-writing app only after central authority is stopped.
    os.environ.pop("FLOPS_ACCOUNT_PEER_URL")
    if service == "gitdoc":
        previous_instance = business.info("server")["run_id"]
        business.close()
        sandbox.crash_and_restart_extra_redis(biz_socket)
        business = Redis(unix_socket_path=biz_socket, db=biz_db, decode_responses=True)
        assert business.info("server")["run_id"] != previous_instance
        assert business.exists(repo_list, repo_data) == 2
        assert business.get(f"account_cleanup_revision:{uid}") == str(revision)
    legacy_keys = ["user:*", "user_deleted:*", "users:index", "access_token:*",
                   "access_token_lookup:*", "access_token_meta:*", "srp_challenge:*"]
    if service == "flowdrive":
        legacy_keys.append("user_root:*")
    legacy_secret = role(share, "legacy-account-writer", legacy_keys,
                         ["get", "exists", "set", "del", "keys", "ttl", "info", "sadd", "srem"])
    rollback_credential = sandbox.root / "legacy-account.uri"
    rollback_credential.write_text(url(sandbox.socket, 7, "legacy-account-writer", legacy_secret))
    rollback_credential.chmod(0o600)
    os.environ["FLOPS_LEGACY_ACCOUNT_REDIS_URL_FILE"] = str(rollback_credential)
    share.execute_command("ACL", "SETUSER", "default", "on", "nopass",
                          "-@all", "+select", "+get", "+exists", "+ttl", "+info")
    try:
        share.set(f"user:{uid}", "default must be denied")
    except NoPermissionError:
        pass
    else:
        raise AssertionError("Default retained account write privileges")
    rollback_spec = importlib.util.spec_from_file_location("rollback_peer_service", root / "server.py")
    legacy_app = importlib.util.module_from_spec(rollback_spec)
    sys.modules[rollback_spec.name] = legacy_app
    rollback_spec.loader.exec_module(legacy_app)
    with isolated_http(legacy_app.app, lifespan="on") as legacy_ingress:
        assert legacy_app.app.state.redis_user.connection_pool.connection_kwargs["username"] == "legacy-account-writer"
        if service == "gitdoc":
            assert legacy_app.redis_client.info("server")["run_id"] == business.info("server")["run_id"]
            actual_business = legacy_app.redis_client
            with Redis(unix_socket_path=sandbox.socket, db=17) as stale_business:
                legacy_app.redis_client = stale_business
                try:
                    legacy_app.validate_account_redis_separation()
                except RuntimeError as exc:
                    assert "separate instance" in str(exc)
                else:
                    raise AssertionError("GitDoc rollback accepted the old shared Redis")
                finally:
                    legacy_app.redis_client = actual_business
        if service == "flowdrive":
            assert legacy_app.redis_client_user is legacy_app.app.state.redis_user
            assert legacy_app.redis_client_user.set(f"user_root:{uid}", "synthetic-folder")
            assert legacy_app._get_user_root_folder_id(uid) == "synthetic-folder"
        sqlite_before = accounts.read_user_revision(uid)
        with httpx.Client(base_url=legacy_ingress, trust_env=False) as client:
            rolled_back = client.post("/api/user", json={"id":uid, "nickname":"Legacy authority"})
            assert rolled_back.status_code == 200, rolled_back.status_code
            assert json.loads(share.get(f"user:{uid}"))["nickname"] == "Legacy authority"
            assert accounts.read_user_revision(uid) == sqlite_before
            restored_session = client.get(f"/api/user/{uid}", params={"access_token": token})
            assert restored_session.status_code == 200, restored_session.status_code
            assert restored_session.json()["nickname"] == "Legacy authority"
            assert client.get(f"/api/user/{uid}", params={"access_token": "invalid-fixture"}).status_code == 403
            assert share.ttl(token_key) > 0
            if service == "gitdoc":
                assert business.exists(repo_list, repo_data) == 2
                with Redis(unix_socket_path=sandbox.socket, db=17) as stale_business:
                    assert not stale_business.exists(repo_list, repo_data)
    print(svc, "public HTTP account bridge and named live-write rollback passed")
    if service == "gitdoc":
        print("GitDoc business AOF crash recovery, ACL and cleanup receipt persisted")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=("flowdoc-server", "flowdriveserver", "flowtaskserver", "gitdoc-server"))
    parser.add_argument("--checkout-root", type=Path, required=True)
    args = parser.parse_args()
    with TestSandbox() as sandbox:
        run(args.service, args.checkout_root.resolve() / args.service, sandbox)
