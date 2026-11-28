"""Run the real Flops ingress with a scoped writer and the default ACL denied."""
import asyncio
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlencode
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]

from scripts.test_sandbox import TestSandbox


def run():
    with TestSandbox() as sandbox:
        import httpx
        from redis import Redis
        from redis.exceptions import NoPermissionError

        uid = "synthetic-named-authority"
        session = f"access_token:{uid}:existing"
        admin = Redis(unix_socket_path=sandbox.socket, db=7)
        admin.set(session, "test device", ex=60)
        password = uuid4().hex
        secret = uuid4().hex
        principal = "synthetic-authority-writer"
        admin.acl_setuser(
            principal, enabled=True, passwords=["+" + password],
            keys=["user:*", "users:index", "user_mirror_revision:*", "user_deleted:*"],
            commands=["+select", "+get", "+set", "+watch", "+unwatch", "+multi", "+exec",
                      "+scard", "+sadd", "+srem", "+del"],
        )
        credential = sandbox.root / "named-authority.uri"
        credential.write_text("unix://" + sandbox.socket + "?" + urlencode({
            "db": 7, "username": principal, "password": password,
        }))
        credential.chmod(0o600)
        os.environ.pop("FLOPS_USER_REDIS_URL", None)
        os.environ["FLOPS_USER_REDIS_URL_FILE"] = str(credential)
        os.environ["FLOPS_SQLITE_ACCOUNTS"] = "1"
        os.environ["FLOPS_ACCOUNT_PEERS"] = json.dumps({"flowdoc": {"secret": secret}})
        import server

        admin.execute_command("ACL", "SETUSER", "default", "on", "nopass", "-@all",
                              "+select", "+get", "+exists", "+ttl")
        try:
            admin.set(f"user:{uid}", "must not write")
        except NoPermissionError:
            pass
        else:
            raise AssertionError("Default principal retained account write permissions")

        # Select the actual Flops initialization handler. Other production
        # workers and third-party integrations are outside this probe.
        initializer = next(fn for fn in server.app.router.on_startup if fn.__name__ == "_startup_user_redis")
        initializer()
        assert server.app.state.redis_user.connection_pool.connection_kwargs["username"] == principal

        async def exercise():
            transport = httpx.ASGITransport(app=server.app, client=("127.0.0.1", 12345))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                endpoint = "/internal/account-writes/flowdoc/upsert"
                data = {"user_id": uid, "fields": {"id": uid, "nickname": "Synthetic"}}
                assert (await client.post(endpoint, json=data)).status_code == 403
                result = await client.post(endpoint, json=data, headers={"Authorization": "Bearer " + secret})
                assert result.status_code == 200, result.status_code

        try:
            asyncio.run(exercise())
            assert json.loads(admin.get(f"user:{uid}"))["nickname"] == "Synthetic"
            assert 0 < admin.ttl(session) <= 60
        finally:
            server.app.state.redis_user.close()


if __name__ == "__main__":
    run()
    print("Flops named authority ingress and shared session preservation passed")
