import asyncio
import base64
import copy
import json
import logging
import os
import time

import httpx
import pytest
import redis
from test_codex_backend import CALL, MSG, REASON, done, upstream  # noqa: F401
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
        ([], "👍", 1),
        ([], " ", 0),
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
            {"messages": [], "tools": [replies.TOOL_SCHEMA]}, {"role": "assistant", "content": "Done."}, "deepseek/deepseek-flash", locale,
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
def test_allows_status_drafts_without_inferring_context_from_the_words(draft):
    assert replies.parse_options(json.dumps({"common_ids": ["ok"], "custom_reply": draft}), 0) == [
        replies.CATALOG["ok"][0], draft,
    ]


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


@pytest.mark.parametrize("live", [True, False])
def test_confirmed_background_wait_lets_model_choose(monkeypatch, live):
    class Redis:
        def set(self, _key, payload, *, ex):
            assert ex == replies.TTL
            self.result = json.loads(payload)

    storage = Redis()
    archived = []
    calls = []

    class Model:
        async def acompletion(self, **kwargs):
            calls.append(kwargs)

            async def stream():
                yield ToolCallStreamChunk(index=0, id="fixture", name=replies.TOOL_NAME,
                    arguments_delta=json.dumps({"common_ids": ["ok"], "custom_reply": None}))
                yield FinishStreamChunk("tool_calls", {})

            return stream()

    from agent.conversation_system import protected_reply
    monkeypatch.setattr(protected_reply, "binding", lambda *_: None)
    monkeypatch.setattr(completions, "save_recommendation", lambda *args: archived.append(args))
    monkeypatch.setattr(completions, "get", lambda *_: {"status": "completed", "messages": [("msg", 1)]})
    monkeypatch.setattr(completions, "recommendation_source", lambda *_: True)
    monkeypatch.setattr(replies, "_current", lambda *_: ("run", "msg", 1, False) if live else None)
    monkeypatch.setattr(replies, "get_subagent_task_assoc", lambda *_: {
        "spawner_conversation_id": "parent", "track": "notify", "run_id": "run",
    })
    asyncio.run(replies._generate(
        Model(), storage, "fixture", "parent", "run", "msg", False, None,
        {"messages": [], "tools": [replies.TOOL_SCHEMA]}, {"role": "assistant", "content": "后台任务已经启动。"},
        "deepseek/deepseek-flash", 0, background_tasks={("executor", "task")},
    ))
    assert len(calls) == 1
    assert "background task started in this run is still pending" in calls[0]["messages"][-1]["content"]
    assert f"Use {replies.TOOL_NAME} exactly once" in calls[0]["messages"][-1]["content"]
    assert hasattr(storage, "result") == live
    assert archived[0][-3:] == ({"outcome": "scheduled", "call": None}, 0, None)
    details, count, options = archived[-1][-3:]
    assert details["outcome"] == "ready" and details["call"]["model"] == "deepseek/deepseek-flash"
    assert count == 1 and json.loads(options) == [replies.CATALOG["ok"][0]]


def test_new_run_does_not_cancel_another_runs_recommendation(monkeypatch):
    async def scenario():
        started = []
        finished = []
        release = asyncio.Event()

        async def generate(_llm, _redis, _uid, _cid, rid, *_args, **_kwargs):
            started.append(rid)
            await release.wait()
            finished.append(rid)

        monkeypatch.setattr(replies, "_generate", generate)
        monkeypatch.setattr(replies, "notify_ready", None)
        for rid in ("first", "second", "second"):
            replies.schedule(None, None, TEST_USER, "fixture", rid, "message", False, None,
                             {}, {}, "model", 0)
            await asyncio.sleep(0)
        assert started == ["first", "second"]
        release.set()
        await asyncio.gather(*(replies._tasks[(TEST_USER, "fixture", rid)] for rid in started))
        assert finished == started

    asyncio.run(scenario())


def test_keeps_wire_history_and_tool_configuration():
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "show me"},
        {"role": "assistant", "tool_calls": [{"id": "paired", "function": {"name": "prior_tool"}}]},
        {"role": "tool", "tool_call_id": "paired", "content": "previous result"},
    ]
    answer = {"role": "assistant", "content": "final answer"}
    main = {"messages": messages, "model": "same", "api_key": "fixture", "flops_backend": "deepseek",
            "tools": [{"name": "prior_tool"}, replies.TOOL_SCHEMA], "fallbacks": ["elsewhere"],
            "tool_choice": "auto", "parallel_tool_calls": True,
            "max_completion_tokens": 10000, "reasoning_effort": "high", "timeout": 90}
    derived = replies.build_request(main, answer, "deepseek/deepseek-flash", 1)
    assert derived["messages"][:-2] == messages
    assert derived["messages"][-2] == answer
    assert derived["messages"][-1]["role"] == "user"
    assert derived["api_key"] == main["api_key"] and derived["flops_backend"] == main["flops_backend"]
    assert derived["tools"] == main["tools"]
    assert derived["tool_choice"] == main["tool_choice"]
    assert derived["parallel_tool_calls"] == main["parallel_tool_calls"]
    assert "fallbacks" not in derived
    assert {key: derived[key] for key in ("max_completion_tokens", "reasoning_effort", "timeout")} == {
        "max_completion_tokens": 10000, "reasoning_effort": "high", "timeout": 90,
    }
    assert "max_tokens" not in derived
    assert main["tools"] == [{"name": "prior_tool"}, replies.TOOL_SCHEMA]


