"""Verify active_chat_v2_run_continues_turn & run boundary trigger_kind semantics."""
import asyncio
import socket
from types import SimpleNamespace

import httpx
import pytest
import redis
import uvicorn


async def _wait_for_active_run(client: httpx.AsyncClient, cid: str):
    for _ in range(100):
        resp = await client.get(f"/api/conversations/{cid}/meta")
        resp.raise_for_status()
        meta = resp.json()
        if meta.get("active_chat_v2_run_id"):
            return meta
        await asyncio.sleep(0.05)
    raise AssertionError("Timed out waiting for active_chat_v2_run_id")


def test_resolve_active_run_continues_turn_from_boundary_and_live_run():
    import server
    from agent.conversation_system.data import conversation as conv_data, run_boundary

    uid = "test-turn-boundary-user"
    cid = "test-turn-boundary-conv"
    conv_data.init_schema()
    conv_data.save_conversation({"id": cid, "user_id": uid, "title": "t"})
    msgs = [
        {"_msg_id": "u1", "role": "user", "content": "hi"},
        {"_msg_id": "a1", "role": "assistant", "content": "hello", "run_id": "r0"},
    ]

    for rid, kind, expected in [
        ("run-bg-1", "background", False),
        ("run-new-1", "new_run", False),
        ("run-regen-1", "regenerate", False),
        ("run-sq-1", "send_queue", False),
        ("run-cont-1", "continue_agent", True),
        ("run-resume-1", "resume_user_interaction", True),
    ]:
        run_boundary.record(
            user_id=uid,
            conversation_id=cid,
            run_id=rid,
            messages=msgs,
            start_exclusive_end=len(msgs),
            trigger_kind=kind,
        )
        assert server._resolve_active_run_continues_turn(uid, cid, rid) is expected

    assert server._resolve_active_run_continues_turn(uid, cid, "missing-run-id") is None


@pytest.mark.asyncio
async def test_active_run_continues_turn_on_get_conversation_and_meta(monkeypatch):
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    import server
    from agent.conversation_system import flops_runner, reply_recommendations, store
    from agent.llm_system.stream_chunks import openai_chunk_to_stream_chunks
    from agent.llm_system.user_provider_keys import set_user_provider_key
    from agent.tools import chat_dispatch
    from subsystems.external_wait_system import data as external_wait_data
    from subsystems.user_system import user_apis

    owner = "test-active-turn-boundary"
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: owner)
    r_user = redis.Redis(db=user_apis.REDIS_USER_DB)
    monkeypatch.setattr(server.app.state, "redis_user", r_user, raising=False)
    monkeypatch.setattr(server, "get_user_id_from_token", lambda token, redis_client: owner if token == "synthetic" else None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda redis_client: None)
    monkeypatch.setattr(flops_runner, "_suggest_conversation_title_sync", lambda *a, **kw: (False, "", None))
    monkeypatch.setattr(reply_recommendations, "schedule", lambda *a, **kw: None)

    async def skip_summary(*args, **kwargs):
        return False

    monkeypatch.setattr(flops_runner, "refresh_conversation_summary_after_turn", skip_summary)
    server.startup_event()
    external_wait_data.init_schema()
    set_user_provider_key(owner, "deepseek", "synthetic-test-key")

    gates = {i: asyncio.Event() for i in range(1, 6)}
    replies = {
        1: "Initial completed reply",
        2: "Subagent done reply",
        3: "Wechat message reply",
        4: "External wait reply",
        5: "Continued segment",
    }

    class ScriptedModel:
        calls = 0

        async def acompletion(self, **kwargs):
            self.calls += 1
            turn = self.calls

            async def output():
                await gates[turn].wait()
                chunk = SimpleNamespace(choices=[SimpleNamespace(
                    delta=SimpleNamespace(content=replies[turn], reasoning_content=None, tool_calls=None),
                    finish_reason=None,
                )], usage=None, model="scripted")
                for event in openai_chunk_to_stream_chunks(chunk):
                    yield event
            return output()

    monkeypatch.setattr(chat_dispatch, "_llm_stream_client", ScriptedModel())
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        worker = uvicorn.Server(uvicorn.Config(
            server.app, lifespan="off", access_log=False, timeout_graceful_shutdown=2,
        ))
        worker.install_signal_handlers = lambda: None
        serving = asyncio.create_task(worker.serve(sockets=[listener]))
        try:
            while not worker.started:
                if serving.done():
                    await serving
                    raise AssertionError("HTTP server exited during startup")
                await asyncio.sleep(0.01)

            endpoint = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(
                base_url=endpoint,
                timeout=15.0,
                trust_env=False,
                headers={"X-Flops-Device-Id": "test-desktop"},
            ) as client:
                created = await client.post("/api/conversations", json={})
                created.raise_for_status()
                cid = created.json()["id"]

                async def run_and_check(payload, turn_idx, expected_continues):
                    async with client.stream("POST", f"/api/conversations/{cid}/chat_v2", json=payload) as resp:
                        resp.raise_for_status()
                        meta = await _wait_for_active_run(client, cid)
                        assert meta["active_chat_v2_run_continues_turn"] is expected_continues
                        full = (await client.get(f"/api/conversations/{cid}")).json()
                        assert full["active_chat_v2_run_continues_turn"] is expected_continues
                        gates[turn_idx].set()
                        async for _ in resp.aiter_lines():
                            pass

                # 1. Normal new user turn -> active_chat_v2_run_continues_turn == False
                await run_and_check({"message": "Hello"}, 1, False)

                # Idle -> flag omitted
                idle_meta = (await client.get(f"/api/conversations/{cid}/meta")).json()
                assert not idle_meta.get("active_chat_v2_run_id")
                assert "active_chat_v2_run_continues_turn" not in idle_meta

                # 2. Background trigger (subagent_done) -> active_chat_v2_run_continues_turn == False
                store.push_pending_task_event(r_user, owner, cid, {
                    "kind": "subagent_done",
                    "notification_id": "sa-test-1",
                    "subagent_kind": "codex",
                    "session_id": "sess-1",
                    "title": "Done",
                    "status": "completed",
                })
                await run_and_check({"background_trigger": True}, 2, False)

                # 3. Background trigger (wechat_message) -> active_chat_v2_run_continues_turn == False
                store.push_pending_task_event(r_user, owner, cid, {
                    "kind": "wechat_message",
                    "notification_id": "wx-test-1",
                    "from_user_id": "wx_user_1",
                    "text": "收到请回复",
                })
                await run_and_check({"background_trigger": True}, 3, False)

                # 4. Background trigger (external_wait) -> active_chat_v2_run_continues_turn == False
                store.push_pending_task_event(r_user, owner, cid, {
                    "kind": "external_wait",
                    "notification_id": "xwait:test-1:registered",
                    "wait_id": "test-1",
                    "phase": "registered",
                    "origin": "https://shop.example.test",
                    "label": "导出报表",
                })
                await run_and_check({"background_trigger": True}, 4, False)

                # 5. continue_agent -> active_chat_v2_run_continues_turn == True
                await run_and_check({"continue_agent": True}, 5, True)
        finally:
            worker.should_exit = True
            await serving
