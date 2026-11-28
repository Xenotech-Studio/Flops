"""Race two real sibling public APIs against one isolated SQLite authority."""
import argparse
import asyncio
import importlib.util
import os
from pathlib import Path
import sys
from threading import Barrier
from urllib.parse import urlencode
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]

from scripts.account_peer_harness import isolated_http
from scripts.test_sandbox import TestSandbox


def run(workspace):
    with TestSandbox() as sandbox:
        import httpx
        from fastapi import FastAPI
        from redis import Redis

        from subsystems.auth_system.data import user_mutation
        from subsystems.auth_system.peer_accounts import AccountPeer, account_peer_router
        from subsystems.auth_system.session_store import SQLiteSessionStore

        redis = Redis(unix_socket_path=sandbox.socket, db=7)
        user_mutation.init_schema()
        barrier = Barrier(2, timeout=5)

        class RacingStore(SQLiteSessionStore):
            def upsert_user(self, fields, **kwargs):
                barrier.wait()
                return super().upsert_user(fields, **kwargs)

        store = RacingStore(redis_provider=lambda: redis, issue_token=lambda *_: "",
                            resolve_token=lambda *_: None)
        secrets = {peer: uuid4().hex for peer in ("flowdrive", "flowtask")}
        authority = FastAPI()
        authority.include_router(account_peer_router(store, {
            peer: AccountPeer(secret) for peer, secret in secrets.items()
        }))

        def role(name, db, keys, commands):
            password = uuid4().hex
            redis.acl_setuser(name, enabled=True, passwords=["+" + password], keys=keys,
                              commands=["+" + command for command in ("select", *commands)])
            return "unix://" + sandbox.socket + "?" + urlencode({
                "db": db, "username": name, "password": password,
            })

        reader = role("race-reader", 7, ["user:*"], ["get", "exists"])
        sessions = role("race-sessions", 7, ["access_token:*"], ["get", "exists"])
        tasks = role("race-tasks", 7, ["project:*", "user_projects:*"], ["get", "exists", "set", "sadd"])
        drive = role("race-drive", 19, ["file:*"], ["get", "exists", "set"])
        with isolated_http(authority) as ingress:
            os.environ.update(FLOPS_ACCOUNT_PEER_URL=ingress,
                              FLOPS_ACCOUNT_READER_REDIS_URL=reader,
                              FLOPS_ACCOUNT_SESSION_REDIS_URL=sessions,
                              FLOWTASK_BUSINESS_REDIS_URL=tasks, FLOWDRIVE_BUSINESS_REDIS_URL=drive)

            def load(service, directory):
                os.environ["FLOPS_ACCOUNT_PEER_SECRET"] = secrets[service]
                for name in tuple(sys.modules):
                    if name.split(".", 1)[0] in {"user_system", "flow_upload"}:
                        del sys.modules[name]
                path = workspace / directory
                sys.path.insert(0, str(path))
                try:
                    spec = importlib.util.spec_from_file_location(service + "_race", path / "server.py")
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[spec.name] = module
                    spec.loader.exec_module(module)
                    return module.app
                finally:
                    sys.path.pop(0)

            drive_app = load("flowdrive", "flowdriveserver")
            task_app = load("flowtask", "flowtaskserver")
            uid = "synthetic-cross-service-race"

            async def race(drive_url, task_url):
                async with httpx.AsyncClient(trust_env=False) as client:
                    return await asyncio.gather(*(
                        client.post(url + "/api/user", json={"id": uid, "nickname": name})
                        for url, name in ((drive_url, "drive"), (task_url, "task"))
                    ))

            with isolated_http(drive_app) as drive_url, isolated_http(task_app) as task_url:
                replies = asyncio.run(race(drive_url, task_url))
            assert sorted(response.status_code for response in replies) == [200, 409]
            assert user_mutation.read_user_revision(uid).revision == 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkout-root", type=Path, required=True)
    run(parser.parse_args().checkout_root.resolve())
    print("PASS: concurrent public FlowDrive and FlowTask writes committed exactly one revision")