def test_call_summary_keeps_safe_request_parameters_only():
    request = {
        "max_tokens": 512,
        "tools": [{"name": "recommend_replies", "description": "fixture-private"}],
        "messages": [{"content": "fixture-private"}],
        "api_base": "https://provider.test/v1?credential=fixture-private",
        "api_key": "fixture-private",
        "extra_headers": {"Authorization": "fixture-private"},
        "extra_body": {"thinking": {"type": "disabled", "unexpected": "fixture-private"}},
    }
    assert replies._call_params(request, "fixture-model") == {
        "model": "fixture-model", "max_tokens": 512, "tools_count": 1,
        "extra_headers": True, "api_base": "https://provider.test", "thinking": {"type": "disabled"},
    }


@pytest.mark.parametrize(("encrypted", "agent_encrypted", "with_tool"), [
    (False, False, False), (True, False, False), (False, True, False), (False, False, True),
    (True, False, True), (False, True, True),
])
def test_chat_v2_completion_and_recommendation_http(encrypted, agent_encrypted, with_tool, monkeypatch, caplog, tmp_path):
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
        notified = asyncio.Event()
        recommendation_args = {"common_ids": [], "custom_reply": draft}
        provider_failure = False
        transient_failure = False

        broadcast = server._inbox_sse_broadcast_line

        async def watch_reply_update(user_id, line):
            await broadcast(user_id, line)
            event = json.loads(line.removeprefix("data: "))
            if user_id == TEST_USER and event.get("type") == "reply_recommendations_changed":
                assert event["protected"] == agent_encrypted
                notified.set()

        monkeypatch.setattr(server, "_inbox_sse_broadcast_line", watch_reply_update)
        if with_tool:
            from agent.conversation_system.flops_runner import FlopsRunner

            after_tool = FlopsRunner.after_tool

            async def finish_tool(runner, call, result):
                if call.function.name == replies.TOOL_NAME:
                    assert result["success"] is False and "Safety restriction" in result["error"]
                    assert replies.TOOL_SCHEMA not in runner.visible_tools()
                processed = await after_tool(runner, call, result)
                if call.function.name == "get_current_time":
                    runner._recommendation_background_tasks.add(("executor", "background-fixture"))
                    monkeypatch.setattr(replies, "get_subagent_task_assoc", lambda *_: {
                        "spawner_conversation_id": runner.conversation_id,
                        "run_id": runner.chat_run_id, "track": "notify", "execution_status": "running",
                    })
                return processed

            monkeypatch.setattr(FlopsRunner, "after_tool", finish_tool)
            execute = FlopsRunner._execute_streaming

            async def execute_slot(runner, call, *args, **kwargs):
                assert call.function.name != replies.TOOL_NAME
                return await execute(runner, call, *args, **kwargs)

            monkeypatch.setattr(FlopsRunner, "_execute_streaming", execute_slot)

        class TemporaryProviderError(RuntimeError):
            status_code = 503

        class FakeClient:
            async def acompletion(self, **kwargs):
                calls.append(copy.deepcopy(kwargs))
                attempt = len(calls)

                async def stream():
                    nonlocal transient_failure
                    if replies.RECOMMENDATION_MODEL_KWARG in kwargs:
                        entered.set()
                        await release.wait()
                        if provider_failure:
                            raise RuntimeError("must stay private")
                        if transient_failure:
                            transient_failure = False
                            yield ToolCallStreamChunk(index=0, id="discarded-attempt", name=replies.TOOL_NAME,
                                arguments_delta='{"common_ids":')
                            raise TemporaryProviderError("must stay private")
                        yield TextStreamChunk("must stay off the UI")
                        yield ReasoningStreamChunk("must stay private")
                        yield ToolCallStreamChunk(index=0, id="reply-test", name=replies.TOOL_NAME,
                            arguments_delta=json.dumps(recommendation_args))
                        yield FinishStreamChunk("tool_calls", {"prompt_tokens": 99, "completion_tokens": 8})
                    elif with_tool and attempt == 1:
                        yield ToolCallStreamChunk(index=0, id="denied", name=replies.TOOL_NAME,
                            arguments_delta='{"common_ids":["ok"],"custom_reply":null}')
                        yield ToolCallStreamChunk(index=1, id="get-time", name="get_current_time", arguments_delta="{}")
                        yield FinishStreamChunk("tool_calls", {"prompt_tokens": 10, "completion_tokens": 3})
                    else:
                        yield TextStreamChunk(answer)
                        yield FinishStreamChunk(None if with_tool and attempt == 2 else "stop",
                                                {"prompt_tokens": 10, "completion_tokens": 3})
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

                agent_id = f"recommendation-test-{cid}"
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
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
            except TimeoutError:
                pytest.fail(f"no recommendation: calls={len(calls)} "
                            f"frame_types={[frame.get('type') for frame in frames]} "
                            f"errors={[frame['error'] for frame in frames if frame.get('error')]}")
            assert not notified.is_set()
            archive_path = f"/api/conversations/{cid}/reply-recommendation-history"
            scheduled = (await client.get(archive_path)).json()["records"]
            assert len(scheduled) == 1
            assert scheduled[0]["outcome"] == "scheduled" and scheduled[0]["call"] is None
            assert sum(frame.get("type") == "llm_call_end" for frame in frames) == (2 if with_tool else 1)
            if with_tool:
                assert any(frame.get("type") == "tool_result" for frame in frames)
            assert (await client.get(result_path, params=params)).json() is None
            if not encrypted and not agent_encrypted and not with_tool:
                await asyncio.sleep(5.5)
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
            run_query = {"run_id": result["run_id"]}

            async def archived(query):
                while True:
                    history = await client.get(archive_path, params=query)
                    history.raise_for_status()
                    assert history.headers["Cache-Control"] == "no-store"
                    if history.json()["records"] and history.json()["records"][0]["outcome"] != "scheduled":
                        return history.json()["records"][0]
                    await asyncio.sleep(0.02)

            card = await asyncio.wait_for(archived(run_query), timeout=3)
            await asyncio.wait_for(notified.wait(), timeout=3)
            assert card["option_count"] == 1 and card["outcome"] == "ready"
            assert card["call"]["prompt_tokens"] == 99
            assert card["call"]["total_tokens"] == 107
            assert card["call"]["finish_reason"] == "tool_calls"
            if not encrypted and not agent_encrypted and not with_tool:
                assert card["call"]["duration_ms"] >= 5500
            assert "options" not in card and "ciphertext" not in card
            cache_key = replies._key(
                TEST_USER, cid, result["run_id"], result["assistant_msg_id"], result["message_version"],
            )
            cached = server.redis_client_user.get(cache_key)
            server.redis_client_user.delete(cache_key)
            assert (await client.get(result_path, params=params)).json() is None
            export_path = {"include_options": "true"}
            export = await client.get(archive_path, params=export_path)
            records = export.json()["records"]
            assert len(records) == 1
            if encrypted or agent_encrypted:
                assert draft not in export.text and "options" not in records[0]
                stored = get_conn().execute("SELECT options FROM conversation_reply_recommendations WHERE conversation_id=?", (cid,)).fetchone()
                assert draft not in stored[0]
            from scripts.dev_decrypt_diag import read_recommendations
            key_b64 = base64.b64encode(KEY).decode()
            diagnostic = {"user_id": TEST_USER, "conv_id": cid, "reply_recommendations": records,
                          "bound_agent_id": agent_id if agent_encrypted else None}
            if encrypted:
                diagnostic["k_conv_b64"] = key_b64
            if agent_encrypted:
                assert read_recommendations(diagnostic)[0]["options_unavailable"] == "missing_agent_key"
                diagnostic["k_agent_b64"] = key_b64
            assert read_recommendations(diagnostic)[0]["options"] == [draft]
            server.redis_client_user.set(cache_key, cached, ex=replies.TTL)
            monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: "other-test-owner")
            assert (await client.get(archive_path, params=export_path)).json()["records"] == []
            monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: TEST_USER)
            assert len(calls) == (3 if with_tool else 2)
            assert calls[-1]["messages"][:-2] == calls[-2]["messages"]
            if with_tool:
                assert any(message.get("tool_call_id") == "get-time" for message in calls[-2]["messages"])
                denied = next(message for message in calls[-2]["messages"] if message.get("tool_call_id") == "denied")
                assert "Safety restriction" in denied["content"]
                assert "background task started in this run is still pending" in calls[-1]["messages"][-1]["content"]
            assert calls[-1]["messages"][-2] == {"role": "assistant", "content": answer}
            assert calls[-1]["messages"][-1]["role"] == "user"
            assert calls[-1]["tools"] == calls[-2]["tools"]
            for call in calls[:-1]:
                assert call["tools"].count(replies.TOOL_SCHEMA) == 1
                assert replies.TOOL_NAME not in call["messages"][0]["content"]
            assert calls[-1].get("tool_choice") == calls[-2].get("tool_choice")
            assert draft not in response.text and "must stay" not in response.text
            assert draft not in caplog.text and "must stay" not in caplog.text
            if agent_encrypted:
                from agent.conversation_system import protected_reply

                scope = protected_reply.parse_scope(result["scope"], TEST_USER, cid)
                assert scope is not None
                protected_reply.store().expire_offers(result["expires_at"] + 1)
                assert protected_reply.store().read_offer(scope, result["options_id"], lambda _: True) is None
            recommendation_args.update(common_ids=["continue", "what_next"], custom_reply=None)
            follow_up = await asyncio.wait_for(
                client.post(f"/api/conversations/{cid}/chat_v2", json={**send, "message": "请继续"}, headers=headers),
                timeout=8,
            )
            follow_up.raise_for_status()
            newest = await asyncio.wait_for(ready(), timeout=3)
            assert newest["run_id"] != result["run_id"]
            newest_card = await asyncio.wait_for(archived({"run_id": newest["run_id"]}), timeout=3)
            assert newest_card["option_count"] == 2
            export = await client.get(archive_path, params=export_path)
            diagnostic["reply_recommendations"] = export.json()["records"]
            exported = {entry["run_id"]: entry for entry in read_recommendations(diagnostic)}
            assert {rid: entry["options"] for rid, entry in exported.items()} == {
                result["run_id"]: [draft],
                newest["run_id"]: [replies.CATALOG[choice][0] for choice in ("continue", "what_next")],
            }
            assert await archived(run_query) == card
            if encrypted:
                assert "options" not in result
                sealed = json.loads(aes_gcm_decrypt(base64.b64decode(result["ciphertext"]), KEY))
                assert sealed == {**{k: v for k, v in result.items() if k != "ciphertext"}, "options": [draft]}
                raw = server.redis_client_user.get(replies._key(
                    TEST_USER, cid, result["run_id"], result["assistant_msg_id"], result["message_version"],
                ))
                assert draft.encode() not in raw
            elif agent_encrypted:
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
                assert (await client.get(archive_path, params=export_path)).json()["records"] == []
                return
            else:
                assert result["options"] == [draft]
            assert "outcome=ready" in caplog.text and "'prompt_tokens': 99" in caplog.text
            assert completions.recommendation_tail(TEST_USER, cid)[:3] == (
                newest["run_id"], newest["assistant_msg_id"], newest["message_version"],
            )
            monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: "other-test-owner")
            assert (await client.get(result_path, params=params)).json() is None
            assert (await client.get(archive_path, params=export_path)).json()["records"] == []
            monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: TEST_USER)
            if encrypted:
                get_conn().execute("UPDATE messages SET content_ciphertext=? WHERE conversation_id=? AND msg_id=?",
                    (base64.b64encode(aes_gcm_encrypt(b'"version changed"', KEY)).decode(), cid, result["assistant_msg_id"]))
            else:
                get_conn().execute("UPDATE messages SET content=? WHERE conversation_id=? AND msg_id=?",
                    ("version changed", cid, result["assistant_msg_id"]))
            assert (await client.get(archive_path, params=run_query)).json()["records"] == []
            assert get_conn().execute(
                "SELECT 1 FROM conversation_reply_recommendations WHERE conversation_id=? AND run_id=?",
                (cid, result["run_id"]),
            ).fetchone() is None
            assert (await client.get(result_path, params=params)).json()["run_id"] == newest["run_id"]
            if not encrypted:
                transient_failure = True
                attempts_before = len(calls)
                recovered = await client.post(
                    f"/api/conversations/{cid}/chat_v2", json=send, headers=headers,
                )
                recovered.raise_for_status()
                recovery = await asyncio.wait_for(ready(), timeout=4)
                assert recovery["options"] == newest["options"]
                recovered_card = await asyncio.wait_for(archived({"run_id": recovery["run_id"]}), timeout=3)
                assert recovered_card["outcome"] == "ready"
                assert recovered_card["call"]["prompt_tokens"] == 99
                assert len(calls) == attempts_before + 3
                provider_failure = True
                failed = await client.post(
                    f"/api/conversations/{cid}/chat_v2", json=send, headers=headers,
                )
                failed.raise_for_status()
                latest = completions.recommendation_tail(TEST_USER, cid)
                assert latest is not None and latest[0] != recovery["run_id"]
                failed_card = await asyncio.wait_for(archived({"run_id": latest[0]}), timeout=3)
                assert failed_card["outcome"] == "request_failed"
                assert failed_card["option_count"] == 0
                assert failed_card["call"]["model"] == card["call"]["model"]
                assert "must stay private" not in json.dumps(failed_card)
                assert (await client.get(result_path, params=params)).json() is None
                get_conn().execute("UPDATE conversations SET encrypted=1 WHERE id=?", (cid,))
                assert get_conn().execute(
                    "SELECT 1 FROM conversation_reply_recommendations WHERE conversation_id=?", (cid,),
                ).fetchone() is None

    asyncio.run(scenario())


