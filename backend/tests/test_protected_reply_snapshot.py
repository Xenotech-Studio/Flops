import asyncio
import base64
import json

import httpx
import redis

from agent.conversation_system import protected_reply, reply_recommendations
from agent.conversation_system.protected_reply_envelope import seal
from agent.conversation_system.store import patch_conversation_root_meta
from agent.identity_system.storage import _agent_record_key
from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk, ToolCallStreamChunk


def test_protected_snapshot_and_inbox_from_real_run_submit_and_revocation(monkeypatch):
    import server
    from agent.llm_system import user_provider_keys
    from agent.tools import chat_dispatch
    from subsystems.auth_system.current_user import get_current_user_id

    uid, agent_id = "protected-snapshot-fixture", "protected-snapshot-agent"
    key = b"p" * 32
    backing = redis.Redis(db=7)
    frames = []

    async def broadcast(account, line):
        if account == uid:
            frames.append(json.loads(line.removeprefix("data: ").strip()))

    class SyntheticModel:
        async def acompletion(self, **request):
            async def stream():
                if reply_recommendations.RECOMMENDATION_MODEL_KWARG in request and request.get("tools"):
                    yield ToolCallStreamChunk(index=0, id="suggest", name=reply_recommendations.TOOL_NAME,
                                              arguments_delta='{"common_ids":["continue"],"custom_reply":null}')
                    yield FinishStreamChunk("tool_calls", {})
                else:
                    yield TextStreamChunk("Synthetic answer.")
                    yield FinishStreamChunk("stop", {})
            return stream()

    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _: None)
    monkeypatch.setattr(server, "_suggest_conversation_title_sync", lambda *a, **kw: (False, "", None))
    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", broadcast)
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: uid)
    monkeypatch.setitem(server.app.dependency_overrides, get_current_user_id, lambda: uid)
    server.startup_event()
    monkeypatch.setattr(chat_dispatch, "_llm_stream_client", SyntheticModel())
    user_provider_keys.set_user_provider_key(uid, "deepseek", "sk-synthetic-snapshot")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            headers = {"X-Flops-Device-Id": "protected-snapshot-device"}
            created = await client.post("/api/conversations", json={}, headers=headers)
            created.raise_for_status()
            cid = created.json()["id"]
            route = f"/api/conversations/{cid}/protected-replies"
            assert (await client.get(route + "/snapshot")).json() == {}
            backing.set(_agent_record_key(uid, agent_id), json.dumps({
                "encrypted": True, "k_agent_blob": "synthetic-agent-envelope", "created_at": "synthetic",
            }))
            assert patch_conversation_root_meta(backing, f"conversation:{uid}:{cid}", {"bound_agent_id": agent_id})
            response = await asyncio.wait_for(client.post(f"/api/conversations/{cid}/chat_v2", headers=headers, json={
                "message": "Synthetic input", "device_id": headers["X-Flops-Device-Id"],
                "k_agent_wire": server._wrap_kconv_wire(key),
            }), timeout=10)
            response.raise_for_status()

            async def read_when(predicate):
                while True:
                    snapshot = await client.get(route + "/snapshot")
                    snapshot.raise_for_status()
                    assert snapshot.headers["Cache-Control"] == "no-store"
                    data = snapshot.json()
                    if predicate(data):
                        return data
                    await asyncio.sleep(0.025)

            snapshot = await asyncio.wait_for(read_when(lambda data: data.get("offer")), timeout=5)
            assert set(snapshot) == {"binding", "offer", "history"}
            assert snapshot["history"] == []
            assert "options" not in snapshot["offer"]
            offer = snapshot["offer"]
            scope = protected_reply.parse_scope(offer["scope"], uid, cid)
            assert scope is not None
            assert snapshot["binding"]["agent_profile"]["key_revision"] == scope.agent_key_revision

            async def wait_for_notifications(count):
                while sum(frame.get("type") == "reply_recommendations_changed" and frame.get("conversation_id") == cid
                          for frame in frames) < count:
                    await asyncio.sleep(0.025)

            await asyncio.wait_for(wait_for_notifications(1), timeout=3)
            body = {"text": "Protected synthetic input", "options_id": offer["options_id"]}
            submission = await client.post(route, headers=headers, json={
                "scope": offer["scope"], "options_id": offer["options_id"], "turn_id": "synthetic-turn",
                "ciphertext": seal(key, scope, "edited-input", "synthetic-turn", body),
                "key_wire": server._wrap_kconv_wire(key),
            })
            assert submission.json()["state"] == "accepted", submission.status_code
            await asyncio.wait_for(wait_for_notifications(2), timeout=3)
            current = await asyncio.wait_for(read_when(lambda data: len(data.get("history", [])) == 2), timeout=3)
            assert "Protected synthetic input" not in json.dumps(current)
            assert current["binding"]["encrypted"] is False
            assert current["binding"]["locked_reason"] is None

            for field, value in (("encrypted", True), ("locked_reason", "missing_key")):
                assert patch_conversation_root_meta(backing, f"conversation:{uid}:{cid}", {field: value})
                assert (await client.get(route + "/snapshot")).json() == {}
                assert patch_conversation_root_meta(backing, f"conversation:{uid}:{cid}", {field: None})

            # A stale Redis root must not hide a persisted encryption or lock change.
            from infra.sqlite import get_conn
            conn = get_conn()
            original = conn.execute("SELECT meta_json FROM conversations WHERE id=?", (cid,)).fetchone()[0]
            conn.execute("UPDATE conversations SET encrypted=1 WHERE id=?", (cid,))
            assert (await client.get(route + "/snapshot")).json() == {}
            conn.execute("UPDATE conversations SET encrypted=0, meta_json=? WHERE id=?",
                         (json.dumps({"locked_reason": "title_decryption_failed"}), cid))
            assert (await client.get(route + "/snapshot")).json() == {}
            conn.execute("UPDATE conversations SET meta_json=? WHERE id=?", (original, cid))

            def unexpected_meta(*args, **kwargs):
                raise AssertionError("snapshot ran full conversation metadata projection")

            with monkeypatch.context() as scoped:
                scoped.setattr(server.hybrid_store, "load_conversation_meta", unexpected_meta)
                scoped.setattr(server, "_project_pending_interaction", unexpected_meta)
                lightweight = await client.get(route + "/snapshot")
            assert lightweight.json()["binding"] == current["binding"]
            assert lightweight.json()["history"] == current["history"]

            # Compatibility callers can still request a large /meta response.
            from agent.conversation_system.data import hybrid_store
            extras = json.loads(original or "{}")
            extras["context_size_fixture"] = "x" * 700_000
            conn.execute("UPDATE conversations SET meta_json=? WHERE id=?", (json.dumps(extras), cid))
            hybrid_store.invalidate_conversation_meta_cache(cid)
            meta = await client.get(f"/api/conversations/{cid}/meta")
            meta.raise_for_status()
            snapshot_response = await client.get(route + "/snapshot")
            snapshot_response.raise_for_status()
            assert len(meta.content) > 700_000
            assert len(snapshot_response.content) < 20_000
            assert "context_size_fixture" not in snapshot_response.json()
            conn.execute("UPDATE conversations SET meta_json=? WHERE id=?", (original, cid))
            hybrid_store.invalidate_conversation_meta_cache(cid)

            assert (await client.get(route + "/snapshot", params={"include_history": "false"})).json()["history"] == []

            monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: "synthetic-stranger")
            assert (await client.get(route + "/snapshot")).json() == {}
            monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: uid)
            rotated = await client.post("/api/agentf/encrypt", headers=headers, json={
                "agent_id": agent_id, "k_agent_blob": "rotated-synthetic-envelope",
            })
            rotated.raise_for_status()
            assert any(frame.get("reason") == "agent_keys" for frame in frames)
            revoked = (await client.get(route + "/snapshot")).json()
            assert revoked["history"] == [] and revoked["offer"] is None
            assert revoked["binding"]["agent_profile"]["key_revision"] != scope.agent_key_revision

    asyncio.run(scenario())
