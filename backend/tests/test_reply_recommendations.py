import asyncio
import base64
import copy
import json
import logging
import os

import httpx
import pytest
import redis
from test_codex_backend import CALL, REASON, done, upstream  # noqa: F401
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from agent.conversation_system import reply_recommendations as replies
from agent.conversation_system.data import completions
from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from flops_agent.entities.contracts import (
    FinishStreamChunk,
    ReasoningStreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)

TEST_USER = "reply-recommendations-test"
KEY = b"r" * 32
CUSTOM = "请给个更短的例子"


@pytest.mark.parametrize(
    ("ids", "custom", "count"),
    [
        (["show_example"], None, 1),
        ([], CUSTOM, 1),
        (["show_example", "summarize"], None, 2),
        (["show_example", "summarize", "next_steps"], None, 3),
        (["show_example", "summarize"], "例" * 20 + " " + "word " * 15, 3),
        ([], "例" * 21, 0),
        ([], "word " * 16, 0),
        ([], None, 0),
        (["unknown"], None, 0),
        (["show_example", "show_example"], None, 0),
        (["show_example", "summarize", "next_steps"], CUSTOM, 0),
        ([], "/skill unsafe", 0),
        ([], "hello\nworld", 0),
        (["show_example"], "给我一个例子", 0),
    ],
)
def test_options(ids, custom, count):
    raw = json.dumps({"common_ids": ids, "custom_reply": custom})
    if not count:
        with pytest.raises(replies.InvalidRecommendation):
            replies.parse_options(raw, 0)
    else:
        assert len(replies.parse_options(raw, 0)) == count


def test_common_reply_catalog_labels_match_parser_and_tool():
    expected = {
        "explain_more": ("再解释一下", "Explain a bit more"),
        "show_example": ("给我一个例子", "Give me an example"),
        "summarize": ("总结一下", "Summarize that"),
        "next_steps": ("下一步怎么做？", "What should I do next?"),
        "continue": ("继续", "Continue"),
        "go_ahead": ("就这么做", "Go ahead with that"),
        "what_next": ("接下来呢？", "What comes next?"),
        "after_done_next": ("我做完了，然后呢？", "I've done it. What's next?"),
        "ok": ("OK", "OK"),
        "commit_push_sync": ("代码提交推送同步", "Commit, push, and sync the code"),
        "summarize_task_status": ("概括一下任务状态", "Summarize the task status"),
        "check_progress": ("进展如何", "How is it going?"),
        "retry": ("重试", "Retry"),
    }
    for locale in (0, 1):
        request = replies.build_request(
            {"messages": []}, {"role": "assistant", "content": "Done."}, "deepseek/deepseek-flash", locale,
        )
        tool = request["tools"][0]["function"]
        assert tool["parameters"]["properties"]["common_ids"]["items"]["enum"] == list(expected)
        labels = {key: pair[locale] for key, pair in expected.items()}
        assert json.dumps(labels, ensure_ascii=False) in request["messages"][-1]["content"]
        for key, label in labels.items():
            raw = json.dumps({"common_ids": [key], "custom_reply": None})
            assert replies.parse_options(raw, locale) == [label]


@pytest.mark.parametrize("first", ["ok", "next_steps", "what_next", "after_done_next", "show_example"])
def test_custom_follow_up_leads_only_when_there_is_a_handoff(first):
    custom = "重启后，我该怎么验证？"
    arguments = json.dumps({"common_ids": [first], "custom_reply": custom})
    choices = replies.parse_options(arguments, 0, handoff=True)
    label = replies.CATALOG[first][0]
    assert choices == [custom, label]
    assert replies.parse_options(arguments, 0) == [label, custom]


@pytest.mark.parametrize(("answer", "handoff"), [
    ("需要你重启 yarn dev；我没有打断当前进程。", True),
    ("Please check the export status and tell me what it says.", True),
    ("The setting is saved. No action is needed.", False),
    ("现在无需操作。如果以后再次断线，请你先重启。", False),
    ("If this happens again, please restart the app.", False),
    ("不需要你重启，我已经处理好了。", False),
])
def test_only_explicit_current_user_actions_prioritize_the_custom_reply(answer, handoff):
    assert replies.has_explicit_handoff(answer) is handoff