def test_obsolete_job_closes_provider_stream(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=replies.__name__)
    anchor = ("reply-test-run", "reply-test-message", 1, False)

    async def run():
        closed = asyncio.Event()
        finish_close = asyncio.Event()
        archived = asyncio.Event()
        saved = []
        loop = asyncio.get_running_loop()
        current = anchor

        def save(*args):
            if args[-3]["outcome"] == "scheduled":
                return
            saved.append(args[-3:])
            loop.call_soon_threadsafe(archived.set)

        class HeldClient:
            async def acompletion(self, **kwargs):
                nonlocal current

                async def stream():
                    nonlocal current
                    try:
                        yield TextStreamChunk("discarded")
                        current = None
                        await asyncio.Event().wait()
                    finally:
                        try:
                            await finish_close.wait()
                        finally:
                            closed.set()

                return stream()

        monkeypatch.setattr(replies.completions, "get", lambda *_: {
            "status": "completed", "messages": [[anchor[1], anchor[2]]],
        })
        monkeypatch.setattr(replies.completions, "recommendation_source", lambda *_: current is not None)
        monkeypatch.setattr(replies.completions, "save_recommendation", save)
        main = {"model": "deepseek/fixture", "messages": [{"role": "user", "content": "fixture"}],
                "tools": [replies.TOOL_SCHEMA]}
        job = asyncio.create_task(replies._generate(
            HeldClient(), None, TEST_USER, "reply-test-conv", anchor[0], anchor[1],
            False, None, main, {"role": "assistant", "content": "answer"}, "deepseek/fixture", 1,
        ))
        try:
            await asyncio.wait_for(archived.wait(), timeout=2)
            assert not closed.is_set()
            [(metadata, count, options)] = saved
            assert metadata["outcome"] == "obsolete"
            assert metadata["call"]["model"] == "deepseek/fixture"
            assert count == 0 and options is None
        finally:
            finish_close.set()
            await asyncio.wait_for(job, timeout=2)
        assert closed.is_set()

    asyncio.run(run())
    assert "outcome=obsolete" in caplog.text
    assert "discarded" not in caplog.text


