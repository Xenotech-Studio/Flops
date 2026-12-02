"""引用身份、加密与授权回归；仅使用根 conftest 的临时 SQLite/Redis。"""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from redis import Redis

from agent.conversation_system import conversation_refs as refs, conversation_grants as grants
from agent.conversation_system.chatv2_state_impl import ChatV2RunStore
from agent.conversation_system.data import conversation as conversations, message as messages, hybrid_store
from agent.conversation_system.message_crypto import encrypt_message_for_storage, decrypt_message_for_use
from agent.conversation_system.message_normalize import _extract_flops_refs_from_request_body, _format_flops_refs_is_meta_content
from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
from infra import redis_clients
from infra.sqlite import get_conn

CURRENT_KEY, TARGET_KEY = b"c" * 32, b"t" * 32


def pointer(cid, *, msg=None, run=None):
    source = {"conversation_id": cid, "encrypted": False}
    if msg is not None or run is not None:
        source.update(message_role="user" if msg is not None else "assistant")
        source.update({"msg_id": msg} if msg is not None else {"run_id": run})
    return {"kind": "conversation_message" if msg is not None or run is not None else "conversation_full",
            "source": source, "title": "客户端私密标题", "content_md": "不能保存的私密预览", "mention_text": "@私密标题"}


@pytest.fixture
def env(monkeypatch):
    conversations.init_schema()
    messages.init_schema()
    r = Redis(db=7, decode_responses=True)
    monkeypatch.setattr(redis_clients, "redis_client_user", r)
    uid = "test-conversation-ref-" + uuid.uuid4().hex
    def create(cid=None, *, key=None, owner=None, **extra):
        cid = cid or uuid.uuid4().hex
        row = {"id": cid, "user_id": owner or uid, "title": "目标对话", "encrypted": key is not None,
               "meta": extra}
        if key is not None:
            row["title"] = "加密对话"
            row["title_ciphertext"] = grants.encrypt_value("私密目标标题", key)
        conversations.save_conversation(row)
        r.set(f"conversation:{owner or uid}:{cid}", json.dumps({**row, **extra}))
        return cid
    current, target = create(key=CURRENT_KEY), create(key=TARGET_KEY)
    def save(cid, mid, index, *, key=None, **body):
        message = {"conversation_id": cid, "user_id": uid, "_msg_id": mid, "_msg_index": index,
                   "role": "user", "content": "正文", **body}
        messages.save_message(encrypt_message_for_storage(message, key) if key else message)
        return message
    def prepare(raw, credentials=True, current_id=None, key=CURRENT_KEY):
        wire = [{"conversation_id": target, "target_k_conv_wire": base64.b64encode(TARGET_KEY).decode()}] if credentials else []
        return refs.prepare_refs(r, uid, current_id or current, key,
                                 _extract_flops_refs_from_request_body({"flops_refs": raw}), wire, lambda blob: blob)
    return SimpleNamespace(r=r, uid=uid, current=current, target=target, create=create, save=save, prepare=prepare)


def test_encrypted_target_rejected_in_plain_current_and_cross_owner_hidden(env):
    plain = env.create()
    with pytest.raises(refs.RefError) as exc:
        env.prepare([pointer(env.target)], current_id=plain, key=None)
    assert exc.value.code == "encrypted_ref_requires_encrypted_conversation"
    other = env.create(owner="test-other-owner")
    with pytest.raises(refs.RefError) as exc:
        env.prepare([pointer(other)], credentials=False)
    assert exc.value.code == "conversation_unavailable"
    assert "authorized_conversations_ciphertext" not in conversations.get_conversation(plain)["meta"]


def test_credentials_are_scoped_to_submitted_refs_and_key_is_verified(env):
    with pytest.raises(refs.RefError) as exc:
        env.prepare([])
    assert exc.value.code == "invalid_credentials"
    raw = refs.normalize_ref(pointer(env.target))
    with pytest.raises(refs.RefError) as exc:
        refs.prepare_refs(env.r, env.uid, env.current, CURRENT_KEY, [raw],
                          [{"conversation_id": env.target, "target_k_conv_wire": base64.b64encode(b"w" * 32).decode()}], lambda x: x)
    assert exc.value.code == "credential_invalid"
    assert grants.credential_map(grants.authoritative_meta(env.r, env.uid, env.current), CURRENT_KEY) == {}


@pytest.fixture
def server_env(env, monkeypatch):
    import server
    monkeypatch.setattr(server, "redis_client_user", env.r)
    monkeypatch.setattr(server, "_conversation_store", server._RedisConversationStore(env.r))
    monkeypatch.setattr(server, "_chat_v2_get_run", AsyncMock(return_value=None))
    monkeypatch.setattr(server, "_get_pending_user_interaction", lambda *args: None)
    monkeypatch.setattr(server, "apply_flowdoc_auth_meta", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "apply_client_context_meta", lambda *args, **kwargs: None)
    return server


def subagent_read(server, env, session_id=None, **arguments):
    return asyncio.run(server._execute_flops_subagent(
        function_name="subagent_get_session",
        arguments={"agent_type": "flops", "session_id": session_id or env.target, **arguments},
        user_id=env.uid, conversation_id=env.current,
    ))


def test_subagent_view_auth_gates_preserve_ownership_and_encrypted_title(env, server_env, monkeypatch):
    server = server_env
    env.save(env.target, "private", 0, key=TARGET_KEY, content="private needle")
    env.save(env.target, "wrong-owner-row", 1, key=TARGET_KEY, user_id="test-other-subagent-view",
             content="foreign needle")
    broadcasts = AsyncMock()
    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", broadcasts)
    monkeypatch.setattr(server, "_get_encrypted_child_kconv", lambda *args: None)
    monkeypatch.setattr(server, "_keystash", SimpleNamespace(take=lambda *args: None))

    args = {"mode": "grep", "keyword": "needle"}
    root_key = f"conversation:{env.uid}:{env.target}"
    env.r.set(root_key, json.dumps({**json.loads(env.r.get(root_key)), "encrypted": False}))
    denied = subagent_read(server, env, **args)
    assert denied["status"] == "needs_authorization" and "matched" not in denied and "title" not in denied
    expired = subagent_read(server, env, __resume_no_new_request=True, **args)
    assert expired["status"] == "authorization_expired" and "blocks" not in expired
    other = env.create(owner="test-other-subagent-view", key=TARGET_KEY)
    # A forged/stale Redis root must still fail the SQLite owner check.
    env.r.set(f"conversation:{env.uid}:{other}", "{}")
    foreign = subagent_read(server, env, other, **args)
    assert foreign["status"] == "conversation_unavailable" and "matched" not in foreign
    assert broadcasts.await_count == 1

    token = set_active_kconv(CURRENT_KEY)
    try:
        env.prepare([pointer(env.target)])
        authorized = subagent_read(server, env, **args)
        assert authorized["matched"] == 1 and authorized["total_blocks"] == 1
        assert authorized["title"] == "加密对话" and "foreign needle" not in json.dumps(authorized)
        assert authorized["blocks"][0]["messages"][0]["content"] == "private needle"
        invalid = set_active_kconv(b"x" * 32)
        try:
            lost = subagent_read(server, env, **args)
            assert lost["status"] == "credential_invalid" and "matched" not in lost
        finally:
            clear_active_kconv(invalid)
        assert broadcasts.await_count == 1
    finally:
        clear_active_kconv(token)


