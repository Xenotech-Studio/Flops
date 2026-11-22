"""Catalog contracts and real product/executor wiring; no inference or user data."""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import logging
import os
import shlex
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid
import typing
from datetime import datetime

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(relative, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def api(monkeypatch):
    module = load("backend/agent/tools/subagent/api.py", "model_api")
    monkeypatch.setitem(sys.modules, "agent.tools.subagent.api", module)
    return module


@pytest.fixture
def cli():
    return load("FlopsDesktop/python_core/executor/cli_models.py", "cli_models")


@pytest.fixture
def errors():
    return load("FlopsDesktop/python_core/executor/agent_errors.py", "agent_errors")


def functions(relative, names, extra=None):
    tree = ast.parse((ROOT / relative).read_text())
    nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    assert {node.name for node in nodes} == set(names)
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *nodes], type_ignores=[])
    ast.fix_missing_locations(module)
    scope = {"asyncio": asyncio, "json": json, "logging": logging, "uuid": uuid, "datetime": datetime}
    scope.update({name: getattr(typing, name) for name in ("Any", "Dict", "List", "Optional", "cast")})
    scope.update(extra or {})
    exec(compile(module, str(ROOT / relative), "exec"), scope)
    return SimpleNamespace(**scope)


def rejected(model="gpt-6.1-sol"):
    return {"code": "model_not_found", "message": f"HTTP400 invalid_request_error: The '{model}' model is not supported when using Codex with a ChatGPT account."}


@pytest.mark.parametrize("model", ["gpt-5.3-codex", "gpt-6.1-sol"])
def test_mac_error_shapes_enriched_and_rejected_ids_excluded(api, model):
    original = {"ok": False, "exit_code": 1, "terminal_error": rejected(model)}
    catalog = {"models": [{"id": model}, {"id": "gpt-6-astra"}], "status": "ok"}
    query = AsyncMock(return_value=catalog)
    result = asyncio.run(api.enrich_model_failure(original, requested_model=model, discover=query))
    assert result["terminal_error"] == original["terminal_error"]
    assert result["model_discovery"]["models"] == [{"id": "gpt-6-astra"}]
    assert result["model_discovery"]["rejected_models"] == [model]
    assert original.get("model_discovery") is None
    query.assert_awaited_once()


@pytest.mark.parametrize("message", [
    "Model metadata for gpt-6.1-sol not found", "WARNING: Resuming with a different model",
    "Your account is on hold", "Account has been deactivated", "Not logged in", "Authentication failed",
    "Your account is suspended; model not found", "Account is frozen; invalid model",
    "Insufficient quota", "Rate limit reached", "Insufficient balance", "Network error", "Connection timed out",
])
def test_non_model_failures_do_not_discover(api, message):
    query = AsyncMock()
    original = {"exit_code": 1, "ok": False, "error": message}
    assert asyncio.run(api.enrich_model_failure(original, discover=query)) is original
    query.assert_not_awaited()


def test_launch_ack_or_recovered_error_not_terminal(api):
    for result in ({"ok": True, "task_id": "synthetic", "terminal_error": rejected()},
                   {"ok": True, "exit_code": 0, "terminal_error": rejected()}):
        assert api.terminal_model_error(result) is None


def test_stdout_text_and_reasoning_not_classified(api):
    result = {"exit_code": 1, "stdout": json.dumps({"type": "item.completed", "item": {
        "type": "reasoning", "text": "unsupported model"}})}
    assert api.terminal_model_error(result) is None
    result["stdout"] = "The 'gpt-test' model is not supported"
    assert api.terminal_model_error(result) is None


@pytest.mark.parametrize("kind", ["claude", "cursor", "codex", "flops"])
def test_four_types_and_ids_are_unmodified(api, monkeypatch, kind):
    model = "user-owner/provider/model-id" if kind == "flops" else "model-exact[1m]"
    raw = {"models": [{"id": model, "display_name": "Name", "api_key": "do-not-forward"}], "status": "ok"}
    monkeypatch.setattr(api, "_flops_models", lambda user: raw if user == "synthetic-user" else None)
    query = AsyncMock(return_value=raw)
    result = asyncio.run(api.discover_subagent_models(
        agent_type=kind, user_id="synthetic-user", device_id="synthetic-device", cwd="/project", query_executor=query,
        capabilities=[api.DISCOVERY_CAPABILITY]))
    assert result["models"] == [{"id": model, "display_name": "Name"}]
    assert result["source"]["entitlement_verified"] is False
    assert result["device_id"] == (None if kind == "flops" else "synthetic-device")
    if kind == "flops":
        query.assert_not_awaited()
    else:
        query.assert_awaited_once_with({"agent_type": kind, "cwd": "/project", "refresh": False})


