"""Unit and end-to-end tests for on-demand composer draft continuation."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from typing import Any

import pytest
import redis
from fastapi.testclient import TestClient

from agent.conversation_system import (
    draft_completion,
    protected_reply,
    reply_recommendations,
)
from agent.conversation_system.agent_run_crypto import AgentRunCrypto, active_agent_run_crypto
from agent.conversation_system.data import completions
from agent.conversation_system.message_crypto import encrypt_message_for_storage
from agent.conversation_system.store import patch_conversation_root_meta
from agent.crypto_system.crypto_context import get_active_kagent, get_active_kconv
from agent.identity_system.storage import _agent_record_key
from agent.llm_system import request_capture
from flops_agent.crypto import aes_gcm_decrypt, aes_gcm_encrypt, encrypt_with_transport_pub
from flops_agent.entities.contracts import FinishStreamChunk, ToolCallStreamChunk
from infra import redis_clients, sqlite


# ── Pure unit tests: prompt, sanitization, parser ────────────────────────────


def test_parse_continuation_options_strict_single_and_no_templates() -> None:
    # Valid single continuation
    res = draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": ["这个报错的具体堆栈"]}, ensure_ascii=False),
        "帮我看看",
    )
    assert res == ["这个报错的具体堆栈"]

    # Built-in catalog templates are forbidden
    with pytest.raises(reply_recommendations.InvalidRecommendation):
        draft_completion.parse_continuation_options(
            json.dumps({"common_ids": ["continue"], "custom_replies": []}, ensure_ascii=False),
            "帮我",
        )
    with pytest.raises(reply_recommendations.InvalidRecommendation):
        draft_completion.parse_continuation_options(
            json.dumps({"common_ids": ["ok"], "custom_replies": ["续写"]}, ensure_ascii=False),
            "帮我",
        )

    # Shared recommend_replies schema allows 1-3 items: validate all 1-3 and slice to first `limit`
    sliced_two = draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": ["选项一", "选项二"]}, ensure_ascii=False),
        "请",
        max_options=1,
    )
    assert sliced_two == ["选项一"]

    sliced_three = draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": ["选项一", "选项二", "选项三"]}, ensure_ascii=False),
        "请",
        max_options=1,
    )
    assert sliced_three == ["选项一"]

    # Every candidate in 1-3 is still validated before slicing (fail closed on illegal tail item!)
    with pytest.raises(draft_completion.InvalidContinuationOutput) as exc_sec:
        draft_completion.parse_continuation_options(
            json.dumps(
                {"common_ids": [], "custom_replies": ["选项一", "sk-proj-1234567890abcdefghij12345"]},
                ensure_ascii=False,
            ),
            "请",
            max_options=1,
        )
    assert exc_sec.value.reason == "length_or_secret_guard"

    # 0 or >3 candidates still fails closed with fixed enum reason
    with pytest.raises(draft_completion.InvalidContinuationOutput) as exc_zero:
        draft_completion.parse_continuation_options(
            json.dumps({"common_ids": [], "custom_replies": []}, ensure_ascii=False),
            "请",
            max_options=1,
        )
    assert exc_zero.value.reason == "count_out_of_range"

    with pytest.raises(draft_completion.InvalidContinuationOutput) as exc_four:
        draft_completion.parse_continuation_options(
            json.dumps({"common_ids": [], "custom_replies": ["一", "二", "三", "四"]}, ensure_ascii=False),
            "请",
            max_options=1,
        )
    assert exc_four.value.reason == "count_out_of_range"

    # Multi-option mode (max_options=3) succeeds
    multi = draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": ["选项一", "选项二"]}, ensure_ascii=False),
        "请",
        max_options=3,
    )
    assert multi == ["选项一", "选项二"]


def test_parse_continuation_exact_prefix_dedup_and_spacing() -> None:
    # Exact CJK prefix repeated -> stripped
    assert draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": ["帮我看看这个报错"]}, ensure_ascii=False),
        "帮我看看",
    ) == ["这个报错"]

    # Exact English prefix repeated without trailing space -> leading space preserved!
    assert draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": ["Please check the server logs"]}, ensure_ascii=False),
        "Please check",
    ) == [" the server logs"]

    # Model returns leading space directly when draft has no trailing space -> preserved!
    assert draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": [" the server logs  "]}, ensure_ascii=False),
        "Please check",
    ) == [" the server logs"]

    # Draft already ends with space -> no double space
    assert draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": ["Please check the server logs"]}, ensure_ascii=False),
        "Please check ",
    ) == ["the server logs"]
    assert draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": [" the server logs"]}, ensure_ascii=False),
        "Please check ",
    ) == ["the server logs"]

    # Path continuation starting with '/' is allowed
    assert draft_completion.parse_continuation_options(
        json.dumps({"common_ids": [], "custom_replies": ["/agent/server.py"]}, ensure_ascii=False),
        "请查看 backend",
    ) == ["/agent/server.py"]

    # Exact echo with nothing left -> invalid
    with pytest.raises(reply_recommendations.InvalidRecommendation):
        draft_completion.parse_continuation_options(
            json.dumps({"common_ids": [], "custom_replies": ["帮我看看"]}, ensure_ascii=False),
            "帮我看看",
        )


def test_parse_continuation_rejects_control_chars_and_secrets() -> None:
    with pytest.raises(reply_recommendations.InvalidRecommendation):
        draft_completion.parse_continuation_options(
            json.dumps({"common_ids": [], "custom_replies": ["第一行\n第二行"]}, ensure_ascii=False),
            "请",
        )
    with pytest.raises(reply_recommendations.InvalidRecommendation):
        draft_completion.parse_continuation_options(
            json.dumps({"common_ids": [], "custom_replies": ["sk-proj-1234567890abcdefghij12345"]}, ensure_ascii=False),
            "key is ",
        )


def test_prompt_excludes_catalog_and_sanitizes_metadata() -> None:
    refs, atts = draft_completion.sanitize_draft_context(
        [{"mention": "@notes.md\nsecret", "title": "notes", "kind": "file", "content_md": "SHOULD_NOT_APPEAR"}],
        [{"name": "shot.png", "kind": "image", "mimeType": "image/png", "cosUrl": "https://secret"}],
    )
    assert refs == [{"mention": "@notes.mdsecret", "title": "notes", "kind": "file"}]
    assert atts == [{"name": "shot.png", "kind": "image", "mime_type": "image/png"}]

    prompt = draft_completion.build_continuation_task_prompt(
        "帮我分析一下",
        max_options=1,
        draft_refs=refs,
        draft_attachments=atts,
    )
    assert reply_recommendations.TOOL_NAME in prompt
    assert "common_ids MUST be an empty array []" in prompt
    assert "catalog v" not in prompt.lower()
    assert "commit_push_sync" not in prompt
    assert '"帮我分析一下"' in prompt
    assert "SHOULD_NOT_APPEAR" not in prompt
    assert "https://secret" not in prompt


# ── End-to-end integration tests with isolated SQLite + Redis ────────────────


def _seed_conversation(
    uid: str,
    cid: str,
    *,
    encrypted: bool = False,
    k_conv: bytes | None = None,
    bound_agent_id: str | None = None,
    agent_encrypted: bool = False,
    k_agent: bytes | None = None,
    binding_rev: str = "bind-1",
    key_rev: str = "key-1",
    soul_text: str = "SYNTHETIC_AGENT_SOUL_MARKER",
    messages: list[dict[str, Any]] | None = None,
) -> None:
    backing = redis_clients.redis_client_user
    assert backing is not None
    completions.init_schema()
    conn = sqlite.get_conn()
    now = time.time()

    meta: dict[str, Any] = {
        "id": cid,
        "user_id": uid,
        "title": "synthetic-conv",
        "encrypted": encrypted,
        "model": "deepseek/synthetic",
    }
    if bound_agent_id:
        meta["bound_agent_id"] = bound_agent_id
        meta["agent_binding_revision"] = binding_rev
        if agent_encrypted:
            assert k_agent is not None
            soul_ct = base64.b64encode(
                aes_gcm_encrypt(json.dumps(soul_text, ensure_ascii=False).encode(), k_agent)
            ).decode("ascii")
            backing.set(
                _agent_record_key(uid, bound_agent_id),
                json.dumps({
                    "agent_id": bound_agent_id,
                    "encrypted": True,
                    "k_agent_blob": "synthetic-agent-blob",
                    "key_revision": key_rev,
                    "soul_ciphertext": soul_ct,
                    "created_at": "synthetic",
                }),
            )
        else:
            backing.set(
                _agent_record_key(uid, bound_agent_id),
                json.dumps({
                    "agent_id": bound_agent_id,
                    "encrypted": False,
                    "soul": soul_text,
                    "created_at": "synthetic",
                }),
            )

    conn.execute(
        "INSERT INTO conversations(id, user_id, title, encrypted, meta_json, created_at, updated_at, history_rev) VALUES(?,?,?,?,?,?,?,NULL)",
        (cid, uid, "synthetic-conv", int(encrypted), json.dumps(meta, ensure_ascii=False), now, now),
    )
    backing.set(f"conversation:{uid}:{cid}", json.dumps(meta, ensure_ascii=False))

    seed_msgs = messages if messages is not None else [
        {"msg_id": "m-u1", "role": "user", "content": "请帮我排查 502 错误", "run_id": None},
        {"msg_id": "m-a1", "role": "assistant", "content": "我看到 Nginx 上游超时了，你想看日志还是改配置？", "run_id": "run-1"},
    ]
    for idx, msg in enumerate(seed_msgs):
        row = {
            "_msg_id": msg["msg_id"],
            "role": msg["role"],
            "content": msg["content"],
            "run_id": msg.get("run_id"),
            "user_id": uid,
            "conversation_id": cid,
        }
        content: str | None = msg["content"]
        content_ct: str | None = None
        metadata: dict[str, Any] = {}
        if encrypted:
            assert k_conv is not None
            enc = encrypt_message_for_storage(row, k_conv)
            content = None
            content_ct = enc["content_ciphertext"]
        elif bound_agent_id and agent_encrypted and msg["role"] == "assistant" and msg.get("run_id"):
            assert k_agent is not None
            from agent.identity_system.storage import get_agent_key_revision
            real_key_rev = get_agent_key_revision(backing, uid, bound_agent_id)
            auth = protected_reply.RunAuthorization(uid, cid, (bound_agent_id, binding_rev, real_key_rev))
            crypto = AgentRunCrypto(auth, msg["run_id"], k_agent)
            sealed = crypto.seal(row)
            content = None
            content_ct = sealed["content_ciphertext"]
            metadata = sealed["metadata"]
        conn.execute(
            """
            INSERT INTO messages(
                msg_id, conversation_id, user_id, role, content, content_ciphertext,
                metadata_json, run_id, msg_index, created_at, is_meta, is_canonical
            ) VALUES(?,?,?,?,?,?,?,?,?,?,0,1)
            """,
            (
                msg["msg_id"], cid, uid, msg["role"], content, content_ct,
                json.dumps(metadata, ensure_ascii=False) if metadata else None,
                msg.get("run_id"), idx, now + idx,
            ),
        )
    conn.commit()


def _wrap_wire(server_mod: Any, raw_key: bytes) -> str:
    return base64.b64encode(encrypt_with_transport_pub(server_mod.TRANSPORT_KEY, raw_key)).decode("ascii")


class _CaptureFakeLLM:
    def __init__(self, reply_text: str, *, delay: float = 0.0, on_start: Any = None) -> None:
        self.reply_text = reply_text
        self.delay = delay
        self.on_start = on_start
        self.requests: list[dict[str, Any]] = []
        self.cancelled_count = 0

    async def acompletion(self, **request: Any) -> Any:
        self.requests.append(request)
        if self.on_start is not None:
            self.on_start(request)
        reply_text = self.reply_text
        delay = self.delay

        async def _stream() -> Any:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                yield ToolCallStreamChunk(
                    index=0,
                    id="call-cont-1",
                    name=reply_recommendations.TOOL_NAME,
                    arguments_delta=json.dumps(
                        {"common_ids": [], "custom_replies": [reply_text]},
                        ensure_ascii=False,
                    ),
                )
                yield FinishStreamChunk("tool_calls", {"prompt_tokens": 42, "completion_tokens": 9, "total_tokens": 51})
            except asyncio.CancelledError:
                self.cancelled_count += 1
                raise

        return _stream()


def _setup_server(monkeypatch: pytest.MonkeyPatch, uid: str, fake_llm: Any) -> tuple[Any, Any]:
    import server
    from agent.llm_system import user_provider_keys
    from agent.tools import chat_dispatch
    from subsystems.auth_system.current_user import get_current_user_id

    backing = redis.Redis(db=7)
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _: None)
    monkeypatch.setattr(server, "_suggest_conversation_title_sync", lambda *a, **kw: (False, "", None))
    monkeypatch.setattr(server.app.state, "redis_user", backing, raising=False)
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: uid)
    monkeypatch.setitem(server.app.dependency_overrides, get_current_user_id, lambda: uid)
    server.startup_event()
    monkeypatch.setattr(server, "redis_client_user", backing)
    monkeypatch.setattr(redis_clients, "redis_client_user", backing)
    monkeypatch.setattr(chat_dispatch, "_llm_stream_client", fake_llm)
    monkeypatch.setattr(server.runtime, "llm", fake_llm)
    user_provider_keys.set_user_provider_key(uid, "deepseek", "sk-synthetic-draft-test")
    return server, backing


def test_endpoint_ordinary_conversation_context_no_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    uid = "test-user-draft-ord"
    cid = "conv-draft-ord-1"
    fake_llm = _CaptureFakeLLM("先帮我看日志里的具体报错")
    server, _backing = _setup_server(monkeypatch, uid, fake_llm)
    _seed_conversation(uid, cid, bound_agent_id="agent-ord", agent_encrypted=False, soul_text="ORDINARY_SOUL_999")

    secret_draft = "先帮我看"
    caplog.set_level(logging.INFO)
    tc = TestClient(server.app)
    resp = tc.post(
        f"/api/conversations/{cid}/reply-continuation",
        json={
            "draft_text": secret_draft,
            "draft_refs": [{"mention": "@nginx.conf", "title": "nginx.conf", "kind": "file"}],
            "draft_attachments": [{"name": "error.png", "kind": "image", "mime_type": "image/png"}],
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    data = resp.json()
    assert data["conversation_id"] == cid
    assert data["encrypted"] is False
    assert data["protected"] is False
    # Exact prefix "先帮我看" stripped from model reply!
    assert data["options"] == ["日志里的具体报错"]
    assert data["tail_id"].startswith("m-a1:run-1:")

    # Verify model received original agent SOUL, conversation history, TOOL_SCHEMA, and task at tail
    assert len(fake_llm.requests) == 1
    req = fake_llm.requests[0]
    assert req["no-log"] is True
    assert request_capture.CAPTURE_KWARG not in req
    assert any(t.get("function", {}).get("name") == reply_recommendations.TOOL_NAME for t in req["tools"])
    msgs = req["messages"]
    assert msgs[0]["role"] == "system" and "ORDINARY_SOUL_999" in msgs[0]["content"]
    assert any(m["role"] == "assistant" and "Nginx 上游超时" in str(m.get("content")) for m in msgs)
    assert msgs[-1]["role"] == "user"
    assert '"先帮我看"' in msgs[-1]["content"]
    assert "@nginx.conf" in msgs[-1]["content"]
    assert "error.png" in msgs[-1]["content"]
    assert "common_ids MUST be an empty array []" in msgs[-1]["content"]

    # Zero side effects in DB & no plaintext draft in logs
    conn = sqlite.get_conn()
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=?", (cid,)).fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM conversation_reply_recommendations WHERE conversation_id=?", (cid,)).fetchone()[0] == 0
    assert not protected_reply.store().has_active_offers(uid, cid)
    for rec in caplog.records:
        assert secret_draft not in rec.getMessage()
        assert "日志里的具体报错" not in rec.getMessage()


def test_endpoint_e2ee_encrypted_conversation_requires_key_and_seals_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = "test-user-draft-e2ee"
    cid = "conv-draft-e2ee-1"
    k_conv = os.urandom(32)
    fake_llm = _CaptureFakeLLM("确认一下发布清单")
    server, _backing = _setup_server(monkeypatch, uid, fake_llm)
    _seed_conversation(
        uid,
        cid,
        encrypted=True,
        k_conv=k_conv,
        messages=[
            {"msg_id": "em-u1", "role": "user", "content": "机密部署代号 ALPHA-77", "run_id": None},
            {"msg_id": "em-a1", "role": "assistant", "content": "已确认 ALPHA-77 的发布窗口。", "run_id": "run-e1"},
        ],
    )
    tc = TestClient(server.app)

    # Missing k_conv_wire fails closed with 400
    r_missing = tc.post(f"/api/conversations/{cid}/reply-continuation", json={"draft_text": "帮我"})
    assert r_missing.status_code == 400
    assert len(fake_llm.requests) == 0

    # Valid k_conv_wire decrypts context and returns K_conv-sealed ciphertext (no plaintext options!)
    r_ok = tc.post(
        f"/api/conversations/{cid}/reply-continuation",
        json={"draft_text": "帮我", "k_conv_wire": _wrap_wire(server, k_conv)},
    )
    assert r_ok.status_code == 200
    payload = r_ok.json()
    assert payload["encrypted"] is True
    assert payload["protected"] is False
    assert "options" not in payload
    assert isinstance(payload["ciphertext"], str)

    # Verify model actually received decrypted history
    assert any("ALPHA-77" in str(m.get("content")) for m in fake_llm.requests[0]["messages"])

    # Client opens ciphertext with K_conv
    opened = json.loads(aes_gcm_decrypt(base64.b64decode(payload["ciphertext"]), k_conv))
    assert opened["conversation_id"] == cid
    assert opened["tail_id"] == payload["tail_id"]
    assert opened["options"] == ["确认一下发布清单"]
    # Request-scoped key cleared after request
    assert get_active_kconv() is None


def test_endpoint_protected_encrypted_agent_seals_and_checks_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uid = "test-user-draft-prot"
    cid = "conv-draft-prot-1"
    aid = "agent-prot-1"
    k_agent = os.urandom(32)
    fake_llm = _CaptureFakeLLM("先处理第一个")
    server, backing = _setup_server(monkeypatch, uid, fake_llm)
    _seed_conversation(
        uid,
        cid,
        encrypted=False,
        bound_agent_id=aid,
        agent_encrypted=True,
        k_agent=k_agent,
        soul_text="SECRET_AGENT_PERSONA_XYZ",
        messages=[
            {"msg_id": "pm-u1", "role": "user", "content": "今天计划是什么", "run_id": None},
            {"msg_id": "pm-a1", "role": "assistant", "content": "PROTECTED_ASSISTANT_REPLY_42", "run_id": "run-p1"},
        ],
    )
    tc = TestClient(server.app)

    # Missing k_agent_wire -> 400
    assert tc.post(f"/api/conversations/{cid}/reply-continuation", json={"draft_text": "好的，"}).status_code == 400

    # Valid k_agent_wire -> model sees decrypted agent soul & decrypted protected assistant reply
    resp = tc.post(
        f"/api/conversations/{cid}/reply-continuation",
        json={"draft_text": "好的，", "k_agent_wire": _wrap_wire(server, k_agent)},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["protected"] is True
    assert "options" not in body
    assert isinstance(body["ciphertext"], str)
    assert body["scope"]["agent_id"] == aid

    msgs = fake_llm.requests[0]["messages"]
    assert "SECRET_AGENT_PERSONA_XYZ" in msgs[0]["content"]
    assert any("PROTECTED_ASSISTANT_REPLY_42" in str(m.get("content")) for m in msgs)

    opened = draft_completion.open_protected_continuation(
        k_agent,
        body["scope"],
        tail_id=body["tail_id"],
        request_id=body["request_id"],
        ciphertext=body["ciphertext"],
    )
    assert opened == ["先处理第一个"]
    # Tampered tail_id cannot decrypt/verify
    assert draft_completion.open_protected_continuation(
        k_agent,
        body["scope"],
        tail_id="tampered",
        request_id=body["request_id"],
        ciphertext=body["ciphertext"],
    ) is None
    assert get_active_kagent() is None
    assert active_agent_run_crypto.get() is None

    # Mid-flight agent revocation fails closed with 409!
    def _revoke_mid_flight(_req: Any) -> None:
        patch_conversation_root_meta(
            backing,
            f"conversation:{uid}:{cid}",
            {"agent_binding_revision": "bind-rotated-2"},
        )

    revoked_llm = _CaptureFakeLLM("不应返回", delay=0.45, on_start=_revoke_mid_flight)
    monkeypatch.setattr(server.runtime, "llm", revoked_llm)
    r_rev = tc.post(
        f"/api/conversations/{cid}/reply-continuation",
        json={"draft_text": "好的，", "k_agent_wire": _wrap_wire(server, k_agent)},
    )
    assert r_rev.status_code == 409
    assert "options" not in r_rev.json()
    assert "ciphertext" not in r_rev.json()


def test_endpoint_guards_cross_user_active_run_and_concurrent_supersede(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from subsystems.auth_system.current_user import get_current_user_id

    uid = "test-user-draft-conc"
    other_uid = "test-user-draft-other"
    cid = "conv-draft-conc-1"
    fake_llm = _CaptureFakeLLM("续写内容")
    server, backing = _setup_server(monkeypatch, uid, fake_llm)
    _seed_conversation(uid, cid)

    # Cross-user access -> 404
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: other_uid)
    monkeypatch.setitem(server.app.dependency_overrides, get_current_user_id, lambda: other_uid)
    tc = TestClient(server.app)
    assert tc.post(f"/api/conversations/{cid}/reply-continuation", json={"draft_text": "测试"}).status_code == 404

    # Active run -> 409
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: uid)
    monkeypatch.setitem(server.app.dependency_overrides, get_current_user_id, lambda: uid)
    patch_conversation_root_meta(backing, f"conversation:{uid}:{cid}", {"active_chat_v2_run_id": "run-active"})
    assert tc.post(f"/api/conversations/{cid}/reply-continuation", json={"draft_text": "测试"}).status_code == 409
    patch_conversation_root_meta(backing, f"conversation:{uid}:{cid}", {"active_chat_v2_run_id": None})

    # Concurrent second request for same (uid, cid) cancels the first in-flight task
    slow_llm = _CaptureFakeLLM("后发结果", delay=0.5)
    monkeypatch.setattr(server.runtime, "llm", slow_llm)

    async def _race() -> tuple[Any, Any]:
        first = asyncio.create_task(
            draft_completion.generate_draft_continuation(
                runtime=server.runtime,
                redis=backing,
                user_id=uid,
                conversation_id=cid,
                draft_text="第一个草稿",
            )
        )
        await asyncio.sleep(0.08)
        second = asyncio.create_task(
            draft_completion.generate_draft_continuation(
                runtime=server.runtime,
                redis=backing,
                user_id=uid,
                conversation_id=cid,
                draft_text="第二个草稿",
            )
        )
        r1 = await asyncio.gather(first, return_exceptions=True)
        r2 = await second
        return r1[0], r2

    res1, res2 = asyncio.run(_race())
    assert isinstance(res1, asyncio.CancelledError)
    assert res2["options"] == ["后发结果"]
    assert slow_llm.cancelled_count >= 1


def test_endpoint_slices_multi_candidate_and_logs_enum_reason_without_plaintext(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    uid = "test-user-draft-enum-log"
    cid = "conv-draft-enum-log-1"

    class _RawArgsFakeLLM:
        def __init__(self, args_payload: dict[str, Any]) -> None:
            self._args = json.dumps(args_payload, ensure_ascii=False)

        async def acompletion(self, **kwargs: Any) -> Any:
            async def _gen() -> Any:
                yield ToolCallStreamChunk(
                    index=0,
                    id="call_enum_1",
                    name=reply_recommendations.TOOL_NAME,
                    arguments_delta=self._args,
                )
                yield FinishStreamChunk(reason="tool_calls", usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
            return _gen()

    # 1. Model returns 3 valid candidates under max_options=1 -> sliced cleanly to first 1
    llm_multi = _RawArgsFakeLLM({"common_ids": [], "custom_replies": ["主候选续写", "备选二", "备选三"]})
    server, _ = _setup_server(monkeypatch, uid, llm_multi)
    _seed_conversation(uid, cid)
    tc = TestClient(server.app)

    caplog.set_level(logging.INFO, logger=draft_completion.logger.name)
    caplog.clear()
    r_ok = tc.post(
        f"/api/conversations/{cid}/reply-continuation",
        json={"draft_text": "SECRET_DRAFT_ALPHA", "max_options": 1},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["options"] == ["主候选续写"]
    ok_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "outcome=ready" in ok_logs
    assert "reject_reason=none" in ok_logs
    assert "SECRET_DRAFT_ALPHA" not in ok_logs
    assert "主候选续写" not in ok_logs

    # 2. Invalid output (template forbidden) -> empty options + enum reject_reason logged, zero plaintext!
    llm_bad = _RawArgsFakeLLM({"common_ids": ["continue"], "custom_replies": ["SECRET_BAD_CANDIDATE"]})
    monkeypatch.setattr(server.runtime, "llm", llm_bad)
    caplog.clear()
    r_bad = tc.post(
        f"/api/conversations/{cid}/reply-continuation",
        json={"draft_text": "SECRET_DRAFT_BETA", "max_options": 1},
    )
    assert r_bad.status_code == 200
    assert r_bad.json()["options"] == []
    bad_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "outcome=invalid_output" in bad_logs
    assert "reject_reason=templates_forbidden" in bad_logs
    assert "SECRET_DRAFT_BETA" not in bad_logs
    assert "SECRET_BAD_CANDIDATE" not in bad_logs
