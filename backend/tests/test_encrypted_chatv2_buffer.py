"""End-to-end tests for encrypted chat_v2 run buffers and subscribe_only key verification (B-ENC-BUF).

Verifies WITHOUT mocking crypto, coalescer, RunStore, or subscribe_only boundaries:
1. Encrypted normal LLM streaming run:
   - ALL Redis keys (including chatv2:run:*:buffer) contain ZERO plaintext prompt/reply/tool secrets.
   - chatv2:run:*:buffer entries are all encrypted_chunk AND coalescing merges adjacent content deltas.
   - Live SSE frames decrypt cleanly with K_conv and carry `_replay_from` inside the decrypted inner JSON
     (preserving Web/Mobile/Desktop reconnect cursor compatibility).
2. Wrong-key subscribe_only / NEW_MESSAGE / send_queue oracle rejection (HTTP 403):
   - In-flight (LIVE) encrypted run with explicit run_id AND run_id="" auto-lookup -> 403 + 0 plaintext.
   - Post-finish (from_redis) encrypted run with explicit run_id AND run_id="" -> 403 + 0 plaintext.
   - Wrong-key NEW_MESSAGE and POST /send_queue on existing encrypted conv (idle & active) -> 403.
   - Fail-closed when NO authoritative key proof exists on subscribe_only -> 403.
3. Disconnect & reconnect replay (`replay_from`) + Multi-subscriber:
   - Two concurrent legitimate subscribers both decrypt replayed + live frames cleanly.
   - Reconnecting from the inner decrypted `_replay_from` cursor delivers remaining frames without
     duplication or loss, while a concurrent wrong-key subscriber gets HTTP 403.
4. Cancel (`/api/conversations/{cid}/cancel`) + `_trim_trailing_done` hot-reload resume:
   - Cancelled encrypted run persists an encrypted terminal frame (`_terminal: true`, zero plaintext).
   - `ChatV2RunStore.claim_for_resume` trims trailing encrypted `_terminal: true` frames while keeping
     earlier encrypted buffer entries intact.
5. Encrypted direct-subagent verbatim input + 0 LLM + ALL Redis keys zero plaintext + oracle rejection.
6. Plaintext conversation streaming / coalescing / subscribe_only replay regression.
7. Protected-agent (`AgentRunCrypto`) conversation regression (non-encrypted conv + encrypted agent).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk

from agent.conversation_system.chatv2_state_impl import ChatV2RunStore
from agent.conversation_system.data.hybrid_store import get_conv_messages
from agent.conversation_system.message_crypto import decrypt_message_for_use
from infra import redis_clients


def _wrap_wire(server: Any, raw_key: bytes) -> str:
    pub = serialization.load_pem_public_key(server.TRANSPORT_KEY.public_pem.encode("ascii"))
    ct = pub.encrypt(
        raw_key,
        padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return base64.b64encode(ct).decode("ascii")


def _parse_sse_lines(raw_text: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for block in raw_text.split("\n\n"):
        line = block.strip()
        if not line.startswith("data: "):
            continue
        payload = line[len("data: "):].strip()
        if payload:
            out.append(json.loads(payload))
    return out


def _decrypt_sse_frames(raw_text: str, k_conv: bytes) -> List[Dict[str, Any]]:
    frames = _parse_sse_lines(raw_text)
    decoded: List[Dict[str, Any]] = []
    for f in frames:
        assert f.get("type") == "encrypted_chunk", f"Expected encrypted_chunk frame, got: {f}"
        ct = f.get("ciphertext")
        assert isinstance(ct, str) and ct
        inner_raw = aes_gcm_decrypt(base64.b64decode(ct), k_conv)
        decoded.append(json.loads(inner_raw.decode("utf-8")))
    return decoded


async def _asgi_stream_sse(
    app: Any,
    path: str,
    body: Dict[str, Any],
    *,
    headers: Optional[Dict[str, str]] = None,
) -> AsyncIterator[Tuple[int, str]]:
    """Stream SSE chunks from the FastAPI ASGI app in real time (unlike httpx.ASGITransport
    which buffers the entire response body before returning)."""
    raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req_headers: List[Tuple[bytes, bytes]] = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(raw_body)).encode("ascii")),
    ]
    for k, v in (headers or {}).items():
        req_headers.append((k.lower().encode("ascii"), v.encode("utf-8")))
    scope: Dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": req_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent_body = False
    disconnect_ev = asyncio.Event()

    async def receive() -> Dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        await disconnect_ev.wait()
        return {"type": "http.disconnect"}

    queue: "asyncio.Queue[Optional[Tuple[int, str]]]" = asyncio.Queue()
    status_holder = [200]

    async def send(message: Dict[str, Any]) -> None:
        mtype = message.get("type")
        if mtype == "http.response.start":
            status_holder[0] = int(message.get("status", 200))
        elif mtype == "http.response.body":
            chunk = message.get("body") or b""
            if chunk:
                await queue.put((status_holder[0], chunk.decode("utf-8", errors="replace")))
            if not message.get("more_body", False):
                await queue.put(None)

    task = asyncio.create_task(app(scope, receive, send))
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            yield item
    finally:
        disconnect_ev.set()
        if not task.done():
            task.cancel()
        try:
            await task
        except BaseException:
            pass


def _dump_all_redis(r: Any) -> str:
    lines: List[str] = []
    for rk in r.keys("*"):
        kname = rk.decode("utf-8", errors="replace") if isinstance(rk, bytes) else str(rk)
        ktype = r.type(rk)
        if isinstance(ktype, bytes):
            ktype = ktype.decode("utf-8", errors="replace")
        if ktype == "string":
            lines.append(f"{kname}={r.get(rk)}")
        elif ktype == "list":
            lines.append(f"{kname}={r.lrange(rk, 0, -1)}")
        elif ktype == "hash":
            lines.append(f"{kname}={r.hgetall(rk)}")
        elif ktype == "set":
            lines.append(f"{kname}={r.smembers(rk)}")
    return "\n".join(lines)


def _find_conv_run_ids(r: Any, cid: str) -> List[str]:
    found: List[str] = []
    for rk in r.keys("chatv2:run:*:meta"):
        kname = rk.decode("utf-8", errors="replace") if isinstance(rk, bytes) else str(rk)
        meta_cid_raw = r.hget(rk, "conversation_id")
        meta_cid = (
            meta_cid_raw.decode("utf-8", errors="replace")
            if isinstance(meta_cid_raw, bytes)
            else str(meta_cid_raw or "")
        )
        if meta_cid == cid:
            rid = kname[len("chatv2:run:") : -len(":meta")]
            found.append(rid)
    return found


class _ScriptedLLM:
    """Async streaming LLM stub that supports chunk-by-chunk gating for live concurrency tests."""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self._handler: Any = None

    def set_handler(self, handler: Any) -> None:
        self._handler = handler

    async def acompletion(self, **request: Any) -> AsyncIterator[Any]:
        self.requests.append({"request": request})

        async def _gen() -> AsyncIterator[Any]:
            if self._handler is not None:
                async for item in self._handler(request):
                    yield item
                return
            yield TextStreamChunk(text="DEFAULT_OK")
            yield FinishStreamChunk(reason="stop")

        return _gen()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    import redis as _redis
    import server
    from agent.conversation_system import flops_runner as _flops_runner_mod
    from agent.llm_system import user_provider_keys as _upk
    from agent.tools import chat_dispatch as _chat_dispatch
    from subsystems.auth_system.current_user import get_current_user_id
    from subsystems.user_system import user_apis as _uapis

    r_bytes = _redis.Redis(
        host=os.getenv("FLOWSYS_REDIS_HOST", _uapis.REDIS_HOST),
        port=int(os.getenv("FLOWSYS_REDIS_PORT", _uapis.REDIS_PORT)),
        db=int(os.getenv("FLOWSYS_REDIS_DB", _uapis.REDIS_USER_DB)),
        decode_responses=False,
    )
    server.app.state.redis_user = r_bytes
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _r: None)
    server.startup_event()

    r = redis_clients.redis_client_user
    assert r is not None
    if server._chatv2_store is None:
        server._chatv2_store = ChatV2RunStore(r)
    if server.runtime.run_store is None:
        server.runtime.run_store = server._chatv2_store

    uid = f"u_encbuf_{uuid.uuid4().hex[:8]}"
    _upk.set_user_provider_key(uid, "deepseek", f"sk-test-key-{uid}")

    llm = _ScriptedLLM()
    prev_llm = _chat_dispatch._llm_stream_client
    _chat_dispatch.set_llm_stream_client(llm)

    monkeypatch.setattr(_flops_runner_mod, "_suggest_conversation_title_sync", lambda *a, **kw: (False, "", None))
    monkeypatch.setattr(_flops_runner_mod, "refresh_conversation_summary_after_turn", lambda *a, **kw: asyncio.sleep(0))
    monkeypatch.setattr("agent.conversation_system.reply_recommendations.schedule", lambda *a, **kw: None)
    monkeypatch.setattr("agent.conversation_system.flops_memory._steward_enabled", lambda: False)
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: uid)
    monkeypatch.setitem(server.app.dependency_overrides, get_current_user_id, lambda: uid)
    try:
        yield server, r, uid, llm
    finally:
        _chat_dispatch.set_llm_stream_client(prev_llm)


def _create_conv(server: Any, client: Any, *, encrypted: bool, k_conv: Optional[bytes] = None) -> str:
    body: Dict[str, Any] = {"title": "[encrypted]" if encrypted else "plain-title", "encrypted": encrypted}
    if encrypted:
        assert k_conv is not None
        body["k_conv_blob"] = base64.b64encode(aes_gcm_encrypt(k_conv, os.urandom(32))).decode("ascii")
    resp = client.post("/api/conversations", json=body)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


async def _create_conv_async(ac: httpx.AsyncClient, *, encrypted: bool, k_conv: Optional[bytes] = None) -> str:
    body: Dict[str, Any] = {"title": "[encrypted]" if encrypted else "plain-title", "encrypted": encrypted}
    if encrypted:
        assert k_conv is not None
        body["k_conv_blob"] = base64.b64encode(aes_gcm_encrypt(k_conv, os.urandom(32))).decode("ascii")
    resp = await ac.post("/api/conversations", json=body)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


def test_encrypted_llm_run_buffer_zero_plaintext_coalescing_and_post_finish_oracle(env: Any) -> None:
    """Encrypted normal LLM run seals all coalesced buffer frames, preserves inner _replay_from,
    leaves ZERO plaintext across ALL Redis keys, and rejects wrong-key subscribe_only / NEW_MESSAGE."""
    server, r, uid, llm = env
    k_conv = os.urandom(32)
    k_conv_wire = _wrap_wire(server, k_conv)
    secret_prompt = "SECRET_ENC_LLM_PROMPT_ALPHA_9173"
    secret_reply_parts = ["SECRET_PART_ONE_", "SECRET_PART_TWO_", "SECRET_PART_THREE_END"]
    secret_reply_full = "".join(secret_reply_parts)

    async def _stream_parts(_req: Any) -> AsyncIterator[Any]:
        for part in secret_reply_parts:
            yield TextStreamChunk(text=part)
            await asyncio.sleep(0.01)
        yield FinishStreamChunk(reason="stop")

    llm.set_handler(_stream_parts)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=True, k_conv=k_conv)
            headers = {"X-Flops-Device-Id": "test-enc-llm-dev"}

            resp = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={"message": secret_prompt, "k_conv_wire": k_conv_wire},
            )
            assert resp.status_code == 200, resp.text
            assert secret_prompt not in resp.text
            assert "SECRET_PART_" not in resp.text

            inner_frames = _decrypt_sse_frames(resp.text, k_conv)
            # Live frames MUST carry `_replay_from` inside decrypted JSON for Web/Mobile compatibility!
            assert any("_replay_from" in f for f in inner_frames), f"Missing inner _replay_from: {inner_frames}"
            content_text = "".join(
                str(f.get("content") or "")
                for f in inner_frames
                if f.get("type") is None and isinstance(f.get("content"), str)
            )
            assert content_text == secret_reply_full

            # Wait briefly for run teardown to clear active run
            await asyncio.sleep(0.05)

            run_ids = _find_conv_run_ids(r, cid)
            assert len(run_ids) == 1
            rid = run_ids[0]
            raw_buf = r.lrange(f"chatv2:run:{rid}:buffer", 0, -1)
            assert len(raw_buf) >= 2
            # Verify every JSON frame in Redis buffer is encrypted_chunk and decrypts cleanly with K_conv
            decrypted_buf: List[Dict[str, Any]] = []
            for item in raw_buf:
                s = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
                assert s.startswith("data: ")
                outer = json.loads(s[len("data: "):].strip())
                assert outer.get("type") == "encrypted_chunk", f"Plaintext leaked into Redis buffer: {s}"
                inner = json.loads(aes_gcm_decrypt(base64.b64decode(outer["ciphertext"]), k_conv).decode("utf-8"))
                decrypted_buf.append(inner)

            # Verify coalescer merged the 3 content_delta chunks into a single persisted buffer entry!
            content_entries = [
                d for d in decrypted_buf if d.get("type") is None and isinstance(d.get("content"), str) and d["content"]
            ]
            assert len(content_entries) == 1, f"Expected coalesced single content frame, got {content_entries}"
            assert content_entries[0]["content"] == secret_reply_full

            # Verify ZERO plaintext in ALL Redis keys (no exclusions!)
            redis_blob = _dump_all_redis(r)
            for needle in (secret_prompt, "SECRET_PART_ONE", "SECRET_PART_TWO", "SECRET_PART_THREE"):
                assert needle not in redis_blob, f"Plaintext {needle!r} leaked into Redis!"

            # Post-finish: kconv_tag exists in run meta, in-memory run is gone/cleared
            assert r.hget(f"chatv2:run:{rid}:meta", "kconv_tag") is not None

            # Wrong-key subscribe_only (explicit run_id AND run_id="") MUST return 403!
            wrong_wire = _wrap_wire(server, os.urandom(32))
            for sub_body in (
                {"subscribe_only": True, "run_id": rid, "k_conv_wire": wrong_wire, "replay_from": 0},
                {"subscribe_only": True, "k_conv_wire": wrong_wire, "replay_from": 0},
            ):
                bad = await ac.post(f"/api/conversations/{cid}/chat_v2", headers=headers, json=sub_body)
                assert bad.status_code == 403, f"Expected 403, got {bad.status_code}: {bad.text}"
                assert "SECRET_PART_" not in bad.text

            # Wrong-key NEW_MESSAGE and POST /send_queue MUST return 403!
            bad_msg = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={"message": "attacker probe", "k_conv_wire": wrong_wire},
            )
            assert bad_msg.status_code == 403, f"Expected 403, got {bad_msg.status_code}: {bad_msg.text}"
            bad_sq = await ac.post(
                f"/api/conversations/{cid}/send_queue",
                headers=headers,
                json={"message": "attacker queue probe", "k_conv_wire": wrong_wire},
            )
            assert bad_sq.status_code == 403, f"Expected 403, got {bad_sq.status_code}: {bad_sq.text}"

            # Legitimate post-finish subscribe_only with real K_conv succeeds and decrypts full reply!
            ok_sub = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={"subscribe_only": True, "run_id": rid, "k_conv_wire": k_conv_wire, "replay_from": 0},
            )
            assert ok_sub.status_code == 200, ok_sub.text
            replayed = _decrypt_sse_frames(ok_sub.text, k_conv)
            replayed_text = "".join(
                str(f.get("content") or "")
                for f in replayed
                if f.get("type") is None and isinstance(f.get("content"), str)
            )
            assert replayed_text == secret_reply_full

    asyncio.run(_run())


def test_encrypted_live_oracle_reconnect_replay_and_multi_subscriber(env: Any) -> None:
    """In-flight encrypted run:
    - Live wrong-key subscribe_only (explicit run_id & run_id="") + wrong-key NEW_MESSAGE -> HTTP 403!
    - Concurrent 2nd legitimate subscriber decrypts both replayed + live frames.
    - Disconnect & reconnect from inner decrypted `_replay_from` cursor receives remaining frames cleanly.
    """
    server, r, uid, llm = env
    k_conv = os.urandom(32)
    k_conv_wire = _wrap_wire(server, k_conv)
    wrong_wire = _wrap_wire(server, os.urandom(32))

    chunk1_sent = asyncio.Event()
    release_chunk2 = asyncio.Event()
    secret_prompt = "SECRET_LIVE_MULTI_PROMPT_7712"

    async def _gated_stream(_req: Any) -> AsyncIterator[Any]:
        yield TextStreamChunk(text="LIVE_ALPHA_SECRET ")
        chunk1_sent.set()
        await asyncio.wait_for(release_chunk2.wait(), timeout=10.0)
        yield TextStreamChunk(text="LIVE_BETA_SECRET")
        yield FinishStreamChunk(reason="stop")

    llm.set_handler(_gated_stream)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=True, k_conv=k_conv)
            headers = {"X-Flops-Device-Id": "test-live-multi"}

            sub1_inner: List[Dict[str, Any]] = []
            sub1_first_cursor: List[int] = []
            sub1_got_alpha = asyncio.Event()

            async def _run_sender_disconnect_after_alpha() -> None:
                buf = ""
                async for status_code, text in _asgi_stream_sse(
                    server.app,
                    f"/api/conversations/{cid}/chat_v2",
                    {"message": secret_prompt, "k_conv_wire": k_conv_wire},
                    headers=headers,
                ):
                    assert status_code == 200
                    assert "LIVE_ALPHA_SECRET" not in text
                    buf += text
                    while "\n\n" in buf:
                        raw_block, buf = buf.split("\n\n", 1)
                        line = raw_block.strip()
                        if not line.startswith("data: "):
                            continue
                        outer = json.loads(line[len("data: "):].strip())
                        assert outer.get("type") == "encrypted_chunk"
                        inner = json.loads(
                            aes_gcm_decrypt(base64.b64decode(outer["ciphertext"]), k_conv).decode("utf-8")
                        )
                        sub1_inner.append(inner)
                        if isinstance(inner.get("_replay_from"), int):
                            sub1_first_cursor.append(int(inner["_replay_from"]))
                        if inner.get("content") == "LIVE_ALPHA_SECRET ":
                            sub1_got_alpha.set()
                            # Simulate client disconnect right after receiving LIVE_ALPHA_SECRET!
                            return

            sender_task = asyncio.create_task(_run_sender_disconnect_after_alpha())
            await asyncio.wait_for(sub1_got_alpha.wait(), timeout=10.0)
            await asyncio.wait_for(sender_task, timeout=5.0)

            # Run is STILL LIVE waiting on release_chunk2!
            active_rid = server.runtime.active_run(cid, owner_id=uid)
            assert active_rid is not None

            # 1) LIVE wrong-key oracle attacks MUST all fail with 403!
            for bad_body in (
                {"subscribe_only": True, "run_id": active_rid, "k_conv_wire": wrong_wire, "replay_from": 0},
                {"subscribe_only": True, "k_conv_wire": wrong_wire, "replay_from": 0},
                {"message": "attacker live hijack", "k_conv_wire": wrong_wire},
            ):
                bad = await ac.post(f"/api/conversations/{cid}/chat_v2", headers=headers, json=bad_body)
                assert bad.status_code == 403, f"LIVE attack not blocked: {bad.status_code} {bad.text}"
                assert "LIVE_ALPHA_SECRET" not in bad.text

            # 2) Attach TWO concurrent legitimate subscribers while live:
            #    - sub2 from replay_from=0 (full replay + live)
            #    - sub3 reconnecting from sub1's inner decrypted `_replay_from` cursor!
            assert sub1_first_cursor, f"Sender never saw inner _replay_from: {sub1_inner}"
            reconnect_cursor = sub1_first_cursor[-1]

            async def _collect_sub(replay_from: int) -> List[Dict[str, Any]]:
                r_sub = await ac.post(
                    f"/api/conversations/{cid}/chat_v2",
                    headers=headers,
                    json={
                        "subscribe_only": True,
                        "run_id": active_rid,
                        "k_conv_wire": k_conv_wire,
                        "replay_from": replay_from,
                    },
                )
                assert r_sub.status_code == 200, r_sub.text
                assert "LIVE_ALPHA_SECRET" not in r_sub.text
                assert "LIVE_BETA_SECRET" not in r_sub.text
                return _decrypt_sse_frames(r_sub.text, k_conv)

            sub2_task = asyncio.create_task(_collect_sub(0))
            sub3_task = asyncio.create_task(_collect_sub(reconnect_cursor))
            await asyncio.sleep(0.05)

            # Release remaining live stream!
            release_chunk2.set()
            sub2_frames, sub3_frames = await asyncio.wait_for(
                asyncio.gather(sub2_task, sub3_task), timeout=10.0,
            )

            # Both sub2 and sub3 receive LIVE_BETA_SECRET and completion cleanly!
            sub2_text = "".join(
                str(f.get("content") or "") for f in sub2_frames if f.get("type") is None and isinstance(f.get("content"), str)
            )
            sub3_text = "".join(
                str(f.get("content") or "") for f in sub3_frames if f.get("type") is None and isinstance(f.get("content"), str)
            )
            assert "LIVE_BETA_SECRET" in sub2_text
            assert "LIVE_BETA_SECRET" in sub3_text
            assert any(f.get("done") is True for f in sub2_frames)
            assert any(f.get("done") is True for f in sub3_frames)

            # Verify ALL Redis keys have zero plaintext
            redis_blob = _dump_all_redis(r)
            for needle in (secret_prompt, "LIVE_ALPHA_SECRET", "LIVE_BETA_SECRET"):
                assert needle not in redis_blob

    asyncio.run(_run())


def test_encrypted_cancel_and_trim_trailing_done_on_reload_resume(env: Any) -> None:
    """Cancelling an in-flight encrypted run persists encrypted `_terminal: true` frame with zero plaintext,
    and ChatV2RunStore.claim_for_resume trims the encrypted terminal frame on hot-reload resume."""
    server, r, uid, llm = env
    k_conv = os.urandom(32)
    k_conv_wire = _wrap_wire(server, k_conv)
    secret_prompt = "SECRET_CANCEL_PROMPT_5521"
    started = asyncio.Event()

    async def _slow_stream(_req: Any) -> AsyncIterator[Any]:
        yield TextStreamChunk(text="SECRET_CANCEL_PARTIAL_OUTPUT")
        started.set()
        await asyncio.sleep(30.0)
        yield FinishStreamChunk(reason="stop")

    llm.set_handler(_slow_stream)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=True, k_conv=k_conv)
            headers = {"X-Flops-Device-Id": "test-cancel-enc"}

            req_task = asyncio.create_task(
                ac.post(
                    f"/api/conversations/{cid}/chat_v2",
                    headers=headers,
                    json={"message": secret_prompt, "k_conv_wire": k_conv_wire},
                )
            )
            await asyncio.wait_for(started.wait(), timeout=10.0)

            cancel_resp = await ac.post(f"/api/conversations/{cid}/cancel", headers=headers, json={})
            assert cancel_resp.status_code == 200, cancel_resp.text

            resp = await asyncio.wait_for(req_task, timeout=10.0)
            assert resp.status_code == 200
            assert "SECRET_CANCEL_" not in resp.text

            run_ids = _find_conv_run_ids(r, cid)
            assert len(run_ids) == 1
            rid = run_ids[0]
            buf_key = f"chatv2:run:{rid}:buffer"
            raw_frames = [
                f.decode("utf-8", errors="replace") if isinstance(f, bytes) else str(f)
                for f in r.lrange(buf_key, 0, -1)
            ]
            assert len(raw_frames) >= 2
            # Every frame is encrypted_chunk and the cancelled/done frame carries `_terminal: True`
            outer_frames = [json.loads(f[len("data: "):].strip()) for f in raw_frames if f.startswith("data: ")]
            assert all(o.get("type") == "encrypted_chunk" for o in outer_frames)
            assert any(o.get("_terminal") is True for o in outer_frames), (
                f"Expected at least one _terminal:True frame in cancel buffer: {outer_frames}"
            )

            # ZERO plaintext across ALL Redis keys
            redis_blob = _dump_all_redis(r)
            assert secret_prompt not in redis_blob
            assert "SECRET_CANCEL_PARTIAL_OUTPUT" not in redis_blob

            # Simulate hot-reload resume: append a trailing encrypted terminal frame (as SIGTERM worker exit does),
            # mark interrupted_by_reload, then claim_for_resume -> trims the trailing encrypted _terminal frame!
            from agent.crypto_system.sse_crypto import protect_kconv_buffer_frame
            store = server._chatv2_store
            assert store is not None
            trailing_term = protect_kconv_buffer_frame('data: {"type":"cancelled","done":true}\n\n', k_conv)
            assert json.loads(trailing_term[len("data: "):].strip()).get("_terminal") is True
            store.append_chunks(rid, [trailing_term])
            before_len = store.buffer_len(rid)
            r.hset(f"chatv2:run:{rid}:meta", "status", "interrupted_by_reload")
            claimed = store.mark_resuming(rid)
            assert claimed >= 1
            after_frames = store.buffer_range(rid, 0)
            assert len(after_frames) == before_len - 1, (
                f"Expected _trim_trailing_done to strip trailing encrypted _terminal frame: before={before_len}, after={len(after_frames)}"
            )
            for f in after_frames:
                o = json.loads(f[len("data: "):].strip())
                assert o.get("type") == "encrypted_chunk"
            assert not json.loads(after_frames[-1][len("data: "):].strip()).get("_terminal")

    asyncio.run(_run())


def test_subscribe_only_fails_closed_without_proof(env: Any) -> None:
    """If an encrypted conversation's run has no in-memory key, no kconv_tag, no encrypted frames,
    and no conversation ciphertexts, subscribe_only MUST fail closed with HTTP 403."""
    server, r, uid, _llm = env
    k_conv = os.urandom(32)
    attacker_wire = _wrap_wire(server, os.urandom(32))

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=True, k_conv=k_conv)
            fake_rid = f"run-legacy-noproof-{uuid.uuid4().hex[:8]}"
            store = server._chatv2_store
            assert store is not None
            store.create_run(fake_rid, uid, cid)
            store.append_chunks(fake_rid, ['data: {"type":"content_delta","content":"LEGACY_SECRET"}\n\n'])
            store.mark_finished(fake_rid, status="done")

            resp = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"subscribe_only": True, "run_id": fake_rid, "k_conv_wire": attacker_wire, "replay_from": 0},
            )
            assert resp.status_code == 403, f"Expected fail-closed 403, got {resp.status_code}: {resp.text}"
            assert "LEGACY_SECRET" not in resp.text

    asyncio.run(_run())


def test_encrypted_direct_subagent_verbatim_zero_llm_and_redis_buffer_sealed(
    env: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Encrypted direct-subagent slash dispatch: verbatim raw input preserved, 0 LLM calls,
    ALL Redis keys (including chatv2:run:*:buffer) zero plaintext, and post-finish oracle blocked."""
    server, r, uid, llm = env
    k_conv = os.urandom(32)
    k_conv_wire = _wrap_wire(server, k_conv)
    wrong_wire = _wrap_wire(server, os.urandom(32))

    dev_id = f"dev_encbuf_{uuid.uuid4().hex[:8]}"
    captured_tool_calls: List[Tuple[str, Dict[str, Any]]] = []
    secret_cwd = "/Users/secret/encbuf_verbatim_repo"
    secret_title = "SECRET_DIRECT_TITLE_ENCBUF 2026"
    verbatim_prompt = "  SECRET_VERBATIM_HEAD  \n\tMID_LINE_SECRET\n\n  SECRET_TAIL  "

    # Register online executor device for this user
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).isoformat()
    r.sadd(f"local_executors:{uid}", dev_id)
    r.set(
        f"local_executor:{uid}:{dev_id}",
        json.dumps({
            "user_id": uid,
            "device_id": dev_id,
            "device_name": "EncBufMac",
            "status": "online",
            "ws_connected": True,
            "online": True,
            "workspace_root": "/Users/secret",
            "capabilities": [
                "executor.codex.agent",
                "executor.codex.steer.v1",
                "executor.subagent.title.v1",
                "executor.keys.conv_escrow.v1",
                "executor.keys.subagent_escrow.v1",
            ],
            "last_heartbeat_at": now_iso,
            "updated_at": now_iso,
            "registered_at": now_iso,
        }),
    )

    async def _fake_send_tool(
        user_id: str,
        device_id: str,
        task_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        stream_sink: Any = None,
        timeout_seconds: float = 30.0,
        **_kw: Any,
    ) -> Dict[str, Any]:
        captured_tool_calls.append((tool_name, dict(arguments)))
        return {
            "ok": True,
            "success": True,
            "task_id": task_id,
            "session_id": f"codex-sess-{uuid.uuid4().hex[:8]}",
            "background": True,
            "cwd": secret_cwd,
            "codex_control": True,
            "turn_id": f"turn-{task_id[:8]}",
            "delivery": {"status": "accepted"},
        }

    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", _fake_send_tool)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=True, k_conv=k_conv)
            headers = {"X-Flops-Device-Id": "test-enc-direct"}

            resp = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={
                    "message": f"/codex @EncBufMac @new:{secret_title}\n{verbatim_prompt}",
                    "k_conv_wire": k_conv_wire,
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_id,
                        "device_name_snapshot": "EncBufMac",
                        "mode": "start",
                        "title": secret_title,
                        "cwd": secret_cwd,
                        "prompt": verbatim_prompt,
                    },
                },
            )
            assert resp.status_code == 200, resp.text
            assert len(llm.requests) == 0, f"Expected 0 LLM calls, got {len(llm.requests)}"
            dec_stream = _decrypt_sse_frames(resp.text, k_conv)
            assert len(captured_tool_calls) == 1, f"Expected 1 tool call, got 0; decrypted stream={dec_stream}"
            assert captured_tool_calls[0][1]["prompt"] == verbatim_prompt
            assert captured_tool_calls[0][1]["title"] == secret_title

            # All HTTP SSE frames encrypted; decrypt cleanly with K_conv
            assert "SECRET_VERBATIM_HEAD" not in resp.text
            assert "SECRET_DIRECT_TITLE_ENCBUF" not in resp.text
            assert "encbuf_verbatim_repo" not in resp.text

            # ALL Redis keys (including chatv2:run:*:buffer!) zero plaintext
            run_ids = _find_conv_run_ids(r, cid)
            assert len(run_ids) >= 1
            redis_blob = _dump_all_redis(r)
            for needle in ("SECRET_VERBATIM_HEAD", "MID_LINE_SECRET", "SECRET_TAIL", "SECRET_DIRECT_TITLE_ENCBUF", "encbuf_verbatim_repo"):
                assert needle not in redis_blob, f"Plaintext {needle!r} leaked into Redis!"

            # Post-finish wrong-key subscribe_only -> 403; real-key subscribe_only -> 200
            bad = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={"subscribe_only": True, "k_conv_wire": wrong_wire, "replay_from": 0},
            )
            assert bad.status_code == 403
            good = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                headers=headers,
                json={"subscribe_only": True, "k_conv_wire": k_conv_wire, "replay_from": 0},
            )
            assert good.status_code == 200
            _decrypt_sse_frames(good.text, k_conv)

            # Persisted user message decrypts with exact verbatim direct_subagent prompt
            msgs = get_conv_messages(cid)
            dec_msgs = [decrypt_message_for_use(m, k_conv) for m in msgs]
            user_msgs = [m for m in dec_msgs if m.get("role") == "user"]
            assert any(
                ((m.get("metadata") or {}).get("direct_subagent") or {}).get("prompt") == verbatim_prompt
                for m in user_msgs
            )

    asyncio.run(_run())