@pytest.mark.parametrize("case,expected", [("old", "executor_upgrade_required"), ("offline", "executor_offline"),
                                         ("shape", "executor_query_unsupported_or_failed"), ("timeout", "timeout")])
def test_discovery_degradation(api, monkeypatch, case, expected):
    monkeypatch.setattr(api, "DISCOVERY_TIMEOUT", .01)
    async def slow(_):
        await asyncio.sleep(5)
    query = slow if case == "timeout" else None if case == "offline" else AsyncMock(return_value={"error": "Unknown tool"})
    result = asyncio.run(api.discover_subagent_models(agent_type="codex", user_id="test-user", device_id="test-device",
                                                     capabilities=[] if case == "old" else None, query_executor=query))
    assert result["models"] == []
    assert result["discovery_error"] == expected


def test_discovery_exception_preserves_original(api):
    result = asyncio.run(api.enrich_model_failure({"ok": False, "error": rejected()},
                        discover=AsyncMock(side_effect=RuntimeError("secret=must-not-echo"))))
    assert result["error"] == rejected()
    assert result["model_discovery"]["discovery_error"] == "query_failed"
    assert "must-not-echo" not in json.dumps(result)


def test_recent_rejection_is_scoped_and_expires(api, monkeypatch):
    api.remember_rejections(("u", "codex", "device", "/project"), {"rejected"})
    query = AsyncMock(return_value={"models": [{"id": "rejected"}, {"id": "good"}]})
    def run(user="u"):
        return asyncio.run(api.discover_subagent_models(agent_type="codex", user_id=user, device_id="device",
                                                       cwd="/project", query_executor=query))
    assert run()["models"] == [{"id": "good"}]
    assert len(run("other-user")["models"]) == 2
    monkeypatch.setattr(api.time, "monotonic", lambda: 10**12)
    assert len(run()["models"]) == 2


def test_cli_terminal_error_ignores_reasoning_and_preserves_long_message(errors):
    error = rejected()
    error["message"] += " diagnostic" * 300
    raw = "\n".join(map(json.dumps, [{"type": "item.completed", "item": {"type": "reasoning", "text": "PRIVATE"}},
                                 {"type": "turn.failed", "error": error}]))
    assert errors.terminal_error(raw, "WARN Model metadata not found", 1) == error
    assert errors.terminal_error(raw, "", 0) == error
    assert errors.terminal_error(raw + '\n' + json.dumps({"type": "turn.completed"}), "", 0) is None
    assert "PRIVATE" not in json.dumps(errors.terminal_error(raw, "", 1))
    assert len(error["message"]) > 400


def test_claude_account_on_hold_stays_error_without_model_query(errors, api):
    obj = {"type": "result", "is_error": True, "result": "Your account is on hold. Please contact support."}
    error = errors.error_from_event(obj)
    query = AsyncMock()
    result = asyncio.run(api.enrich_model_failure({"exit_code": 1, "terminal_error": error}, discover=query))
    assert result["terminal_error"]["message"] == obj["result"]
    query.assert_not_awaited()


def test_redaction_and_error_whitelist(errors):
    error = errors.clean_error({"message": "invalid model; api_key=example-secret Bearer example-token", "headers": {"authorization": "NEVER"}})
    assert "example-secret" not in json.dumps(error)
    assert "example-token" not in json.dumps(error)
    assert "headers" not in error


class FakeSession:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []
    def send(self, request):
        self.requests.append(request)
    def response(self, _id, **kwargs):
        return next(self.responses)