@pytest.mark.parametrize("draft", [
    "已查看，状态显示失败。", "状态显示失败。", "结果：通过。",
    "I've checked; the status shows failed.", "It failed.", "Status: pending.",
])
def test_does_not_publish_invented_outcomes_as_suggestions(draft):
    with pytest.raises(replies.InvalidRecommendation):
        replies.parse_options(json.dumps({"common_ids": ["ok"], "custom_reply": draft}), 0)


@pytest.mark.parametrize("draft", [
    "我做好这件事了，然后呢？", "我已重启，然后呢？", "我重启了，然后呢？", "重启完成，接下来呢？",
    "I restarted. What's next?", "I've checked. What's next?", "Restarted; what's next?",
    "如果已经重启，该怎么验证？", "重启完成后，我该怎么验证？", "状态显示什么？", "状态显示失败吗？",
    "How do I verify after I've restarted?", "If it failed, where should I look?",
])
def test_allows_completion_drafts_and_questions(draft):
    assert replies.parse_options(json.dumps({"common_ids": [], "custom_reply": draft}), 0) == [draft]


def test_background_recommendation_checks_this_runs_pending_notifications(monkeypatch):
    cloud = {"status": "spawned", "notification_waits": {"parent": {}}}
    local = {"spawner_conversation_id": "parent", "track": "notify", "run_id": "run"}
    monkeypatch.setattr(replies, "get_subagent_session", lambda *_: cloud)
    monkeypatch.setattr(replies, "get_subagent_task_assoc", lambda *_: local)

    def waiting(*tasks):
        return replies.waiting_for_background(None, "fixture", "parent", "run", set(tasks))

    assert not waiting()
    assert waiting(("cloud", "child"))
    assert waiting(("executor", "task"))
    cloud["status"] = "awaiting_input"
    local["run_id"] = "previous"
    assert not waiting(("cloud", "child"), ("executor", "task"))
    local.update(run_id="run", completed=True)
    assert not waiting(("executor", "task"))
    local.update(completed=False, track="none")
    assert not waiting(("executor", "task"))


def test_confirmed_background_wait_publishes_progress_without_model(monkeypatch):
    class Redis:
        def set(self, _key, payload, *, ex):
            assert ex == replies.TTL
            self.result = json.loads(payload)

    storage = Redis()
    monkeypatch.setattr(completions, "get", lambda *_: {"status": "completed", "messages": [("msg", 1)]})
    monkeypatch.setattr(replies, "_current", lambda *_: ("run", "msg", 1, False))
    monkeypatch.setattr(replies, "get_subagent_task_assoc", lambda *_: {
        "spawner_conversation_id": "parent", "track": "notify", "run_id": "run",
    })
    asyncio.run(replies._generate(
        None, storage, "fixture", "parent", "run", "msg", False, None,
        {"messages": []}, {"role": "assistant", "content": "后台任务已经启动。"},
        "deepseek/deepseek-flash", 0, background_tasks={("executor", "task")},
    ))
    assert storage.result["options"] == ["进展如何"]


def test_keeps_wire_history_and_routes_only_recommendation_tool():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "show me"},
        {"role": "assistant", "tool_calls": [{"id": "paired", "function": {"name": "prior_tool"}}]},
        {"role": "tool", "tool_call_id": "paired", "content": "previous result"},
    ]
    answer = {"role": "assistant", "content": "final answer"}
    main = {"messages": messages, "model": "same", "api_key": "fixture", "flops_backend": "deepseek",
            "tools": [{"name": "prior_tool"}], "fallbacks": ["elsewhere"]}
    derived = replies.build_request(main, answer, "deepseek/deepseek-flash", 1)
    assert derived["messages"][:-2] == messages
    assert derived["messages"][-2] == answer
    assert derived["messages"][-1]["role"] == "user"
    assert derived["api_key"] == main["api_key"] and derived["flops_backend"] == main["flops_backend"]
    assert [item["function"]["name"] for item in derived["tools"]] == [replies.TOOL_NAME]
    assert "fallbacks" not in derived
    assert main["tools"] == [{"name": "prior_tool"}]


