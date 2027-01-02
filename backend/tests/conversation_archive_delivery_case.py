import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import redis
import pytest
from fastapi.testclient import TestClient

# The child uses the root sandbox's guards and temporary transport key. No
# developer config or application lifespan is needed in either process.
CHILD = """
import json, os, sys, types
from pathlib import Path
import redis

config = types.ModuleType("config")
config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = str(Path(os.environ["FLOPS_TEST_ROOT"]) / "transport-private.pem")
sys.modules["config"] = config

import server
from fastapi.testclient import TestClient
from infra import redis_clients

with redis.Redis(unix_socket_path=os.environ["FLOPS_TEST_REDIS_SOCKET"], db=29) as backing:
    server.redis_client_user = redis_clients.redis_client_user = server.app.state.redis_user = backing
    cid = sys.argv[1]
    headers = json.loads(sys.stdin.read())
    response = TestClient(server.app).delete(f"/api/conversations/{cid}", headers=headers)
    assert response.status_code == 200
"""
ROUTE = "/api/user/conversation-archives"


def test_archive_delivery_across_processes(monkeypatch, pytestconfig, request):
    import server
    from infra import redis_clients, sqlite

    child_env = {**os.environ, "FLOPS_SQLITE_PATH": str(sqlite.DB_PATH)}
    r = redis.Redis(unix_socket_path=pytestconfig._flops_test_redis_socket, db=29)
    request.addfinalizer(r.close)
    monkeypatch.setattr(server, "redis_client_user", r)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    monkeypatch.setattr(server.app.state, "redis_user", r, raising=False)
    monkeypatch.setattr(server.archive_events, "RECONCILE_SECONDS", 60)
    owner, outsider = [f"archive-probe-{uuid4()}" for _ in range(2)]
    headers = []
    for user in (owner, outsider):
        token = uuid4().hex
        r.setex(f"access_token_lookup:{token}", 120, user)
        r.setex(f"access_token:{user}:{token}", 120, "synthetic")
        headers.append({"Authorization": f"Bearer {token}"})
    own, other = headers
    client = TestClient(server.app)
    request.addfinalizer(client.close)
    assert client.get(ROUTE).status_code == 401
    assert client.put(f"{ROUTE}/missing", json={"archived": True}).status_code == 401
    assert client.get(ROUTE, headers={"Authorization": "Bearer invalid"}).status_code == 403
    assert client.get(ROUTE, cookies={"estore_access_token": own["Authorization"][7:]}).status_code == 200
    ids = [str(uuid4()) for _ in range(10)]
    for i, cid in enumerate(ids):
        card = {"id": cid, "user_id": owner, "title": "Fixture", "updated_at": 1700000000 + i, "meta": {"flowtask_project_id": "archive-probe-project"}}
        if i == 9:
            card.update(title="[encrypted title]", encrypted=True, title_ciphertext="synthetic-title-ciphertext", k_conv_blob="synthetic-envelope")
        server.hybrid_store.save_conversation(card)
        r.set(f"conversation:{owner}:{cid}", json.dumps({"id":cid,"user_id":owner,"chat_v2_unread":i == 9}))
        r.sadd(f"conversations:{owner}", cid)
    first, last = ids[0], ids[-1]
    for cid in (first, ids[2]):
        server.hybrid_store.save_message({
            "conversation_id": cid, "user_id": owner, "_msg_id": f"msg-{cid}", "_msg_index": 0,
            "role": "user", "content": "synthetic archived history",
        })
    pins = "/api/user/conversation-pins"
    assert client.post(pins, headers=own, json={"operations": [{"op":"add", "id":last}, {"op":"set_collapsed","id":last,"collapsed":True}]}).status_code == 200
    original_pins = client.get(pins, headers=own).json()
    assert last in original_pins["conversation_ids"] and last in original_pins["collapsed_ids"]

    def archive(cid, header=own, archived=True):
        return client.put(f"{ROUTE}/{cid}", headers=header, json={"archived":archived})

    assert archive(first, other).status_code == 404
    assert archive(first, archived="true").status_code == 422
    with ThreadPoolExecutor(max_workers=8) as pool:
        snapshots = [response.raise_for_status().json() for response in pool.map(archive, ids)]
    assert all(1 <= state["seq"] <= 10 for state in snapshots)
    assert set(max(snapshots, key=lambda state:state["seq"])["conversation_ids"]) == set(ids)
    assert archive(last).json()["seq"] == 10
    assert archive(last, other, False).json() == {"conversation_ids": [], "epoch": "0", "seq": 0}
    assert client.get(ROUTE, headers=own).json()["seq"] == 10
    after_archive_pins = client.get(pins, headers=own).json()
    assert after_archive_pins["conversation_ids"] == []
    assert after_archive_pins["collapsed_ids"] == []
    assert after_archive_pins["seq"] == original_pins["seq"] + 1
    cards_route = "/api/conversations/by_ids"
    assert client.post(cards_route, headers=other, json={"ids":ids}).json() == []
    assert client.post(cards_route, headers=own, json={"ids":[first]*501}).status_code == 400
    cards = client.post(cards_route, headers=own, json={"ids":[first,last]}).json()
    assert [c["id"] for c in cards] == [last,first]
    assert [c["chat_v2_unread"] for c in cards] == [True, False]
    assert cards[0]["encrypted"] and cards[0]["title"] == "[encrypted title]"
    assert cards[0]["title_ciphertext"] == "synthetic-title-ciphertext"
    assert cards[0]["k_conv_blob"] == "synthetic-envelope"
    assert {c["flowtask_project_id"] for c in cards} == {"archive-probe-project"}
    for offset in (0, 5):
        page = client.get("/api/conversations", headers=own, params={"limit":5,"offset":offset}).json()
        assert [c["id"] for c in page["conversations"]] == list(reversed(ids))[offset:offset+5]
        assert page["total"] == 10 and page["has_more"] == (offset == 0)
    from agent.conversation_system.data.hybrid_store import _conv_cache_key
    r.delete(*[_conv_cache_key(cid) for cid in ids])
    assert client.post(cards_route, headers=own, json={"ids":[first,last]}).json() == cards

    async def check_sse():
        shutdown = asyncio.Event()
        monkeypatch.setattr(server, "_chatv2_shutdown_event", shutdown)
        path = "/api/conversations/inbox/stream"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
            assert (await ac.get(path)).status_code == 401

            class Stream:
                def __init__(self, auth):
                    self.messages = asyncio.Queue()
                    self.disconnected = asyncio.Event()
                    self.scope = {
                        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                        "method": "GET", "path": path, "query_string": b"",
                        "headers": [(b"authorization", auth["Authorization"].encode())],
                    }

                async def __aenter__(self):
                    async def receive():
                        await self.disconnected.wait()
                        return {"type": "http.disconnect"}

                    self.task = asyncio.create_task(server.app(self.scope, receive, self.messages.put))
                    assert (await asyncio.wait_for(self.messages.get(), 3))["status"] == 200
                    assert (await self.event())["type"] == "inbox_snapshot"
                    assert (await self.event())["type"] == "conversation_pins"
                    return self

                async def __aexit__(self, *_):
                    self.disconnected.set()
                    await asyncio.wait_for(self.task, 3)

                async def event(self):
                    frame = await asyncio.wait_for(self.messages.get(), 3)
                    return json.loads(frame["body"].removeprefix(b"data: "))

                async def archive_event(self):
                    while True:
                        event = await self.event()
                        if event["type"] == "conversation_archives":
                            return event

            async with Stream(own) as stream, Stream(other) as other_stream:
                initial = await stream.event()
                assert initial["type"] == "conversation_archives" and initial["seq"] == 10
                assert (await other_stream.event())["conversation_ids"] == []
                state = (await ac.put(f"{ROUTE}/{first}", headers=own, json={"archived": False})).raise_for_status().json()
                assert await stream.event() == {"type": "conversation_archives", **state}
                remote = await asyncio.to_thread(
                    subprocess.run, [sys.executable, "-c", CHILD, ids[1]],
                    input=json.dumps(own), env=child_env, capture_output=True, text=True, timeout=50,
                )
                assert remote.returncode == 0, remote.stderr[-2000:]
                latest = (await ac.get(ROUTE, headers=own)).raise_for_status().json()
                assert latest["seq"] == 12 and set(latest["conversation_ids"]) == set(ids[2:])
                assert await stream.archive_event() == {"type": "conversation_archives", **latest}
                for connected in (stream, other_stream):
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(connected.archive_event(), 0.2)
                # A deletion also wakes this stream and prunes membership with a new seq.
                assert (await ac.delete(f"/api/conversations/{ids[4]}", headers=own)).status_code == 200
                after_delete = await stream.archive_event()
                assert after_delete["type"] == "conversation_archives" and after_delete["seq"] == 13
                assert ids[4] not in after_delete["conversation_ids"]

            # Disable subscription and publish to prove the recovery uses SQLite polling.
            async def unavailable_listener(*_):
                return

            monkeypatch.setattr(server.archive_events, "listen", unavailable_listener)
            monkeypatch.setattr(server.archive_events, "RECONCILE_SECONDS", 0.15)
            monkeypatch.setattr(server.archive_events, "publish", lambda *_: None)
            async with Stream(own) as reconnected:
                assert await reconnected.event() == after_delete
                result = (await ac.put(f"{ROUTE}/{last}", headers=own, json={"archived": False})).raise_for_status().json()
                assert await reconnected.event() == {"type": "conversation_archives", **result}
                shutdown.set()
                # The server closes the inbox without waiting for a client disconnect.
                await asyncio.wait_for(reconnected.task, 1)
            assert owner not in server._inbox_sse_subscribers

    asyncio.run(check_sse())
    # Restoring `last` during check_sse MUST NOT auto-pin or restore collapsed_ids.
    assert client.get(pins, headers=own).json()["conversation_ids"] == []
    assert client.get(pins, headers=own).json()["collapsed_ids"] == []
    assert client.post(cards_route, headers=own, json={"ids": [ids[1]]}).json() == []
    racing_id = ids[3]
    assert client.delete(f"/api/conversations/{racing_id}", headers=other).status_code == 404
    with ThreadPoolExecutor(max_workers=2) as pool:
        restore = pool.submit(archive, racing_id, own, False)
        concurrent_archive = pool.submit(archive, racing_id)
        assert restore.result().status_code == concurrent_archive.result().status_code == 200
        archive_again = pool.submit(archive, racing_id)
        delete = pool.submit(client.delete, f"/api/conversations/{racing_id}", headers=own)
        assert archive_again.result().status_code in (200, 404)
        assert delete.result().status_code == 200
    assert racing_id not in client.get(ROUTE, headers=own).json()["conversation_ids"]
    assert archive(racing_id).status_code == 404

    # Lose all Redis keys and restore only the short-lived test session.
    before = client.get(ROUTE, headers=own).json()
    r.flushdb()
    token = own["Authorization"][7:]
    r.setex(f"access_token_lookup:{token}", 120, owner)
    r.setex(f"access_token:{owner}:{token}", 120, "synthetic")
    assert client.get(ROUTE, headers=own).json() == before
    for cid in (first, ids[2]):
        row = server.hybrid_store.get_message(cid, f"msg-{cid}")
        assert row and row["content"] == "synthetic archived history"