@pytest.mark.parametrize("responses_backend", ["codex", "siwc", "deepseek", "zhipu-coding"])
def test_responses_backend_keeps_fixed_recommendation_prefix(upstream, monkeypatch, responses_backend):
    from dataclasses import replace

    import server
    from agent.llm_system import responses_backend as responses, siwc_stream

    config = replace(responses.get_backend(responses_backend), base_url=upstream.base, use_proxy=False)
    monkeypatch.setitem(responses._BACKENDS, responses_backend, config)
    if responses_backend == "siwc":
        monkeypatch.setattr(siwc_stream, "SIWC_BACKEND_CONFIG", config)

    main = {
        "model": "openai/fixture", "api_key": upstream.cred["access_token"], "stream": True,
        "flops_backend": responses_backend, "parallel_tool_calls": True,
        "messages": [{"role": "system", "content": "Stable fixture instructions."},
                     {"role": "user", "content": "Is the fixture ready?"}],
        "tools": [{"type": "function", "function": {
            "name": "fixture_read", "parameters": {"type": "object"},
        }}, replies.TOOL_SCHEMA],
    }
    selected = {**CALL, "name": replies.TOOL_NAME, "arguments": '{"common_ids":["ok"],"custom_reply":null}'}
    upstream.queue.extend([(200, [done([MSG])]), (200, [done([selected])])])

    async def run():
        stream = await server._llm_stream_client.acompletion(**main)
        try:
            async for _ in stream:
                pass
        finally:
            await stream.aclose()
        request = replies.build_request(main, {"role": "assistant", "content": "OK"}, "fixture", 1)
        assert await replies._collect(server._llm_stream_client, request, 1, {}, {}) == ["OK"]

    asyncio.run(run())
    (_, first_path, first, _), (_, follow_path, follow, _) = upstream.calls[-2:]
    assert first_path == follow_path
    assert first == {**follow, "input": follow["input"][:-2]}
    assert [item["name"] for item in follow["tools"]] == ["fixture_read", replies.TOOL_NAME]
    assert "tool_choice" not in follow
    assert [item["role"] for item in follow["input"][-2:]] == ["assistant", "user"]
    assert replies.TOOL_NAME in json.dumps(follow["input"][-1])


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
def test_recommendation_through_provider_http(upstream, backend, question, answer, ids, custom, expected, monkeypatch, tmp_path):
    import server
    from agent.llm_system import request_capture as capture, request_capture_store as store

    messages = [{"role": "user", "content": question}]
    arguments = json.dumps({"common_ids": ids, "custom_reply": custom})
    main = {"api_key": "test-transport-key", "model": "openai/fixture", "messages": messages,
            "tools": [{"type": "function", "function": {"name": "fixture_read", "parameters": {"type": "object"}}},
                      replies.TOOL_SCHEMA], "stream": True}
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
        chunks = [
            {"object": "chat.completion.chunk", "id": "test-provider-stream", "model": "fixture",
             "created": 1, "choices": [{"index": 0, **delta}]} for delta in deltas
        ]
        def provider_stream():
            yield chunks[0]
            if backend == "proxy":
                time.sleep(5.5)
            yield chunks[1]

        upstream.queue.append((200, provider_stream()))
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        if backend == "proxy":
            logical_model = main["model"] = "openrouter/fixture"
            main["api_base"] = "http://fixture.invalid/api/v1"
            monkeypatch.setattr(server, "get_llm_proxy_url", lambda: upstream.base)
    locale = replies.catalog_language(question, answer)
    request = replies.build_request(main, {"role": "assistant", "content": answer}, logical_model, locale)
    if backend == "chat":
        monkeypatch.setattr(store, "DATA_DIR", tmp_path)
        monkeypatch.setattr(store, "PLAINTEXT_CAPTURE_OWNERS", frozenset({TEST_USER}))
        monkeypatch.setattr(capture, "_writer", capture._Writer())
        archive = store.CaptureStore()
        archive.enable(TEST_USER, "chat-capture-fixture")
        context = capture.CaptureContext(TEST_USER, "chat-capture-fixture", logical_model,
                                         purpose="reply_recommendation")
        request[capture.CAPTURE_KWARG] = lambda: context
    if backend == "chat":
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        baseline = {"object": "chat.completion.chunk", "id": "test-provider-stream",
                    "model": "fixture", "created": 1,
                    "choices": [{"index": 0, "delta": {"content": answer}, "finish_reason": "stop"}]}
        upstream.queue.appendleft((200, [baseline]))

        async def run_main():
            stream = await server._llm_stream_client.acompletion(**main)
            try:
                async for _ in stream:
                    pass
            finally:
                await stream.aclose()

        asyncio.run(run_main())
    assert asyncio.run(replies._collect(server._llm_stream_client, request, locale, {}, {})) == expected
    actual = upstream.calls[-1][2]
    if backend == "chat":
        first = upstream.calls[-2][2]
        assert first == {**actual, "messages": actual["messages"][:-2]}
        capture._writer.jobs.join()
        [record] = archive.rows(TEST_USER, "chat-capture-fixture")
        assert record["backend"] == "chat_completions" and record["terminal"] == "tool_calls"
        raw, _ = capture.read_record(record)
        assert json.loads(raw) == actual
        assert b"test-transport-key" not in raw
    tool = actual["tools"][-1]
    assert (tool.get("function") or tool)["name"] == replies.TOOL_NAME
    assert "tool_choice" not in actual
    assert len(actual["tools"]) == 2
    provider_messages = actual.get("input", actual.get("messages"))
    assert [message["role"] for message in provider_messages[-3:]] == ["user", "assistant", "user"]
    assert question in json.dumps(provider_messages[-3], ensure_ascii=False)
    assert answer in json.dumps(provider_messages[-2], ensure_ascii=False)
    task = json.dumps(provider_messages[-1], ensure_ascii=False)
    assert "Drafts do not establish that the user has acted" in task and "do not invent a specific check result" in task


