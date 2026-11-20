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