def test_codex_official_model_field_pagination_and_no_inference(cli):
    session = FakeSession([{}, {"data": [{"id": "ui-id", "model": "exact-cli-id", "displayName": "Readable"}], "nextCursor": "next"},
                           {"data": [{"model": "another"}], "nextCursor": None}])
    rows, truncated = cli.codex_models(session)
    assert [row["id"] for row in rows] == ["exact-cli-id", "another"]
    assert not truncated
    assert [x["method"] for x in session.requests] == ["initialize", "initialized", "model/list", "model/list"]
    assert session.requests[-1]["params"]["cursor"] == "next"


def test_claude_control_query_only_and_cursor_empty(cli):
    session = FakeSession([{"models": [{"value": "opus", "displayName": "Opus"}]}])
    rows, truncated = cli.claude_models(session)
    assert rows == [{"id": "opus", "display_name": "Opus"}]
    assert len(session.requests) == 1 and session.requests[0]["request"]["subtype"] == "initialize"
    assert cli.parse_cursor_models("\x1b[2KNo models available for this account.\n") == ([], False)
    with pytest.raises(cli.DiscoveryError):
        cli.parse_cursor_models("A new unsupported display format")


def test_cli_timeout_and_output_limit_reap_only_owned_process(cli, tmp_path):
    session = cli.Session([sys.executable, "-c", "import time;time.sleep(10)"], str(tmp_path), dict(os.environ), .05)
    try:
        with pytest.raises(cli.DiscoveryError, match="timeout"):
            session.line()
    finally:
        session.close()
    assert session.proc.poll() is not None
    session = cli.Session([sys.executable, "-c", "print('x'*1100000)"], str(tmp_path), dict(os.environ), 2)
    try:
        with pytest.raises(cli.DiscoveryError, match="output_limit"):
            session.line()
    finally:
        session.close()
    assert session.proc.poll() is not None


def test_legacy_error_and_unsupported_executor_preserve_terminal_error(api, errors):
    item = {"type": "item.completed", "item": {"type": "error", **rejected()}}
    result = {"exit_code": 1, "log_tail": json.dumps(item), "log_tail_truncated": True}
    query = AsyncMock(return_value=api.discovery_failure("codex", "old-device", "executor_upgrade_required"))
    enriched = asyncio.run(api.enrich_model_failure(result, discover=query))
    assert enriched["terminal_error"]["message"] == rejected()["message"]
    assert enriched["model_discovery"]["discovery_error"] == "executor_upgrade_required"
    assert errors.error_from_event(item)["message"] == rejected()["message"]


def test_flops_membership_not_limited_to_visible_page(api, monkeypatch):
    monkeypatch.setattr(api, "_flops_models", lambda user: {"models": [{"id": f"owner/provider/{i}"} for i in range(150)]})
    assert asyncio.run(api.flops_model_enabled("synthetic", "owner/provider/149")) is True
    assert asyncio.run(api.flops_model_enabled("synthetic", "provider/149")) is False


def test_subagent_schema_registration_and_start_continue_roundtrip():
    tree = ast.parse((ROOT / "backend/agent/tools/tool_defs.py").read_text())
    schema = next(ast.literal_eval(n) for n in ast.walk(tree) if isinstance(n, ast.Dict)
                  and any(isinstance(x, ast.Constant) and x.value == "subagent_list_models" for x in ast.walk(n))
                  and any(isinstance(k, ast.Constant) and k.value == "function" for k in n.keys))
    props = schema["function"]["parameters"]["properties"]
    assert props["agent_type"]["enum"] == ["claude", "cursor", "codex", "agy", "flops"]
    assert set(props) == {"agent_type", "device_id", "cwd", "refresh"}
    domain = next(n for n in tree.body if isinstance(n, ast.Assign)
                  and any(isinstance(t, ast.Name) and t.id == "LOCAL_EXECUTOR_TOOLS_BY_DOMAIN" for t in n.targets))
    assert "subagent_list_models" in ast.literal_eval(domain.value)["/tools/subagent"]
    scope = functions("backend/agent/tools/tool_routing.py", ["_subagent_translate_to_executor", "_subagent_track", "_subagent_agent_type"],
                      {"SUBAGENT_TYPES": {kind: {"executor_run_tool": "local_"+kind+"_agent"} for kind in ("claude", "cursor", "codex")}})
    for kind in ("claude", "cursor", "codex"):
        for tool in ("subagent_start", "subagent_continue"):
            for track in ("sync", "notify", "none"):
                _, args = scope._subagent_translate_to_executor(tool, {"agent_type": kind, "model": "model-exact", "track": track})
                assert args["model"] == "model-exact"
                assert bool(args.get("background")) == (track != "sync")
    name, args = scope._subagent_translate_to_executor("subagent_list_models", {"agent_type": "codex", "cwd": "/p", "refresh": True})
    assert name == "local_subagent_list_models" and args == {"agent_type": "codex", "cwd": "/p", "refresh": True}


