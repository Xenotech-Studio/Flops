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


@pytest.mark.parametrize("enabled", [False, True])
def test_pointer_has_no_preview_or_secret_title_under_either_write_gate(env, monkeypatch, enabled):
    from agent.conversation_system import message_crypto
    monkeypatch.setattr(message_crypto, "FLOPS_REFS_ENCRYPTION_WRITES_ENABLED", enabled)
    normalized, patch = env.prepare([pointer(env.target)])
    ref = normalized[0]
    assert ref["source"]["encrypted"] is True
    assert ref["title"] == "加密对话" and ref["content_md"] == "" and ref["char_count"] == 0
    stored = encrypt_message_for_storage({"role": "user", "content": "看引用", "metadata": {"flops_refs": normalized}}, CURRENT_KEY)
    assert ("flops_refs_ciphertext" in stored["metadata"]) == enabled
    assert "私密" not in json.dumps(stored, ensure_ascii=False)
    assert decrypt_message_for_use(stored, CURRENT_KEY)["metadata"]["flops_refs"] == normalized
    assert grants.grant_key(patch, CURRENT_KEY, env.target, "read") == TARGET_KEY
    assert grants.grant_key(patch, CURRENT_KEY, env.target, "send") is None
    assert base64.b64encode(TARGET_KEY).decode() not in json.dumps(patch)
    assert "subagent_get_session" in _format_flops_refs_is_meta_content(normalized)


def test_message_follows_current_content_across_identity_reissue_and_never_reads_meta(env):
    env.save(env.target, "user-1", 0, key=TARGET_KEY, content="旧内容")
    normalized, _ = env.prepare([pointer(env.target, msg="user-1")])
    # An edit is stored under a new id (identity invariant); the old id records its successor.
    env.save(env.target, "user-1-edited", 0, key=TARGET_KEY, content="编辑后的当前内容")
    messages.relink_parent(env.target, "user-1", "user-1-edited")
    result = refs.resolve_ref(env.r, env.uid, env.current, CURRENT_KEY, normalized[0])
    assert result["messages"][0]["content"] == "编辑后的当前内容"
    assert result["messages"][0]["_msg_id"] == "user-1-edited"
    env.save(env.target, "user-2", 0, key=TARGET_KEY, content="重答丢弃后的另一条")   # discard, no successor
    replaced = refs.resolve_ref(env.r, env.uid, env.current, CURRENT_KEY, normalized[0])
    assert replaced["success"] is False and replaced["status"] == "message_replaced"
    env.save(env.target, "meta", 1, key=TARGET_KEY, isMeta=True)
    with pytest.raises(refs.RefError) as exc:
        env.prepare([pointer(env.target, msg="meta")])
    assert exc.value.code == "invalid_ref"


def test_completed_work_aggregates_assistants_and_legacy_tools_without_guessing(env):
    env.save(env.target, "u", 0, key=TARGET_KEY)
    env.save(env.target, "a1", 1, key=TARGET_KEY, role="assistant", run_id="work-1", content="计划",
             tool_calls=[{"id": "call-1", "type": "function", "function": {"name": "read", "arguments": "{}"}}])
    env.save(env.target, "t1", 2, key=TARGET_KEY, role="tool", tool_call_id="call-1", _parent_msg_id="unrelated", content="工具结果")
    env.save(env.target, "noise", 3, key=TARGET_KEY, role="tool", tool_call_id="other", content="不属于这个 run")
    env.save(env.target, "a2", 4, key=TARGET_KEY, role="assistant", run_id="work-1", content="结论" * 6000)
    env.save(env.target, "a3", 5, key=TARGET_KEY, role="assistant", run_id="work-2", content="下一轮")
    env.save(env.target, "reused-call", 6, key=TARGET_KEY, role="tool", tool_call_id="call-1", content="其它轮的旧格式工具结果")
    env.save(env.target, "other-run", 7, key=TARGET_KEY, role="tool", run_id="work-2", tool_call_id="call-1", content="其它轮的新格式工具结果")
    ref = env.prepare([pointer(env.target, run="work-1")])[0][0]
    result = refs.resolve_ref(env.r, env.uid, env.current, CURRENT_KEY, ref)
    assert [m["_msg_id"] for m in result["messages"]] == ["a1", "t1", "a2"]
    assert result["messages"][-1]["content"] == "结论" * 6000
    assert result["messages"][0]["tool_calls"][0]["id"] == "call-1"


