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

    # 加密 @对话 只读引用：双空串可正常只读，标题保持「加密对话」，不弹授权，且禁止 send（subagent_continue）。
    token = set_active_kconv(CURRENT_KEY)
    try:
        env.prepare([pointer(env.target)])
        ro_tail = subagent_read(server, env, env.target, msg_id="", run_id="")
        assert ro_tail["success"] is True and ro_tail["status"] == "available"
        assert ro_tail["title"] == "加密对话"
        assert [m["content"] for m in ro_tail["messages"]] == ["secret hello"]
        assert "foreign secret" not in json.dumps(ro_tail)

        ro_outline = subagent_read(
            server, env, env.target,
            msg_id="", run_id="", mode="outline", offset=0, limit=10, tail=0, keyword="", context=0,
        )
        assert ro_outline["success"] is True and ro_outline["title"] == "加密对话"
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

        # 有效精确锚（含另一锚为空/空白与多余 mode）严格保持单消息/单工作范围。
        msg_res = subagent_read(server_env, env, msg_id="known-user", run_id=" \t", mode="grep", keyword="other")
        assert msg_res["success"] is True and msg_res["title"] == "加密对话"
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



