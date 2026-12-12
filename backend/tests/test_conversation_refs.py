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
        assert authorized["title"] == "私密目标标题" and "foreign needle" not in json.dumps(authorized)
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


def test_conversation_full_ref_hint_and_empty_anchor_fillers_preserve_readonly_and_auth(
    env, server_env, monkeypatch
):
    """普通 @对话 引用在干净调用与双空串填充下均可读，且加密授权与只读边界不降级。"""
    server = server_env
    broadcasts = AsyncMock()
    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", broadcasts)
    monkeypatch.setattr(server, "_get_encrypted_child_kconv", lambda *args: None)
    monkeypatch.setattr(server, "_keystash", SimpleNamespace(take=lambda *args: None))

    plain_target = env.create()
    env.save(plain_target, "p-u1", 0, content="plain hello")
    env.save(plain_target, "p-a1", 1, role="assistant", run_id="plain-run-1", content="plain answer")

    full_ref_meta = _format_flops_refs_is_meta_content([refs.normalize_ref(pointer(plain_target))])
    assert f'session_id="{plain_target}"' in full_ref_meta
    assert "读取当前内容" in full_ref_meta and "省略 msg_id 与 run_id" in full_ref_meta
    assert "不改读新的 run" not in full_ref_meta

    for extra_args in (
        {},
        {"msg_id": "", "run_id": ""},
        {"msg_id": "", "run_id": "", "mode": "", "offset": 0, "limit": 0, "tail": 0, "keyword": "", "context": 0},
    ):
        plain_res = subagent_read(server, env, plain_target, **extra_args)
        assert plain_res["success"] is True
        assert [m["content"] for m in plain_res["messages"]] == ["plain hello", "plain answer"]

    outlined = subagent_read(
        server, env, plain_target,
        msg_id="", run_id="", mode="outline", offset=0, limit=10, tail=0, keyword="", context=0,
    )
    assert outlined["success"] is True and outlined["total_blocks"] == 1
    assert outlined["outline"][0]["preview"] == "plain hello"

    # 未授权加密对话即使带双空串 msg_id/run_id 也不能绕过授权门禁。
    env.save(env.target, "enc-u1", 0, key=TARGET_KEY, content="secret hello")
    env.save(env.target, "enc-foreign", 1, key=TARGET_KEY, user_id="test-other-owner", content="foreign secret")
    unauth = subagent_read(server, env, env.target, msg_id="", run_id="")
    assert unauth["status"] == "needs_authorization" and "messages" not in unauth
    assert broadcasts.await_count == 1

    # 加密 @对话 只读引用：双空串可正常只读，返回目标明文标题，不弹授权，且禁止 send（subagent_continue）。
    token = set_active_kconv(CURRENT_KEY)
    try:
        env.prepare([pointer(env.target)])
        ro_tail = subagent_read(server, env, env.target, msg_id="", run_id="")
        assert ro_tail["success"] is True and ro_tail["status"] == "available"
        assert ro_tail["title"] == "私密目标标题"
        assert [m["content"] for m in ro_tail["messages"]] == ["secret hello"]
        assert "foreign secret" not in json.dumps(ro_tail)

        ro_outline = subagent_read(
            server, env, env.target,
            msg_id="", run_id="", mode="outline", offset=0, limit=10, tail=0, keyword="", context=0,
        )
        assert ro_outline["success"] is True and ro_outline["title"] == "私密目标标题"
        assert ro_outline["outline"][0]["preview"] == "secret hello"
        assert broadcasts.await_count == 1

        # 只读引用绝不授予发送消息权限：subagent_continue 必须挂起要求发送授权，不投递消息。
        send_attempt = asyncio.run(server._execute_flops_subagent(
            function_name="subagent_continue",
            arguments={
                "agent_type": "flops", "session_id": env.target,
                "prompt": "do not send", "track": "none",
            },
            user_id=env.uid, conversation_id=env.current,
        ))
        assert send_attempt["status"] == "needs_authorization" and "delivery" not in send_attempt
        assert "发消息" in send_attempt.get("note", "")
        assert broadcasts.await_count == 2
    finally:
        clear_active_kconv(token)