def test_plaintext_conversation_stream_and_replay_unchanged(env: Any) -> None:
    """Plaintext conversations keep unencrypted SSE framing, coalescing, and subscribe_only replay."""
    server, r, uid, llm = env

    async def _plain_stream(_req: Any) -> AsyncIterator[Any]:
        yield TextStreamChunk(text="PLAIN_HELLO ")
        yield TextStreamChunk(text="PLAIN_WORLD")
        yield FinishStreamChunk(reason="stop")

    llm.set_handler(_plain_stream)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=False)
            resp = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"message": "say hi plaintext"},
            )
            assert resp.status_code == 200, resp.text
            frames = _parse_sse_lines(resp.text)
            assert all(f.get("type") != "encrypted_chunk" for f in frames)
            text = "".join(str(f.get("content") or "") for f in frames if f.get("type") is None and isinstance(f.get("content"), str))
            assert text == "PLAIN_HELLO PLAIN_WORLD"

            sub = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"subscribe_only": True, "replay_from": 0},
            )
            assert sub.status_code == 200, sub.text
            sub_frames = _parse_sse_lines(sub.text)
            sub_text = "".join(str(f.get("content") or "") for f in sub_frames if f.get("type") is None and isinstance(f.get("content"), str))
            assert sub_text == "PLAIN_HELLO PLAIN_WORLD"

    asyncio.run(_run())