@pytest.mark.parametrize("kind", ["claude", "cursor", "codex"])
@pytest.mark.parametrize("resume", [None, "same-session"])
def test_exact_id_reaches_cli_model_argument(kind, resume):
    name = f"_build_{kind}_agent_shell_command"
    scope = functions("FlopsDesktop/python_core/shared/service/runtime_service.py", [name],
                      {"os": os, "sys": SimpleNamespace(platform="linux"), "shlex": shlex})
    args = {"exe": kind, "model": "provider/model-exact", "resume_session_id": resume, "prompt": "synthetic test"}
    if kind != "claude":
        args["sub"] = ["exec"] if kind == "codex" else []
    if kind == "codex":
        args["cwd"] = "/project"
    argv = shlex.split(getattr(scope, name)(**args))
    index = argv.index("-m" if kind == "codex" else "--model")
    assert argv[index + 1] == "provider/model-exact"
    if resume:
        assert resume in argv


def test_queryable_task_failure_uses_shared_entry_and_keeps_rpc_ok_distinct(api):
    assoc = {"kind": "codex", "track": "none", "device_id": "target", "cwd": "/p",
             "requested_model": "gpt-6.1-sol", "spawner_conversation_id": "parent"}
    stored = {"task": assoc}
    discovery = AsyncMock(return_value={"models": [{"id": "gpt-6.1-sol"}, {"id": "gpt-6-astra"}]})
    scope = functions("server.py", ["_enrich_subagent_model_failure", "_subagent_task_result_with_models"], {
        "redis_client_user": object(), "_discover_subagent_models_on_device": discovery,
        "get_subagent_task_assoc": lambda r,u,t: stored.get(t),
        "set_subagent_task_assoc": lambda r,u,t,value: stored.update({t:value}),
    })
    result = asyncio.run(scope._subagent_task_result_with_models("u", "task", {
        "ok": True, "status": "finished", "exit_code": 1, "terminal_error": rejected()}))
    assert result["ok"] is True and result["exit_code"] == 1
    assert result["model_discovery"]["models"] == [{"id": "gpt-6-astra"}]
    discovery.assert_awaited_once_with("u", "parent", "codex", "target", "/p", True)
    again = asyncio.run(scope._subagent_task_result_with_models("u", "task", {"ok": True, "exit_code": 1}))
    assert again["model_discovery"] == result["model_discovery"]
    discovery.assert_awaited_once()


@pytest.mark.parametrize("track", ["notify", "none"])
def test_background_store_event_and_wake_order(api, track):
    events, stored, order = [], {}, []
    assoc = {"kind": "codex", "session_id": "session", "spawner_conversation_id": "conversation", "device_id": "device", "track": track}
    rich = {"terminal_error": rejected(), "model_discovery": {"models": [{"id": "valid"}], "status": "ok"}}
    async def enrich(data, *args):
        order.append("discover")
        return {**data, **rich}
    async def wake(*args, **kwargs):
        order.append("wake")
    def push(*args):
        order.append("push")
        events.append(args[-1])
    scope = functions("server.py", ["_subagent_cli_task_finished_with_models", "_subagent_cli_task_finished_push", "_subagent_saved_failure"], {
        "_enrich_subagent_model_failure": enrich, "redis_client_user": object(),
        "set_subagent_task_assoc": lambda r,u,t,a: stored.update({t:a}),
        "get_subagent_task_assoc": lambda r,u,t: stored.get(t),
        "get_subagent_session": lambda *args: {}, "upsert_subagent_session": Mock(),
        "reap_subagent_session_running_tasks": Mock(), "push_pending_task_event": push,
        "_wake_spawner_for_subagent": wake, "_evict_spawner_keys_for_subagent": Mock(),
        "task_origin": lambda *args: {},
    })
    asyncio.run(scope._subagent_cli_task_finished_with_models("user", "task", assoc,
                {"status": "exited", "exit_code": 1, "log_tail": "Warning " * 1000}))
    assert scope._subagent_saved_failure("user", task_id="task") == rich
    if track == "notify":
        assert order == ["discover", "push", "wake"]
        assert events[0]["terminal_error"] == rich["terminal_error"]
        assert events[0]["model_discovery"] == rich["model_discovery"]
        assert events[0]["agent_ok"] is False and len(events[0]["summary"]) == 400
    else:
        assert not events and order == ["discover"]