@pytest.mark.parametrize(("encrypted", "agent_encrypted"), [(False, False), (True, False), (False, True)])
def test_chat_v2_completion_and_recommendation_http(encrypted, agent_encrypted, monkeypatch, caplog, tmp_path):
    draft = "我已重启，然后呢？"
    answer = "需要你重启开发客户端。"
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (tmp_path / "dad2026_priv.pem").write_bytes(private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    (tmp_path / "dad2026_pub.pem").write_bytes(private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    monkeypatch.setenv("FLOPS_DAD2026_KEY_DIR", str(tmp_path))
    caplog.set_level(logging.INFO, logger=replies.__name__)
    import server
    from agent.llm_system import user_provider_keys
    from agent.tools import chat_dispatch
    from infra.sqlite import get_conn

    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "0")
    monkeypatch.setattr(server, "_chatv2_shutdown_event", None)
    monkeypatch.setattr(server, "_suggest_conversation_title_sync", lambda *a, **k: (False, "", None))
    monkeypatch.setattr(server, "_video_preview_recover_pending_on_boot", lambda _: None)
    from subsystems.user_system import user_apis
    client_redis = redis.Redis(
        host=os.getenv("FLOWSYS_REDIS_HOST", user_apis.REDIS_HOST),
        port=int(os.getenv("FLOWSYS_REDIS_PORT", user_apis.REDIS_PORT)),
        db=int(os.getenv("FLOWSYS_REDIS_DB", user_apis.REDIS_USER_DB)),
        decode_responses=False,
    )
    monkeypatch.setattr(server.app.state, "redis_user", client_redis, raising=False)
    server.startup_event()
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: TEST_USER)
    user_provider_keys.set_user_provider_key(TEST_USER, "deepseek", "sk-test-replies")

    async def scenario():
        calls = []
        release = asyncio.Event()
        entered = asyncio.Event()

        class FakeClient:
            async def acompletion(self, **kwargs):
                calls.append(copy.deepcopy(kwargs))

                async def stream():
                    if kwargs.get("tool_choice"):
                        entered.set()
                        await release.wait()
                        yield TextStreamChunk("must stay off the UI")
                        yield ReasoningStreamChunk("must stay private")
                        yield ToolCallStreamChunk(index=0, id="reply-test", name=replies.TOOL_NAME,
                            arguments_delta=json.dumps({"common_ids": [], "custom_reply": draft}))
                        yield FinishStreamChunk("tool_calls", {"prompt_tokens": 99, "completion_tokens": 8})
                    else:
                        yield TextStreamChunk(answer)
                        yield FinishStreamChunk("stop", {"prompt_tokens": 10, "completion_tokens": 3})
                return stream()

        monkeypatch.setattr(chat_dispatch, "_llm_stream_client", FakeClient())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            headers = {"X-Flops-Device-Id": "reply-test-device"}
            create = {"encrypted": True, "k_conv_blob": base64.b64encode(b"wrapped-fixture").decode()} if encrypted else {}
            created = await client.post("/api/conversations", json=create, headers=headers)
            created.raise_for_status()
            cid = created.json()["id"]
            if agent_encrypted:
                from agent.conversation_system.store import patch_conversation_root_meta
                from agent.identity_system.storage import _agent_record_key

                agent_id = "recommendation-test-protected-agent"
                client_redis.set(_agent_record_key(TEST_USER, agent_id), json.dumps({
                    "encrypted": True, "created_at": "fixture", "k_agent_blob": "wrapped-fixture",
                }))
                assert patch_conversation_root_meta(client_redis, f"conversation:{TEST_USER}:{cid}",
                                                    {"bound_agent_id": agent_id})
            result_path = "/api/chat/v2/reply-recommendations"
            params = {"conversation_id": cid}
            assert (await client.get(result_path, params=params)).json() is None
            send = {"message": "请解释", "device_id": headers["X-Flops-Device-Id"]}
            if encrypted:
                send["k_conv_wire"] = server._wrap_kconv_wire(KEY)
            if agent_encrypted:
                send["k_agent_wire"] = server._wrap_kconv_wire(KEY)
            response = await asyncio.wait_for(
                client.post(f"/api/conversations/{cid}/chat_v2", json=send, headers=headers), timeout=8,
            )
            assert response.is_success, response.text
            frames = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
            if encrypted:
                frames = [
                    json.loads(aes_gcm_decrypt(base64.b64decode(frame["ciphertext"]), KEY))
                    if frame.get("type") == "encrypted_chunk" else frame
                    for frame in frames
                ]
            assert any(frame.get("done") is True for frame in frames)
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert (await client.get(result_path, params=params)).json() is None
            release.set()

            async def ready():
                while True:
                    value = await client.get(result_path, params=params)
                    value.raise_for_status()
                    if value.json():
                        assert value.headers["Cache-Control"] == "no-store"
                        return value.json()
                    await asyncio.sleep(0.02)

            result = await asyncio.wait_for(ready(), timeout=3)
            assert len(calls) == 2
            assert calls[1]["messages"][:-2] == calls[0]["messages"]
            assert calls[1]["messages"][-2] == {"role": "assistant", "content": answer}
            assert calls[1]["messages"][-1]["role"] == "user"
            assert [item["function"]["name"] for item in calls[1]["tools"]] == [replies.TOOL_NAME]
            assert draft not in response.text and "must stay" not in response.text
            if encrypted:
                assert "options" not in result
                sealed = json.loads(aes_gcm_decrypt(base64.b64decode(result["ciphertext"]), KEY))
                assert sealed == {**{k: v for k, v in result.items() if k != "ciphertext"}, "options": [draft]}
                raw = server.redis_client_user.get(replies._key(
                    TEST_USER, cid, result["run_id"], result["assistant_msg_id"], result["message_version"],
                ))
                assert draft.encode() not in raw
            elif agent_encrypted:
                from agent.conversation_system import protected_reply
                from agent.conversation_system.protected_reply_envelope import open_envelope

                scope = protected_reply.parse_scope(result["scope"], TEST_USER, cid)
                assert scope is not None and scope.agent_id == agent_id
                assert "options" not in result
                assert open_envelope(KEY, scope, "options", result["options_id"], result["ciphertext"]) == [draft]
                assert draft.encode() not in protected_reply.store().path.read_bytes()
                assert patch_conversation_root_meta(client_redis, f"conversation:{TEST_USER}:{cid}",
                                                    {"bound_agent_id": ""})
                assert patch_conversation_root_meta(client_redis, f"conversation:{TEST_USER}:{cid}",
                                                    {"bound_agent_id": agent_id})
                assert (await client.get(result_path, params=params)).json() is None
                return
            else:
                assert result["options"] == [draft]
            assert draft not in caplog.text and "must stay" not in caplog.text
            assert "outcome=ready" in caplog.text and "'prompt_tokens': 99" in caplog.text
            assert completions.recommendation_tail(TEST_USER, cid)[:3] == (
                result["run_id"], result["assistant_msg_id"], result["message_version"],
            )
            monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: "other-test-owner")
            assert (await client.get(result_path, params=params)).json() is None
            monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: TEST_USER)
            if encrypted:
                get_conn().execute("UPDATE messages SET content_ciphertext=? WHERE conversation_id=? AND msg_id=?",
                    (base64.b64encode(aes_gcm_encrypt(b'"version changed"', KEY)).decode(), cid, result["assistant_msg_id"]))
            else:
                get_conn().execute("UPDATE messages SET content=? WHERE conversation_id=? AND msg_id=?",
                    ("version changed", cid, result["assistant_msg_id"]))
            assert (await client.get(result_path, params=params)).json() is None

    asyncio.run(scenario())