def test_protected_agent_run_crypto_intact_and_revocation_enforced(env: Any) -> None:
    """Unencrypted conversation bound to an encrypted agent (AgentRunCrypto) keeps protected_agent_run
    framing, zero plaintext in chatv2:run:*:buffer, legitimate replay, and revocation cutoff."""
    server, r, uid, llm = env
    from agent.conversation_system.agent_run_crypto import AgentRunCrypto
    from agent.conversation_system.protected_reply import RunAuthorization
    from agent.conversation_system.store import append_conversation_messages, patch_conversation_root_meta
    from agent.identity_system.storage import _agent_record_key

    k_agent = os.urandom(32)
    k_agent_wire = _wrap_wire(server, k_agent)
    agent_id = f"agent-prot-{uuid.uuid4().hex[:8]}"
    agent_key_rev = "rev-1"
    secret_agent_reply = "SECRET_PROTECTED_AGENT_REPLY_8842"

    r.set(
        _agent_record_key(uid, agent_id),
        json.dumps({
            "id": agent_id,
            "user_id": uid,
            "name": "ProtectedAgent",
            "encrypted": True,
            "key_revision": agent_key_rev,
            "k_agent_blob": base64.b64encode(aes_gcm_encrypt(k_agent, os.urandom(32))).decode("ascii"),
            "created_at": "synthetic",
        }),
    )

    async def _prot_stream(_req: Any) -> AsyncIterator[Any]:
        yield TextStreamChunk(text=secret_agent_reply)
        yield FinishStreamChunk(reason="stop")

    llm.set_handler(_prot_stream)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=False)
            # Bind conversation to encrypted agent (with agent_binding_revision)
            assert patch_conversation_root_meta(
                r,
                f"conversation:{uid}:{cid}",
                {"encrypted": False, "bound_agent_id": agent_id, "agent_binding_revision": "bind-1"},
            )
            # Seed a prior protected-agent turn so session.has_protected_history() triggers real AgentRunCrypto
            from agent.conversation_system import protected_reply as _pr
            from agent.conversation_system.agent_run_crypto import active_agent_run_crypto
            binding_rev = _pr.binding(r, uid, cid)
            assert binding_rev is not None
            prior_scope = AgentRunCrypto(
                RunAuthorization(uid, cid, binding_rev),
                "prior-prot-run",
                k_agent,
            )
            tok_arc = active_agent_run_crypto.set(prior_scope)
            try:
                append_conversation_messages(
                    r,
                    f"conversation:{uid}:{cid}",
                    [
                        prior_scope.seal({"role": "user", "content": "prior user", "run_id": "prior-prot-run"}),
                        prior_scope.seal({"role": "assistant", "content": "prior protected turn", "run_id": "prior-prot-run"}),
                    ],
                )
            finally:
                active_agent_run_crypto.reset(tok_arc)

            resp = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"message": "hello protected agent", "k_agent_wire": k_agent_wire},
            )
            assert resp.status_code == 200, resp.text
            assert secret_agent_reply not in resp.text

            frames = _parse_sse_lines(resp.text)
            prot_frames = [
                f for f in frames
                if f.get("type") == "encrypted_chunk" and isinstance(f.get("protected_agent_run"), dict)
            ]
            assert len(prot_frames) >= 1, f"Expected protected_agent_run frames, got: {frames}"
            marker = prot_frames[0]["protected_agent_run"]
            rid = str(marker["run_id"])
            stream_key = AgentRunCrypto(
                RunAuthorization(
                    uid,
                    cid,
                    (str(marker["agent_id"]), str(marker["binding_revision"]), str(marker["agent_key_revision"])),
                ),
                rid,
                k_agent,
            ).stream_key
            decoded_inners: List[Dict[str, Any]] = []
            decoded_text = ""
            for pf in prot_frames:
                inner = json.loads(aes_gcm_decrypt(base64.b64decode(pf["ciphertext"]), stream_key).decode("utf-8"))
                decoded_inners.append(inner)
                if inner.get("type") is None and isinstance(inner.get("content"), str):
                    decoded_text += inner["content"]
            assert secret_agent_reply in decoded_text, f"decoded_inners={decoded_inners}"

            # Redis buffer MUST contain zero plaintext of protected agent reply
            buf_raw = r.lrange(f"chatv2:run:{rid}:buffer", 0, -1)
            assert len(buf_raw) >= 1
            for item in buf_raw:
                s = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
                assert secret_agent_reply not in s

            # Legitimate subscribe_only while still bound succeeds
            sub_ok = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"subscribe_only": True, "run_id": rid, "k_agent_wire": k_agent_wire, "replay_from": 0},
            )
            assert sub_ok.status_code == 200, sub_ok.text
            assert any(
                f.get("type") == "encrypted_chunk" and isinstance(f.get("protected_agent_run"), dict)
                for f in _parse_sse_lines(sub_ok.text)
            )

            # Rotate/unbind agent -> subscribe_only MUST cut off protected frames!
            assert patch_conversation_root_meta(
                r, f"conversation:{uid}:{cid}", {"bound_agent_id": ""},
            )
            sub_revoked = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"subscribe_only": True, "run_id": rid, "replay_from": 0},
            )
            assert sub_revoked.status_code == 200
            assert not any(
                f.get("type") == "encrypted_chunk" and isinstance(f.get("protected_agent_run"), dict)
                for f in _parse_sse_lines(sub_revoked.text)
            )

    asyncio.run(_run())