def test_notification_does_not_clip_rich_error():
    formatter = functions("backend/agent/conversation_system/task_events.py", ["_format_subagent_done_as_meta_user_content"])
    message = rejected()["message"] + " detail" * 400
    event = {"subagent_kind": "codex", "session_id": "s", "status": "failed", "exit_code": 1,
             "summary": "x" * 400, "terminal_error": {"message": message}, "model_discovery": {"models": [{"id": "exact"}]}}
    text = formatter._format_subagent_done_as_meta_user_content(event)
    assert message in text and '"id": "exact"' in text


def test_agy_done_notification_and_finished_push_forward_true_model(api):
    formatter = functions("backend/agent/conversation_system/task_events.py", ["_format_subagent_done_as_meta_user_content"])
    text = formatter._format_subagent_done_as_meta_user_content({
        "subagent_kind": "agy",
        "session_id": "50faaee9-257e-4648-af42-7bb29e0f328c",
        "model": "gemini-4-carbon-medium",
        "status": "done",
        "summary": "完成",
    })
    assert "Antigravity CLI" in text
    assert "- 模型: gemini-4-carbon-medium" in text
    events = []
    stored = {}
    upserted = []
    scope = functions("server.py", ["_subagent_cli_task_finished_with_models", "_subagent_cli_task_finished_push", "_subagent_saved_failure"], {
        "_enrich_subagent_model_failure": AsyncMock(side_effect=lambda data, *a: data),
        "redis_client_user": object(),
        "set_subagent_task_assoc": lambda r, u, t, a: stored.update({t: a}),
        "get_subagent_task_assoc": lambda r, u, t: stored.get(t),
        "get_subagent_session": lambda *args: {},
        "upsert_subagent_session": lambda r, u, s, d: upserted.append((s, d)),
        "reap_subagent_session_running_tasks": Mock(),
        "push_pending_task_event": lambda r, u, c, ev: events.append(ev),
        "_wake_spawner_for_subagent": AsyncMock(),
        "_evict_spawner_keys_for_subagent": Mock(),
        "task_origin": lambda *args: {},
    })
    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "user", "2a030e900d054674bd4dc53fc01f95ff",
        {"kind": "agy", "track": "notify", "session_id": "50faaee9-257e-4648-af42-7bb29e0f328c", "spawner_conversation_id": "parent"},
        {"status": "exited", "exit_code": 0, "agent_ok": True, "model": "gemini-4-carbon-medium", "log_tail": "done"},
    ))
    assert stored["2a030e900d054674bd4dc53fc01f95ff"]["model"] == "gemini-4-carbon-medium"
    assert upserted[0][1]["model"] == "gemini-4-carbon-medium"
    assert events[0]["model"] == "gemini-4-carbon-medium"
    assert events[0]["subagent_kind"] == "agy"