def test_codex_provider_wire_keeps_ordered_prefix_and_rejects_other_tools(upstream):
    import server
    from agent.llm_system.codex_stream import session_cache_key
    from agent.llm_system.responses_metadata import NativeHistory, fingerprint
    from agent.llm_system.stream_chunks import ResponsesStateFinishChunk

    names = ["fixture_add", "fixture_read"]
    tools = [{"type": "function", "function": {
        "name": name, "description": "Synthetic local schema", "parameters": {"type": "object"},
    }} for name in names] + [replies.TOOL_SCHEMA]
    messages = [
        {"role": "system", "content": "Synthetic stable system context. " * 180},
        {"role": "user", "content": "Check this fixture"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "type": "function", "id": CALL["call_id"],
            "function": {"name": CALL["name"], "arguments": CALL["arguments"]},
        }]},
        {"role": "tool", "tool_call_id": CALL["call_id"], "content": "Synthetic tool result"},
    ]
    key = session_cache_key(TEST_USER, "fixture-conversation")
    upstream.directory()
    upstream.queue.append((200, [done([REASON, MSG])]))
    hosted = [{"type": "web_search"}]
    main_chunks = asyncio.run(upstream.call(messages, tools=tools, prompt_cache_key=key,
                                           reasoning_effort="low", parallel_tool_calls=True,
                                           responses_tools=hosted))
    output = next(chunk.output_items for chunk in main_chunks if isinstance(chunk, ResponsesStateFinishChunk))
    answer = {"role": "assistant", "content": "OK"}
    answer["_responses_history"] = NativeHistory(list(output), fingerprint(answer))
    main = {"messages": messages, "model": "openai/fixture-codex", "flops_backend": "codex",
            "api_key": upstream.cred["access_token"], "tools": tools, "prompt_cache_key": key,
            "reasoning_effort": "low", "parallel_tool_calls": True,
            "responses_tools": hosted}
    request = replies.build_request(main, answer, upstream.model, 1)
    selected = {**CALL, "name": replies.TOOL_NAME, "arguments": '{"common_ids":["ok"],"custom_reply":null}'}
    legacy = {**request, "tools": [replies.TOOL_SCHEMA], "parallel_tool_calls": False,
              "messages": [*messages, {"role": "assistant", "content": "OK"}, request["messages"][-1]]}
    for req, cached in ((legacy, 0), (request, 1024)):
        upstream.queue.append((200, [done([selected], input_tokens=1800, output_tokens=10,
                                         input_tokens_details={"cached_tokens": cached})]))
        metrics = {}
        assert asyncio.run(replies._collect(server._llm_stream_client, req, 1, {}, metrics)) == ["OK"]
        assert metrics["cached_tokens"] == cached

    (_, first_path, first, first_headers), (_, _, old, _), (_, next_path, follow_up, next_headers) = upstream.calls[-3:]
    assert first_path == next_path
    assert first["model"] == follow_up["model"]
    assert first["prompt_cache_key"] == follow_up["prompt_cache_key"] == key
    assert first_headers["session-id"] == next_headers["session-id"] == key
    assert first["instructions"] == old["instructions"] == follow_up["instructions"]
    assert first["input"] == old["input"][:len(first["input"])] == follow_up["input"][:len(first["input"])]
    assert old["tools"][0] != first["tools"][0]
    assert first["tools"] == follow_up["tools"]
    assert [tool["name"] for tool in follow_up["tools"] if tool["type"] == "function"] == [*names, replies.TOOL_NAME]
    assert "tool_choice" not in follow_up and "tool_choice" not in first
    assert follow_up["parallel_tool_calls"] == first["parallel_tool_calls"]
    assert [item["type"] for item in follow_up["input"][-3:]] == ["reasoning", "message", "message"]
    assert follow_up["input"][-3]["encrypted_content"] == REASON["encrypted_content"]
    assert follow_up["input"][-1]["role"] == "user"

    upstream.queue.append((200, [done([CALL])]))
    with pytest.raises(replies.InvalidRecommendation):
        asyncio.run(replies._collect(server._llm_stream_client, request, 1, {}, {}))