def test_obsolete_or_timed_out_job_closes_provider_stream(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=replies.__name__)
    anchor = ("reply-test-run", "reply-test-message", 1, False)

    async def run(advance):
        closed = asyncio.Event()
        current = anchor

        class HeldClient:
            async def acompletion(self, **kwargs):
                nonlocal current

                async def stream():
                    nonlocal current
                    try:
                        yield TextStreamChunk("discarded")
                        if advance:
                            current = None
                        await asyncio.Event().wait()
                    finally:
                        closed.set()

                return stream()

        monkeypatch.setattr(replies.completions, "get", lambda *_: {
            "status": "completed", "messages": [[anchor[1], anchor[2]]],
        })
        monkeypatch.setattr(replies, "_current", lambda *_: current)
        monkeypatch.setattr(replies, "TIMEOUT", 0.5 if advance else 0.05)
        main = {"model": "deepseek/fixture", "messages": [{"role": "user", "content": "fixture"}]}
        await asyncio.wait_for(replies._generate(
            HeldClient(), None, TEST_USER, "reply-test-conv", anchor[0], anchor[1],
            False, None, main, {"role": "assistant", "content": "answer"}, "deepseek/fixture", 1,
        ), timeout=1)
        assert closed.is_set()

    asyncio.run(run(False))
    asyncio.run(run(True))
    assert "outcome=timeout" in caplog.text
    assert "outcome=obsolete" in caplog.text
    assert "discarded" not in caplog.text