@pytest.mark.parametrize(("arguments", "fields"), [
    ({"msg_id": ""}, ["msg_id"]),
    ({"run_id": ""}, ["run_id"]),
    ({"msg_id": " "}, ["msg_id"]),
    ({"run_id": " \t "}, ["run_id"]),
    ({"msg_id": "", "run_id": " \t "}, ["msg_id", "run_id"]),
    ({"msg_id": " ", "run_id": " "}, ["msg_id", "run_id"]),
    ({"msg_id": "/", "run_id": "", "mode": "outline", "offset": 0, "limit": 16,
      "tail": 0, "keyword": "", "context": 0}, ["msg_id"]),
    ({"msg_id": "/"}, ["msg_id"]),
    ({"run_id": "/"}, ["run_id"]),
    ({"msg_id": "u", "run_id": "old-run"}, ["msg_id", "run_id"]),
    ({"msg_id": "u", "run_id": None}, ["run_id"]),
    ({"msg_id": None, "run_id": None}, ["msg_id"]),
    ({"msg_id": 42}, ["msg_id"]),
    ({"run_id": []}, ["run_id"]),
    ({"run_id": "old-run "}, ["run_id"]),
])
def test_subagent_invalid_or_single_empty_anchors_fail_closed_before_read_or_auth(
    env, server_env, monkeypatch, arguments, fields
):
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


def test_subagent_exact_anchors_and_stale_states_never_expand_scope(env, server_env, monkeypatch):
    env.save(env.target, "known-user", 0, key=TARGET_KEY, content="known text")
    env.save(
        env.target, "first", 1, key=TARGET_KEY, role="assistant", run_id="legacy-work",
        content="calling tool",
        tool_calls=[{"id": "tc-1", "function": {"name": "lookup", "arguments": "{}"}}],
    )
    env.save(env.target, "tool-res", 2, key=TARGET_KEY, role="tool", run_id="legacy-work",
             tool_call_id="tc-1", content="tool output")
    env.save(env.target, "second", 3, key=TARGET_KEY, role="assistant", run_id="legacy-work", content="done")
    env.save(env.target, "neighbor", 4, key=TARGET_KEY, role="assistant", run_id="other-work", content="other")
    env.save(env.target, "active-msg", 5, key=TARGET_KEY, role="assistant", run_id="active-work", content="wip")

    monkeypatch.setattr(
        server_env, "_flops_read_conversation_or_authorize",
        AsyncMock(side_effect=AssertionError("exact reads must never request broad authorization")),
    )

    msg_ref_meta = _format_flops_refs_is_meta_content([refs.normalize_ref(pointer(env.target, msg="known-user"))])
    assert 'msg_id="known-user"' in msg_ref_meta and "不改读新的 run" in msg_ref_meta

    token = set_active_kconv(CURRENT_KEY)
    try:
        # 未授权精确读取：报 credential_required，不弹广域授权。
        denied = subagent_read(server_env, env, msg_id="known-user", mode="full")
        assert denied["status"] == "credential_required" and denied["fields"] == ["msg_id"]
        assert "messages" not in denied

        env.prepare([pointer(env.target, msg="known-user")])

        # 有效精确锚（含另一锚为空/空白与多余 mode）严格保持单消息/单工作范围，并返回目标明文标题。
        msg_res = subagent_read(server_env, env, msg_id="known-user", run_id=" \t", mode="grep", keyword="other")
        assert msg_res["success"] is True and msg_res["title"] == "私密目标标题"
        assert [row["_msg_id"] for row in msg_res["messages"]] == ["known-user"]

        work_res = subagent_read(server_env, env, msg_id="", run_id="legacy-work", mode="range", tail=1)
        assert work_res["success"] is True
        assert [row["_msg_id"] for row in work_res["messages"]] == ["first", "tool-res", "second"]

        # 失效/缺失/进行中锚均失败于精确范围，不降级改读整段对话。
        missing = subagent_read(server_env, env, run_id="unknown-work", mode="full")
        assert missing["success"] is False and missing["status"] == "anchor_unavailable"
        assert missing["fields"] == ["run_id"] and "messages" not in missing

        root_key = f"conversation:{env.uid}:{env.target}"
        env.r.set(root_key, json.dumps({**json.loads(env.r.get(root_key)), "active_chat_v2_run_id": "active-work"}))
        in_prog = subagent_read(server_env, env, run_id="active-work")
        assert in_prog["success"] is False and in_prog["status"] == "work_in_progress"
        assert in_prog["fields"] == ["run_id"] and "messages" not in in_prog

        # 被替换的消息返回 message_replaced，不回退读整对话。
        env.save(env.target, "replaced-user", 0, key=TARGET_KEY, content="brand new")
        replaced = subagent_read(server_env, env, msg_id="known-user")
        assert replaced["success"] is False and replaced["status"] == "message_replaced"
        assert replaced["fields"] == ["msg_id"] and "messages" not in replaced
    finally:
        clear_active_kconv(token)