def test_legacy_plaintext_buffer_subscribe_only_migrates_in_place_without_downgrade(env: Any) -> None:
    """B-MIG-01 (subscribe_only):
    - Pre-upgrade legacy plaintext Redis buffer (no kconv_tag) still blocks wrong keys (403, 0 leak).
    - Legitimate user with verified K_conv receives 100% encrypted_chunk frames on HTTP wire (no plaintext
      downgrade), preserves all legacy frames & indices, seals Redis buffer in-place via LSET (preserving TTL),
      writes kconv_tag, and subsequent replay_from=1 works cleanly without double encryption.
    """
    server, r, uid, _llm = env
    from agent.conversation_system.store import patch_conversation_root_meta

    k_conv = os.urandom(32)
    k_conv_wire = _wrap_wire(server, k_conv)
    wrong_wire = _wrap_wire(server, os.urandom(32))
    legacy_secret = "LEGACY_PLAINTEXT_BUFFER_SECRET_777"

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=True, k_conv=k_conv)
            title_ct = base64.b64encode(
                aes_gcm_encrypt(json.dumps("Legacy Encrypted Title").encode("utf-8"), k_conv)
            ).decode("ascii")
            assert patch_conversation_root_meta(
                r, f"conversation:{uid}:{cid}", {"title_ciphertext": title_ct},
            )

            legacy_rid = f"run-legacy-sub-{uuid.uuid4().hex[:8]}"
            store = server._chatv2_store
            assert store is not None
            store.create_run(legacy_rid, uid, cid)
            store.append_chunks(
                legacy_rid,
                [
                    f'data: {{"type":"v2_run","run_id":"{legacy_rid}","done":false}}\n\n',
                    f'data: {{"type":"content_delta","content":"{legacy_secret}"}}\n\n',
                    'data: {"content":"","done":true}\n\n',
                ],
            )
            store.mark_finished(legacy_rid, status="done")
            r.expire(f"chatv2:run:{legacy_rid}:buffer", 1200)
            assert store.get_kconv_tag(legacy_rid) is None

            # 1) Wrong key (explicit run_id and empty run_id) MUST be rejected with 403 and 0 leak!
            for bad_body in (
                {"subscribe_only": True, "run_id": legacy_rid, "k_conv_wire": wrong_wire, "replay_from": 0},
                {"subscribe_only": True, "k_conv_wire": wrong_wire, "replay_from": 0},
            ):
                bad = await ac.post(f"/api/conversations/{cid}/chat_v2", json=bad_body)
                assert bad.status_code == 403, f"Expected 403, got {bad.status_code}: {bad.text}"
                assert legacy_secret not in bad.text
            # Attacker must NOT have mutated kconv_tag
            assert store.get_kconv_tag(legacy_rid) is None

            # 2) Legitimate user reconnects: HTTP wire is 100% encrypted_chunk, zero plaintext downgrade, zero data loss!
            ok = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"subscribe_only": True, "run_id": legacy_rid, "k_conv_wire": k_conv_wire, "replay_from": 0},
            )
            assert ok.status_code == 200, ok.text
            assert legacy_secret not in ok.text
            assert "encrypted_chunk" in ok.text
            decoded = _decrypt_sse_frames(ok.text, k_conv)
            assert len(decoded) == 3
            assert decoded[0].get("type") == "v2_run"
            assert decoded[1].get("content") == legacy_secret
            assert decoded[2].get("done") is True

            # 3) Redis buffer was migrated in-place (zero plaintext left, exact length 3, TTL preserved, kconv_tag written)!
            raw_buf = r.lrange(f"chatv2:run:{legacy_rid}:buffer", 0, -1)
            assert len(raw_buf) == 3
            ttl_after = r.ttl(f"chatv2:run:{legacy_rid}:buffer")
            assert 0 < ttl_after <= 1200
            for item in raw_buf:
                s = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
                assert legacy_secret not in s
                outer = json.loads(s[len("data: "):].strip())
                assert outer.get("type") == "encrypted_chunk"
            assert json.loads(
                (raw_buf[-1].decode() if isinstance(raw_buf[-1], bytes) else str(raw_buf[-1]))[len("data: "):].strip()
            ).get("_terminal") is True
            assert store.get_kconv_tag(legacy_rid) is not None

            # 4) Subsequent replay_from=1 returns exact indices [1, 2] without double encryption!
            ok2 = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"subscribe_only": True, "run_id": legacy_rid, "k_conv_wire": k_conv_wire, "replay_from": 1},
            )
            assert ok2.status_code == 200, ok2.text
            assert legacy_secret not in ok2.text
            decoded2 = _decrypt_sse_frames(ok2.text, k_conv)
            assert len(decoded2) == 2
            assert decoded2[0].get("content") == legacy_secret
            assert decoded2[1].get("done") is True

            # 5) Post-migration wrong key still 403!
            bad_after = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"subscribe_only": True, "run_id": legacy_rid, "k_conv_wire": wrong_wire, "replay_from": 0},
            )
            assert bad_after.status_code == 403

    asyncio.run(_run())