def test_agy_partial_notification_prefers_final_response_over_ndjson_log(api):
    events = []
    scope = functions("server.py", ["_subagent_cli_task_finished_with_models", "_subagent_cli_task_finished_push"], {
        "_enrich_subagent_model_failure": AsyncMock(side_effect=lambda data, *a: data),
        "redis_client_user": object(), "get_subagent_task_assoc": lambda *a: {},
        "set_subagent_task_assoc": lambda *a: None, "get_subagent_session": lambda *a: {},
        "upsert_subagent_session": lambda *a: None, "reap_subagent_session_running_tasks": Mock(),
        "push_pending_task_event": lambda _r, _u, _c, ev: events.append(ev),
        "_wake_spawner_for_subagent": AsyncMock(), "_evict_spawner_keys_for_subagent": Mock(),
        "task_origin": lambda *a: {},
    })
    denied = [{"action": "read_file", "reason": "approval required"}]
    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "u", "t", {"kind": "agy", "track": "notify", "session_id": "s", "spawner_conversation_id": "p"},
        {"status": "exited", "exit_code": 0, "agent_ok": False, "partial": True,
         "result_text": "the final answer", "log_tail": '{"event":"init","secret":"no"}',
         "terminal_error": {"code": "permission_denied_partial", "denied_actions": denied}},
    ))
    assert events[0]["status"] == "partial" and events[0]["agent_ok"] is False
    assert events[0]["summary"] == "the final answer"
    assert events[0]["terminal_error"]["denied_actions"] == denied


def test_flops_reads_only_terminal_run_errors(api):
    chunks = [json.dumps({"type": "thinking", "content": "PRIVATE"}),
              'data: ' + json.dumps({"done": True, "error": rejected()["message"]}) + '\n\n']
    assert api.run_failure_from_chunks(chunks)["message"] == rejected()["message"]
    assert "PRIVATE" not in json.dumps(api.run_failure_from_chunks(chunks))


def test_executor_wrapper_preserves_original_signature_and_offline_status(api):
    inner = AsyncMock(return_value={"success": False, "error_code": "executor_offline", "error": "offline", "device_id": "target"})
    scope = functions("server.py", ["_execute_via_executor"], {"_execute_via_executor_inner": inner})
    result = asyncio.run(scope._execute_via_executor(None, function_name="subagent_list_models", arguments={"agent_type": "codex"},
                                                    tool_domains=["/tools/subagent"], user_id="u", conversation_id="c"))
    assert result["discovery_error"] == "executor_offline" and result["models"] == []
    assert result["device_id"] == "target" and result["error"] == "offline"


def test_server_query_reuses_recorded_tool_task_and_actual_device(api):
    send = AsyncMock(return_value={"models": [{"id": "exact"}], "device_id": "untrusted-value", "status": "ok"})
    redis = SimpleNamespace(get=lambda key: json.dumps({"capabilities": [api.DISCOVERY_CAPABILITY]}))
    scope = functions("server.py", ["_discover_subagent_models_on_device"], {
        "redis_client_user": redis, "_executor_online_state": lambda rec: {"online": True},
        "_executor_record_key": lambda user, device: f"local_executor:{user}:{device}",
        "_send_run_tool_and_wait_stream": send,
    })
    result = asyncio.run(scope._discover_subagent_models_on_device("u", "c", "codex", "selected-device", "/p",
                                                                 query_task_id="registered-tool-task"))
    assert result["device_id"] == "selected-device" and result["models"] == [{"id": "exact"}]
    assert send.await_args.kwargs["task_id"] == "registered-tool-task"
    assert send.await_args.kwargs["tool_name"] == "local_subagent_list_models"


def test_executor_finished_fields_include_false_and_error():
    tree = ast.parse((ROOT / "FlopsDesktop/python_core/executor/bg_task_registry.py").read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_subagent_fields")
    node.decorator_list = []
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), node], type_ignores=[])
    ast.fix_missing_locations(module)
    scope = {}
    exec(compile(module, "bg_fields", "exec"), scope)
    result = scope["_subagent_fields"]({
        "kind": "subagent", "agent_ok": False, "partial": True,
        "denied_actions": [{"action": "read_file", "reason": "denied"}],
        "result_text_truncated": True, "result_text_total_chars": 9000, "result_state": "truncated",
        "terminal_error": rejected(),
        "agy_control": True, "superseded": True, "superseded_by_task_id": "t2",
        "superseded_by_sequence": 2, "background_tools_pending": True,
    })
    assert result["agent_ok"] is False and result["terminal_error"] == rejected()
    assert result["partial"] is True
    assert result["denied_actions"] == [{"action": "read_file", "reason": "denied"}]
    assert result["result_text_truncated"] is True and result["result_text_total_chars"] == 9000
    assert result["result_state"] == "truncated"
    assert result["agy_control"] is True
    assert result["superseded"] is True
    assert result["superseded_by_task_id"] == "t2"
    assert result["superseded_by_sequence"] == 2
    assert result["background_tools_pending"] is True