def test_active_interrupted_and_suspended_work_is_not_quotable(env):
    run = "test-work-" + uuid.uuid4().hex
    env.save(env.target, "a", 0, key=TARGET_KEY, role="assistant", run_id=run)
    state = ChatV2RunStore(env.r)
    state.create_run(run, env.uid, env.target)
    for status in ("running", "interrupted_by_reload"):
        env.r.hset(f"chatv2:run:{run}:meta", "status", status)
        with pytest.raises(refs.RefError) as exc:
            env.prepare([pointer(env.target, run=run)])
        assert exc.value.code == "work_in_progress"
    state.mark_finished(run)
    root = f"conversation:{env.uid}:{env.target}"
    meta = json.loads(env.r.get(root))
    meta["pending_user_interaction"] = {"run_id": run}
    env.r.set(root, json.dumps(meta))
    with pytest.raises(refs.RefError) as exc:
        env.prepare([pointer(env.target, run=run)])
    assert exc.value.code == "work_in_progress"


def test_replaced_run_stays_replaced_and_legacy_without_run_is_unavailable(env):
    env.save(env.target, "old", 0, key=TARGET_KEY, role="assistant", run_id="old-run")
    ref = env.prepare([pointer(env.target, run="old-run")])[0][0]
    get_conn().execute("UPDATE messages SET is_canonical=0 WHERE conversation_id=?", (env.target,))
    env.save(env.target, "new", 0, key=TARGET_KEY, role="assistant", run_id="new-run", content="不能自动读这个")
    result = refs.resolve_ref(env.r, env.uid, env.current, CURRENT_KEY, ref)
    assert result == {"success": False, "status": "work_replaced", "error": "原工作已被替换"}
    env.save(env.target, "legacy", 1, key=TARGET_KEY, role="assistant")
    assert refs.resolve_ref(env.r, env.uid, env.current, CURRENT_KEY, pointer(env.target, run="guessed"))["status"] == "anchor_unavailable"


@pytest.mark.parametrize("source", [
    {}, {"conversation_id": "t", "message_role": "assistant", "msg_id": "u"},
    {"conversation_id": "t", "message_role": "user", "msg_id": "u", "run_id": "r"},
    {"conversation_id": "t", "message_role": "tool", "msg_id": "u"},
])
def test_new_kinds_reject_malformed_anchors(source):
    with pytest.raises(refs.RefError):
        _extract_flops_refs_from_request_body({"flops_refs": [{"kind": "conversation_message", "source": source}]})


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


def test_broken_existing_map_not_overwritten_and_storage_failure_rejects(env, monkeypatch):
    conversations.update_conversation_grants(env.current, env.uid, lambda _: {"authorized_conversations_ciphertext": "broken"})
    before = conversations.get_conversation(env.current)["meta"]
    with pytest.raises(refs.RefError) as exc:
        env.prepare([pointer(env.target)])
    assert exc.value.code == "credential_persistence_failed"
    assert conversations.get_conversation(env.current)["meta"] == before
    def fail(*args, **kwargs):
        raise RuntimeError("SQLite unavailable")
    monkeypatch.setattr(conversations, "update_conversation_grants", fail)
    with pytest.raises(refs.RefError) as exc:
        env.prepare([pointer(env.target)])
    assert exc.value.status_code == 503


def test_parallel_grants_and_stale_saves_preserve_keys_and_scopes(env):
    stale = conversations.get_conversation(env.current)
    targets = {"test-target-" + str(i): bytes([i + 1]) * 32 for i in range(5)}
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(grants.persist_grants, env.r, env.uid, env.current, CURRENT_KEY, {cid: key}) for cid, key in targets.items()]
        for future in futures:
            future.result()
    hybrid_store.save_conversation(stale)
    meta = grants.authoritative_meta(env.r, env.uid, env.current)
    for cid, key in targets.items():
        assert grants.grant_key(meta, CURRENT_KEY, cid) == key
        assert grants.grant_key(meta, CURRENT_KEY, cid, "send") is None