def test_subagent_get_session_schema_preserves_non_strict_optional_anchors():
    from agent.llm_system.responses_backend import convert_tools
    from agent.tools.chat_toolset import build_available_tools_for_chat

    tools = build_available_tools_for_chat(["/tools/subagent"], [])
    tool = next(t for t in tools if t["function"]["name"] == "subagent_get_session")
    assert tool["function"]["strict"] is False
    converted, = convert_tools([tool])
    assert converted["strict"] is False
    assert converted["parameters"] == tool["function"]["parameters"]
    schema = converted["parameters"]
    assert schema["required"] == ["agent_type", "session_id"]
    for name in ("msg_id", "run_id", "mode", "offset", "limit", "tail", "keyword", "context"):
        assert "default" not in schema["properties"][name]


def test_encrypted_ref_meta_wire_storage_and_logs_zero_leak(env, server_env, monkeypatch, caplog):
    """同用户加密 @对话：Meta 与实际 LLM wire 含明文标题/ID/自动只读说明，落库与日志零明文泄漏，发送授权保持独立。"""
    import logging
    from agent.conversation_system import durable_input, session_ops
    from agent.conversation_system.compress import prepare_context_projection
    from agent.conversation_system.data import inbound
    from agent.conversation_system.message_normalize import enrich_projected_conversation_ref_meta
    from agent.llm_system.wire_prep import build_llm_messages_with_read_pages_display_stripped

    server = server_env
    broadcasts = AsyncMock()
    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", broadcasts)
    monkeypatch.setattr(server, "_get_encrypted_child_kconv", lambda *args: None)
    monkeypatch.setattr(server, "_keystash", SimpleNamespace(take=lambda *args: None))
    inbound.init_schema()

    secret_body = "绝密正文内容-ONLY-ON-DEMAND"
    env.save(env.target, "t-u1", 0, key=TARGET_KEY, content=secret_body)

    with caplog.at_level(logging.DEBUG):
        prepared_refs, _ = env.prepare([pointer(env.target)])
        assert len(prepared_refs) == 1
        # metadata.flops_refs 持久化字段保持通用标签，不落目标明文标题与客户端伪造标题。
        assert prepared_refs[0]["title"] == "加密对话"
        assert prepared_refs[0]["mention_text"] == "@对话"
        assert prepared_refs[0]["content_md"] == ""

        user_msg = {
            "role": "user",
            "content": "请参考 @对话 帮我总结",
            "metadata": {"timestamp": "2026-12-12T00:00:00Z", "flops_refs": prepared_refs},
            "arrival": "trigger",
        }
        receipt = durable_input.receive(env.uid, env.current, "cid-msg-1", user_msg, CURRENT_KEY)
        assert receipt["state"] == "pending"

        # 1) conversation_inbound 落库不得包含目标明文标题或正文。
        inbound_row = get_conn().execute(
            "SELECT payload FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=?",
            (env.uid, env.current, "cid-msg-1"),
        ).fetchone()
        assert inbound_row is not None
        assert "私密目标标题" not in inbound_row["payload"]
        assert "客户端私密标题" not in inbound_row["payload"]
        assert secret_body not in inbound_row["payload"]

        item = inbound.next_input(env.uid, env.current)
        assert item is not None
        session = SimpleNamespace(messages=[], meta={"id": env.current, "user_id": env.uid, "encrypted": True})
        delivered = durable_input.deliver(item, session=session, key=CURRENT_KEY, redis=env.r)
        assert len(delivered) == 2
        delivered_user, delivered_meta = delivered[0], delivered[1]
        assert delivered_user["metadata"]["flops_refs"][0]["title"] == "加密对话"
        assert "_read_authorized" not in delivered_user["metadata"]["flops_refs"][0]
        assert delivered_meta["isMeta"] is True
        meta_text = delivered_meta["content"]
        assert "私密目标标题" in meta_text
        assert env.target in meta_text
        assert "已自动获得只读权限，无需再次授权即可按需读取正文" in meta_text
        assert f'subagent_get_session(agent_type="flops", session_id="{env.target}")' in meta_text
        assert "不授权发送消息" in meta_text
        assert secret_body not in meta_text
        assert "客户端私密标题" not in meta_text

        # 2) 验证模型实际 wire（prepare_context_projection -> enrich -> strip_to_llm_wire）。
        conv_view = {"id": env.current, "user_id": env.uid, "encrypted": True, "messages": delivered}
        proj = prepare_context_projection(conv_view)
        enriched = enrich_projected_conversation_ref_meta(
            list(proj.messages), delivered[proj.tail_start:],
            redis=env.r, user_id=env.uid, conversation_id=env.current, key=CURRENT_KEY,
        )
        wire = build_llm_messages_with_read_pages_display_stripped(enriched)
        wire_json = json.dumps(wire, ensure_ascii=False)
        assert "私密目标标题" in wire_json
        assert env.target in wire_json
        assert "已自动获得只读权限，无需再次授权即可按需读取正文" in wire_json
        assert f'session_id=\\"{env.target}\\"' in wire_json or f'session_id="{env.target}"' in wire_json
        assert secret_body not in wire_json
        assert "flops_ref_credentials" not in wire_json
        assert all("metadata" not in m and "isMeta" not in m for m in wire)

        # 3) 验证 SQLite messages / conversations 与 Redis 根键零明文泄漏。
        msg_rows = get_conn().execute(
            "SELECT content, content_ciphertext, metadata_json FROM messages WHERE conversation_id=?",
            (env.current,),
        ).fetchall()
        assert len(msg_rows) == 2
        for row in msg_rows:
            assert row["content"] is None
            assert row["content_ciphertext"]
            assert "私密目标标题" not in (row["content"] or "")
            assert "私密目标标题" not in (row["metadata_json"] or "")
            assert secret_body not in (row["metadata_json"] or "")
        conv_row = get_conn().execute(
            "SELECT title, meta_json FROM conversations WHERE id IN (?, ?)",
            (env.current, env.target),
        ).fetchall()
        for row in conv_row:
            assert "私密目标标题" not in (row["title"] or "")
            assert "私密目标标题" not in (row["meta_json"] or "")
        assert "私密目标标题" not in (env.r.get(f"conversation:{env.uid}:{env.current}") or "")
        assert "私密目标标题" not in (env.r.get(f"conversation:{env.uid}:{env.target}") or "")

        # 4) 验证编辑重答与无编辑重答：Meta 含明文标题，且日志不泄漏明文标题。
        token = set_active_kconv(CURRENT_KEY)
        try:
            regen_session = SimpleNamespace(
                messages=list(delivered),
                meta={"id": env.current, "user_id": env.uid, "encrypted": True},
                title="加密对话",
            )
            no_edit_req = SimpleNamespace(raw_client_message=None, message=None, attachments=[], refs=[], active_device_id=None)
            session_ops.apply_regenerate_edit(
                no_edit_req, session=regen_session, meta=regen_session.meta,
                log=logging.getLogger("test.conv_refs"), log_prefix=lambda: "", redis_client=env.r,
            )
            edit_req = SimpleNamespace(
                raw_client_message="编辑后再看 @对话", message="编辑后再看 @对话",
                attachments=[], refs=prepared_refs, active_device_id=None,
            )
            session_ops.apply_regenerate_edit(
                edit_req, session=regen_session, meta=regen_session.meta,
                log=logging.getLogger("test.conv_refs"), log_prefix=lambda: "", redis_client=env.r,
            )
            assert regen_session.messages[-1]["isMeta"] is True
            assert "私密目标标题" in regen_session.messages[-1]["content"]
            assert "已自动获得只读权限，无需再次授权即可按需读取正文" in regen_session.messages[-1]["content"]
            assert regen_session.messages[-2]["metadata"]["flops_refs"][0]["title"] == "加密对话"

            # 5) 标准 subagent_get_session 返回明文标题与正文；subagent_continue 仍需独立发送授权。
            read_res = subagent_read(server, env, env.target)
            assert read_res["success"] is True
            assert read_res["title"] == "私密目标标题"
            assert [m["content"] for m in read_res["messages"]] == [secret_body]
            assert broadcasts.await_count == 0

            send_res = asyncio.run(server._execute_flops_subagent(
                function_name="subagent_continue",
                arguments={"agent_type": "flops", "session_id": env.target, "prompt": "hi", "track": "none"},
                user_id=env.uid, conversation_id=env.current,
            ))
            assert send_res["status"] == "needs_authorization" and "delivery" not in send_res
            assert broadcasts.await_count == 1
        finally:
            clear_active_kconv(token)

    all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "私密目标标题" not in all_logs
    assert secret_body not in all_logs