def test_agy_server_notification_handles_long_empty_denied_failed_and_legacy_core(api):
    events = []
    upserted = []
    stored = {}
    scope = functions("server.py", ["_subagent_cli_task_finished_with_models", "_subagent_cli_task_finished_push", "_subagent_saved_failure"], {
        "_enrich_subagent_model_failure": AsyncMock(side_effect=lambda data, *a: data),
        "redis_client_user": object(),
        "get_subagent_task_assoc": lambda _r, _u, t: stored.get(t, {}),
        "set_subagent_task_assoc": lambda _r, _u, t, a: stored.update({t: a}),
        "get_subagent_session": lambda *a: {},
        "upsert_subagent_session": lambda _r, _u, s, d: upserted.append((s, d)),
        "reap_subagent_session_running_tasks": Mock(),
        "push_pending_task_event": lambda _r, _u, _c, ev: events.append(ev),
        "_wake_spawner_for_subagent": AsyncMock(),
        "_evict_spawner_keys_for_subagent": Mock(),
        "task_origin": lambda *a: {},
    })
    formatter = functions("backend/agent/conversation_system/task_events.py", ["_format_subagent_done_as_meta_user_content"])
    sid = "86114624-945e-48aa-b23d-214e00f6cf49"
    assoc = {"kind": "agy", "track": "notify", "session_id": sid, "spawner_conversation_id": "parent"}

    # 1. Legacy Core without result_text: structured result.response in log_tail is extracted; init/thinking/tool ignored.
    legacy_ndjson = "\n".join([
        json.dumps({"event": "init", "conversation_id": sid, "init": {"prompt": "SECRET_USER_PROMPT"}}),
        json.dumps({"event": "step_update", "step_update": {"step_type": "thinking", "text_delta": "SECRET_THOUGHT"}}),
        json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command"}}),
        json.dumps({"event": "result", "result": {"conversation_id": sid, "status": "SUCCESS", "response": "旧Core恢复的结构化最终答复"}}),
    ])
    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "u", "t-legacy-ok", assoc, {"status": "exited", "exit_code": 0, "log_tail": legacy_ndjson},
    ))
    ev1 = events[-1]
    assert ev1["status"] == "done" and ev1["agent_ok"] is True
    assert ev1["summary"] == "旧Core恢复的结构化最终答复"
    meta1 = formatter._format_subagent_done_as_meta_user_content(ev1)
    assert "旧Core恢复的结构化最终答复" in meta1
    for leak in ("SECRET_USER_PROMPT", "SECRET_THOUGHT", "run_command", '{"event"'):
        assert leak not in meta1

    # 2. Legacy Core with truncated raw NDJSON log_tail (no complete result event): MUST NOT leak raw NDJSON line.
    truncated_raw_tail = 'f95ff","step_update":{"step_type":"thinking","text_delta":"RAW_NDJSON_FRAGMENT_' + ("x" * 500)
    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "u", "t-legacy-trunc", assoc, {"status": "exited", "exit_code": 0, "log_tail": truncated_raw_tail},
    ))
    ev2 = events[-1]
    assert ev2["summary"] == "" and ev2["result_state"] == "unparsed_log_tail"
    meta2 = formatter._format_subagent_done_as_meta_user_content(ev2)
    assert "RAW_NDJSON_FRAGMENT_" not in meta2 and "已拦截原始 NDJSON 行" in meta2

    # 3. Empty response SUCCESS + denied_actions (headless request-review rejected -> empty SUCCESS).
    denied = [{"action": "read_file", "target": "/tmp/x", "reason": "headless request-review rejected"}]
    empty_denied_tail = "\n".join([
        json.dumps({"event": "init", "conversation_id": sid, "init": {}}),
        json.dumps({"event": "result", "result": {"conversation_id": sid, "status": "SUCCESS", "response": "", "denied_actions": denied}}),
    ])
    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "u", "t-empty-denied", assoc, {"status": "exited", "exit_code": 0, "log_tail": empty_denied_tail},
    ))
    ev3 = events[-1]
    assert ev3["status"] == "partial" and ev3["partial"] is True and ev3["agent_ok"] is False
    assert ev3["summary"] == "" and ev3["result_state"] == "empty_response"
    assert ev3["denied_actions"] == denied
    assert scope._subagent_saved_failure("u", task_id="t-empty-denied")["denied_actions"] == denied
    meta3 = formatter._format_subagent_done_as_meta_user_content(ev3)
    assert "- 状态: partial" in meta3 and "headless request-review rejected" in meta3
    assert "AGY 最终 result.response 为空" in meta3
    assert '{"event":"init"' not in meta3

    # 4. Oversized result.response (>4000 chars) gets bounded truncation marker and metadata.
    long_resp = "START_MARK-" + ("答复内容" * 1300) + "-END_MARK"
    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "u", "t-long", assoc, {"status": "exited", "exit_code": 0, "agent_ok": True, "result_text": long_resp},
    ))
    ev4 = events[-1]
    assert len(ev4["summary"]) <= 4000
    assert ev4["result_text_truncated"] is True and ev4["result_text_total_chars"] == len(long_resp)
    assert ev4["summary"].startswith("START_MARK-") and ev4["summary"].endswith("-END_MARK")
    meta4 = formatter._format_subagent_done_as_meta_user_content(ev4)
    assert f"已按有界长度截断（原始 {len(long_resp)} 字符）" in meta4

    # 5. Failed PERMISSION_DENIED with denied_actions preserves failure status, error, and denied_actions without raw tail.
    fail_tail = json.dumps({"event": "result", "result": {
        "conversation_id": sid, "status": "PERMISSION_DENIED", "error": "permission denied", "denied_actions": denied,
    }})
    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "u", "t-fail", assoc, {"status": "exited", "exit_code": 0, "log_tail": fail_tail},
    ))
    ev5 = events[-1]
    assert ev5["status"] == "failed" and ev5["agent_ok"] is False and "partial" not in ev5
    assert ev5["summary"] == "" and ev5["denied_actions"] == denied
    assert ev5["terminal_error"]["code"] == "permission_denied"

    # 6. Regression: Claude/Codex CLI fallback to log_tail[:400] is untouched.
    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "u", "t-claude", {"kind": "claude", "track": "notify", "session_id": "c-sid", "spawner_conversation_id": "parent"},
        {"status": "exited", "exit_code": 1, "agent_ok": False, "log_tail": "Claude plain diagnostic " * 30},
    ))
    ev_claude = events[-1]
    assert ev_claude["subagent_kind"] == "claude" and len(ev_claude["summary"]) == 400
    assert ev_claude["summary"].startswith("Claude plain diagnostic ")

    # 7. AGY background_tools_pending and genuine receipt_unknown render honest meta messages.
    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "u", "t-bg-ok", assoc,
        {"status": "exited", "exit_code": 0, "agent_ok": True, "execution_status": "completed",
         "background_tools_pending": True, "result_text": "已开始后台构建，稍后回报"},
    ))
    ev_bg = events[-1]
    assert ev_bg["status"] == "done" and ev_bg["background_tools_pending"] is True
    meta_bg = formatter._format_subagent_done_as_meta_user_content(ev_bg)
    assert "回合结束时仍有后台工具在执行" in meta_bg and "已开始后台构建，稍后回报" in meta_bg

    asyncio.run(scope._subagent_cli_task_finished_with_models(
        "u", "t-unknown", assoc,
        {"status": "exited", "exit_code": 1, "agent_ok": False, "execution_status": "unknown",
         "terminal_error": {"code": "agy_delivery_unknown", "source": "agy_acp", "message": "disconnect"},
         "result_text": ""},
    ))
    ev_unk = events[-1]
    assert ev_unk["result_state"] == "receipt_unknown" and ev_unk["execution_status"] == "unknown"
    meta_unk = formatter._format_subagent_done_as_meta_user_content(ev_unk)
    assert "ACP 连接中断或未收到明确执行回执" in meta_unk
    assert "AGY 最终 result.response 为空" not in meta_unk