def test_legacy_full_grant_preserved_and_explicit_send_can_upgrade_read(env):
    legacy = {"authorized_conversations_ciphertext": grants.encrypt_value({env.target: base64.b64encode(TARGET_KEY).decode()}, CURRENT_KEY)}
    conversations.update_conversation_grants(env.current, env.uid, lambda _: legacy)
    env.prepare([pointer(env.target)])
    meta = grants.authoritative_meta(env.r, env.uid, env.current)
    assert grants.grant_key(meta, CURRENT_KEY, env.target, "send") == TARGET_KEY
    new_target = env.create(key=TARGET_KEY)
    grants.persist_grants(env.r, env.uid, env.current, CURRENT_KEY, {new_target: TARGET_KEY})
    grants.persist_grants(env.r, env.uid, env.current, CURRENT_KEY, {new_target: TARGET_KEY}, scope="send")
    assert grants.grant_key(grants.authoritative_meta(env.r, env.uid, env.current), CURRENT_KEY, new_target, "send") == TARGET_KEY


def test_deleted_target_and_lost_key_return_unavailable_states(env):
    ref = env.prepare([pointer(env.target)])[0][0]
    assert refs.resolve_ref(env.r, env.uid, env.current, b"wrong".ljust(32, b"x"), ref)["status"] == "credential_invalid"
    get_conn().execute("DELETE FROM conversations WHERE id=?", (env.target,))
    assert refs.resolve_ref(env.r, env.uid, env.current, CURRENT_KEY, ref)["status"] == "conversation_unavailable"


def test_fork_rewraps_only_retained_refs_without_retargeting(env, monkeypatch):
    from agent.conversation_system import fork
    normalized, _ = env.prepare([pointer(env.target)])
    parent_message = {"role": "user", "content": "引用", "metadata": {"flops_refs": normalized}}
    stored = encrypt_message_for_storage(parent_message, CURRENT_KEY, encrypt_refs=True)
    grants.persist_grants(env.r, env.uid, env.current, CURRENT_KEY, {"unrelated": b"u" * 32}, scope="send")
    monkeypatch.setattr(fork, "_read_source_messages_and_compactions", lambda *args: ([stored], []))
    writes = []
    monkeypatch.setattr(fork, "_write_new_conv_pipeline", lambda *args: writes.append(args))
    child_key = b"n" * 32
    fork.fork_conversation(env.r, env.uid, env.current, k_parent=CURRENT_KEY, k_child=child_key,
                          k_child_blob_b64="wrapped", new_title_ciphertext="encrypted-child-title",
                          wrapped_parent_kconv_b64="parent-wrapped", new_title_plain=None)
    child_meta, child_messages = writes[0][3], writes[0][4]
    assert grants.grant_key(child_meta, child_key, env.target) == TARGET_KEY
    assert grants.grant_key(child_meta, child_key, env.target, "send") is None
    assert "unrelated" not in grants.credential_map(child_meta, child_key)
    assert decrypt_message_for_use(child_messages[0], child_key)["metadata"]["flops_refs"] == normalized
    with pytest.raises(Exception):
        grants.credential_map(child_meta, CURRENT_KEY)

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


def request_body(env):
    from server import _wrap_kconv_wire
    return {"message": "引用内容", "device_id": "test-device",
            "flops_refs": [pointer(env.target)],
            "k_conv_wire": _wrap_kconv_wire(CURRENT_KEY),
            "flops_ref_credentials": [{"conversation_id": env.target,
                                      "target_k_conv_wire": _wrap_kconv_wire(TARGET_KEY)}]}


