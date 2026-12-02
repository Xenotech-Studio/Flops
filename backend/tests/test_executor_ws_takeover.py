"""Exercise executor ownership with gated WebSockets and isolated Redis."""

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect
from redis import Redis


class ExecutorSocket:
    def __init__(self, redis, device):
        self.app = SimpleNamespace(state=SimpleNamespace(redis_user=redis))
        self.messages = asyncio.Queue()
        self.messages.put_nowait(json.dumps({
            "type": "auth", "access_token": "synthetic-token",
            "device_id": device, "device_name": "synthetic-name",
            "core_version": "999.0.0",
        }))
        self.authenticated = asyncio.Event()
        self.closing = asyncio.Event()
        self.allow_close = asyncio.Event()

    async def accept(self):
        pass

    async def receive_text(self):
        message = await self.messages.get()
        if isinstance(message, Exception):
            raise message
        return message

    async def send_json(self, message):
        assert message["type"] == "auth_ok"
        self.authenticated.set()

    async def close(self):
        self.closing.set()
        await self.allow_close.wait()

    def disconnect(self):
        self.messages.put_nowait(WebSocketDisconnect(1001, "synthetic-private-reason"))


@pytest.mark.parametrize("newest_disconnects_first", [False, True])
def test_executor_takeover_owns_redis_state(monkeypatch, request, tmp_path, newest_disconnects_first):
    import server
    from agent.conversation_system.store import EXECUTOR_PENDING_DEATH_ZSET

    redis = Redis(unix_socket_path=request.config._flops_test_redis_socket, decode_responses=True)
    user = f"synthetic-user-{uuid.uuid4().hex}"
    key = f"local_executor:{user}:same"
    member = f"{user}|same"
    monkeypatch.setattr(server, "get_user_id_from_token", lambda token, _: user)
    monkeypatch.setattr(server, "redis_client_user", redis)
    monkeypatch.setattr(server, "_executor_ws_connections", {})
    monkeypatch.setattr(server, "_executor_ws_ids", {})
    monkeypatch.setattr(server, "_executor_ws_closers", set())
    monkeypatch.setenv("FLOPS_TEST_ROOT", str(tmp_path))

    async def exercise():
        monkeypatch.setattr(server, "_executor_ws_lock", asyncio.Lock())
        sockets = [ExecutorSocket(redis, device) for device in ("same", "same", "same", "other")]
        first, second, newest, unrelated = sockets
        tasks = []

        async def start(ws):
            task = asyncio.create_task(server.ws_executor(ws))
            tasks.append(task)
            await asyncio.wait_for(ws.authenticated.wait(), 1)
            return task

        def state(status, connected):
            payload = json.loads(redis.get(key))
            assert (payload["status"], payload["ws_connected"]) == (status, connected)

        await server.start_executor_ws_log()
        try:
            redis.zadd(EXECUTOR_PENDING_DEATH_ZSET, {member: 1})
            first_task = await start(first)
            assert redis.zscore(EXECUTOR_PENDING_DEATH_ZSET, member) is None
            second_task = await start(second)
            await asyncio.wait_for(first.closing.wait(), 1)
            other_task = await start(unrelated)
            newest_task = await start(newest)
            await asyncio.wait_for(second.closing.wait(), 1)
            assert not first.allow_close.is_set() and not second.allow_close.is_set()
            assert server._executor_ws_connections[user, "same"] is newest
            state("online", True)

            if newest_disconnects_first:
                newest.allow_close.set()
                newest.disconnect()
                await asyncio.wait_for(newest_task, 1)
                state("offline", False)
                saved_record = redis.get(key)
                saved_deadline = redis.zscore(EXECUTOR_PENDING_DEATH_ZSET, member)
                assert saved_deadline is not None
            else:
                saved_record = redis.get(key)
                saved_deadline = None

            # Retire the two superseded handlers in reverse order while their close calls are still pending.
            for ws, task in [(second, second_task), (first, first_task)]:
                ws.disconnect()
                await asyncio.wait_for(task, 1)
                assert redis.get(key) == saved_record
                assert redis.zscore(EXECUTOR_PENDING_DEATH_ZSET, member) == saved_deadline

            if not newest_disconnects_first:
                assert server._executor_ws_connections[user, "same"] is newest
                state("online", True)
                newest.allow_close.set()
                newest.disconnect()
                await asyncio.wait_for(newest_task, 1)
                state("offline", False)
            assert server._executor_ws_connections[user, "other"] is unrelated
            assert not other_task.done()
        finally:
            for ws in sockets:
                ws.allow_close.set()
                ws.disconnect()
            await asyncio.gather(*tasks)
            await server.stop_executor_ws_log()

    asyncio.run(exercise())
    log = (tmp_path / "logs" / "executor-ws.jsonl").read_text()
    records = [json.loads(line) for line in log.splitlines()]
    takeovers = [r for r in records if r["event"] == "takeover"]
    assert len(takeovers) == 2
    assert takeovers[0]["conn_id"] == takeovers[1]["previous_id"]
    assert sum(r["event"] == "superseded" and r["close_code"] == 1001 for r in records) == 2
    assert all(r["elapsed_ms"] >= 0 for r in records)
    assert not any(value in log for value in (user, "synthetic-token", "synthetic-name", "synthetic-private-reason"))