def test_historical_encrypted_session_wire_enrichment_and_missing_title_fallback(env, server_env):
    """历史会话（升级前旧 isMeta / 无 scope 旧授权 / 无 title_ciphertext 目标）均可正确补齐且不改写历史。"""
    from agent.conversation_system.compress import prepare_context_projection
    from agent.conversation_system.message_normalize import enrich_projected_conversation_ref_meta
    from agent.llm_system.wire_prep import build_llm_messages_with_read_pages_display_stripped

    env.save(env.target, "h-u1", 0, key=TARGET_KEY, content="historical secret")

    # 1) 构造升级前落库的老历史：metadata.flops_refs 与 isMeta 均为旧通用文案「加密对话」。
    old_ref = refs.normalize_ref(pointer(env.target))
    old_ref["source"]["encrypted"] = True
    old_ref["title"] = "加密对话"
    old_meta_text = _format_flops_refs_is_meta_content([old_ref])
    assert "私密目标标题" not in old_meta_text
    assert "已自动获得只读权限" not in old_meta_text

    # 模拟历史无 scope 的旧 authorized_conversations_ciphertext 授权（旧语义=read/send）。
    legacy_patch = {
        "authorized_conversations_ciphertext": grants.encrypt_value(
            {env.target: base64.b64encode(TARGET_KEY).decode("ascii")}, CURRENT_KEY
        ),
        "authorized_conversations": "[encrypted authorized_conversations]",
    }
    conversations.update_conversation_grants(env.current, env.uid, lambda _m: legacy_patch)
    history = [
        {"_msg_id": "old-u", "_msg_index": 0, "role": "user", "content": "看下 @对话",
         "metadata": {"timestamp": "2026-10-01T00:00:00Z", "flops_refs": [old_ref]}},
        {"_msg_id": "old-meta", "_msg_index": 1, "role": "user", "isMeta": True, "content": old_meta_text},
        {"_msg_id": "old-a", "_msg_index": 2, "role": "assistant", "content": "好的"},
    ]
    proj = prepare_context_projection({"id": env.current, "user_id": env.uid, "encrypted": True, "messages": history})
    enriched = enrich_projected_conversation_ref_meta(
        list(proj.messages), history[proj.tail_start:],
        redis=env.r, user_id=env.uid, conversation_id=env.current, key=CURRENT_KEY,
    )
    wire = build_llm_messages_with_read_pages_display_stripped(enriched)
    assert len(wire) == len(proj.messages)
    wire_json = json.dumps(wire, ensure_ascii=False)
    assert "私密目标标题" in wire_json
    assert env.target in wire_json
    assert "已自动获得只读权限，无需再次授权即可按需读取正文" in wire_json
    assert "historical secret" not in wire_json
    # 原始历史对象不被就地篡改。
    assert history[1]["content"] == old_meta_text
    assert history[0]["metadata"]["flops_refs"][0]["title"] == "加密对话"

    # 2) 再引用同一已有历史授权目标，不降级其旧授权（仍保留 send 能力）。
    env.prepare([pointer(env.target)], credentials=False)
    auth_meta = grants.authoritative_meta(env.r, env.uid, env.current)
    assert grants.grant_key(auth_meta, CURRENT_KEY, env.target, "send") == TARGET_KEY

    # 3) 目标加密对话尚无 title_ciphertext 时安全回退为「加密对话」，不报错且保留自动只读说明。
    untitled = uuid.uuid4().hex
    untitled_key = b"u" * 32
    conversations.save_conversation({
        "id": untitled, "user_id": env.uid, "title": "加密对话", "encrypted": True, "meta": {},
    })
    env.r.set(f"conversation:{env.uid}:{untitled}", json.dumps({
        "id": untitled, "user_id": env.uid, "title": "加密对话", "encrypted": True,
    }))
    prepared_untitled, _ = refs.prepare_refs(
        env.r, env.uid, env.current, CURRENT_KEY,
        _extract_flops_refs_from_request_body({"flops_refs": [pointer(untitled)]}),
        [{"conversation_id": untitled, "target_k_conv_wire": base64.b64encode(untitled_key).decode()}],
        lambda blob: blob,
    )
    meta_untitled = _format_flops_refs_is_meta_content(
        refs.resolve_meta_refs(env.r, env.uid, env.current, CURRENT_KEY, prepared_untitled)
    )
    assert "Flops 对话「加密对话」" in meta_untitled
    assert untitled in meta_untitled
    assert "已自动获得只读权限，无需再次授权即可按需读取正文" in meta_untitled
    token = set_active_kconv(CURRENT_KEY)
    try:
        res_untitled = subagent_read(server_env, env, untitled)
        assert res_untitled["success"] is True and res_untitled["title"] == "加密对话"
    finally:
        clear_active_kconv(token)