@pytest.mark.parametrize("edit", [False, True])
def test_real_chat_and_edit_persist_grants_before_history_and_strip_wire(env, server_env, monkeypatch, edit):
    server = server_env
    from agent.conversation_system.flops_session import FlopsSession
    history = [{"role": "user", "content": "旧消息", "_msg_id": "stable-user", "arrival": "trigger"}] if edit else []
    meta = json.loads(env.r.get(f"conversation:{env.uid}:{env.current}"))
    session = FlopsSession(env.current, owner_id=env.uid, messages=history, meta=meta)
    started = []
    def start(session, query, **kw):
        started.append((query, kw))
        grant_meta = grants.authoritative_meta(env.r, env.uid, env.current)
        assert grants.grant_key(grant_meta, CURRENT_KEY, env.target) == TARGET_KEY
        return SimpleNamespace()
    monkeypatch.setattr(server, "runtime", SimpleNamespace(load_session=AsyncMock(return_value=session), start=start))
    monkeypatch.setattr(server, "_sse_response", lambda stream, **kw: "started")
    monkeypatch.setattr(server, "_chat_v2_subscribe_stream", lambda *args, **kwargs: None)
    body = request_body(env)
    if edit:
        body.update(regenerate=True, after_user_index=0)
    async def send():
        return await server.chat_stream(env.current, body, None, env.uid, "test-device")
    if not edit:
        from agent.conversation_system.data import inbound
        from agent.conversation_system import durable_input
        monkeypatch.setattr(server, "_sse_response", lambda stream, **kw: SimpleNamespace(headers={}))
        monkeypatch.setattr(server.runtime, "active_run", lambda *a, **kw: "busy", raising=False)
        response = asyncio.run(send())
        mid = response.headers["X-Flops-Input-Id"]
        assert inbound.get(env.uid,env.current,mid)["state"] == "pending"
        assert hybrid_store.get_conv_messages(env.current) == []
        grant_meta = grants.authoritative_meta(env.r,env.uid,env.current)
        assert grants.grant_key(grant_meta,CURRENT_KEY,env.target) == TARGET_KEY
        item = inbound.next_input(env.uid,env.current)
        landed = durable_input.deliver(item,session=session,key=CURRENT_KEY,redis=env.r)
        assert landed[0]["metadata"]["flops_refs"][0]["title"] == "加密对话"
        assert "target_k_conv_wire" not in json.dumps(inbound.pending(env.uid,env.current))
        return
    assert asyncio.run(send()) == "started"
    req = started[0][1]["context"]
    assert "flops_ref_credentials" not in body and "flops_ref_credentials" not in req.body
    assert req.refs[0]["title"] == "加密对话"
    persisted = hybrid_store.get_conv_messages(env.current)
    user = next(message for message in persisted if not message.get("isMeta"))
    assert decrypt_message_for_use(user, CURRENT_KEY)["metadata"]["flops_refs"] == req.refs
    if edit:
        assert user["_msg_id"] == "stable-user"
    assert "target_k_conv_wire" not in json.dumps(persisted)
    server._inflight_run_keys.pop(started[0][1]["run_id"], None)


def test_real_queue_and_resolve_endpoints_reuse_grants_without_execution(env, server_env, monkeypatch):
    server = server_env
    env.save(env.target, "u", 0, key=TARGET_KEY, content="当前目标内容")
    monkeypatch.setattr(server, "runtime", SimpleNamespace(active_run=lambda *args, **kwargs: object()))
    body = request_body(env)
    result = asyncio.run(server.enqueue_send_message(env.current, body, env.uid, "test-device"))
    assert result["ok"] and "flops_ref_credentials" not in body
    item = decrypt_message_for_use(result["item"], CURRENT_KEY)
    ref = item["metadata"]["flops_refs"][0]
    response = asyncio.run(server.resolve_conversation_reference(
        env.current, {"ref": ref, "k_conv_wire": body["k_conv_wire"]}, env.uid))
    assert response.headers["cache-control"] == "no-store"
    assert json.loads(response.body)["messages"][0]["content"] == "当前目标内容"
    # 后续编辑/重发可以复用凭证，不要求重新上送 wire。
    normalized, _ = env.prepare([pointer(env.target)], credentials=False)
    assert normalized[0]["source"]["encrypted"]


