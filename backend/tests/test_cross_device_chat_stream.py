"""Two HTTP clients against the actual inbox, chat and conversation routes."""
import asyncio
import json
import socket
from types import SimpleNamespace

import httpx
import pytest
import redis
import uvicorn
import websockets



async def frames(response):
    response.raise_for_status()
    async for line in response.aiter_lines():
        if line.startswith("data: "):
            yield json.loads(line[6:])


async def until(events, predicate):
    async for event in events:
        if predicate(event):
            return event
    raise AssertionError("SSE ended before expected event")


@pytest.mark.asyncio
async def test_open_inbox_follow_and_reconnect(monkeypatch):
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    import server
    from agent.conversation_system import flops_runner
    from agent.llm_system.stream_chunks import openai_chunk_to_stream_chunks
    from agent.llm_system.user_provider_keys import set_user_provider_key
    from agent.tools import chat_dispatch
    from subsystems.user_system import user_apis

    owner = "test-cross-device-chat"
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: owner)
    monkeypatch.setattr(server.app.state, "redis_user", redis.Redis(db=user_apis.REDIS_USER_DB), raising=False)
    monkeypatch.setattr(server, "get_user_id_from_token", lambda token, redis_client: owner if token == "synthetic" else None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda redis_client: None)
    monkeypatch.setattr(flops_runner, "_suggest_conversation_title_sync", lambda *a, **kw: (False, "", None))

    async def skip_summary(*args, **kwargs):
        return False

    monkeypatch.setattr(flops_runner, "refresh_conversation_summary_after_turn", skip_summary)
    server.startup_event()
    set_user_provider_key(owner, "deepseek", "synthetic-test-key")

    first_gate = asyncio.Event()
    second_gate = asyncio.Event()
    background_gate = asyncio.Event()
    class GatedModel:
        calls = 0

        async def acompletion(self, **kwargs):
            self.calls += 1
            first = self.calls == 1

            async def output():
                await (first_gate if first else background_gate).wait()
                for content in ("one", "two") if first else ("three",):
                    chunk = SimpleNamespace(choices=[SimpleNamespace(
                        delta=SimpleNamespace(content=content, reasoning_content=None, tool_calls=None),
                        finish_reason=None,
                    )], usage=None, model="scripted")
                    for event in openai_chunk_to_stream_chunks(chunk):
                        yield event
                    if first:
                        await second_gate.wait()
            return output()

    monkeypatch.setattr(chat_dispatch, "_llm_stream_client", GatedModel())
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        worker = uvicorn.Server(uvicorn.Config(server.app, lifespan="off", access_log=False,
                                               timeout_graceful_shutdown=2))
        worker.install_signal_handlers = lambda: None
        serving = asyncio.create_task(worker.serve(sockets=[listener]))
        try:
            while not worker.started:
                if serving.done():
                    await serving
                    raise AssertionError("HTTP server exited during startup")
                await asyncio.sleep(0.01)
            endpoint = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=endpoint, timeout=15, trust_env=False,
                                         headers={"X-Flops-Device-Id": "test-desktop"}) as desktop, \
                       httpx.AsyncClient(base_url=endpoint, timeout=15, trust_env=False,
                                         headers={"X-Flops-Device-Id": "test-mobile"}) as phone:
                created = await desktop.post("/api/conversations", json={})
                created.raise_for_status()
                path = "/api/conversations/" + created.json()["id"]
                chat = path + "/chat_v2"
                inbox_path = "/api/conversations/inbox/stream"
                assert not (await phone.get(path)).json().get("messages")
                async with phone.stream("GET", inbox_path) as connection:
                    inbox = frames(connection)
                    await until(inbox, lambda e: e.get("type") == "inbox_snapshot")
                    async with desktop.stream("POST", chat, json={"message": "synthetic"}) as sender:
                        sender.raise_for_status()
                        started = await until(inbox, lambda e: e.get("type") == "conversation_run" and e.get("running"))
                        run = started["run_id"]
                        before = (await phone.get(path)).json()
                        assert before["active_chat_v2_run_id"] == run
                        # The receiver has opened the conversation but has not subscribed to the
                        # run. An inbox history signal must make the input observable on its own.
                        changed = await asyncio.wait_for(until(
                            inbox, lambda e: e.get("type") == "conversation_history_changed",
                        ), 5)
                        assert set(changed) == {"type", "conversation_id"}
                        persisted = (await phone.get(path)).json()["messages"]
                        assert [m["role"] for m in persisted if not m.get("isMeta")] == ["user"]
                        subscribe = {"subscribe_only": True, "run_id": run}
                        async with phone.stream("POST", chat, json=subscribe) as stream:
                            events = frames(stream)
                            await until(events, lambda e: e.get("type") == "send_queue_trigger")
                            delivered = (await phone.get(path)).json()["messages"]
                            assert [m["role"] for m in delivered if not m.get("isMeta")] == ["user"]
                            first_gate.set()
                            first = await until(events, lambda e: e.get("content") == "one")
                            cursor = first["_replay_from"]
                        async with phone.stream("POST", chat, json={**subscribe, "replay_from": cursor}) as stream:
                            second_gate.set()
                            replay = [e async for e in frames(stream)]
                            assert "".join(e.get("content", "") for e in replay if not e.get("type")) == "two"
                        await until(inbox, lambda e: e.get("type") == "conversation_run" and not e.get("running"))

                    cid = created.json()["id"]
                    async with websockets.connect(f"ws://127.0.0.1:{port}/api/ws/executor") as executor:
                        async def receive(kind):
                            while True:
                                event = json.loads(await asyncio.wait_for(executor.recv(), 5))
                                if event["type"] == kind:
                                    return event
                                assert event["type"] != "auth_fail"

                        await executor.send(json.dumps({
                            "type": "auth", "access_token": "synthetic", "device_id": "test-desktop",
                            "core_version": "9.9.9",
                        }))
                        await receive("auth_ok")
                        completion = json.dumps({
                            "type": "task_finished", "conversation_id": cid,
                            "task_id": "test-task", "status": "exited", "exit_code": 0,
                        })
                        await executor.send(completion)
                        await receive("task_event_ack")
                        await executor.send(completion)
                        await receive("task_event_ack")
                        terminal = await until(inbox, lambda e: e.get("type") == "task_status")
                        assert terminal["status"] == "exited"
                        history = await until(inbox, lambda e: e.get("type") == "conversation_history_changed")
                    assert set(history) == {"type", "conversation_id"}
                    start = await until(inbox, lambda e: e.get("type") == "conversation_run" and e.get("running"))
                    async with phone.stream("GET", inbox_path) as reconnected:
                        snapshot = await until(frames(reconnected), lambda e: e.get("type") == "inbox_snapshot")
                        assert snapshot["running"][cid] is True
                    async with phone.stream("POST", chat, json={"subscribe_only": True, "run_id": start["run_id"]}) as stream:
                        background_gate.set()
                        result = [e async for e in frames(stream)]
                    revision = next(i for i, e in enumerate(result) if e.get("before_output"))
                    assert revision < next(i for i, e in enumerate(result) if e.get("content") == "three")
                async with phone.stream("GET", inbox_path) as connection:
                    snapshot = await until(frames(connection), lambda e: e.get("type") == "inbox_snapshot")
                    assert cid not in snapshot["running"]
                messages = (await phone.get(path)).json()["messages"]
                assert [m.get("kind") or m["role"] for m in messages] == ["user", "assistant", "task_event", "assistant"]
                assert len({m["_msg_id"] for m in messages}) == len(messages)
        finally:
            first_gate.set()
            second_gate.set()
            background_gate.set()
            worker.should_exit = True
            await asyncio.wait_for(serving, 5)
