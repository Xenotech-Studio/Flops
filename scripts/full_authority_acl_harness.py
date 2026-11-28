"""Full Flops lifespan with disposable storage, scoped ACL, and TCP disabled."""
import asyncio
import json
import os
from pathlib import Path
import socket
import sys
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]

from scripts.test_sandbox import TestSandbox


def run():
    with TestSandbox() as sandbox:
        import httpx
        from redis import Redis
        from redis.exceptions import NoPermissionError

        admin = Redis(unix_socket_path=sandbox.socket, db=7)
        principal = "synthetic-runtime"
        password = os.urandom(24).hex()
        peer_secret = os.urandom(24).hex()
        live = "access_token:synthetic-runtime-user:active"
        lookup = "access_token_lookup:active"
        admin.set(live, "synthetic-device", ex=60)
        admin.set(lookup, "synthetic-runtime-user", ex=60)
        admin.acl_setuser(
            principal, enabled=True, passwords=["+" + password], keys=["*"],
            commands=["+@read", "+@write", "+@connection", "+@transaction", "+@pubsub", "+info", "+select",
                      "-flushall", "-flushdb", "-migrate", "-move", "-swapdb", "-restore", "-config", "-acl"],
        )
        path = sandbox.root / "runtime-authority.uri"
        path.write_text("unix://" + sandbox.socket + "?" + urlencode({
            "db": 7, "username": principal, "password": password,
        }))
        path.chmod(0o600)
        os.environ.pop("FLOPS_USER_REDIS_URL", None)
        os.environ["FLOPS_USER_REDIS_URL_FILE"] = str(path)
        os.environ["FLOPS_SQLITE_ACCOUNTS"] = "1"
        os.environ["FLOPS_ACCOUNT_PEERS"] = json.dumps({"flowdoc": {"secret": peer_secret}})
        original_connect = socket.socket.connect
        original_connect_ex = socket.socket.connect_ex

        def local_only(original):
            def checked(sock, address):
                if sock.family != socket.AF_UNIX or address != sandbox.socket:
                    raise OSError("Network egress disabled for the isolated lifespan")
                return original(sock, address)
            return checked

        # Keep an observer for ACL diagnostics, then close the synthetic default
        # role to writes. ACL LOG entries are never printed with key names.
        observer_password = os.urandom(24).hex()
        admin.acl_setuser("synthetic-observer", enabled=True, passwords=["+" + observer_password], keys=["*"],
                          commands=["+select", "+get", "+exists", "+ttl", "+acl|log"])
        observer = Redis(unix_socket_path=sandbox.socket, db=7,
                         username="synthetic-observer", password=observer_password)
        admin.execute_command("ACL", "SETUSER", "default", "on", "nopass", "-@all",
                              "+select", "+get", "+exists", "+ttl")
        try:
            admin.set("user:synthetic-runtime-user", "must be denied")
        except NoPermissionError:
            pass
        else:
            raise AssertionError("Default role retained writes")

        async def exercise(server):
            app = server.app
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
                async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                    target = "/internal/account-writes/flowdoc/upsert"
                    response = await client.post(target, headers={"Authorization": "Bearer " + peer_secret},
                                                 json={"user_id":"synthetic-runtime-user",
                                                       "fields":{"id":"synthetic-runtime-user","nickname":"Synthetic"}})
                    assert response.status_code == 200, response.status_code
                    assert (await client.get("/api/user/synthetic-runtime-user")).status_code == 200
                    run = "synthetic-runtime-run"
                    server._chatv2_store.create_run(run, "synthetic-runtime-user", "synthetic-conversation")
                    assert run in server._chatv2_store.list_active_run_ids()
                    server._chatv2_store.mark_finished(run, status="done")
                    assert run not in server._chatv2_store.list_active_run_ids()
                    auth = {"Authorization": "Bearer active"}
                    result = await client.get("/api/conversations", headers=auth)
                    assert result.status_code == 200, result.status_code
                    assert await asyncio.to_thread(observer.exists, live)
                    assert 0 < observer.ttl(live) <= 60
                # Let startup recovery and the first worker turn run under the ACL.
                await asyncio.sleep(35)

        with patch.object(socket.socket, "connect", local_only(original_connect)), patch.object(
            socket.socket, "connect_ex", local_only(original_connect_ex)
        ):
            import server
            asyncio.run(exercise(server))

        denied = [row for row in observer.acl_log(128) if row.get("username") == principal]
        if denied:
            reasons = sorted({row.get("reason", "unknown") for row in denied})
            commands = sorted({row.get("object", "unknown") for row in denied if row.get("reason") == "command"})
            raise AssertionError(f"Runtime ACL denials: {reasons}; commands: {commands}")


if __name__ == "__main__":
    run()
    print("PASS: real Flops lifespan, named Redis account ingress, existing session, conversation route and startup workers")