def test_send_tool_cannot_spend_read_only_reference_grant(env, server_env, monkeypatch):
    server = server_env
    env.prepare([pointer(env.target)])
    monkeypatch.setattr(server, "_get_encrypted_child_kconv", lambda *args: None)
    monkeypatch.setattr(server, "_keystash", SimpleNamespace(take=lambda *args: None))
    monkeypatch.setattr(server, "_resolve_kagent_for_target", lambda *args, **kwargs: (None, "plaintext"))
    monkeypatch.setattr(server, "_emit_conv_access_request", lambda *args, **kwargs: {"success": False, "status": "needs_authorization"})
    writes = []
    monkeypatch.setattr(server, "push_send_queue_item", lambda *args: writes.append(args))
    token = set_active_kconv(CURRENT_KEY)
    try:
        read = asyncio.run(server._execute_flops_subagent(function_name="subagent_get_session",
            arguments={"agent_type": "flops", "session_id": env.target},
            user_id=env.uid, conversation_id=env.current))
        assert read["success"]
        result = asyncio.run(server._execute_flops_subagent(function_name="subagent_continue",
            arguments={"agent_type": "flops", "session_id": env.target, "prompt": "不应发送"},
            user_id=env.uid, conversation_id=env.current))
        assert result["status"] == "needs_authorization"
        assert writes == []
    finally:
        clear_active_kconv(token)


@pytest.mark.parametrize("edit", [False, True])
def test_credential_failure_happens_before_chat_or_edit_changes_history(env, server_env, monkeypatch, edit):
    server = server_env
    from agent.conversation_system.flops_session import FlopsSession
    history = [{"role": "user", "content": "原文", "_msg_id": "original", "arrival": "trigger"},
               {"role": "assistant", "content": "原回复", "_msg_id": "answer", "run_id": "old"}]
    session = FlopsSession(env.current, owner_id=env.uid, messages=history,
                           meta=json.loads(env.r.get(f"conversation:{env.uid}:{env.current}")))
    monkeypatch.setattr(server, "runtime", SimpleNamespace(load_session=AsyncMock(return_value=session)))
    body = request_body(env)
    body["flops_ref_credentials"][0]["target_k_conv_wire"] = server._wrap_kconv_wire(b"bad".ljust(32, b"x"))
    if edit:
        body.update(regenerate=True)
    with pytest.raises(refs.RefError) as exc:
        asyncio.run(server.chat_stream(env.current, body, None, env.uid, "test-device"))
    assert exc.value.code == "credential_invalid"
    assert [m["content"] for m in session.messages] == ["原文", "原回复"]


def test_empty_encrypted_conversation_can_receive_first_reference(env):
    fresh = env.create(key=CURRENT_KEY)
    row = conversations.get_conversation(fresh)
    row["title_ciphertext"] = None
    conversations.save_conversation(row)
    normalized, _ = env.prepare([pointer(env.target)], current_id=fresh)
    assert normalized[0]["source"]["encrypted"]


def test_plain_target_requires_no_credential(env):
    plain_current, plain_target = env.create(), env.create()
    env.save(plain_target, "u", 0, content="明文目标")
    normalized, patch = env.prepare([pointer(plain_target, msg="u")], credentials=False,
                                    current_id=plain_current, key=None)
    assert patch == {} and normalized[0]["source"]["encrypted"] is False
    assert refs.resolve_ref(env.r, env.uid, plain_current, None, normalized[0])["messages"][0]["content"] == "明文目标"


def test_queue_does_not_accept_message_when_grant_persistence_fails(env, server_env, monkeypatch):
    writes = []
    monkeypatch.setattr(server_env, "push_send_queue_item", lambda *args: writes.append(args))
    def fail(*args, **kwargs):
        raise RuntimeError("storage unavailable")
    monkeypatch.setattr(conversations, "update_conversation_grants", fail)
    with pytest.raises(refs.RefError) as exc:
        asyncio.run(server_env.enqueue_send_message(env.current, request_body(env), env.uid, "test-device"))
    assert exc.value.code == "credential_persistence_failed"
    assert writes == []