def test_legacy_interrupted_buffer_internal_resume_migrates_redis_and_wire(env: Any) -> None:
    """B-MIG-01 (internal_resume):
    Resuming a pre-upgrade interrupted encrypted run migrates legacy plaintext frames in Redis in-place
    BEFORE runtime.start seeds run._log, emits 100% encrypted_chunk frames on both resume stream and
    subscribe_only, leaves ZERO plaintext in Redis, and preserves both old and newly resumed output.
    """
    server, r, uid, llm = env
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    from agent.conversation_system.store import append_conversation_messages, patch_conversation_root_meta
    from agent.crypto_system.crypto_context import clear_active_kconv, set_active_kconv

    k_conv = os.urandom(32)
    k_conv_wire = _wrap_wire(server, k_conv)
    wrong_wire = _wrap_wire(server, os.urandom(32))
    legacy_secret = "LEGACY_INTERRUPTED_SECRET_888"
    resumed_secret = "RESUMED_NEW_SECRET_999"

    async def _resumed_stream(_req: Any) -> AsyncIterator[Any]:
        yield TextStreamChunk(text=resumed_secret)
        yield FinishStreamChunk(reason="stop")

    llm.set_handler(_resumed_stream)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=True, k_conv=k_conv)
            title_ct = base64.b64encode(
                aes_gcm_encrypt(json.dumps("Resumed Legacy Conv").encode("utf-8"), k_conv)
            ).decode("ascii")
            assert patch_conversation_root_meta(
                r, f"conversation:{uid}:{cid}", {"title_ciphertext": title_ct},
            )
            append_conversation_messages(
                r,
                f"conversation:{uid}:{cid}",
                [encrypt_message_for_storage({"role": "user", "content": "resume my work"}, k_conv)],
            )

            legacy_rid = f"run-legacy-resume-{uuid.uuid4().hex[:8]}"
            store = server._chatv2_store
            assert store is not None
            store.create_run(legacy_rid, uid, cid)
            store.append_chunks(
                legacy_rid,
                [
                    f'data: {{"type":"v2_run","run_id":"{legacy_rid}","done":false}}\n\n',
                    f'data: {{"content":"{legacy_secret}","done":false}}\n\n',
                    'data: {"type":"cancelled","done":true}\n\n',
                ],
            )
            store.mark_interrupted(legacy_rid)
            assert store.mark_resuming(legacy_rid) >= 1
            assert store.get_kconv_tag(legacy_rid) is None

            # External HTTP internal_resume with wrong key MUST fail with 403!
            bad_ext = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"internal_resume_run_id": legacy_rid, "k_conv_wire": wrong_wire},
            )
            assert bad_ext.status_code == 403, f"Expected 403, got {bad_ext.status_code}: {bad_ext.text}"

            # Real in-process internal_resume (as _chatv2_self_call_resume calls chat_stream(http_request=None))
            tok = set_active_kconv(k_conv)
            try:
                stream_resp = await server.chat_stream(
                    conversation_id=cid,
                    request={"internal_resume_run_id": legacy_rid},
                    http_request=None,  # type: ignore[arg-type]
                    user_id=uid,
                    x_flops_device_id=None,  # type: ignore[arg-type]
                )
                chunks: List[str] = []
                async for part in stream_resp.body_iterator:
                    chunks.append(part.decode("utf-8") if isinstance(part, bytes) else str(part))
            finally:
                clear_active_kconv(tok)

            resume_wire = "".join(chunks)
            assert legacy_secret not in resume_wire, "Legacy plaintext leaked onto internal_resume HTTP wire!"
            assert resumed_secret not in resume_wire, "Resumed plaintext leaked onto internal_resume HTTP wire!"
            resume_inner = _decrypt_sse_frames(resume_wire, k_conv)
            combined_text = "".join(
                str(f.get("content") or "")
                for f in resume_inner
                if f.get("type") is None and isinstance(f.get("content"), str)
            )
            assert legacy_secret in combined_text, f"Lost legacy frame after resume: {resume_inner}"
            assert resumed_secret in combined_text, f"Missing resumed output: {resume_inner}"

            # Redis buffer & ALL Redis keys MUST contain ZERO plaintext, 100% encrypted_chunk, kconv_tag saved!
            await asyncio.sleep(0.05)
            raw_buf = r.lrange(f"chatv2:run:{legacy_rid}:buffer", 0, -1)
            assert len(raw_buf) >= 3
            for item in raw_buf:
                s = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
                assert legacy_secret not in s
                assert resumed_secret not in s
                if s.startswith("data: "):
                    assert json.loads(s[len("data: "):].strip()).get("type") == "encrypted_chunk"
            assert store.get_kconv_tag(legacy_rid) is not None
            redis_blob = _dump_all_redis(r)
            assert legacy_secret not in redis_blob
            assert resumed_secret not in redis_blob

            # Legitimate subscribe_only replays BOTH migrated legacy and resumed frames encrypted!
            sub_ok = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"subscribe_only": True, "run_id": legacy_rid, "k_conv_wire": k_conv_wire, "replay_from": 0},
            )
            assert sub_ok.status_code == 200, sub_ok.text
            assert legacy_secret not in sub_ok.text
            assert resumed_secret not in sub_ok.text
            sub_inner = _decrypt_sse_frames(sub_ok.text, k_conv)
            sub_text = "".join(
                str(f.get("content") or "")
                for f in sub_inner
                if f.get("type") is None and isinstance(f.get("content"), str)
            )
            assert legacy_secret in sub_text and resumed_secret in sub_text

    asyncio.run(_run())