def test_encrypted_ref_meta_fail_closed_and_plain_target_compat(env, server_env):
    """无密钥、错密钥、无权限、跨用户、明文当前对话均 fail closed；明文目标保持兼容。"""
    from agent.conversation_system.message_normalize import enrich_projected_conversation_ref_meta

    enc_ref = refs.normalize_ref(pointer(env.target))
    enc_ref["source"]["encrypted"] = True
    enc_ref["title"] = "加密对话"

    # 未授权（尚未写入 grant）、无密钥、错密钥均不得输出明文标题或自动只读说明。
    for key in (None, b"x" * 32, CURRENT_KEY):
        resolved = refs.resolve_meta_refs(env.r, env.uid, env.current, key, [enc_ref])
        text = _format_flops_refs_is_meta_content(resolved)
        assert "私密目标标题" not in text
        assert "已自动获得只读权限" not in text

    # 跨用户目标即使伪造 ref 也 fail closed。
    other_target = env.create(owner="test-other-owner", key=TARGET_KEY)
    other_ref = refs.normalize_ref(pointer(other_target))
    other_ref["source"]["encrypted"] = True
    other_ref["title"] = "加密对话"
    other_text = _format_flops_refs_is_meta_content(
        refs.resolve_meta_refs(env.r, env.uid, env.current, CURRENT_KEY, [other_ref])
    )
    assert "私密目标标题" not in other_text
    assert "已自动获得只读权限" not in other_text

    # 授予权限后：缺密钥 / 错密钥 / 明文当前对话仍 fail closed。
    env.prepare([pointer(env.target)])
    plain_current = env.create()
    for cur_id, key in ((env.current, None), (env.current, b"z" * 32), (plain_current, CURRENT_KEY)):
        resolved = refs.resolve_meta_refs(env.r, env.uid, cur_id, key, [enc_ref])
        text = _format_flops_refs_is_meta_content(resolved)
        assert "私密目标标题" not in text
        assert "已自动获得只读权限" not in text

    old_text = _format_flops_refs_is_meta_content([enc_ref])
    hist = [
        {"role": "user", "content": "@对话", "metadata": {"flops_refs": [enc_ref]}},
        {"role": "user", "isMeta": True, "content": old_text},
    ]
    projected = [{"role": "user", "content": "@对话"}, {"role": "user", "content": old_text}]
    assert enrich_projected_conversation_ref_meta(
        projected, hist, redis=env.r, user_id=env.uid, conversation_id=env.current, key=None,
    ) == projected
    assert enrich_projected_conversation_ref_meta(
        projected, hist, redis=env.r, user_id=env.uid, conversation_id=env.current, key=b"z" * 32,
    ) == projected

    # 明文目标在明文与加密当前对话中均免凭证、保留明文标题与可读性。
    plain_target = env.create()
    env.save(plain_target, "pt-u1", 0, content="plain body")
    for cur_id, cur_key in ((plain_current, None), (env.current, CURRENT_KEY)):
        prepared_plain, _ = env.prepare([pointer(plain_target)], credentials=False, current_id=cur_id, key=cur_key)
        assert prepared_plain[0]["title"] == "目标对话"
        plain_meta = _format_flops_refs_is_meta_content(
            refs.resolve_meta_refs(env.r, env.uid, cur_id, cur_key, prepared_plain)
        )
        assert "目标对话" in plain_meta and plain_target in plain_meta
        assert "加密对话" not in plain_meta
    plain_read = subagent_read(server_env, env, plain_target)
    assert plain_read["success"] is True and plain_read["title"] == "目标对话"
    assert [m["content"] for m in plain_read["messages"]] == ["plain body"]