@pytest.mark.parametrize(("backend", "question", "answer", "ids", "custom", "expected"), [
    ("chat", "请让开发客户端用上修复。",
     "要让运行中的开发客户端用上修复，需要你重启 yarn dev；我没有打断当前进程。",
     ["next_steps"], "我已重启，然后呢？", ["我已重启，然后呢？", "下一步怎么做？"]),
    ("responses", "Tell me when the setting has been saved.",
     "The setting is saved; no action is needed.", ["ok"], None, ["OK"]),
    ("chat", "这个选项有什么作用？",
     "它会重新连接。现在不必改动；以后若再次断线，可以试试重启。",
     ["ok"], "重启后如何验证？", ["OK", "重启后如何验证？"]),
    ("proxy", "The report export fails for me.",
     "Please check the export status and tell me whether it says Pending or Failed.",
     ["explain_more"], "Where can I check the export status?",
     ["Where can I check the export status?", "Explain a bit more"]),
])
def test_recommendation_through_provider_http(upstream, backend, question, answer, ids, custom, expected, monkeypatch):
    import server

    messages = [{"role": "user", "content": question}]
    arguments = json.dumps({"common_ids": ids, "custom_reply": custom})
    main = {"api_key": "test-transport-key", "model": "openai/fixture", "messages": messages}
    logical_model = "deepseek/fixture"
    if backend == "responses":
        logical_model = upstream.model
        upstream.directory()
        main.update(model="openai/fixture-codex", flops_backend="codex", api_key=upstream.cred["access_token"])
        upstream.queue.append((200, [done([REASON, {**CALL, "name": replies.TOOL_NAME, "arguments": arguments}])]))
    else:
        main["api_base"] = upstream.base + "/v1"
        deltas = [
            {"delta": {"tool_calls": [{"index": 0, "type": "function", "id": "test-tool",
                "function": {"name": replies.TOOL_NAME, "arguments": arguments}}]}, "finish_reason": None},
            {"delta": {}, "finish_reason": "tool_calls"},
        ]
        upstream.queue.append((200, [
            {"object": "chat.completion.chunk", "id": "test-provider-stream", "model": "fixture",
             "created": 1, "choices": [{"index": 0, **delta}]} for delta in deltas
        ]))
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        if backend == "proxy":
            logical_model = main["model"] = "openrouter/fixture"
            main["api_base"] = "http://fixture.invalid/api/v1"
            monkeypatch.setattr(server, "get_llm_proxy_url", lambda: upstream.base)
    locale = replies.catalog_language(question, answer)
    request = replies.build_request(main, {"role": "assistant", "content": answer}, logical_model, locale)
    assert asyncio.run(replies._collect(server._llm_stream_client, request, locale, {})) == expected
    actual = upstream.calls[-1][2]
    tool = actual["tools"][0]
    assert (tool.get("function") or tool)["name"] == replies.TOOL_NAME
    choice = actual["tool_choice"]
    assert (choice.get("function") or choice)["name"] == replies.TOOL_NAME
    assert len(actual["tools"]) == 1
    provider_messages = actual.get("input", actual.get("messages"))
    assert [message["role"] for message in provider_messages[-3:]] == ["user", "assistant", "user"]
    assert question in json.dumps(provider_messages[-3], ensure_ascii=False)
    assert answer in json.dumps(provider_messages[-2], ensure_ascii=False)
    task = json.dumps(provider_messages[-1], ensure_ascii=False)
    assert "Drafts do not establish that the user has acted" in task and "do not invent a specific check result" in task