@pytest.mark.parametrize("mode", ["ordinary", "encrypted", "protected_agent", "disabled", "protected_disabled"])
@pytest.mark.parametrize("contains_credential", [False, True])
def test_recommendation_capture_uses_same_control_with_its_own_http_record(
    upstream, monkeypatch, tmp_path, mode, contains_credential,
):
    import server
    from agent.conversation_system import protected_reply
    from agent.conversation_system.agent_run_crypto import AgentRunCrypto, active_agent_run_crypto
    from agent.llm_system import request_capture as capture, request_capture_store as store

    uid = upstream.uid
    cid, rid, mid = "capture-test-conversation", "capture-test-run", "capture-test-message"
    encrypted = mode == "encrypted"
    binding = ("fixture-agent", "fixture-binding", "fixture-revision") if mode.startswith("protected_") else None
    monkeypatch.setattr(store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(store, "PLAINTEXT_CAPTURE_OWNERS", frozenset({uid}))
    monkeypatch.setattr(capture, "_writer", capture._Writer())
    archive = store.CaptureStore()
    archive.enable(uid, cid)
    if mode.endswith("disabled"):
        archive.disable(uid, cid)
    monkeypatch.setattr(completions, "get", lambda *_: {"status": "completed", "messages": [[mid, 1]]})
    monkeypatch.setattr(completions, "recommendation_source", lambda *_: True)
    monkeypatch.setattr(completions, "save_recommendation", lambda *_: None)
    current_binding = binding
    monkeypatch.setattr(protected_reply, "binding", lambda *_: current_binding)
    monkeypatch.setattr(replies, "_current", lambda *_: None)

    upstream.directory()
    task = {**CALL, "name": replies.TOOL_NAME, "arguments": '{"common_ids":["ok"],"custom_reply":null}'}
    usage = dict(input_tokens=2048, output_tokens=15, input_tokens_details={"cached_tokens": 1024})
    upstream.queue.extend([(200, [done([task], **usage)])] * 2)
    messages = [{"role": "user", "content": "synthetic-capture-fixture"}]
    tools = [{"type": "function", "function": {"name": f"fixture_tool_{index}", "parameters": {
        "type": "object", "properties": {"nested": {"type": "object", "properties": {
            "authorization": {"type": "string", "description": "Credential field declaration"},
        }}}},
    }} for index in range(32)] + [replies.TOOL_SCHEMA]
    request = {"messages": messages, "model": "openai/fixture-codex", "flops_backend": "codex",
               "api_key": upstream.cred["access_token"], "tools": tools}
    auth = protected_reply.RunAuthorization(uid, cid, binding) if binding else None
    crypto = AgentRunCrypto(auth, rid, KEY) if auth else None
    synthetic_secret = "synthetic-opaque-fixture-credential"
    answer = json.dumps({"status": "fixture answer", "access_token": synthetic_secret}) if contains_credential else "fixture answer"
    context = capture.CaptureContext(uid, cid, upstream.model, run_id=rid, purpose="main",
                                     agent_scope=crypto.marker if crypto else None)
    async def main_call():
        if auth:
            token = protected_reply.active_run_authorization.set(auth)
            crypto_token = active_agent_run_crypto.set(crypto)
            try:
                await upstream.call(messages, tools=tools, **{capture.CAPTURE_KWARG: lambda: context})
            finally:
                active_agent_run_crypto.reset(crypto_token)
                protected_reply.active_run_authorization.reset(token)
        else:
            await upstream.call(messages, tools=tools, **{capture.CAPTURE_KWARG: lambda: context})

    async def scenario():
        await asyncio.gather(main_call(), replies._generate(
            server._llm_stream_client, None, uid, cid, rid, mid, encrypted,
            KEY if encrypted else None, request, {"role": "assistant", "content": answer},
            upstream.model, 1, agent_binding=binding, agent_key=KEY if binding else None,
        ))

    asyncio.run(scenario())
    capture._writer.jobs.join()
    records = archive.rows(uid, cid)
    assert upstream.calls[-2][2]["tools"] == upstream.calls[-1][2]["tools"]
    if mode.endswith("disabled"):
        assert records == []
        return
    by_purpose = {record["purpose"]: record for record in records}
    assert len(records) == 2 and set(by_purpose) == {"main", "reply_recommendation"}
    main, recommendation = by_purpose["main"], by_purpose["reply_recommendation"]
    assert main["attempt_id"] != recommendation["attempt_id"]
    assert main["operation_id"] != recommendation["operation_id"]
    assert recommendation["request_id"] != main["request_id"]
    assert main["run_id"] == recommendation["run_id"] == rid
    if encrypted:
        assert recommendation["encoding"] == store.ENCRYPTED_ENCODING
        assert recommendation["payload_plaintext"] is None
    if crypto:
        from agent.llm_system import request_capture_api as api
        assert all(row["encoding"] == store.AGENT_ENCODING and row["payload_plaintext"] is None for row in records)
        key = crypto.derive_key("request-capture")
        monkeypatch.setattr(api, "_owner", lambda *_: {})
        page = api.records(cid, after=0, limit=5, user_id=uid)
        assert len(page["records"]) == 2
        from pathlib import Path
        from types import SimpleNamespace
        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "FlopsDesktop"))
        from python_core.shared.service.runtime_service import RuntimeService
        from python_core.shared.service.server import build_handler
        from python_core.client import srp_client
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from http.server import ThreadingHTTPServer
        from http.client import HTTPConnection
        import subprocess
        import sys
        from threading import Thread

        user_key = b"u" * 32
        key_blob = base64.b64encode(srp_client._aes_gcm_encrypt(KEY, user_key)).decode()
        session = SimpleNamespace(user_id=uid, server_base_url="http://capture-fixture", access_token="fixture",
                                  device_id="fixture", k_user_base64=base64.b64encode(user_key).decode())
        service = RuntimeService.__new__(RuntimeService)
        service.store = SimpleNamespace(load=lambda: session)
        service._load_session_or_raise = lambda: session
        service.client_remote = SimpleNamespace(get_conversation_meta=lambda **_kwargs: {
            "id": cid, "encrypted": False, "bound_agent_id": binding[0], "agent_binding_revision": binding[1],
            "agent_profile": {"encrypted": True, "agent_id": binding[0], "k_agent_blob": key_blob,
                              "key_revision": current_binding[2]},
        } if current_binding else {})
        app = FastAPI()
        app.include_router(api.router)
        app.dependency_overrides[api.get_current_user_id] = lambda: uid
        test_client = TestClient(app)
        def request_json(**kwargs):
            reply = test_client.get(kwargs["path"], params=kwargs["query"])
            reply.raise_for_status()
            return reply.json()
        monkeypatch.setattr("python_core.shared.http.request_json", request_json)
        with ThreadingHTTPServer(("127.0.0.1", 0), build_handler(service)) as listener:
            thread = Thread(target=listener.serve_forever, daemon=True)
            thread.start()
            try:
                cursor = 0
                for record in records:
                    conn = HTTPConnection("127.0.0.1", listener.server_port, timeout=10)
                    try:
                        conn.request("POST", "/core/chat/request_capture_records",
                                     body=json.dumps({"conversation_id": cid, "after": cursor}),
                                     headers={"Content-Type": "application/json"})
                        response = conn.getresponse()
                        assert response.status == 200
                        assert response.getheader("Cache-Control") == "no-store"
                        result = json.load(response)
                    finally:
                        conn.close()
                    [opened] = result["records"]
                    assert base64.b64decode(opened["payload_opened"]) == capture.read_record(record, key)[0]
                    cursor = result["next_after"]
                output = subprocess.check_output([
                    sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/analyze_request_capture.py"),
                    "--core-url", f"http://127.0.0.1:{listener.server_port}", "--user", uid, "--conversation", cid,
                ], text=True, timeout=20)
                lines = [json.loads(line) for line in output.splitlines()]
                assert {line["purpose"]: line["body_analysis"] for line in lines} == {
                    "main": "available", "reply_recommendation": "available",
                }
                assert synthetic_secret not in output
                assert "synthetic-capture-fixture" not in output
            finally:
                listener.shutdown()
                thread.join()
        current_binding = (binding[0], binding[1], "rotated")
        revoked = api.records(cid, after=0, limit=5, user_id=uid)
        assert revoked["records"] == [] and revoked["next_after"] == page["next_after"]
        assert service.request_capture_records({"conversation_id": cid})["records"] == []
        current_binding = None
        assert api.records(cid, after=0, limit=5, user_id=uid)["records"] == []
        with pytest.raises(Exception):
            capture.read_record(recommendation, KEY)
    else:
        key = KEY if encrypted else None
    body, private = capture.read_record(recommendation, key)
    wire = next(wire for _, _, wire, _ in upstream.calls[-2:] if len(wire["input"]) == 3)
    if contains_credential:
        assert synthetic_secret in json.dumps(wire)
    assert private["wire_encoding"] == "httpx-request-content"
    # Requests run concurrently. The recommendation adds the answer and its task message.
    bodies = {
        "reply_recommendation" if len(parsed["input"]) == 3 else "main": raw
        for parsed, raw in upstream.wire_bodies[-2:]
    }
    assert body == bodies["reply_recommendation"]
    assert capture.read_record(main, key)[0] == bodies["main"]
    assert upstream.cred["access_token"].encode() not in body
    assert recommendation["outcome"] == "completed" and recommendation["terminal"] == "response.completed"
    assert (recommendation["input_tokens"], recommendation["cached_tokens"]) == (2048, 1024)