def test_fork_reference_to_original_message_keeps_original_conversation_and_msg_id(env, monkeypatch):
    from agent.conversation_system import fork
    env.save(env.current, "origin", 0, key=CURRENT_KEY, content="原对话中的消息")
    normalized, _ = env.prepare([pointer(env.current, msg="origin")], credentials=False)
    parent_message = {"role": "user", "content": "引用", "_msg_id": "origin", "metadata": {"flops_refs": normalized}}
    stored = encrypt_message_for_storage(parent_message, CURRENT_KEY, encrypt_refs=True)
    monkeypatch.setattr(fork, "_read_source_messages_and_compactions", lambda *args: ([stored], []))
    writes = []
    monkeypatch.setattr(fork, "_write_new_conv_pipeline", lambda *args: writes.append(args))
    child_key = b"n" * 32
    fork.fork_conversation(env.r, env.uid, env.current, k_parent=CURRENT_KEY, k_child=child_key,
                          k_child_blob_b64="wrapped", new_title_ciphertext="encrypted-child-title",
                          wrapped_parent_kconv_b64="parent-wrapped", new_title_plain=None)
    child_meta, child_messages = writes[0][3], writes[0][4]
    child_message = decrypt_message_for_use(child_messages[0], child_key)
    assert child_message["_msg_id"] != "origin"
    assert child_message["metadata"]["flops_refs"][0]["source"] == {
        "conversation_id": env.current, "message_role": "user", "msg_id": "origin", "encrypted": True}
    assert grants.grant_key(child_meta, child_key, env.current) == CURRENT_KEY


def subagent_read(server, env, session_id=None, **arguments):
    return asyncio.run(server._execute_flops_subagent(
        function_name="subagent_get_session",
        arguments={"agent_type": "flops", "session_id": session_id or env.target, **arguments},
        user_id=env.uid, conversation_id=env.current,
    ))


@pytest.mark.parametrize(("arguments", "fields"), [
    ({"msg_id": "/", "run_id": "", "mode": "outline", "offset": 0, "limit": 16,
      "tail": 0, "keyword": "", "context": 0}, ["msg_id"]),
    ({"msg_id": "/"}, ["msg_id"]),
    ({"run_id": "/"}, ["run_id"]),
    ({"msg_id": "", "run_id": " \t "}, ["msg_id", "run_id"]),
    ({"msg_id": " "}, ["msg_id"]),
    ({"msg_id": "u", "run_id": "old-run"}, ["msg_id", "run_id"]),
    ({"msg_id": "u", "run_id": None}, ["run_id"]),
    ({"msg_id": 42}, ["msg_id"]),
    ({"run_id": []}, ["run_id"]),
    ({"run_id": "old-run "}, ["run_id"]),
])
def test_subagent_ref_input_errors_before_any_read_or_authorization(env, server_env, monkeypatch, arguments, fields):
    from flops_agent.tools.schema import parse_tool_arguments

    read = AsyncMock(side_effect=AssertionError("invalid anchors must never expand scope"))
    resolve = AsyncMock(side_effect=AssertionError("invalid anchors must never resolve"))
    monkeypatch.setattr(server_env, "_flops_read_conversation_or_authorize", read)
    monkeypatch.setattr(refs, "resolve_ref", resolve)
    parsed = parse_tool_arguments(json.dumps(arguments))
    assert parsed.ok
    result = subagent_read(server_env, env, **parsed.arguments)
    assert result["status"] == "invalid_ref" and result["success"] is False
    assert result["fields"] == fields and result["hint"]
    assert read.call_count == 0 and resolve.call_count == 0