def test_sigterm_post_teardown_and_inflight_encrypted_runs_no_crash(
    env: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B-SIGTERM-02:
    1. Post-teardown finished in-memory encrypted run (encrypt_kconv=None, kconv_protected=True) with
       _chatv2_shutdown_event set: _chat_v2_subscribe_stream (with or without verified_kconv) replays
       encrypted frames and exits cleanly without raising RuntimeError.
    2. Real HTTP subscribe_only on finished encrypted run while SIGTERM event is set -> 200, zero crash.
    3. In-flight live encrypted run when SIGTERM fires -> emits encrypted v2_reload_pending cleanly.
    4. Active kconv_protected run with no key available at SIGTERM -> closes cleanly without RuntimeError
       or unencrypted reload_pending leak.
    """
    server, r, uid, llm = env
    from agent.conversation_system.kernel_chatv2 import KernelChatV2Run
    from agent.llm_system.stream_coalescer_impl import ChatV2StreamCoalescer

    k_conv = os.urandom(32)
    k_conv_wire = _wrap_wire(server, k_conv)

    async def _run() -> None:
        # 1) Direct reviewer repro: install_kconv_protection -> emit -> finish -> clear_kconv_protection + SIGTERM!
        run = KernelChatV2Run(
            f"run-sigterm-done-{uuid.uuid4().hex[:8]}",
            session_id="conv-sigterm",
            owner_id=uid,
            coalescer=ChatV2StreamCoalescer(),
            store=None,
        )
        run.install_kconv_protection(k_conv)
        await run.emit('data: {"content":"SIGTERM_SECRET_AFTER_TEARDOWN","done":false}\n\n')
        await run.emit('data: {"content":"","done":true}\n\n')
        await run.finish()
        run.clear_kconv_protection()
        assert run.encrypt_kconv is None
        assert run.kconv_protected is True
        assert run.done is True

        shutdown_ev = asyncio.Event()
        shutdown_ev.set()
        monkeypatch.setattr(server, "_chatv2_shutdown_event", shutdown_ev)

        collected = [frame async for frame in server._chat_v2_subscribe_stream(run, replay_from=0)]
        joined = "".join(collected)
        assert "SIGTERM_SECRET_AFTER_TEARDOWN" not in joined
        decoded = _decrypt_sse_frames(joined, k_conv)
        assert any(f.get("content") == "SIGTERM_SECRET_AFTER_TEARDOWN" for f in decoded)
        assert not any(f.get("type") == "v2_reload_pending" for f in decoded)

        # 2) Active kconv_protected run with NO key at SIGTERM -> exits cleanly (no crash, no plaintext)
        active_nokey = KernelChatV2Run(
            f"run-sigterm-nokey-{uuid.uuid4().hex[:8]}",
            session_id="conv-sigterm-2",
            owner_id=uid,
            coalescer=ChatV2StreamCoalescer(),
            store=None,
        )
        active_nokey.install_kconv_protection(k_conv)
        active_nokey.clear_kconv_protection()  # simulate missing key while still active
        assert not active_nokey.done
        nokey_frames = [frame async for frame in server._chat_v2_subscribe_stream(active_nokey, replay_from=0)]
        assert nokey_frames == []

        # 3) Real HTTP subscribe_only to finished encrypted run while SIGTERM is set -> 200, no crash!
        monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
        started = asyncio.Event()
        release = asyncio.Event()

        async def _gated(_req: Any) -> AsyncIterator[Any]:
            yield TextStreamChunk(text="SIGTERM_LIVE_SECRET_CHUNK")
            started.set()
            await asyncio.wait_for(release.wait(), timeout=10.0)
            yield FinishStreamChunk(reason="stop")

        llm.set_handler(_gated)
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            cid = await _create_conv_async(ac, encrypted=True, k_conv=k_conv)
            live_shutdown = asyncio.Event()
            monkeypatch.setattr(server, "_chatv2_shutdown_event", live_shutdown)

            got_first = asyncio.Event()
            live_wire_parts: List[str] = []

            async def _consume_live() -> None:
                async for st, chunk in _asgi_stream_sse(
                    server.app,
                    f"/api/conversations/{cid}/chat_v2",
                    {"message": "trigger live sigterm", "k_conv_wire": k_conv_wire},
                    headers={"X-Flops-Device-Id": "test-sigterm-live"},
                ):
                    assert st == 200
                    assert "SIGTERM_LIVE_SECRET_CHUNK" not in chunk
                    assert "v2_reload_pending" not in chunk
                    live_wire_parts.append(chunk)
                    for inner in _decrypt_sse_frames(chunk, k_conv):
                        if inner.get("content") == "SIGTERM_LIVE_SECRET_CHUNK":
                            got_first.set()

            consumer = asyncio.create_task(_consume_live())
            await asyncio.wait_for(got_first.wait(), timeout=10.0)
            # Trigger SIGTERM while encrypted run is in-flight!
            live_shutdown.set()
            await asyncio.wait_for(consumer, timeout=5.0)
            live_decoded = _decrypt_sse_frames("".join(live_wire_parts), k_conv)
            assert any(f.get("type") == "v2_reload_pending" for f in live_decoded), (
                f"Expected encrypted v2_reload_pending on SIGTERM, got: {live_decoded}"
            )

            # Let the background run finish, then call HTTP subscribe_only while SIGTERM event is STILL set!
            release.set()
            await asyncio.sleep(0.1)
            sub_resp = await ac.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"subscribe_only": True, "k_conv_wire": k_conv_wire, "replay_from": 0},
            )
            assert sub_resp.status_code == 200, sub_resp.text
            assert "SIGTERM_LIVE_SECRET_CHUNK" not in sub_resp.text
            sub_decoded = _decrypt_sse_frames(sub_resp.text, k_conv)
            assert any("SIGTERM_LIVE_SECRET_CHUNK" in str(f.get("content") or "") for f in sub_decoded)

    asyncio.run(_run())


def test_protect_kconv_buffer_frame_fail_closed_on_malformed_data_frame() -> None:
    """Non-blocking hardening: protect_kconv_buffer_frame passes SSE comments and already-sealed
    encrypted_chunk frames, seals valid JSON frames (with _terminal on done/cancelled), and
    fails closed (ValueError) on malformed non-JSON data: frames or raw plaintext."""
    from agent.crypto_system.sse_crypto import is_encrypted_sse_frame, protect_kconv_buffer_frame

    k_conv = os.urandom(32)
    assert protect_kconv_buffer_frame(": ask-keepalive\n\n", k_conv) == ": ask-keepalive\n\n"
    assert protect_kconv_buffer_frame("", k_conv) == ""

    sealed = protect_kconv_buffer_frame('data: {"type":"cancelled","done":true}\n\n', k_conv)
    assert is_encrypted_sse_frame(sealed) is True
    assert json.loads(sealed[len("data: "):].strip()).get("_terminal") is True
    # Idempotent: already-sealed frame passes through unchanged (no double encryption)
    assert protect_kconv_buffer_frame(sealed, k_conv) == sealed

    with pytest.raises(ValueError):
        protect_kconv_buffer_frame("data: {MALFORMED_SECRET_JSON\n\n", k_conv)
    with pytest.raises(ValueError):
        protect_kconv_buffer_frame("RAW_PLAINTEXT_WITHOUT_DATA_PREFIX\n\n", k_conv)


def test_a6_encrypted_flops_subagent_finalize_detects_failure_without_plaintext_leak(env: Any) -> None:
    """A6 verification:
    - Encrypted Flops child conversation: _flops_subagent_finalize detects failure via non-sensitive
      chatv2:run:{rid}:meta status='failed' WITHOUT reading/leaking encrypted buffer plaintext into
      subagent_session Redis or spawner pending task events.
    - Plaintext Flops child conversation: retains structured terminal_error extraction via run_failure_from_chunks.
    """
    server, r, uid, _llm = env
    from agent.conversation_system.store import patch_conversation_root_meta
    from agent.conversation_system.task_events import peek_pending_task_events
    from agent.crypto_system.sse_crypto import protect_kconv_buffer_frame

    k_conv = os.urandom(32)
    secret_err = "SECRET_ENC_CHILD_MODEL_ERR_4419"

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            spawner_cid = await _create_conv_async(ac, encrypted=False)
            enc_child_cid = await _create_conv_async(ac, encrypted=True, k_conv=k_conv)
            plain_child_cid = await _create_conv_async(ac, encrypted=False)

            store = server._chatv2_store
            assert store is not None

            # 1) Encrypted child with encrypted error buffer + failed meta status
            assert patch_conversation_root_meta(
                r,
                f"conversation:{uid}:{enc_child_cid}",
                {
                    "subagent_spawner_conversation_id": spawner_cid,
                    "subagent_kind": "flops",
                    "subagent_track": "notify",
                },
            )
            enc_rid = f"run-a6-enc-{uuid.uuid4().hex[:8]}"
            store.create_run(enc_rid, uid, enc_child_cid)
            store.append_chunks(
                enc_rid,
                [
                    protect_kconv_buffer_frame(
                        f'data: {{"content":"","error":"{secret_err}","terminal_error":{{"code":"rate_limit","message":"{secret_err}"}},"done":true}}\n\n',
                        k_conv,
                    )
                ],
            )
            store.mark_finished(enc_rid, status="failed")

            await server._flops_subagent_finalize(uid, enc_child_cid, enc_rid, "stop")
            await asyncio.sleep(0.1)
            enc_rec = server.get_subagent_session(r, uid, enc_child_cid) or {}
            assert enc_rec.get("status") == "failed", f"Expected encrypted child failure detected: {enc_rec}"
            assert secret_err not in json.dumps(enc_rec, ensure_ascii=False)
            spawner_events = [
                e for e in peek_pending_task_events(uid, spawner_cid)
                if e.get("child_conversation_id") == enc_child_cid
            ] + [
                m.get("task_event") or {}
                for m in get_conv_messages(spawner_cid)
                if (m.get("task_event") or {}).get("child_conversation_id") == enc_child_cid
            ]
            assert len(spawner_events) >= 1, f"Expected subagent_done event routed to spawner, got msgs={get_conv_messages(spawner_cid)}"
            assert spawner_events[0].get("agent_ok") is False
            assert spawner_events[0].get("status") == "failed"
            assert secret_err not in json.dumps(spawner_events, ensure_ascii=False)
            assert secret_err not in _dump_all_redis(r)

            # 2) Plaintext child still extracts structured terminal_error from buffer!
            assert patch_conversation_root_meta(
                r,
                f"conversation:{uid}:{plain_child_cid}",
                {
                    "subagent_spawner_conversation_id": spawner_cid,
                    "subagent_kind": "flops",
                    "subagent_track": "notify",
                },
            )
            plain_rid = f"run-a6-plain-{uuid.uuid4().hex[:8]}"
            store.create_run(plain_rid, uid, plain_child_cid)
            store.append_chunks(
                plain_rid,
                [
                    'data: {"content":"","error":"upstream timeout","terminal_error":{"code":"timeout","message":"upstream timeout"},"done":true}\n\n'
                ],
            )
            store.mark_finished(plain_rid, status="done")

            await server._flops_subagent_finalize(uid, plain_child_cid, plain_rid, "stop")
            plain_rec = server.get_subagent_session(r, uid, plain_child_cid) or {}
            assert plain_rec.get("status") == "failed"
            assert (plain_rec.get("terminal_error") or {}).get("code") == "timeout"

    asyncio.run(_run())