def test_subagent_view_endpoint_serves_referenced_and_self_encrypted_conversations_safely(
    env, server_env, monkeypatch
):
    """复用 SubagentViewModal 的 /subagent_view 端点支持已授权引用对话与加密自引用，未授权/错密钥仍 fail closed。"""
    server = server_env
    monkeypatch.setattr(server, "_get_encrypted_child_kconv", lambda *args: None)
    monkeypatch.setattr(server, "_keystash", SimpleNamespace(take=lambda *args: None))
    monkeypatch.setattr(server, "decrypt_with_transport_priv", lambda _priv, raw: raw)

    env.save(env.current, "cur-u1", 0, key=CURRENT_KEY, content="self secret message")
    env.save(env.target, "tgt-u1", 0, key=TARGET_KEY, content="referenced secret message")
    cur_wire = base64.b64encode(CURRENT_KEY).decode("ascii")
    wrong_wire = base64.b64encode(b"w" * 32).decode("ascii")

    # 未建立引用授权前，外部加密目标不得经 /subagent_view 泄露正文。
    unauth = asyncio.run(server.get_subagent_conversation_view(
        env.current,
        {"target": env.target, "agent_type": "flops", "limit_rounds": 1, "k_conv_wire": cur_wire},
        user_id=env.uid,
    ))
    assert unauth["status"] == "needs_authorization"
    assert "referenced secret message" not in json.dumps(unauth, ensure_ascii=False)

    # 建立只读引用授权后，/subagent_view 可直接解密展示最近一轮供 SubagentViewModal 复用。
    env.prepare([pointer(env.target)])
    ref_view = asyncio.run(server.get_subagent_conversation_view(
        env.current,
        {"target": env.target, "agent_type": "flops", "limit_rounds": 1, "k_conv_wire": cur_wire},
        user_id=env.uid,
    ))
    assert ref_view["success"] is True
    assert ref_view.get("status") != "needs_authorization"
    assert [m["content"] for m in ref_view["messages_full"]] == ["referenced secret message"]

    # 加密自引用：有效当前对话 k_conv_wire 可读；缺密钥或错密钥必须 fail closed。
    self_view = asyncio.run(server.get_subagent_conversation_view(
        env.current,
        {"target": env.current, "agent_type": "flops", "limit_rounds": 1, "k_conv_wire": cur_wire},
        user_id=env.uid,
    ))
    assert self_view["success"] is True and self_view["access"] == "self_conversation"
    assert [m["content"] for m in self_view["messages_full"]] == ["self secret message"]

    for bad_req in (
        {"target": env.current, "agent_type": "flops", "limit_rounds": 1},
        {"target": env.current, "agent_type": "flops", "limit_rounds": 1, "k_conv_wire": wrong_wire},
    ):
        denied_self = asyncio.run(server.get_subagent_conversation_view(
            env.current, bad_req, user_id=env.uid,
        ))
        assert denied_self["status"] == "needs_authorization"
        assert "self secret message" not in json.dumps(denied_self, ensure_ascii=False)