def test_subagent_exact_reads_keep_scope_with_blank_alternative_and_mode(env, server_env, monkeypatch):
    env.save(env.target, "known-user", 0, key=TARGET_KEY, content="known text")
    env.save(env.target, "first", 1, key=TARGET_KEY, role="assistant", run_id="legacy-work")
    env.save(env.target, "second", 2, key=TARGET_KEY, role="assistant", run_id="legacy-work")
    env.save(env.target, "neighbor", 3, key=TARGET_KEY, role="assistant", run_id="other-work")
    monkeypatch.setattr(server_env, "_flops_read_conversation_or_authorize",
                        AsyncMock(side_effect=AssertionError("exact reads never request broad authorization")))
    token = set_active_kconv(CURRENT_KEY)
    try:
        denied = subagent_read(server_env, env, msg_id="known-user", mode="full")
        assert denied["status"] == "credential_required" and "messages" not in denied
        env.prepare([pointer(env.target, msg="known-user")])
        message = subagent_read(server_env, env, msg_id="known-user", run_id=" \t", mode="grep", keyword="other")
        assert [row["_msg_id"] for row in message["messages"]] == ["known-user"]
        work = subagent_read(server_env, env, msg_id="", run_id="legacy-work", mode="range", tail=1)
        assert [row["_msg_id"] for row in work["messages"]] == ["first", "second"]
        missing = subagent_read(server_env, env, run_id="unknown-work", mode="full")
        assert missing["status"] == "anchor_unavailable" and missing["fields"] == ["run_id"]
        assert "messages" not in missing and message["title"] == "加密对话"
    finally:
        clear_active_kconv(token)


def test_subagent_outline_range_and_grep_use_user_rounds(env, server_env):
    target = env.create()
    env.save(target, "intro", 0, role="assistant", content="leading text")
    env.save(target, "u1", 1, content="First question")
    env.save(target, "a1", 2, role="assistant", run_id="run-one",
             tool_calls=[{"id": "tool-1", "function": {"name": "search", "arguments": '{"q":"FindMe"}'}}])
    env.save(target, "t1", 3, role="tool", run_id="run-one", tool_call_id="tool-1", content="example tool result")
    env.save(target, "a2", 4, role="assistant", run_id="run-one", content="a reply")
    env.save(target, "a3", 5, role="assistant", run_id="another-run", content="same user turn")
    env.save(target, "meta", 6, isMeta=True, content="META-NO-SEARCH")
    env.save(target, "u2", 7, content="second question")
    env.save(target, "u3", 8, content="third FindMe question")

    outline = subagent_read(server_env, env, target, mode="outline", offset=1, limit=2)
    assert outline["total_blocks"] == 4 and outline["message_count"] == 8
    assert outline["next_offset"] == 3 and outline["has_older"] and outline["has_more"]
    assert outline["outline"][0] == {"index": 1, "message_count": 5, "preview": "First question",
                                      "first_role": "user", "run_ids": ["run-one", "another-run"],
                                      "assistant_messages": 3, "tool_results": 1}
    assert "example tool result" not in json.dumps(outline)
    page = subagent_read(server_env, env, target, mode="range", offset=1, limit=1)
    assert [row["_msg_id"] for row in page["blocks"][0]["messages"]] == ["u1", "a1", "t1", "a2", "a3"]
    assert page["blocks"][0]["messages"][1]["tool_calls"][0]["name"] == "search"
    tail = subagent_read(server_env, env, target, mode="range", tail=1)
    assert tail["offset"] == 3 and tail["end_offset"] == 4 and tail["next_offset"] is None
    assert tail["blocks"][0]["index"] == 3 and tail["has_older"]
    outside = subagent_read(server_env, env, target, mode="range", offset=99)
    assert outside["offset"] == 4 and outside["blocks"] == [] and outside["next_offset"] is None

    first = subagent_read(server_env, env, target, mode="grep", keyword="FINDME", context=1, limit=2)
    assert first["matched"] == 2 and first["total_selected"] == 4 and first["next_offset"] == 2
    assert [block["matched"] for block in first["blocks"]] == [False, True]
    assert "FindMe" in first["blocks"][1]["match_preview"]
    second = subagent_read(server_env, env, target, mode="grep", keyword="FindMe", context=1, offset=2)
    assert [block["index"] for block in second["blocks"]] == [2, 3]
    assert second["next_offset"] is None
    for keyword, matched in (("example tool result", 1), ("META-NO-SEARCH", 0), ("missing", 0)):
        assert subagent_read(server_env, env, target, mode="grep", keyword=keyword)["matched"] == matched


@pytest.mark.parametrize(("arguments", "fields"), [
    ({"mode": "range", "tail": 4, "offset": 0}, ["tail", "offset"]),
    ({"mode": "range", "tail": 4, "limit": 2}, ["tail", "limit"]),
    ({"mode": "range", "limit": True}, ["limit"]),
    ({"mode": "range", "offset": -1}, ["offset"]),
    ({"mode": "outline", "keyword": "secret"}, ["keyword"]),
    ({"mode": "grep", "context": 1}, ["keyword"]),
    ({"mode": "grep", "keyword": "value", "context": 11}, ["context"]),
    ({"mode": "full", "limit": 5}, ["limit"]),
    ({"mode": None}, ["mode"]),
])
def test_subagent_view_argument_errors_do_not_enter_authorization(env, server_env, monkeypatch, arguments, fields):
    monkeypatch.setattr(server_env, "_flops_read_conversation_or_authorize",
                        AsyncMock(side_effect=AssertionError("invalid view attempted a read")))
    result = subagent_read(server_env, env, **arguments)
    assert result["status"] == "invalid_arguments" and result["fields"] == fields and result["hint"]


def test_subagent_empty_legacy_tail_and_output_caps(env, server_env):
    target = env.create()
    empty = subagent_read(server_env, env, target, mode="outline")
    assert empty["outline"] == [] and empty["total_blocks"] == 0 and empty["truncated"] is False
    for index in range(32):
        env.save(target, f"user-{index}", index, content=f"message {index}")
    legacy = subagent_read(server_env, env, target)
    assert legacy["messages"] == [{"role": "user", "content": f"message {i}"} for i in range(12, 32)]
    assert subagent_read(server_env, env, target, limit=1)["messages"] == legacy["messages"][-1:]
    full = subagent_read(server_env, env, target, mode="full")
    assert full["returned"] == 30 and full["truncated"] and full["next_offset"] == 30

    env.save(target, "long", 32, content="x" * 5000 + "late match")
    grep = subagent_read(server_env, env, target, mode="grep", keyword="late match")
    [block] = grep["blocks"]
    assert block["message_count"] == 1 and block["truncated"]
    assert "late match" in block["match_preview"] and len(block["messages"][0]["content"]) == 4000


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


def test_subagent_one_time_grant_projects_only_requested_page(env, server_env, monkeypatch):
    server = server_env
    env.save(env.target, "u1", 0, key=TARGET_KEY, content="excluded")
    env.save(env.target, "u2", 1, key=TARGET_KEY, content="selected")
    monkeypatch.setattr(server, "_get_encrypted_child_kconv", lambda *args: None)
    temporary_grants = {f"kconv:access:{env.current}:{env.target}": TARGET_KEY}
    monkeypatch.setattr(server, "_keystash", SimpleNamespace(take=lambda key: temporary_grants.pop(key, None)))
    result = subagent_read(server, env, mode="range", tail=1, __resume_no_new_request=True)
    assert result["authorization"] == "just_granted" and result["access"] == "authorized_once"
    assert result["title"] == "加密对话" and result["total_blocks"] == 2
    assert result["blocks"][0]["messages"][0]["content"] == "selected"
    assert "excluded" not in json.dumps(result) and temporary_grants == {}


def test_subagent_registered_schema_keeps_anchors_and_mode_optional(server_env):
    from agent.llm_system.responses_backend import convert_tools
    from agent.tools.chat_toolset import build_available_tools_for_chat

    tools = build_available_tools_for_chat(["/tools/subagent"], [])
    tool = next(tool for tool in tools if tool["function"]["name"] == "subagent_get_session")
    converted, = convert_tools([tool])
    assert converted["parameters"] == tool["function"]["parameters"]
    schema = converted["parameters"]
    assert schema["required"] == ["agent_type", "session_id"]
    for name in ("msg_id", "run_id", "mode", "offset", "limit", "tail", "keyword", "context"):
        assert "default" not in schema["properties"][name]
    assert "尾部 20 条消息" in converted["description"] and "next_offset" in converted["description"]
