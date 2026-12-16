"""Comprehensive unit + real-entrypoint E2E tests for direct slash-command subagent
invocation (/codex, /cc, /cursor, /agy).

Verifies:
1. Zero main-LLM calls (neither main run, nor reply_recommendations, title_agent,
   smart_summary, nor async task_finished wakeup).
2. Exact byte-for-byte raw prompt preservation (leading spaces, tabs, newlines,
   code blocks, Markdown, embedded @ and /, CJK, quotes).
3. No fabricated titles on @new starts (`title` & `_subagent_title_v1` omitted).
4. Incomplete commands & empty prompts rejected (HTTP 400), NEVER silently falling
   back to the main LLM.
5. Encrypted conversations (K_conv) keep zero plaintext at rest in SQLite messages,
   conversation_inbound, and metadata.llm, while decrypting cleanly and persisting
   quiet completion cards without waking the main LLM.
6. Shared device strict isolation: coding_sessions never enumerates owner native
   disk sessions; grantee cannot continue owner-private sessions (403) or start
   outside workspace_root (403).
7. Running-state queueing & forbid mid-run injection (HTTP 409) for both plaintext
   and encrypted conversations.
8. Honest failure receipts (offline executor, busy session) without looping or
   falling back to LLM, plus idempotency on duplicate client_msg_id.
9. 3-way parity across Python backend, shared flops-chat-ui JS, and Mobile TS.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import httpx
import pytest

from agent.conversation_system import message_crypto
from agent.conversation_system.store import upsert_subagent_session
from agent.tools import executor_sharing as _xshare
from agent.tools.direct_subagent import (
    DIRECT_SUBAGENT_CALL_ID_SUFFIX,
    DIRECT_SUBAGENT_CIPHERTEXT_KEY,
    DIRECT_SUBAGENT_COMMANDS,
    DIRECT_SUBAGENT_KIND_KEY,
    DIRECT_SUBAGENT_METADATA_KEY,
    DIRECT_SUBAGENT_SOURCE,
    build_direct_subagent_programmatic_meta,
    build_direct_subagent_tool_call,
    parse_plain_text_direct_subagent,
    validate_direct_subagent_payload,
)
from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from infra import redis_clients
from infra.sqlite import get_conn


# ---------------------------------------------------------------------------
# 1. Pure Unit Tests (verbatim prompt, incomplete rejection, crypto, parity)
# ---------------------------------------------------------------------------

def test_validate_and_parse_preserves_verbatim_prompt_and_rejects_incomplete() -> None:
    raw_prompt = "  leading spaces\n\tindented line\n```python\nprint('@stay /stay')\n```\n  "
    spec, err = validate_direct_subagent_payload(
        {
            "command": "/codex",
            "agent_type": "codex",
            "device_id": "dev_mac_1",
            "device_name_snapshot": "My MacBook Pro",
            "mode": "start",
            "title": "测试任务",
            "cwd": "/Users/me/Flops",
            "prompt": raw_prompt,
        }
    )
    assert err is None and spec is not None
    assert spec["prompt"] == raw_prompt  # exact byte-for-byte preservation!
    assert spec["agent_type"] == "codex"
    assert spec["mode"] == "start"

    fn, args = build_direct_subagent_tool_call(spec, client_msg_id="cmid-1")
    assert fn == "subagent_start"
    assert args["prompt"] == raw_prompt
    assert args["track"] == "sync"  # default is foreground!
    assert args["title"] == "测试任务"
    assert "__direct_subagent_allow_untitled" not in args  # canonical history stays clean
    assert "__wake_on_done" not in args

    # Explicit background=True selects track="notify"
    spec_bg, err_bg = validate_direct_subagent_payload(
        {
            "command": "/codex",
            "agent_type": "codex",
            "device_id": "dev_mac_1",
            "mode": "start",
            "title": "测试任务",
            "background": True,
            "prompt": raw_prompt,
        }
    )
    assert err_bg is None and spec_bg is not None
    assert spec_bg["background"] is True
    assert spec_bg["execution_mode"] == "background"
    _, args_bg = build_direct_subagent_tool_call(spec_bg, client_msg_id="cmid-2")
    assert args_bg["track"] == "notify"

    # Empty / whitespace-only prompt rejected
    _, err_empty = validate_direct_subagent_payload(
        {"command": "/cc", "device_id": "dev_1", "mode": "start", "title": "空正文测试", "prompt": "  \n\t  "}
    )
    assert err_empty and "正文不能为空" in err_empty

    # Attachments rejected
    _, err_att = validate_direct_subagent_payload(
        {"command": "/agy", "device_id": "dev_1", "mode": "start", "title": "附件测试", "prompt": "hi"},
        has_attachments=True,
    )
    assert err_att and "附件" in err_att

    # Plain-text incomplete commands NEVER return (None, None) (never fall back to LLM)
    for incomplete in (
        "/codex",
        "/cc   ",
        "/codex --background",
        "/codex --background   ",
        "/cursor @my-mac",
        "/cursor @my-mac missing_at_session",
        "/agy @my-mac @new",
        "/agy @my-mac @new --background",
        "/codex @my-mac @new   \n\t ",
    ):
        draft, perr = parse_plain_text_direct_subagent(incomplete)
        assert draft is None
        assert perr is not None, f"incomplete command must error, not fall back: {incomplete!r}"

    # Plain-text auto-resume shortcut (`/codex <prompt>` & `/codex --background <prompt>`)
    auto_fg, auto_fg_err = parse_plain_text_direct_subagent("/codex   keep leading spaces\nline2")
    assert auto_fg_err is None and auto_fg is not None
    assert auto_fg["mode"] == "auto_resume"
    assert auto_fg["background"] is False
    assert auto_fg["prompt"] == "  keep leading spaces\nline2"

    auto_bg, auto_bg_err = parse_plain_text_direct_subagent("/cc --background fix flaky test")
    assert auto_bg_err is None and auto_bg is not None
    assert auto_bg["mode"] == "auto_resume"
    assert auto_bg["background"] is True
    assert auto_bg["prompt"] == "fix flaky test"

    # `--background` INSIDE prompt body must NEVER be swallowed!
    body_flag, body_flag_err = parse_plain_text_direct_subagent("/codex explain --background flag")
    assert body_flag_err is None and body_flag is not None
    assert body_flag["background"] is False
    assert body_flag["prompt"] == "explain --background flag"

    body_flag2, body_flag2_err = parse_plain_text_direct_subagent("/codex @Mac1 @new:讲解参数 explain --background flag")
    assert body_flag2_err is None and body_flag2 is not None
    assert body_flag2["background"] is False
    assert body_flag2["prompt"] == "explain --background flag"

    # Both flag positions before prompt body work
    bg_pos1, bg_pos1_err = parse_plain_text_direct_subagent("/codex --background @Mac1 @new:跑测试 run suite")
    assert bg_pos1_err is None and bg_pos1 is not None
    assert bg_pos1["background"] is True
    assert bg_pos1["prompt"] == "run suite"

    bg_pos2, bg_pos2_err = parse_plain_text_direct_subagent("/codex @Mac1 @new:跑测试 --background run suite")
    assert bg_pos2_err is None and bg_pos2 is not None
    assert bg_pos2["background"] is True
    assert bg_pos2["prompt"] == "run suite"

    # Plain-text complete command preserves indentation after single separator
    draft_ok, perr_ok = parse_plain_text_direct_subagent("/cc @Mac1 @new:保留缩进 标题\n  keep indent\nline2")
    assert perr_ok is None and draft_ok is not None
    assert draft_ok["agent_type"] == "claude"
    assert draft_ok["device_selector"] == "Mac1"
    assert draft_ok["mode"] == "start"
    assert draft_ok["prompt"] == "  keep indent\nline2"

    # Ordinary messages still pass through untouched
    assert parse_plain_text_direct_subagent("hello /codex world") == (None, None)
    assert parse_plain_text_direct_subagent("/other-skill hi") == (None, None)


def test_direct_subagent_metadata_encryption_roundtrip_and_zero_plaintext() -> None:
    k_conv = os.urandom(32)
    secret_prompt = "TOP_SECRET_DIRECT_PROMPT_9911\n  with indent"
    msg = {
        "role": "user",
        "content": f"/agy @SecretMac @new\n{secret_prompt}",
        "metadata": {
            DIRECT_SUBAGENT_METADATA_KEY: {
                "version": 1,
                "command": "/agy",
                "agent_type": "agy",
                "device_id": "dev_secret_1",
                "device_name_snapshot": "SecretMac",
                "mode": "start",
                "title": "测试任务",
                "cwd": "/Users/alice/secret-repo",
                "prompt": secret_prompt,
            },
            DIRECT_SUBAGENT_KIND_KEY: DIRECT_SUBAGENT_SOURCE,
        },
    }
    stored = message_crypto.encrypt_message_for_storage(msg, k_conv)
    stored_blob = json.dumps(stored, ensure_ascii=False)
    assert "TOP_SECRET_DIRECT_PROMPT_9911" not in stored_blob
    assert "SecretMac" not in stored_blob
    assert "/Users/alice/secret-repo" not in stored_blob
    assert DIRECT_SUBAGENT_METADATA_KEY not in stored["metadata"]
    assert DIRECT_SUBAGENT_CIPHERTEXT_KEY in stored["metadata"]
    assert stored["metadata"][DIRECT_SUBAGENT_KIND_KEY] == DIRECT_SUBAGENT_SOURCE

    # B1 fail-closed: plaintext direct_subagent without k_conv MUST raise ValueError
    with pytest.raises(ValueError, match="K_conv is required"):
        message_crypto.encrypt_message_for_storage(msg, None)
    # Already-encrypted loopback resave without k_conv succeeds and preserves ciphertext
    resaved = message_crypto.encrypt_message_for_storage(stored, None)
    assert resaved["metadata"][DIRECT_SUBAGENT_CIPHERTEXT_KEY] == stored["metadata"][DIRECT_SUBAGENT_CIPHERTEXT_KEY]

    decrypted = message_crypto.decrypt_message_for_use(stored, k_conv)
    assert decrypted["metadata"][DIRECT_SUBAGENT_METADATA_KEY]["prompt"] == secret_prompt
    assert DIRECT_SUBAGENT_CIPHERTEXT_KEY not in decrypted["metadata"]

    # Programmatic LLM metadata contains zero user plaintext
    pmeta = build_direct_subagent_programmatic_meta(
        identity={"request_id": "r1", "run_id": "run1", "step": 1, "attempt": 1},
        agent_type="agy",
        mode="start",
    )
    assert pmeta["programmatic"] is True
    assert pmeta["source"] == DIRECT_SUBAGENT_SOURCE
    assert pmeta["model"] is None
    assert secret_prompt not in json.dumps(pmeta)
    assert "text" not in pmeta.get("direct_subagent", {})


def test_cross_layer_direct_subagent_command_parity() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    web_js = repo_root / "FlopsWeb" / "src" / "flops-chat-ui" / "directSubagent.js"
    mobile_ts = repo_root / "FlopsMobile" / "src" / "chat" / "directSubagent.ts"
    assert web_js.is_file()
    assert mobile_ts.is_file()

    script = (
        f"import {{ DIRECT_SUBAGENT_COMMANDS, detectDirectSubagentCommand }} from {json.dumps(web_js.as_uri())};"
        "console.log(JSON.stringify({"
        "  map: Object.fromEntries(DIRECT_SUBAGENT_COMMANDS.map(c => [c.command, c.agent_type])),"
        "  detected: ['/codex hi', '/cc @a', '/cursor', '/agy', '/other'].map(s => detectDirectSubagentCommand(s)?.agent_type || null)"
        "}));"
    )
    out = subprocess.check_output(["node", "--input-type=module", "-e", script], text=True)
    parsed = json.loads(out)
    assert parsed["map"] == DIRECT_SUBAGENT_COMMANDS
    assert parsed["detected"] == ["codex", "claude", "cursor", "agy", None]

    # Verify Mobile TS mirror declares identical command mappings
    ts_src = mobile_ts.read_text(encoding="utf-8")
    for cmd, agent in DIRECT_SUBAGENT_COMMANDS.items():
        assert f"command: '{cmd}'" in ts_src
        assert f"agent_type: '{agent}'" in ts_src


# ---------------------------------------------------------------------------
# 2. Real-Entrypoint E2E Harness (reuses real FastAPI server + SQLite + Redis)
# ---------------------------------------------------------------------------

class _RecordingFailOnCallLLM:
    """Fake LLM that records every acompletion request and fails if called during direct subagent runs."""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.allow_calls: bool = False

    async def acompletion(self, **kwargs: Any) -> Any:
        from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk

        self.requests.append(dict(kwargs))
        if not self.allow_calls:
            raise AssertionError(f"Main LLM MUST NOT be called in direct-subagent path! kwargs keys={list(kwargs.keys())}")

        async def _gen():
            yield TextStreamChunk(text="Main LLM saw the direct subagent history.")
            yield FinishStreamChunk(
                reason="stop",
                usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            )

        return _gen()


def _register_fake_device(
    server_mod: Any,
    owner_uid: str,
    device_id: str,
    device_name: str,
    *,
    online: bool = True,
    workspace_root: str = "/Users/dev/Projects",
    capabilities: List[str] | None = None,
) -> None:
    r = redis_clients.redis_client_user
    assert r is not None
    caps = capabilities if capabilities is not None else [
        "executor.codex.agent",
        "executor.codex.steer.v1",
        "executor.claude.agent",
        "executor.claude.steer.v1",
        "executor.cursor.agent",
        "executor.agy.agent",
        "executor.agy.steer_at_safe_boundary.v1",
        "executor.subagent.title.v1",
        "executor.subagent.native_list.v1",
        "executor.keys.conv_escrow.v1",
        "executor.keys.subagent_escrow.v1",
    ]
    rec = {
        "user_id": owner_uid,
        "device_id": device_id,
        "device_name": device_name,
        "workspace_root": workspace_root,
        "capabilities": caps,
        "status": "online" if online else "offline",
        "ws_connected": online,
        "online": online,
        "last_heartbeat_at": "2026-12-14T22:00:00Z",
        "updated_at": "2026-12-14T22:00:00Z",
        "registered_at": "2026-12-14T22:00:00Z",
    }
    r.sadd(f"local_executors:{owner_uid}", device_id)
    r.set(f"local_executor:{owner_uid}:{device_id}", json.dumps(rec, ensure_ascii=False))


@pytest.fixture()
def direct_e2e(monkeypatch: pytest.MonkeyPatch) -> Any:
    import os
    import redis as _redis
    import server
    from agent.conversation_system import flops_runner as _flops_runner_mod
    from agent.llm_system import user_provider_keys as _upk
    from agent.tools import chat_dispatch as _chat_dispatch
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

    uid_owner = f"u_direct_owner_{uuid.uuid4().hex[:8]}"
    uid_grantee = f"u_direct_grantee_{uuid.uuid4().hex[:8]}"
    active_uid = [uid_owner]

    for uid in (uid_owner, uid_grantee):
        _upk.set_user_provider_key(uid, "deepseek", f"sk-test-fake-{uid}")

    async def _override_user() -> str:
        return active_uid[0]

    server.app.dependency_overrides[server.get_current_user_id] = _override_user

    fake_llm = _RecordingFailOnCallLLM()
    prev_client = _chat_dispatch._llm_stream_client
    _chat_dispatch.set_llm_stream_client(fake_llm)

    # Intercept auxiliary LLM side-paths too so we PROVE zero auxiliary LLM calls!
    aux_calls: List[str] = []

    def _fail_title(*args: Any, **kwargs: Any) -> Any:
        aux_calls.append("title_agent")
        raise AssertionError("title_agent LLM MUST NOT run on direct-subagent path")

    async def _fail_summary(*args: Any, **kwargs: Any) -> Any:
        aux_calls.append("smart_summary")
        raise AssertionError("smart_summary LLM MUST NOT run on direct-subagent path")

    def _fail_reply_recs(*args: Any, **kwargs: Any) -> Any:
        aux_calls.append("reply_recommendations")
        raise AssertionError("reply_recommendations LLM MUST NOT run on direct-subagent path")

    monkeypatch.setattr(_flops_runner_mod, "_suggest_conversation_title_sync", _fail_title)
    monkeypatch.setattr(_flops_runner_mod, "refresh_conversation_summary_after_turn", _fail_summary)
    monkeypatch.setattr("agent.conversation_system.reply_recommendations.schedule", _fail_reply_recs)
    monkeypatch.setattr("agent.conversation_system.flops_memory._steward_enabled", lambda: False)

    dispatched_exec_calls: List[Dict[str, Any]] = []
    exec_handler: List[Any] = [None]

    async def _fake_send_run_tool(
        user_id: str,
        device_id: str,
        task_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        stream_sink: Any,
        timeout_seconds: float,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        entry = {
            "user_id": user_id,
            "device_id": device_id,
            "task_id": task_id,
            "tool_name": tool_name,
            "arguments": dict(arguments),
            "kwargs": dict(kwargs),
        }
        dispatched_exec_calls.append(entry)
        if exec_handler[0] is not None:
            return await exec_handler[0](entry)
        if tool_name.endswith("_list_sessions"):
            return {
                "ok": True,
                "native_discovery": "native",
                "sessions": [
                    {
                        "session_id": "native-owner-sess-1",
                        "title": "Owner Private Native Session",
                        "title_source": "claude.ai-title",
                        "prompt_preview": "Owner private work",
                        "cwd": "/Users/dev/Projects/secret",
                        "updated_at": "2026-12-14T21:00:00Z",
                        "running": False,
                        "source": "native",
                    }
                ],
            }
        # Default async launch result for local_*_agent
        is_codex = tool_name == "local_codex_agent"
        is_claude = tool_name == "local_claude_agent"
        is_agy = tool_name == "local_agy_agent"
        sid = str(arguments.get("resume_session_id") or f"sess-{uuid.uuid4().hex[:10]}")
        res: Dict[str, Any] = {
            "ok": True,
            "success": True,
            "task_id": task_id,
            "session_id": sid,
            "background": bool(arguments.get("background")),
            "cwd": arguments.get("cwd") or "/Users/dev/Projects",
        }
        if is_codex:
            res.update({"codex_control": True, "turn_id": f"turn-{task_id[:8]}", "delivery": {"status": "accepted"}})
        elif is_claude:
            res.update({"claude_control": True, "turn_id": f"claude-turn-{task_id[:8]}", "delivery": {"status": "accepted"}})
        elif is_agy:
            res.update({"agy_control": True, "turn_sequence": 1, "delivery": {"status": "accepted"}})
        return res

    orig_send_run_tool = server._send_run_tool_and_wait_stream
    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", _fake_send_run_tool)

    try:
        yield SimpleNamespace(
            server=server,
            llm=fake_llm,
            aux_calls=aux_calls,
            dispatched=dispatched_exec_calls,
            exec_handler=exec_handler,
            orig_send_run_tool=orig_send_run_tool,
            uid_owner=uid_owner,
            uid_grantee=uid_grantee,
            active_uid=active_uid,
        )
    finally:
        _chat_dispatch.set_llm_stream_client(prev_client)
        server.app.dependency_overrides.pop(server.get_current_user_id, None)


async def _post_chat_v2_stream(
    client: httpx.AsyncClient,
    cid: str,
    payload: Dict[str, Any],
) -> tuple[int, List[Dict[str, Any]], bytes]:
    events: List[Dict[str, Any]] = []
    async with client.stream(
        "POST",
        f"/api/conversations/{cid}/chat_v2",
        json=payload,
        headers={"X-Flops-Device-Id": "test-direct-client"},
    ) as resp:
        if resp.status_code != 200:
            return resp.status_code, [], await resp.aread()
        async for line in resp.aiter_lines():
            if line.startswith("data: "):
                try:
                    events.append(json.loads(line[len("data: "):]))
                except Exception:
                    pass
    return 200, events, b""


def test_e2e_zero_llm_direct_start_continue_verbatim_and_quiet_completion(direct_e2e: Any) -> None:
    async def _run() -> None:
        server = direct_e2e.server
        dev_id = f"dev_mac_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, direct_e2e.uid_owner, dev_id, "我的 MacBook", workspace_root="/Users/me/Work")

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "Direct Test"})).json()["id"]

            # 1) Direct @new start for all 4 commands (/codex, /cc, /cursor, /agy) with exact verbatim prompt
            exact_prompt = "  Keep leading spaces!\n\tTab indent\n```js\nconst x = '@not_a_mention /not_cmd';\n```\n中文保留  "
            for cmd, expected_tool, expected_agent in (
                ("/codex", "local_codex_agent", "codex"),
                ("/cc", "local_claude_agent", "claude"),
                ("/cursor", "local_cursor_agent", "cursor"),
                ("/agy", "local_agy_agent", "agy"),
            ):
                direct_e2e.dispatched.clear()
                status, events, raw_err = await _post_chat_v2_stream(
                    client,
                    cid,
                    {
                        "message": f"{cmd} @我的 MacBook @new\n{exact_prompt}",
                        "direct_subagent": {
                            "version": 1,
                            "command": cmd,
                            "agent_type": expected_agent,
                            "device_id": dev_id,
                            "device_name_snapshot": "我的 MacBook",
                            "mode": "start",
                            "title": "测试任务",
                            "prompt": exact_prompt,
                        },
                    },
                )
                assert status == 200, raw_err
                assert len(direct_e2e.llm.requests) == 0
                assert len(direct_e2e.aux_calls) == 0
                assert len(direct_e2e.dispatched) == 1
                call = direct_e2e.dispatched[0]
                assert call["tool_name"] == expected_tool
                assert call["arguments"]["prompt"] == exact_prompt  # verbatim!
                assert not call["arguments"].get("background")  # default is foreground (track=sync)!
                assert call["arguments"]["title"] == "测试任务"
                assert call["arguments"].get("_subagent_title_v1") is True
                assert any(e.get("type") == "tool_call_ready" for e in events)
                assert any(e.get("type") == "tool_result" for e in events)

            # 2) Direct continue on an existing AGY session with --background + simulate async completion -> card persisted, ZERO LLM wakeup!
            direct_e2e.dispatched.clear()
            cont_prompt = "Continue AGY task verbatim\n  second line"
            status, _, raw_err = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": f"/agy --background @我的 MacBook @agy-existing-1\n{cont_prompt}",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/agy",
                        "agent_type": "agy",
                        "device_id": dev_id,
                        "device_name_snapshot": "我的 MacBook",
                        "mode": "continue",
                        "session_id": "agy-existing-1",
                        "cwd": "/Users/me/Work/subproj",
                        "background": True,
                        "prompt": cont_prompt,
                    },
                },
            )
            assert status == 200, raw_err
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 1
            agy_call = direct_e2e.dispatched[0]
            assert agy_call["tool_name"] == "local_agy_agent"
            assert agy_call["arguments"]["background"] is True
            assert agy_call["arguments"]["resume_session_id"] == "agy-existing-1"
            assert agy_call["arguments"]["cwd"] == "/Users/me/Work/subproj"
            assert agy_call["arguments"]["prompt"] == cont_prompt

            # Simulate async completion of that AGY task -> must persist subagent_done card with ZERO LLM call!
            agy_task_id = agy_call["task_id"]
            assoc = server.get_subagent_task_assoc(redis_clients.redis_client_user, direct_e2e.uid_owner, agy_task_id)
            assert assoc is not None and assoc.get("wake_on_done") is False
            await server._subagent_cli_task_finished_with_models(
                direct_e2e.uid_owner,
                agy_task_id,
                assoc,
                {
                    "task_id": agy_task_id,
                    "session_id": "agy-existing-1",
                    "status": "exited",
                    "exit_code": 0,
                    "agent_ok": True,
                    "result_text": "AGY finished cleanly!",
                },
            )
            assert len(direct_e2e.llm.requests) == 0  # NO main-LLM wakeup on completion!

            # Verify persisted conversation history has the user message, programmatic assistant+tool, AND subagent_done card!
            conv = (await client.get(f"/api/conversations/{cid}")).json()
            msgs = conv["messages"]
            done_cards = [m for m in msgs if m.get("kind") == "task_event" and (m.get("task_event") or {}).get("kind") == "subagent_done"]
            assert len(done_cards) == 1
            assert "AGY finished cleanly!" in str(done_cards[0].get("content") or "")

            prog_assts = [
                m for m in msgs
                if m.get("role") == "assistant"
                and (m.get("metadata") or {}).get("llm", {}).get("source") == DIRECT_SUBAGENT_SOURCE
            ]
            assert len(prog_assts) == 5
            assert all(str(m["tool_calls"][0]["id"]).endswith(DIRECT_SUBAGENT_CALL_ID_SUFFIX) for m in prog_assts)

            # 3) Next normal user turn DOES invoke main LLM and sees the direct subagent history + completion card!
            direct_e2e.llm.allow_calls = True
            status, _, raw_err = await _post_chat_v2_stream(client, cid, {"message": "总结一下刚才 AGY 做的事情"})
            assert status == 200, raw_err
            assert len(direct_e2e.llm.requests) == 1
            wire_blob = json.dumps(direct_e2e.llm.requests[0]["messages"], ensure_ascii=False)
            assert "AGY finished cleanly!" in wire_blob
            assert "agy-existing-1" in wire_blob

    asyncio.run(_run())


def test_e2e_incomplete_command_rejected_never_calls_llm(direct_e2e: Any) -> None:
    async def _run() -> None:
        server = direct_e2e.server
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "Incomplete Test"})).json()["id"]
            for bad_body in (
                {"message": "/codex"},
                {"message": "/cc @MyMac"},
                {"message": "/cursor @MyMac @new   "},
                {
                    "message": "/agy @MyMac @new",
                    "direct_subagent": {
                        "command": "/agy",
                        "device_id": "dev_1",
                        "mode": "start",
                        "title": "测试任务",
                        "prompt": "   \n ",
                    },
                },
            ):
                status, _, body_bytes = await _post_chat_v2_stream(client, cid, bad_body)
                assert status == 400, f"expected 400 for {bad_body}, got {status}: {body_bytes!r}"
            assert len(direct_e2e.llm.requests) == 0
            conv = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv["messages"] == []

    asyncio.run(_run())


def test_e2e_encrypted_conversation_zero_plaintext_and_forbid_inject(direct_e2e: Any) -> None:
    async def _run() -> None:
        server = direct_e2e.server
        dev_id = f"dev_enc_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, direct_e2e.uid_owner, dev_id, "EncMac", workspace_root="/Users/enc/ws")

        # Generate a 32-byte K_conv and wrap for wire with server TRANSPORT_KEY
        k_conv = os.urandom(32)
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        pub = serialization.load_pem_public_key(server.TRANSPORT_KEY.public_pem.encode("ascii"))
        k_conv_wire = base64.b64encode(
            pub.encrypt(k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        ).decode("ascii")
        k_conv_blob = base64.b64encode(aes_gcm_encrypt(k_conv, os.urandom(32))).decode("ascii")

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (
                await client.post("/api/conversations", json={"title": "Enc Direct", "encrypted": True, "k_conv_blob": k_conv_blob})
            ).json()["id"]

            secret_text = "ULTRA_SECRET_PROMPT_XYZ_7788"
            status, events, raw_err = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": f"/codex @EncMac @new\n{secret_text}",
                    "k_conv_wire": k_conv_wire,
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_id,
                        "device_name_snapshot": "EncMac",
                        "mode": "start",
                        "title": "测试任务",
                        "background": True,
                        "prompt": secret_text,
                    },
                },
            )
            assert status == 200, raw_err
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 1
            assert direct_e2e.dispatched[0]["arguments"]["prompt"] == secret_text
            # SSE response must be encrypted chunks
            assert any(e.get("type") == "encrypted_chunk" for e in events)

            # Inspect raw SQLite storage across EVERY column: ZERO plaintext prompt/cwd/device_name anywhere at rest!
            conn = get_conn()
            msg_rows = conn.execute(
                "SELECT * FROM messages WHERE conversation_id=?",
                (cid,),
            ).fetchall()
            assert len(msg_rows) >= 3
            for row in msg_rows:
                blob = json.dumps(dict(row), ensure_ascii=False, default=str)
                assert secret_text not in blob
                assert "EncMac" not in blob
                assert "/Users/enc/ws" not in blob

            inb_rows = conn.execute(
                "SELECT * FROM conversation_inbound WHERE conversation_id=?",
                (cid,),
            ).fetchall()
            for row in inb_rows:
                blob = json.dumps(dict(row), ensure_ascii=False, default=str)
                assert secret_text not in blob
                assert "EncMac" not in blob

            # Also simulate quiet task completion on encrypted conversation with k_conv_wire:
            # must persist encrypted subagent_done card with ZERO plaintext at rest and ZERO LLM calls!
            task_id = direct_e2e.dispatched[0]["task_id"]
            assoc = server.get_subagent_task_assoc(redis_clients.redis_client_user, direct_e2e.uid_owner, task_id)
            assert assoc is not None and assoc.get("wake_on_done") is False
            await server._subagent_cli_task_finished_with_models(
                direct_e2e.uid_owner,
                task_id,
                assoc,
                {
                    "task_id": task_id,
                    "session_id": "enc-sess-001",
                    "status": "exited",
                    "exit_code": 0,
                    "agent_ok": True,
                    "result_text": "ENC_SECRET_OUTPUT_9911",
                    "k_conv_wire": k_conv_wire,
                },
            )
            assert len(direct_e2e.llm.requests) == 0
            conn = get_conn()
            msg_rows2 = conn.execute(
                "SELECT * FROM messages WHERE conversation_id=?",
                (cid,),
            ).fetchall()
            assert len(msg_rows2) > len(msg_rows)
            done_rows = [dict(r) for r in msg_rows2 if r["kind"] == "task_event"]
            assert len(done_rows) == 1
            # B1 strict check: content encrypted AND ZERO plaintext anywhere in EVERY SQLite column (incl. task_event_json)!
            assert done_rows[0]["content"] is None
            assert bool(done_rows[0]["content_ciphertext"])
            for row in msg_rows2:
                blob = json.dumps(dict(row), ensure_ascii=False, default=str)
                assert secret_text not in blob
                assert "ENC_SECRET_OUTPUT_9911" not in blob
                assert "EncMac" not in blob
            # B1 strict check on Redis: ZERO plaintext prompt_preview / result_summary in subagent_session / subagent_task / pending_task_events!
            r_chk = redis_clients.redis_client_user
            assert r_chk is not None
            for rkey in r_chk.keys(f"*{direct_e2e.uid_owner}*"):
                rk_str = rkey.decode("utf-8", errors="replace") if isinstance(rkey, bytes) else str(rkey)
                if not any(p in rk_str for p in ("subagent_session:", "subagent_task:", "pending_task_events:")):
                    continue
                ktype = r_chk.type(rkey)
                kt_str = ktype.decode("ascii") if isinstance(ktype, bytes) else str(ktype)
                if kt_str == "string":
                    raw_val = r_chk.get(rkey)
                    s_val = raw_val.decode("utf-8", errors="replace") if isinstance(raw_val, bytes) else str(raw_val or "")
                    assert secret_text not in s_val, f"Plaintext prompt leaked into Redis key {rk_str}"
                    assert "ENC_SECRET_OUTPUT_9911" not in s_val, f"Plaintext result leaked into Redis key {rk_str}"
                elif kt_str == "list":
                    for item in r_chk.lrange(rkey, 0, -1):
                        s_val = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item or "")
                        assert secret_text not in s_val, f"Plaintext prompt leaked into Redis list {rk_str}"
                        assert "ENC_SECRET_OUTPUT_9911" not in s_val, f"Plaintext result leaked into Redis list {rk_str}"
            # And client decrypting with k_conv recovers the completion result cleanly!
            conv_enc = (await client.get(f"/api/conversations/{cid}")).json()
            dec_msgs = [message_crypto.decrypt_message_for_use(m, k_conv) for m in conv_enc["messages"]]
            assert any("ENC_SECRET_OUTPUT_9911" in str(m.get("content") or "") for m in dec_msgs)

            # Running-state queue + forbid-inject (409) even on encrypted conversation!
            r = redis_clients.redis_client_user
            assert r is not None
            conv_key = f"conversation:{direct_e2e.uid_owner}:{cid}"
            conv_raw = json.loads(r.get(conv_key))
            conv_raw["active_chat_v2_run_id"] = "fake-active-run-1"
            r.set(conv_key, json.dumps(conv_raw))

            q_resp = await client.post(
                f"/api/conversations/{cid}/send_queue",
                json={
                    "client_msg_id": f"queued-direct-{uuid.uuid4().hex[:8]}",
                    "message": f"/cc @EncMac @new\n{secret_text}_queued",
                    "k_conv_wire": k_conv_wire,
                    "direct_subagent": {
                        "version": 1,
                        "command": "/cc",
                        "agent_type": "claude",
                        "device_id": dev_id,
                        "mode": "start",
                        "title": "测试任务",
                        "prompt": f"{secret_text}_queued",
                    },
                },
            )
            assert q_resp.status_code == 200, q_resp.text
            item_id = q_resp.json()["id"]

            inj_resp = await client.post(f"/api/conversations/{cid}/send_queue/{item_id}/inject")
            assert inj_resp.status_code == 409
            assert "不支持穿插" in inj_resp.text

    asyncio.run(_run())


def test_e2e_shared_device_strict_isolation_and_permissions(direct_e2e: Any) -> None:
    async def _run() -> None:
        server = direct_e2e.server
        r = redis_clients.redis_client_user
        assert r is not None

        raw_dev_id = f"dev_shared_host_{uuid.uuid4().hex[:8]}"
        _register_fake_device(
            server,
            direct_e2e.uid_owner,
            raw_dev_id,
            "OwnerWorkstation",
            workspace_root="/Users/owner/SharedWS",
        )
        _xshare.grant(r, direct_e2e.uid_owner, raw_dev_id, direct_e2e.uid_grantee)
        shared_public_id = _xshare.compose_shared_id(direct_e2e.uid_owner, raw_dev_id)

        # Register one Flops session belonging to grantee on this shared device
        upsert_subagent_session(
            r,
            direct_e2e.uid_grantee,
            "grantee-own-sess-1",
            {
                "kind": "claude",
                "device_id": shared_public_id,
                "status": "done",
                "cwd": "/Users/owner/SharedWS/projA",
                "prompt_preview": "Grantee own task",
            },
        )

        # Switch active user to grantee
        direct_e2e.active_uid[0] = direct_e2e.uid_grantee
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1) coding_sessions on shared device MUST NOT call executor native disk list RPC and MUST ONLY return grantee's own session
            direct_e2e.dispatched.clear()
            list_resp = await client.get(
                f"/api/local_executor/{shared_public_id}/coding_sessions",
                params={"agent_type": "claude"},
            )
            assert list_resp.status_code == 200, list_resp.text
            data = list_resp.json()
            assert data["shared"] is True
            assert data["scope"] == "shared_owned_only"
            assert data["native_discovery"] == "restricted_shared"
            assert len(direct_e2e.dispatched) == 0  # NEVER touched owner's native disk!
            assert [s["session_id"] for s in data["sessions"]] == ["grantee-own-sess-1"]

            cid = (await client.post("/api/conversations", json={"title": "Shared Perm Test"})).json()["id"]

            # 2) Grantee trying to continue owner's private native session_id -> 403!
            s_priv, _, b_priv = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/cc @OwnerWorkstation @native-owner-sess-1\nsteal",
                    "direct_subagent": {
                        "command": "/cc",
                        "agent_type": "claude",
                        "device_id": shared_public_id,
                        "mode": "continue",
                        "session_id": "native-owner-sess-1",
                        "prompt": "steal",
                    },
                },
            )
            assert s_priv == 403, b_priv

            # 2b) B3: Grantee trying mode="continue" on OWN session with escaped cwd="/etc" -> 403!
            s_cont_esc, _, b_cont_esc = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/cc @OwnerWorkstation @grantee-own-sess-1\nescape continue",
                    "direct_subagent": {
                        "command": "/cc",
                        "agent_type": "claude",
                        "device_id": shared_public_id,
                        "mode": "continue",
                        "session_id": "grantee-own-sess-1",
                        "cwd": "/etc",
                        "prompt": "escape continue",
                    },
                },
            )
            assert s_cont_esc == 403, b_cont_esc

            # 2c) B3: Grantee trying mode="continue" on OWN claude session with mismatched agent_type="cursor" -> 403!
            s_kind_mis, _, b_kind_mis = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/cursor @OwnerWorkstation @grantee-own-sess-1\ncross kind",
                    "direct_subagent": {
                        "command": "/cursor",
                        "agent_type": "cursor",
                        "device_id": shared_public_id,
                        "mode": "continue",
                        "session_id": "grantee-own-sess-1",
                        "cwd": "/Users/owner/SharedWS/projA",
                        "prompt": "cross kind",
                    },
                },
            )
            assert s_kind_mis == 403, b_kind_mis

            # 3) Grantee trying @new outside shared device workspace_root -> 403!
            s_esc, _, b_esc = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/cc @OwnerWorkstation @new\nescape",
                    "direct_subagent": {
                        "command": "/cc",
                        "agent_type": "claude",
                        "device_id": shared_public_id,
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/etc",
                        "prompt": "escape",
                    },
                },
            )
            assert s_esc == 403, b_esc

            # 4) Grantee @new inside workspace_root succeeds with 0 LLM calls!
            direct_e2e.dispatched.clear()
            s_ok, _, b_ok = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/cc @OwnerWorkstation @new\nlegit work",
                    "direct_subagent": {
                        "command": "/cc",
                        "agent_type": "claude",
                        "device_id": shared_public_id,
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/owner/SharedWS/projA",
                        "prompt": "legit work",
                    },
                },
            )
            assert s_ok == 200, b_ok
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 1
            assert direct_e2e.dispatched[0]["arguments"]["cwd"] == "/Users/owner/SharedWS/projA"

    asyncio.run(_run())


def test_e2e_offline_failure_receipt_and_no_llm_fallback(direct_e2e: Any) -> None:
    async def _run() -> None:
        server = direct_e2e.server
        dev_id = f"dev_off_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, direct_e2e.uid_owner, dev_id, "OfflineMac", online=False)

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "Offline Test"})).json()["id"]
            status, events, raw_err = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/codex @OfflineMac @new\nrun tests",
                    "direct_subagent": {
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_id,
                        "mode": "start",
                        "title": "测试任务",
                        "prompt": "run tests",
                    },
                },
            )
            assert status == 200, raw_err
            assert len(direct_e2e.llm.requests) == 0  # Even on failure, NEVER invokes main LLM!
            conv = (await client.get(f"/api/conversations/{cid}")).json()
            tool_msgs = [m for m in conv["messages"] if m.get("role") == "tool"]
            assert len(tool_msgs) == 1
            parsed = json.loads(tool_msgs[0]["content"])
            assert parsed.get("success") is False or parsed.get("ok") is False

    asyncio.run(_run())


def test_e2e_client_msg_id_idempotency_and_queued_direct_drain(direct_e2e: Any) -> None:
    """Duplicate client_msg_id deduplicates cleanly; queued direct command preserves metadata & forbids inject."""
    async def _run() -> None:
        server = direct_e2e.server
        dev_id = f"dev_idem_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, direct_e2e.uid_owner, dev_id, "IdemMac", workspace_root="/Users/idem/ws")

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "Idem Test"})).json()["id"]

            # Simulate an active run so send_queue keeps the item queued
            r = redis_clients.redis_client_user
            assert r is not None
            conv_key = f"conversation:{direct_e2e.uid_owner}:{cid}"
            conv_raw = json.loads(r.get(conv_key))
            conv_raw["active_chat_v2_run_id"] = "fake-active-run-idem"
            r.set(conv_key, json.dumps(conv_raw))

            cmid = f"direct-idem-{uuid.uuid4().hex[:10]}"
            body = {
                "client_msg_id": cmid,
                "message": "/cursor @IdemMac @new\n  exact queued prompt\nline 2  ",
                "direct_subagent": {
                    "version": 1,
                    "command": "/cursor",
                    "agent_type": "cursor",
                    "device_id": dev_id,
                    "device_name_snapshot": "IdemMac",
                    "mode": "start",
                    "title": "测试任务",
                    "prompt": "  exact queued prompt\nline 2  ",
                },
            }
            r1 = await client.post(f"/api/conversations/{cid}/send_queue", json=body)
            r2 = await client.post(f"/api/conversations/{cid}/send_queue", json=body)
            assert r1.status_code == 200, r1.text
            assert r2.status_code == 200, r2.text
            assert r1.json()["id"] == r2.json()["id"]  # Idempotent dedup!

            q_list = (await client.get(f"/api/conversations/{cid}/send_queue")).json()
            items = q_list.get("items") or []
            assert len(items) == 1
            assert (items[0].get("metadata") or {}).get("direct_subagent", {}).get("prompt") == "  exact queued prompt\nline 2  "

            # Injecting a queued direct-subagent item MUST return 409
            inj = await client.post(f"/api/conversations/{cid}/send_queue/{items[0]['id']}/inject")
            assert inj.status_code == 409
            assert len(direct_e2e.llm.requests) == 0

    asyncio.run(_run())


def test_e2e_strict_zero_llm_with_steward_on_no_api_key_compaction_race_and_regenerate(
    direct_e2e: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2 regression with production switches ON:
    1) Memory Steward enabled (not turned off) -> schedule_remember MUST NOT be called.
    2) User with ZERO main-LLM API keys configured -> direct subagent STILL succeeds (no PreflightError).
    3) Pre-loop compaction hooks -> MUST NOT run on direct-subagent turn.
    4) Real _receive_codex_task_event + Lua record_codex_receipt after dispatch timeout -> preserves wake_on_done=False.
    5) Regenerate editing message into incomplete /codex -> 400 (no LLM); complete /agy -> direct 0-LLM dispatch.
    """
    from agent.conversation_system import flops_runner as _flops_runner_mod

    async def _run() -> None:
        server = direct_e2e.server
        # Brand new user with NO LLM provider API keys whatsoever!
        uid_nokey = f"u_direct_nokey_{uuid.uuid4().hex[:8]}"
        direct_e2e.active_uid[0] = uid_nokey

        dev_id = f"dev_b2_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, uid_nokey, dev_id, "NoKeyMac", workspace_root="/Users/nokey/ws")

        # Keep Memory Steward ENABLED and assert schedule_remember is NEVER triggered!
        monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "1")
        monkeypatch.setattr("agent.conversation_system.flops_memory._steward_enabled", lambda: True)
        steward_calls: List[str] = []

        def _fail_remember(self_agent: Any, session: Any) -> None:
            steward_calls.append("schedule_remember")
            raise AssertionError("Memory Steward schedule_remember MUST NOT run on direct subagent turn!")

        from flops_agent.entities.agent import Agent as _FrameworkAgent
        monkeypatch.setattr(_FrameworkAgent, "schedule_remember", _fail_remember)

        compaction_calls: List[str] = []

        async def _fail_await_compact(self_r: Any, *a: Any, **k: Any) -> None:
            compaction_calls.append("await_compaction")
            raise AssertionError("_await_compaction_pre_loop MUST NOT run on direct subagent turn!")

        async def _fail_sched_compact(self_r: Any, *a: Any, **k: Any) -> None:
            compaction_calls.append("schedule_compaction")
            raise AssertionError("_schedule_compaction_pre_loop MUST NOT run on direct subagent turn!")

        monkeypatch.setattr(_flops_runner_mod.FlopsRunner, "_await_compaction_pre_loop", _fail_await_compact)
        monkeypatch.setattr(_flops_runner_mod.FlopsRunner, "_schedule_compaction_pre_loop", _fail_sched_compact)

        # Simulate a Codex dispatch that times out (delivery.status="unknown"), then real WS task_finished arrives!
        async def _timeout_codex(entry: Dict[str, Any]) -> Dict[str, Any]:
            if entry["tool_name"] == "local_codex_agent":
                return {
                    "ok": True,
                    "codex_control": True,
                    "background": True,
                    "task_id": entry["task_id"],
                    "session_id": "codex-race-sess-1",
                    "turn_id": "turn-race-1",
                    # Omit delivery -> server records delivery={"status": "unknown"} and skips post-dispatch receipt!
                }
            return {
                "ok": True,
                "success": True,
                "agent_type": "agy",
                "session_id": "agy-regen-sess-1",
                "task_id": entry["task_id"],
                "background": True,
                "cwd": "/Users/nokey/ws",
            }

        direct_e2e.exec_handler[0] = _timeout_codex

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "B2 Strict Zero LLM"})).json()["id"]

            # 1) Direct /codex with ZERO API keys, Steward ON, Compaction spy ON -> 200 & 0 LLM calls!
            status, events, raw_err = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/codex @NoKeyMac @new\nfix race condition",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_id,
                        "device_name_snapshot": "NoKeyMac",
                        "mode": "start",
                        "title": "测试任务",
                        "prompt": "fix race condition",
                    },
                },
            )
            assert status == 200, raw_err
            assert len(direct_e2e.llm.requests) == 0
            assert steward_calls == []
            assert compaction_calls == []
            assert len(direct_e2e.dispatched) == 1
            codex_tid = direct_e2e.dispatched[0]["task_id"]
            assert direct_e2e.dispatched[0]["arguments"].get("_subagent_wake_on_done") is False

            # 2) Real WS callback `_receive_codex_task_event` -> real Lua `record_codex_receipt`
            # EVEN THOUGH dispatch timed out (delivery="unknown"), pre-dispatch assoc + subagent_wake_on_done=False
            # MUST keep wake=False and persist subagent_done card with ZERO LLM wakeup!
            ws_acks: List[Dict[str, Any]] = []

            class _FakeWS:
                async def send_json(self, msg: Dict[str, Any]) -> None:
                    ws_acks.append(msg)

            await server._receive_codex_task_event(
                _FakeWS(),
                uid_nokey,
                dev_id,
                {
                    "type": "task_finished",
                    "task_id": codex_tid,
                    "session_id": "codex-race-sess-1",
                    "turn_id": "turn-race-1",
                    "conversation_id": cid,
                    "subagent_track": "notify",
                    "subagent_wake_on_done": False,
                    "background": True,
                    "execution_status": "completed",
                    "agent_ok": True,
                    "ok": True,
                    "exit_code": 0,
                    "result_text": "Race fixed cleanly via real Lua receipt",
                    "message_id": "msg-race-1",
                    "delivery": {"status": "accepted"},
                },
            )
            assert len(ws_acks) == 1 and ws_acks[0]["type"] == "task_event_ack"
            assert len(direct_e2e.llm.requests) == 0
            conv = (await client.get(f"/api/conversations/{cid}")).json()
            done_cards = [
                m for m in conv["messages"]
                if m.get("kind") == "task_event" and (m.get("task_event") or {}).get("kind") == "subagent_done"
            ]
            assert len(done_cards) == 1
            assert "Race fixed cleanly" in str(done_cards[0].get("content") or "")

            # 3) Regenerate editing first user turn into incomplete `/codex @NoKeyMac` -> 400 & 0 LLM!
            user_msgs = [m for m in conv["messages"] if m.get("role") == "user" and not m.get("isMeta")]
            first_uid_msg = user_msgs[0]["_msg_id"]
            s_inc, _, b_inc = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "regenerate": True,
                    "regenerate_user_message_id": first_uid_msg,
                    "confirm_truncate": True,
                    "message": "/codex @NoKeyMac",
                },
            )
            assert s_inc == 400, b_inc
            assert len(direct_e2e.llm.requests) == 0

            # 4) Regenerate editing first user turn into complete `/agy` -> 200 direct dispatch & 0 LLM!
            direct_e2e.dispatched.clear()
            s_reg, _, b_reg = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "regenerate": True,
                    "regenerate_user_message_id": first_uid_msg,
                    "confirm_truncate": True,
                    "message": "/agy @NoKeyMac @new\nrerun with agy",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/agy",
                        "agent_type": "agy",
                        "device_id": dev_id,
                        "device_name_snapshot": "NoKeyMac",
                        "mode": "start",
                        "title": "测试任务",
                        "prompt": "rerun with agy",
                    },
                },
            )
            assert s_reg == 200, b_reg
            assert len(direct_e2e.llm.requests) == 0
            assert steward_calls == []
            assert compaction_calls == []
            assert len(direct_e2e.dispatched) == 1
            assert direct_e2e.dispatched[0]["tool_name"] == "local_agy_agent"
            assert direct_e2e.dispatched[0]["arguments"]["prompt"] == "rerun with agy"

    asyncio.run(_run())


def test_e2e_real_registry_ws_executor_encrypted_failure_zero_plaintext_and_quiet_wake(
    direct_e2e: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """UNMOCKED critical-boundary E2E regression covering R1 (backend payload), R2, R3, keystash order & 0 LLM:
    - Real BgTaskRegistry serialization (imported directly from FlopsDesktop/python_core)
    - Real /api/ws/executor WebSocket + real server._send_run_tool_and_wait_stream (NO dispatch stub)
    - Real FastAPI HTTP + real SQLite + real Redis + real Inbox SSE capture
    - Production FLOPS_MEMORY_STEWARD="1" ON + ZERO main-LLM API keys
    - Encrypted conversation: BOTH failing Cursor task (before RPC return!) and quiet Codex task (without
      pre-dispatch Redis assoc!) produce ZERO plaintext across SQLite, ALL Redis keys, and ALL Inbox SSE lines,
      while decrypting cleanly with K_conv and invoking 0 main-LLM / 0 steward calls.
    """
    import time
    from concurrent.futures import ThreadPoolExecutor
    from starlette.testclient import TestClient

    from agent.conversation_system.message_crypto import decrypt_message_for_use
    import agent.conversation_system.store as conv_store
    from flops_agent.entities.agent import Agent as _FrameworkAgent

    server = direct_e2e.server

    # Linux production uses kernel keyring (libkeyutils). On macOS/dev hosts without libkeyutils,
    # substitute a faithful in-memory keystash so this E2E still verifies real keystash ordering,
    # encrypted persistence, and zero-plaintext invariants instead of failing on missing libkeyutils.
    if not server._keystash.available():
        _mem_stash: dict[str, bytes] = {}
        monkeypatch.setattr(
            server,
            "_keystash",
            SimpleNamespace(
                available=lambda: True,
                put=lambda name, payload, ttl_seconds=3600: (_mem_stash.__setitem__(name, bytes(payload)), True)[1],
                peek=lambda name: _mem_stash.get(name),
                take=lambda name: _mem_stash.pop(name, None),
                evict=lambda name: _mem_stash.pop(name, None) is not None,
            ),
        )

    # Load REAL BgTaskRegistry + REAL SQLite ResultOutbox directly from FlopsDesktop/python_core
    desktop_root = Path(__file__).resolve().parents[2] / "FlopsDesktop"
    assert (desktop_root / "python_core" / "executor" / "bg_task_registry.py").is_file()
    monkeypatch.syspath_prepend(str(desktop_root))
    from python_core.executor import result_outbox as _result_outbox
    from python_core.executor.bg_task_registry import BgTaskRegistry

    _real_outbox = _result_outbox.ResultOutbox(db_path=tmp_path / "executor_outbox.db")
    monkeypatch.setattr(_result_outbox, "_singleton", _real_outbox)

    # Restore REAL _send_run_tool_and_wait_stream so dispatch goes over the real WebSocket!
    monkeypatch.setattr(server, "_send_run_tool_and_wait_stream", direct_e2e.orig_send_run_tool)

    # Enable production Memory Steward + use brand-new user with ZERO main-LLM API keys
    monkeypatch.setenv("FLOPS_MEMORY_STEWARD", "1")
    monkeypatch.setattr("agent.conversation_system.flops_memory._steward_enabled", lambda: True)
    steward_calls: list[Any] = []
    monkeypatch.setattr(_FrameworkAgent, "schedule_remember", lambda *a, **kw: steward_calls.append((a, kw)))

    uid = f"u_realws_{uuid.uuid4().hex[:8]}"
    direct_e2e.active_uid[0] = uid
    dev_id = f"dev_realws_{uuid.uuid4().hex[:8]}"
    ws_token = f"tok_realws_{uuid.uuid4().hex[:12]}"
    monkeypatch.setattr(server, "get_user_id_from_token", lambda tok, _r=None: uid if tok == ws_token else None)
    monkeypatch.setattr(
        "subsystems.releasing_system.executor_compat.is_core_version_supported",
        lambda v: (True, v or "0.1.76", None),
    )

    # Transparently capture EVERY Inbox SSE line without altering real delivery
    captured_sse_lines: list[str] = []
    orig_broadcast = server._inbox_sse_broadcast_line

    async def _spy_broadcast(target_uid: str, line: str) -> None:
        if target_uid == uid:
            captured_sse_lines.append(line)
        await orig_broadcast(target_uid, line)

    monkeypatch.setattr(server, "_inbox_sse_broadcast_line", _spy_broadcast)

    secret_prompt = "  SECRET_PROMPT_WS_R2_ALPHA\n  keep_indent  "
    secret_term_err = "SECRET_TERM_ERR_R2_BETA"
    secret_denied = "SECRET_DENIED_ACTION_R2_GAMMA"
    secret_err_out = "SECRET_CURSOR_FAILURE_OUT_R2_DELTA"
    secret_cwd = "/Users/secret/private_repo_r2_eps"
    secret_codex_out = "SECRET_CODEX_QUIET_RESULT_R3_ZETA"
    secret_codex_prompt = "SECRET_CODEX_PROMPT_R3_ETA"

    k_conv = os.urandom(32)
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    pub = serialization.load_pem_public_key(server.TRANSPORT_KEY.public_pem.encode("ascii"))
    k_conv_wire = base64.b64encode(
        pub.encrypt(k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    ).decode("ascii")
    k_conv_blob = base64.b64encode(aes_gcm_encrypt(k_conv, os.urandom(32))).decode("ascii")

    async def _asgi_app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
        else:
            await server.app(scope, receive, send)

    with TestClient(_asgi_app) as client, client.websocket_connect("/api/ws/executor") as executor_ws:
        executor_ws.send_json({
            "type": "auth",
            "access_token": ws_token,
            "device_id": dev_id,
            "device_name": "RealWSMac",
            "workspace_root": "/Users/real/ws",
            "core_version": "0.1.76",
            "capabilities": [
                "executor.codex.agent",
                "executor.codex.steer.v1",
                "executor.claude.agent",
                "executor.claude.steer.v1",
                "executor.cursor.agent",
                "executor.agy.agent",
                "executor.agy.steer_at_safe_boundary.v1",
                "executor.subagent.title.v1",
                "executor.subagent.native_list.v1",
                "executor.keys.conv_escrow.v1",
                "executor.keys.subagent_escrow.v1",
            ],
        })
        auth_reply = executor_ws.receive_json()
        assert auth_reply["type"] == "auth_ok"

        # Create encrypted conversation
        c_resp = client.post(
            "/api/conversations",
            json={"title": "[encrypted]", "encrypted": True, "k_conv_blob": k_conv_blob},
        )
        assert c_resp.status_code == 200, c_resp.text
        cid = c_resp.json()["id"]
        enc_headers = {"X-Flops-Device-Id": "test-real-ws-client"}

        def _ws_recv(ws: Any, *, timeout: float = 8.0, pending_fut: Any = None, label: str = "") -> Dict[str, Any]:
            import threading
            box: Dict[str, Any] = {}
            done_ev = threading.Event()

            def _reader() -> None:
                try:
                    box["msg"] = ws.receive_json()
                except BaseException as exc:
                    box["err"] = exc
                finally:
                    done_ev.set()

            t = threading.Thread(target=_reader, daemon=True)
            t.start()
            deadline_r = time.time() + timeout
            while time.time() < deadline_r:
                if done_ev.wait(timeout=0.05):
                    if "err" in box:
                        raise box["err"]
                    return box["msg"]
                if pending_fut is not None and pending_fut.done():
                    resp_early = pending_fut.result()
                    if done_ev.is_set() and "msg" in box:
                        return box["msg"]
                    raise AssertionError(
                        f"[{label}] HTTP request ended before WS message arrived: "
                        f"status={resp_early.status_code} body={resp_early.text[:600]}"
                    )
            extra_info = f" pending_fut.done={pending_fut.done()}" if pending_fut is not None else ""
            raise TimeoutError(f"[{label}] Timed out after {timeout}s waiting for WebSocket message.{extra_info}")

        # Initialize REAL BgTaskRegistry (no mock registry!)
        registry = BgTaskRegistry()
        try:
            # 1) Send encrypted direct /cursor command in background thread so main thread drives real WS
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(
                    client.post,
                    f"/api/conversations/{cid}/chat_v2",
                    json={
                        "message": f"/cursor @RealWSMac @new\n{secret_prompt}",
                        "k_conv_wire": k_conv_wire,
                        "direct_subagent": {
                            "version": 1,
                            "command": "/cursor",
                            "agent_type": "cursor",
                            "device_id": dev_id,
                            "device_name_snapshot": "RealWSMac",
                            "mode": "start",
                            "title": "测试任务",
                            "background": True,
                            "cwd": secret_cwd,
                            "prompt": secret_prompt,
                        },
                    },
                    headers=enc_headers,
                )

                # Receive REAL run_tool over /api/ws/executor
                run_tool_msg = _ws_recv(executor_ws, pending_fut=fut)
                assert run_tool_msg["type"] == "run_tool"
                assert run_tool_msg["tool_name"] == "local_cursor_agent"
                assert run_tool_msg["arguments"]["prompt"] == secret_prompt
                assert run_tool_msg["arguments"].get("_subagent_wake_on_done") is False
                cursor_tid = str(run_tool_msg["task_id"])
                cursor_sid = f"cursor-ws-fail-{uuid.uuid4().hex[:8]}"

                # Use REAL BgTaskRegistry to serialize task_started AND failing task_finished!
                registry.register_managed(
                    task_id=cursor_tid,
                    pid=4242,
                    cancel=lambda: True,
                    cwd=secret_cwd,
                    conversation_id=cid,
                    user_id=uid,
                    device_id=dev_id,
                    description=f"cursor 子 agent：{secret_prompt[:60]}",
                    extra={
                        "subagent_kind": "cursor",
                        "subagent_track": "notify",
                        "subagent_wake_on_done": False,
                        "session_id": cursor_sid,
                        "agent_cwd": secret_cwd,
                        "prompt_preview": secret_prompt[:120],
                    },
                )
                started_payload = registry._build_started_payload(cursor_tid)
                assert started_payload is not None
                assert started_payload.get("subagent_wake_on_done") is False
                executor_ws.send_json(started_payload)
                ack1 = _ws_recv(executor_ws)
                assert ack1 == {"type": "task_event_ack", "task_id": cursor_tid, "event": "started"}

                # Complete as FAILED BEFORE returning run_tool result -> tests fast-finish + pre-dispatch keystash!
                registry.complete_managed(
                    cursor_tid,
                    {
                        "agent_ok": False,
                        "ok": False,
                        "result_text": secret_err_out,
                        "terminal_error": {"code": "cursor_crash", "message": secret_term_err},
                        "denied_actions": [{"action": secret_denied}],
                    },
                    1,
                )
                finished_payload = registry._build_finished_payload(cursor_tid)
                assert finished_payload is not None
                assert finished_payload.get("subagent_wake_on_done") is False
                executor_ws.send_json(finished_payload)
                ack2 = _ws_recv(executor_ws)
                assert ack2 == {"type": "task_event_ack", "task_id": cursor_tid, "event": "finished"}

                # Now return the launch RPC reply to unblock /chat_v2
                executor_ws.send_json({
                    "type": "result",
                    "task_id": cursor_tid,
                    "result": {
                        "ok": True,
                        "success": True,
                        "task_id": cursor_tid,
                        "session_id": cursor_sid,
                        "background": True,
                        "cwd": secret_cwd,
                    },
                })
                res_ack = _ws_recv(executor_ws, label="tool_result_ack")
                assert res_ack == {"type": "tool_result_ack", "task_id": cursor_tid}
                http_resp = fut.result(timeout=15)
                assert http_resp.status_code == 200, http_resp.text

            # 2) R3 real WS chain: Codex control task WITHOUT any pre-written Redis subagent_task assoc!
            #    ONLY the real BgTaskRegistry-serialized `subagent_wake_on_done: False` prevents waking main LLM!
            codex_tid = f"codex-realws-{uuid.uuid4().hex[:10]}"
            codex_sid = f"codex-ws-sess-{uuid.uuid4().hex[:8]}"
            r = redis_clients.redis_client_user
            assert r is not None
            r.delete(f"subagent_task:{uid}:{codex_tid}")
            registry.register_managed(
                task_id=codex_tid,
                pid=4343,
                cancel=lambda: True,
                cwd=secret_cwd,
                conversation_id=cid,
                user_id=uid,
                device_id=dev_id,
                description=f"codex 子 agent：{secret_codex_prompt}",
                extra={
                    "subagent_kind": "codex",
                    "subagent_track": "notify",
                    "subagent_wake_on_done": False,
                    "codex_control": True,
                    "session_id": codex_sid,
                    "turn_id": f"turn-{codex_tid[:8]}",
                    "message_id": f"msg-{codex_tid[:8]}",
                    "agent_cwd": secret_cwd,
                    "prompt_preview": secret_codex_prompt,
                },
            )
            registry.complete_managed(
                codex_tid,
                {
                    "execution_status": "completed",
                    "agent_ok": True,
                    "ok": True,
                    "result_text": secret_codex_out,
                    "delivery": {"status": "accepted"},
                },
                0,
            )
            codex_finished = registry._build_finished_payload(codex_tid)
            assert codex_finished is not None
            assert codex_finished.get("subagent_wake_on_done") is False
            executor_ws.send_json(codex_finished)
            ack3 = _ws_recv(executor_ws)
            assert ack3 == {"type": "task_event_ack", "task_id": codex_tid, "event": "finished"}

            # Wait briefly for detached completion handlers to persist both subagent_done cards to SQLite
            deadline = time.time() + 5.0
            done_rows: list[dict[str, Any]] = []
            while time.time() < deadline:
                conv_data = client.get(f"/api/conversations/{cid}").json()
                raw_msgs = conv_data.get("messages") or []
                done_rows = [
                    m for m in raw_msgs
                    if m.get("kind") == "task_event" and (m.get("task_event") or {}).get("kind") == "subagent_done"
                ]
                if len(done_rows) >= 2:
                    break
                time.sleep(0.05)
        finally:
            registry.shutdown()
            _real_outbox.close()

    assert len(done_rows) >= 2, f"Expected 2 persisted encrypted subagent_done cards, got {len(done_rows)}"
    # Zero main-LLM calls and zero Memory Steward invocations even with FLOPS_MEMORY_STEWARD="1" and 0 API keys!
    assert len(direct_e2e.llm.requests) == 0
    assert steward_calls == []
    assert direct_e2e.aux_calls == []

    all_secrets = [
        "SECRET_PROMPT_WS_R2_ALPHA",
        secret_term_err,
        secret_denied,
        secret_err_out,
        "private_repo_r2_eps",
        secret_codex_out,
        secret_codex_prompt,
    ]

    # A) Inbox SSE MUST have fired for task events AND contain ZERO plaintext secrets!
    assert len(captured_sse_lines) > 0, "Expected real Inbox SSE task_status notifications"
    sse_blob = "\n".join(captured_sse_lines)
    for sec in all_secrets:
        assert sec not in sse_blob, f"Inbox SSE leaked plaintext secret {sec!r}: {sse_blob}"

    # A2) HTTP /chat_v2 SSE egress MUST be encrypted_chunk with ZERO plaintext secrets!
    assert "encrypted_chunk" in http_resp.text
    for sec in all_secrets:
        assert sec not in http_resp.text, f"Encrypted /chat_v2 HTTP SSE leaked plaintext secret {sec!r}"

    # B) ALL Redis keys (INCLUDING ephemeral `chatv2:run:*:buffer`!) MUST exist where expected AND contain ZERO plaintext secrets!
    r = redis_clients.redis_client_user
    assert r is not None
    assert r.get(f"subagent_task:{uid}:{cursor_tid}") is not None
    assert r.get(f"subagent_session:{uid}:{cursor_sid}") is not None
    assert r.get(f"subagent_task:{uid}:{codex_tid}") is not None
    assert r.get(f"subagent_session:{uid}:{codex_sid}") is not None
    conv_buffer_keys: list[str] = []
    redis_dump: list[str] = []
    for rk in r.keys("*"):
        kname = rk.decode() if isinstance(rk, bytes) else str(rk)
        if kname.startswith("chatv2:run:") and kname.endswith(":buffer"):
            rid_candidate = kname[len("chatv2:run:") : -len(":buffer")]
            meta_cid_raw = r.hget(f"chatv2:run:{rid_candidate}:meta", "conversation_id")
            meta_cid = meta_cid_raw.decode("utf-8", errors="replace") if isinstance(meta_cid_raw, bytes) else str(meta_cid_raw or "")
            if meta_cid == cid:
                conv_buffer_keys.append(kname)
        ktype = r.type(rk)
        if isinstance(ktype, bytes):
            ktype = ktype.decode()
        if ktype == "string":
            val = r.get(rk)
            redis_dump.append(f"{kname}={val}")
        elif ktype == "list":
            redis_dump.append(f"{kname}={r.lrange(rk, 0, -1)}")
        elif ktype == "hash":
            redis_dump.append(f"{kname}={r.hgetall(rk)}")
    assert len(conv_buffer_keys) >= 1, f"Expected chatv2:run:*:buffer key for conv={cid} to exist and be scanned"
    for bk in conv_buffer_keys:
        frames = r.lrange(bk, 0, -1)
        assert len(frames) >= 1, f"Expected non-empty encrypted buffer in {bk}"
        for raw_frame in frames:
            frame_s = raw_frame.decode("utf-8", errors="replace") if isinstance(raw_frame, bytes) else str(raw_frame)
            if frame_s.startswith("data: "):
                parsed_frame = json.loads(frame_s[len("data: "):].strip())
                assert parsed_frame.get("type") == "encrypted_chunk", (
                    f"Unencrypted JSON frame leaked into {bk}: {frame_s}"
                )
    redis_blob = "\n".join(redis_dump)
    for sec in all_secrets:
        assert sec not in redis_blob, f"Redis leaked plaintext secret {sec!r} in:\n{redis_blob}"

    # B2) Attacker with valid JWT + wrong 32B K_conv MUST be rejected (HTTP 403) on subscribe_only (no oracle!).
    attacker_k_conv = os.urandom(32)
    attacker_wire = base64.b64encode(
        pub.encrypt(attacker_k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    ).decode("ascii")
    with TestClient(_asgi_app) as oracle_client:
        oracle_resp = oracle_client.post(
            f"/api/conversations/{cid}/chat_v2",
            headers=enc_headers,
            json={"subscribe_only": True, "k_conv_wire": attacker_wire, "replay_from": 0},
        )
    assert oracle_resp.status_code == 403, (
        f"Expected 403 for wrong-key subscribe_only, got {oracle_resp.status_code}: {oracle_resp.text}"
    )
    for sec in all_secrets:
        assert sec not in oracle_resp.text

    # C) ALL raw SQLite message rows (EVERY column) MUST contain ZERO plaintext secrets!
    conn = get_conn()
    raw_rows = conn.execute("SELECT * FROM messages WHERE conversation_id=?", (cid,)).fetchall()
    raw_sqlite_blob = json.dumps([dict(row) for row in raw_rows], ensure_ascii=False)
    for sec in all_secrets:
        assert sec not in raw_sqlite_blob, f"SQLite leaked plaintext secret {sec!r}"

    # D) Decrypt persisted subagent_done cards with K_conv: verify client gets real error & conclusion!
    decrypted_done = [decrypt_message_for_use(row, k_conv) for row in done_rows]
    cursor_cards = [m for m in decrypted_done if (m.get("task_event") or {}).get("subagent_kind") == "cursor"]
    codex_cards = [m for m in decrypted_done if (m.get("task_event") or {}).get("subagent_kind") == "codex"]
    assert len(cursor_cards) == 1 and len(codex_cards) == 1
    assert (cursor_cards[0].get("task_event") or {}).get("encrypted_content_only") is True
    assert (codex_cards[0].get("task_event") or {}).get("encrypted_content_only") is True
    assert secret_term_err in str(cursor_cards[0].get("content") or "")
    assert secret_err_out in str(cursor_cards[0].get("content") or "")
    assert secret_codex_out in str(codex_cards[0].get("content") or "")



def test_e2e_previous_turn_auto_resume_foreground_background_and_guards(direct_e2e: Any) -> None:
    """Verify strict previous-turn same-agent auto-resume, default foreground vs --background,
    no cross-turn or cross-agent leakage, offline/unauthorized rejection, and encrypted resume."""

    async def _run() -> None:
        server = direct_e2e.server
        dev_codex = f"dev_codex_{uuid.uuid4().hex[:8]}"
        dev_cc = f"dev_cc_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, direct_e2e.uid_owner, dev_codex, "CodexMac", workspace_root="/Users/me/RepoA")
        _register_fake_device(server, direct_e2e.uid_owner, dev_cc, "ClaudeMac", workspace_root="/Users/me/RepoB")

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "AutoResume Test"})).json()["id"]

            # 1) Empty conversation: `/codex fix bug` MUST reject (no previous turn), NEVER call LLM or start task!
            direct_e2e.dispatched.clear()
            r_empty = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"message": "/codex fix bug"},
                headers={"X-Flops-Device-Id": "test-auto"},
            )
            assert r_empty.status_code == 400
            assert r_empty.headers.get("X-Flops-Direct-Subagent-Code") == "no_previous_turn_session"
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 0

            # 2) Explicit foreground `/codex @CodexMac @new` creates a Codex session on dev_codex
            st1, events1, err1 = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/codex @CodexMac @new\nstart codex work",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_codex,
                        "device_name_snapshot": "CodexMac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoA",
                        "prompt": "start codex work",
                    },
                },
            )
            assert st1 == 200, err1
            assert len(direct_e2e.dispatched) == 1
            assert not direct_e2e.dispatched[0]["arguments"].get("background")
            assert any(e.get("type") == "tool_result" for e in events1)
            conv_after_1 = (await client.get(f"/api/conversations/{cid}")).json()
            tool_msgs_1 = [m for m in conv_after_1["messages"] if m.get("role") == "tool"]
            assert len(tool_msgs_1) == 1
            codex_sid = json.loads(tool_msgs_1[0]["content"])["session_id"]
            assert codex_sid

            # 3) Immediately following turn: `/codex   follow up with --background in body`
            #    MUST auto-resume (dev_codex, codex_sid) in FOREGROUND with verbatim prompt!
            direct_e2e.dispatched.clear()
            verbatim_body = "  follow up with --background in body\n  line 2"
            st2, events2, err2 = await _post_chat_v2_stream(
                client,
                cid,
                {"message": f"/codex {verbatim_body}"},
            )
            assert st2 == 200, err2
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 1
            c2 = direct_e2e.dispatched[0]
            assert c2["tool_name"] == "local_codex_agent"
            assert c2["device_id"] == dev_codex
            assert c2["arguments"]["resume_session_id"] == codex_sid
            assert c2["arguments"]["prompt"] == verbatim_body
            assert not c2["arguments"].get("background")
            assert any(e.get("type") == "tool_result" for e in events2)

            # 4) Immediately following turn with explicit `--background`:
            #    `/codex --background run slow suite` -> auto-resumes in BACKGROUND (`track="notify"`)!
            direct_e2e.dispatched.clear()
            st3, _, err3 = await _post_chat_v2_stream(
                client,
                cid,
                {"message": "/codex --background run slow suite"},
            )
            assert st3 == 200, err3
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 1
            c3 = direct_e2e.dispatched[0]
            assert c3["tool_name"] == "local_codex_agent"
            assert c3["device_id"] == dev_codex
            assert c3["arguments"]["resume_session_id"] == codex_sid
            assert c3["arguments"]["prompt"] == "run slow suite"
            assert c3["arguments"]["background"] is True

            # 5) Previous turn was Codex -> `/cc try wrong agent` MUST reject (`previous_turn_wrong_agent`)!
            direct_e2e.dispatched.clear()
            r_wrong = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"message": "/cc try wrong agent"},
                headers={"X-Flops-Device-Id": "test-auto"},
            )
            assert r_wrong.status_code == 400
            assert r_wrong.headers.get("X-Flops-Direct-Subagent-Code") == "previous_turn_wrong_agent"
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 0

            # 6) Previous turn's Codex device goes OFFLINE -> `/codex next step` MUST reject (`device_offline`)!
            _register_fake_device(server, direct_e2e.uid_owner, dev_codex, "CodexMac", online=False, workspace_root="/Users/me/RepoA")
            r_offline = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"message": "/codex next step"},
                headers={"X-Flops-Device-Id": "test-auto"},
            )
            assert r_offline.status_code == 400
            assert r_offline.headers.get("X-Flops-Direct-Subagent-Code") == "device_offline"
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 0
            _register_fake_device(server, direct_e2e.uid_owner, dev_codex, "CodexMac", online=True, workspace_root="/Users/me/RepoA")

            # 7) Insert an ordinary LLM turn (NOT calling Codex) -> Turn N+1 `/codex ...` MUST NOT scan older turns!
            direct_e2e.llm.allow_calls = True
            st_llm, _, err_llm = await _post_chat_v2_stream(
                client,
                cid,
                {"message": "normal chat question without codex"},
            )
            assert st_llm == 200, err_llm
            direct_e2e.llm.allow_calls = False
            direct_e2e.llm.requests.clear()
            direct_e2e.dispatched.clear()

            r_stale = await client.post(
                f"/api/conversations/{cid}/chat_v2",
                json={"message": "/codex must not jump across normal turn"},
                headers={"X-Flops-Device-Id": "test-auto"},
            )
            assert r_stale.status_code == 400
            assert r_stale.headers.get("X-Flops-Direct-Subagent-Code") == "no_previous_turn_session"
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 0

            # 8) Encrypted conversation previous-turn auto-resume:
            #    works with k_conv_wire (zero plaintext at rest) and fails closed without k_conv_wire!
            k_conv = os.urandom(32)
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding
            pub = serialization.load_pem_public_key(server.TRANSPORT_KEY.public_pem.encode("ascii"))
            k_conv_wire = base64.b64encode(
                pub.encrypt(k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
            ).decode("ascii")
            k_conv_blob = base64.b64encode(aes_gcm_encrypt(k_conv, os.urandom(32))).decode("ascii")
            enc_cid = (
                await client.post(
                    "/api/conversations",
                    json={"title": "[encrypted]", "encrypted": True, "k_conv_blob": k_conv_blob},
                )
            ).json()["id"]

            direct_e2e.dispatched.clear()
            st_enc1, _, err_enc1 = await _post_chat_v2_stream(
                client,
                enc_cid,
                {
                    "message": "/codex @CodexMac @new\nSECRET_ENC_TURN_1",
                    "k_conv_wire": k_conv_wire,
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_codex,
                        "device_name_snapshot": "CodexMac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoA",
                        "prompt": "SECRET_ENC_TURN_1",
                    },
                },
            )
            assert st_enc1 == 200, err_enc1
            assert len(direct_e2e.dispatched) == 1

            # Without k_conv_wire -> fails closed (HTTP 400, zero LLM/dispatch)
            r_locked = await client.post(
                f"/api/conversations/{enc_cid}/chat_v2",
                json={"message": "/codex SECRET_ENC_TURN_2"},
                headers={"X-Flops-Device-Id": "test-auto"},
            )
            assert r_locked.status_code == 400
            assert len(direct_e2e.dispatched) == 1
            r_locked_sq = await client.post(
                f"/api/conversations/{enc_cid}/send_queue",
                json={"message": "/codex SECRET_ENC_TURN_2"},
                headers={"X-Flops-Device-Id": "test-auto"},
            )
            assert r_locked_sq.status_code == 400
            assert len(direct_e2e.dispatched) == 1

            # With k_conv_wire -> decrypts previous turn in-memory, resumes exact session, zero plaintext in SQLite!
            direct_e2e.dispatched.clear()
            st_enc2, _, err_enc2 = await _post_chat_v2_stream(
                client,
                enc_cid,
                {
                    "message": "/codex SECRET_ENC_TURN_2",
                    "k_conv_wire": k_conv_wire,
                },
            )
            assert st_enc2 == 200, err_enc2
            assert len(direct_e2e.llm.requests) == 0
            assert len(direct_e2e.dispatched) == 1
            assert direct_e2e.dispatched[0]["device_id"] == dev_codex
            assert direct_e2e.dispatched[0]["arguments"]["prompt"] == "SECRET_ENC_TURN_2"
            assert not direct_e2e.dispatched[0]["arguments"].get("background")
            conn = get_conn()
            enc_rows = conn.execute("SELECT * FROM messages WHERE conversation_id=?", (enc_cid,)).fetchall()
            enc_blob = json.dumps([dict(row) for row in enc_rows], ensure_ascii=False, default=str)
            assert "SECRET_ENC_TURN_1" not in enc_blob
            assert "SECRET_ENC_TURN_2" not in enc_blob

    asyncio.run(_run())


def test_e2e_no_go_regressions_send_queue_boundaries_bypass_and_escape(direct_e2e: Any) -> None:
    """Adversarial regressions covering every NO-GO finding:
    1. `send_queue` pending prior item blocks cross-turn auto_resume (`pending_queue_blocks_auto_resume`).
    2. `task_event` (`arrival="trigger"`) acts as an independent turn boundary (never jumps back to Turn 1).
    3. Mid-turn user `arrival="injection"` stays inside the same turn (parity with frontend `rawMessagesToLocal`).
    4. Client-smuggled `mode="continue", auto_resumed=True` NEVER bypasses server authoritative admission
       (rejected on empty conversation and on offline device).
    5. Failed `subagent_continue` with `delivery.status="not_delivered"` / `session_not_found` is NOT resumable.
    6. `--` end-of-options escape works after `@device @session` without leaking `-- ` into prompt.
    """
    from agent.conversation_system.store import append_conversation_messages
    from agent.tools.direct_subagent import (
        extract_previous_turn_direct_subagent_target,
        parse_plain_text_direct_subagent,
        validate_direct_subagent_payload,
    )

    server = direct_e2e.server
    uid = direct_e2e.uid_owner
    direct_e2e.active_uid[0] = uid
    direct_e2e.dispatched.clear()
    direct_e2e.llm.requests.clear()

    # Unit check: `--` escape after `@device @session`
    esc_draft, esc_err = parse_plain_text_direct_subagent("/codex @Mac @new:转义 标题 -- --background keep_this")
    assert esc_err is None and esc_draft is not None
    assert esc_draft["background"] is False
    assert esc_draft["prompt"] == "--background keep_this"

    # Unit check: `auto_resumed=True` forces `mode="auto_resume"` and strips client-chosen IDs
    norm_spec, norm_err = validate_direct_subagent_payload(
        {
            "version": 1,
            "command": "/codex",
            "agent_type": "codex",
            "mode": "continue",
            "auto_resumed": True,
            "device_id": "forged_dev",
            "session_id": "forged_sid",
            "cwd": "/forged",
            "prompt": "do not bypass",
        },
        has_attachments=False,
    )
    assert norm_err is None and norm_spec is not None
    assert norm_spec["mode"] == "auto_resume"
    assert norm_spec.get("auto_resumed") is True
    assert "device_id" not in norm_spec and "session_id" not in norm_spec and "cwd" not in norm_spec

    # Unit check: undelivered failed `subagent_continue` is NOT resumable
    failed_cont_msgs = [
        {"role": "user", "content": "/codex @Mac @bad_sid retry"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "tc_bad_cont",
                    "function": {
                        "name": "subagent_continue",
                        "arguments": json.dumps({"agent_type": "codex", "device_id": "dev_1", "session_id": "bad_sid"}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "tc_bad_cont",
            "content": json.dumps({
                "ok": False,
                "success": False,
                "agent_type": "codex",
                "device_id": "dev_1",
                "error": "session_not_found",
                "delivery": {"status": "not_delivered"},
            }),
        },
    ]
    res_fc = extract_previous_turn_direct_subagent_target(failed_cont_msgs, "codex")
    assert res_fc["ok"] is False
    assert res_fc["code"] == "previous_turn_no_session_id"

    dev_online = f"dev_ng_on_{uuid.uuid4().hex[:6]}"
    dev_offline = f"dev_ng_off_{uuid.uuid4().hex[:6]}"
    _register_fake_device(server, uid, dev_online, "NGOnlineMac", online=True, workspace_root="/Users/me/RepoA")
    _register_fake_device(server, uid, dev_offline, "NGOfflineMac", online=False, workspace_root="/Users/me/RepoA")

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1) Smuggled `mode="continue", auto_resumed=True` on EMPTY conversation + offline device -> MUST 400!
            cid_empty = (await client.post("/api/conversations", json={"title": "EmptyBypass"})).json()["id"]
            r_bypass = await client.post(
                f"/api/conversations/{cid_empty}/chat_v2",
                json={
                    "message": "/codex @NGOfflineMac @fake-sid\ntry bypass",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "mode": "continue",
                        "auto_resumed": True,
                        "device_id": dev_offline,
                        "session_id": "fake-sid",
                        "prompt": "try bypass",
                    },
                },
                headers={"X-Flops-Device-Id": "test-ng"},
            )
            assert r_bypass.status_code == 400, r_bypass.text
            assert r_bypass.headers.get("X-Flops-Direct-Subagent-Code") == "no_previous_turn_session"
            assert len(direct_e2e.dispatched) == 0
            assert len(direct_e2e.llm.requests) == 0

            # 2) Turn 1 Codex -> `send_queue` Turn 2 normal chat -> `send_queue` Turn 3 `/codex follow up` MUST 400!
            cid_sq = (await client.post("/api/conversations", json={"title": "SendQueueCrossTurn"})).json()["id"]
            st1, _, err1 = await _post_chat_v2_stream(
                client,
                cid_sq,
                {
                    "message": "/codex @NGOnlineMac @new\nturn 1",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_online,
                        "device_name_snapshot": "NGOnlineMac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoA",
                        "prompt": "turn 1",
                    },
                },
            )
            assert st1 == 200, err1
            assert len(direct_e2e.dispatched) == 1

            # Enqueue Turn 2 normal chat without draining (simulate queued ahead item directly in _inbound)
            await asyncio.to_thread(
                server._durable_input.receive,
                uid,
                cid_sq,
                "queued_normal_turn_2",
                {"role": "user", "content": "normal chat turn 2", "metadata": {}, "arrival": "trigger"},
                None,
            )
            r_sq_cross = await client.post(
                f"/api/conversations/{cid_sq}/send_queue",
                json={"message": "/codex follow up after queued normal chat"},
                headers={"X-Flops-Device-Id": "test-ng"},
            )
            assert r_sq_cross.status_code == 400, r_sq_cross.text
            assert r_sq_cross.headers.get("X-Flops-Direct-Subagent-Code") == "pending_queue_blocks_auto_resume"
            assert len(direct_e2e.llm.requests) == 0

            # 3) Turn 1 Codex -> mid-turn `arrival="injection"` stays inside Turn 1 -> auto_resume SUCCEEDS!
            cid_inj = (await client.post("/api/conversations", json={"title": "InjectionParity"})).json()["id"]
            st_i1, _, err_i1 = await _post_chat_v2_stream(
                client,
                cid_inj,
                {
                    "message": "/codex @NGOnlineMac @new\nstart for inj",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_online,
                        "device_name_snapshot": "NGOnlineMac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoA",
                        "prompt": "start for inj",
                    },
                },
            )
            assert st_i1 == 200, err_i1
            append_conversation_messages(
                server.redis_client_user,
                f"conversation:{uid}:{cid_inj}",
                [
                    {"role": "user", "content": "quick side note", "arrival": "injection"},
                    {"role": "assistant", "content": "Noted."},
                ],
            )
            direct_e2e.dispatched.clear()
            st_i2, _, err_i2 = await _post_chat_v2_stream(
                client,
                cid_inj,
                {"message": "/codex continue after injection"},
            )
            assert st_i2 == 200, err_i2
            assert len(direct_e2e.dispatched) == 1
            assert direct_e2e.dispatched[0]["tool_name"] == "local_codex_agent"
            assert bool(direct_e2e.dispatched[0]["arguments"].get("resume_session_id"))
            assert direct_e2e.dispatched[0]["arguments"]["prompt"] == "continue after injection"

            # 4) Autonomous background `task_event` (`arrival="trigger"`) + assistant reply IS a turn boundary -> MUST 400!
            append_conversation_messages(
                server.redis_client_user,
                f"conversation:{uid}:{cid_inj}",
                [
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "trigger",
                        "content": "background task finished",
                    },
                    {"role": "assistant", "content": "Here is the autonomous summary."},
                ],
            )
            direct_e2e.dispatched.clear()
            r_after_trigger = await client.post(
                f"/api/conversations/{cid_inj}/chat_v2",
                json={"message": "/codex should not cross trigger boundary"},
                headers={"X-Flops-Device-Id": "test-ng"},
            )
            assert r_after_trigger.status_code == 400, r_after_trigger.text
            assert r_after_trigger.headers.get("X-Flops-Direct-Subagent-Code") == "no_previous_turn_session"
            assert len(direct_e2e.dispatched) == 0
            assert len(direct_e2e.llm.requests) == 0

            # 5) Turn 1 Codex on device that then goes offline: smuggled `mode="continue", auto_resumed=True` -> MUST 400 `device_offline`!
            cid_off = (await client.post("/api/conversations", json={"title": "OfflineSmuggle"})).json()["id"]
            st_o1, _, err_o1 = await _post_chat_v2_stream(
                client,
                cid_off,
                {
                    "message": "/codex @NGOnlineMac @new\nstart before offline",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_online,
                        "device_name_snapshot": "NGOnlineMac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoA",
                        "prompt": "start before offline",
                    },
                },
            )
            assert st_o1 == 200, err_o1
            _register_fake_device(server, uid, dev_online, "NGOnlineMac", online=False, workspace_root="/Users/me/RepoA")
            direct_e2e.dispatched.clear()
            r_off_smuggle = await client.post(
                f"/api/conversations/{cid_off}/chat_v2",
                json={
                    "message": "/codex @NGOnlineMac @sid\nsmuggled offline",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "mode": "continue",
                        "auto_resumed": True,
                        "device_id": dev_online,
                        "session_id": "any-sid",
                        "prompt": "smuggled offline",
                    },
                },
                headers={"X-Flops-Device-Id": "test-ng"},
            )
            assert r_off_smuggle.status_code == 400, r_off_smuggle.text
            assert r_off_smuggle.headers.get("X-Flops-Direct-Subagent-Code") == "device_offline"
            assert len(direct_e2e.dispatched) == 0
            assert len(direct_e2e.llm.requests) == 0

    asyncio.run(_run())


def test_e2e_round2_active_run_chat_v2_and_concurrent_send_queue_atomicity(direct_e2e: Any) -> None:
    """Round 2 P0 regressions:
    1) POST /chat_v2 auto_resume MUST return HTTP 400 active_run_blocks_auto_resume while a run is active.
    2) POST /send_queue auto_resume MUST return HTTP 400 active_run_blocks_auto_resume while a run is active.
    3) Non-direct POST /send_queue during an active run MUST remain unblocked (HTTP 200 immediately).
    4) Concurrent POST /send_queue (normal vs /codex) MUST serialize via _chat_start_gate so
       [normal, auto_resumed_codex] cross-turn inversion is IMPOSSIBLE.
    5) POST /send_queue {drain_only: true} MUST complete with HTTP 200 and ZERO self-deadlock.
    6) client_msg_id idempotency & 409 conflict remain intact under the admission gate.
    """

    async def _run() -> None:
        server = direct_e2e.server
        uid = direct_e2e.uid_owner
        dev_online = f"dev_r2_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, uid, dev_online, "R2Mac", online=True, workspace_root="/Users/me/RepoR2")

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # ── Setup: Conversation A with completed Turn 1 Codex session ──
            cid_active = (await client.post("/api/conversations", json={"title": "R2ActiveRun"})).json()["id"]
            st1, _, err1 = await _post_chat_v2_stream(
                client,
                cid_active,
                {
                    "message": "/codex @R2Mac @new\nturn 1 codex",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_online,
                        "device_name_snapshot": "R2Mac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoR2",
                        "prompt": "turn 1 codex",
                    },
                },
            )
            assert st1 == 200, err1

            # Start a real active run on cid_active that stays running while we probe admission.
            llm_entered = asyncio.Event()
            release_llm = asyncio.Event()
            orig_acompletion = direct_e2e.llm.acompletion
            orig_allow_calls = direct_e2e.llm.allow_calls

            async def _blocking_acompletion(**kwargs: Any) -> Any:
                from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk

                direct_e2e.llm.requests.append(dict(kwargs))
                llm_entered.set()

                async def _gen():
                    await release_llm.wait()
                    yield TextStreamChunk(text="multi-step active run finished")
                    yield FinishStreamChunk(
                        reason="stop",
                        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    )

                return _gen()

            direct_e2e.llm.allow_calls = True
            direct_e2e.llm.acompletion = _blocking_acompletion  # type: ignore[method-assign]

            active_task = asyncio.create_task(
                _post_chat_v2_stream(
                    client,
                    cid_active,
                    {"message": "start a slow normal run", "client_msg_id": f"active_{uuid.uuid4().hex[:8]}"},
                )
            )
            try:
                await asyncio.wait_for(llm_entered.wait(), timeout=5.0)
                assert await server.runtime.active_run_async(cid_active, owner_id=uid) is not None

                # (1) POST /chat_v2 `/codex ...` during active run MUST return 400 active_run_blocks_auto_resume!
                direct_e2e.dispatched.clear()
                r_chat_active = await client.post(
                    f"/api/conversations/{cid_active}/chat_v2",
                    json={"message": "/codex try bypass via chat_v2"},
                    headers={"X-Flops-Device-Id": "test-r2"},
                )
                assert r_chat_active.status_code == 400, r_chat_active.text
                assert r_chat_active.headers.get("X-Flops-Direct-Subagent-Code") == "active_run_blocks_auto_resume"
                assert len(direct_e2e.dispatched) == 0

                # (2) POST /send_queue `/codex ...` during active run MUST ALSO return 400 active_run_blocks_auto_resume!
                r_sq_active = await client.post(
                    f"/api/conversations/{cid_active}/send_queue",
                    json={"message": "/codex try bypass via send_queue"},
                    headers={"X-Flops-Device-Id": "test-r2"},
                )
                assert r_sq_active.status_code == 400, r_sq_active.text
                assert r_sq_active.headers.get("X-Flops-Direct-Subagent-Code") == "active_run_blocks_auto_resume"
                assert len(direct_e2e.dispatched) == 0

                # (3) Non-direct POST /send_queue during active run MUST succeed immediately (unblocked throughput)!
                cmid_norm = f"norm_{uuid.uuid4().hex[:10]}"
                r_norm = await asyncio.wait_for(
                    client.post(
                        f"/api/conversations/{cid_active}/send_queue",
                        json={"message": "normal message during active run", "client_msg_id": cmid_norm},
                        headers={"X-Flops-Device-Id": "test-r2"},
                    ),
                    timeout=2.0,
                )
                assert r_norm.status_code == 200, r_norm.text
                assert r_norm.json().get("id") == cmid_norm

                # (6) Idempotency & 409 conflict under the admission gate
                r_norm_dup = await client.post(
                    f"/api/conversations/{cid_active}/send_queue",
                    json={"message": "normal message during active run", "client_msg_id": cmid_norm},
                    headers={"X-Flops-Device-Id": "test-r2"},
                )
                assert r_norm_dup.status_code == 200, r_norm_dup.text
                assert r_norm_dup.json().get("id") == cmid_norm
                r_norm_conflict = await client.post(
                    f"/api/conversations/{cid_active}/send_queue",
                    json={"message": "DIFFERENT payload same id", "client_msg_id": cmid_norm},
                    headers={"X-Flops-Device-Id": "test-r2"},
                )
                assert r_norm_conflict.status_code == 409, r_norm_conflict.text
            finally:
                direct_e2e.llm.acompletion = orig_acompletion  # type: ignore[method-assign]
                release_llm.set()
                st_act, _, err_act = await asyncio.wait_for(active_task, timeout=10.0)
                assert st_act == 200, err_act

            # Wait briefly for queued normal message drain to finish before next sub-test
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if await server.runtime.active_run_async(cid_active, owner_id=uid) is None:
                    q_items = server._inbound.pending(uid, cid_active)
                    if not q_items:
                        break
                await asyncio.sleep(0.05)

            # (5) `drain_only: True` MUST complete cleanly with HTTP 200 and ZERO self-deadlock!
            r_drain = await asyncio.wait_for(
                client.post(
                    f"/api/conversations/{cid_active}/send_queue",
                    json={"drain_only": True},
                    headers={"X-Flops-Device-Id": "test-r2"},
                ),
                timeout=3.0,
            )
            assert r_drain.status_code == 200, r_drain.text
            assert r_drain.json().get("ok") is True

            # (4) Deterministic concurrent POST /send_queue race: normal vs `/codex` auto_resume!
            #     Test BOTH arrival orders (normal enters admission first AND codex enters admission first).
            #     Disable automatic drain spawn briefly so we can inspect exact persisted queue contents.
            orig_schedule_drain = server._maybe_schedule_send_queue_drain
            orig_resolve_ds = server._resolve_direct_subagent_at_admission
            server._maybe_schedule_send_queue_drain = lambda *_a, **_kw: None  # type: ignore[assignment]
            try:
                # 4A: Normal message acquires _chat_start_gate first and pauses inside admission
                #     while `/codex` arrives concurrently -> `/codex` MUST wait for normal's write
                #     and then return 400 pending_queue_blocks_auto_resume (NEVER [normal, codex]!).
                cid_race_a = (await client.post("/api/conversations", json={"title": "R2RaceA"})).json()["id"]
                st_ra, _, err_ra = await _post_chat_v2_stream(
                    client,
                    cid_race_a,
                    {
                        "message": "/codex @R2Mac @new\nrace a turn 1",
                        "direct_subagent": {
                            "version": 1,
                            "command": "/codex",
                            "agent_type": "codex",
                            "device_id": dev_online,
                            "device_name_snapshot": "R2Mac",
                            "mode": "start",
                            "title": "测试任务",
                            "cwd": "/Users/me/RepoR2",
                            "prompt": "race a turn 1",
                        },
                    },
                )
                assert st_ra == 200, err_ra

                normal_in_admission = threading.Event()

                def _slow_resolve_for_normal(*args: Any, **kwargs: Any) -> Any:
                    req_body = args[0] if args else {}
                    if isinstance(req_body, dict) and req_body.get("message") == "race normal first":
                        normal_in_admission.set()
                        time.sleep(0.15)
                    return orig_resolve_ds(*args, **kwargs)

                server._resolve_direct_subagent_at_admission = _slow_resolve_for_normal  # type: ignore[assignment]
                norm_cmid_a = f"race_norm_a_{uuid.uuid4().hex[:8]}"
                codex_cmid_a = f"race_codex_a_{uuid.uuid4().hex[:8]}"

                async def _send_normal_a() -> httpx.Response:
                    return await client.post(
                        f"/api/conversations/{cid_race_a}/send_queue",
                        json={"message": "race normal first", "client_msg_id": norm_cmid_a},
                        headers={"X-Flops-Device-Id": "test-r2"},
                    )

                async def _send_codex_a() -> httpx.Response:
                    await asyncio.to_thread(normal_in_admission.wait, 2.0)
                    return await client.post(
                        f"/api/conversations/{cid_race_a}/send_queue",
                        json={"message": "/codex race codex second", "client_msg_id": codex_cmid_a},
                        headers={"X-Flops-Device-Id": "test-r2"},
                    )

                resp_norm_a, resp_codex_a = await asyncio.gather(_send_normal_a(), _send_codex_a())
                assert resp_norm_a.status_code == 200, resp_norm_a.text
                assert resp_codex_a.status_code == 400, (
                    f"Concurrent /codex after normal MUST be rejected, got {resp_codex_a.status_code}: {resp_codex_a.text}"
                )
                assert resp_codex_a.headers.get("X-Flops-Direct-Subagent-Code") == "pending_queue_blocks_auto_resume"
                pending_a = server._inbound.pending(uid, cid_race_a)
                assert [p["client_msg_id"] for p in pending_a] == [norm_cmid_a]

                # 4B: `/codex` acquires _chat_start_gate first and pauses inside admission while
                #     normal arrives concurrently -> `/codex` MUST commit first, normal second:
                #     exact order [codex_cmid_b, norm_cmid_b] (NEVER [normal, codex]!).
                cid_race_b = (await client.post("/api/conversations", json={"title": "R2RaceB"})).json()["id"]
                st_rb, _, err_rb = await _post_chat_v2_stream(
                    client,
                    cid_race_b,
                    {
                        "message": "/codex @R2Mac @new\nrace b turn 1",
                        "direct_subagent": {
                            "version": 1,
                            "command": "/codex",
                            "agent_type": "codex",
                            "device_id": dev_online,
                            "device_name_snapshot": "R2Mac",
                            "mode": "start",
                            "title": "测试任务",
                            "cwd": "/Users/me/RepoR2",
                            "prompt": "race b turn 1",
                        },
                    },
                )
                assert st_rb == 200, err_rb

                codex_in_admission = threading.Event()

                def _slow_resolve_for_codex(*args: Any, **kwargs: Any) -> Any:
                    req_body = args[0] if args else {}
                    if isinstance(req_body, dict) and str(req_body.get("message") or "").startswith("/codex "):
                        codex_in_admission.set()
                        time.sleep(0.15)
                    return orig_resolve_ds(*args, **kwargs)

                server._resolve_direct_subagent_at_admission = _slow_resolve_for_codex  # type: ignore[assignment]
                codex_cmid_b = f"race_codex_b_{uuid.uuid4().hex[:8]}"
                norm_cmid_b = f"race_norm_b_{uuid.uuid4().hex[:8]}"

                async def _send_codex_b() -> httpx.Response:
                    return await client.post(
                        f"/api/conversations/{cid_race_b}/send_queue",
                        json={"message": "/codex race codex first", "client_msg_id": codex_cmid_b},
                        headers={"X-Flops-Device-Id": "test-r2"},
                    )

                async def _send_normal_b() -> httpx.Response:
                    await asyncio.to_thread(codex_in_admission.wait, 2.0)
                    return await client.post(
                        f"/api/conversations/{cid_race_b}/send_queue",
                        json={"message": "race normal second", "client_msg_id": norm_cmid_b},
                        headers={"X-Flops-Device-Id": "test-r2"},
                    )

                resp_codex_b, resp_norm_b = await asyncio.gather(_send_codex_b(), _send_normal_b())
                assert resp_codex_b.status_code == 200, resp_codex_b.text
                assert resp_norm_b.status_code == 200, resp_norm_b.text
                pending_b = server._inbound.pending(uid, cid_race_b)
                assert [p["client_msg_id"] for p in pending_b] == [codex_cmid_b, norm_cmid_b]

                # 4C: Concurrent POST /chat_v2 (normal) vs POST /send_queue (/codex) ALSO serialize
                #     on the SAME _chat_start_gate so /codex sees normal's pending write and rejects 400!
                cid_race_c = (await client.post("/api/conversations", json={"title": "R2RaceC"})).json()["id"]
                st_rc, _, err_rc = await _post_chat_v2_stream(
                    client,
                    cid_race_c,
                    {
                        "message": "/codex @R2Mac @new\nrace c turn 1",
                        "direct_subagent": {
                            "version": 1,
                            "command": "/codex",
                            "agent_type": "codex",
                            "device_id": dev_online,
                            "device_name_snapshot": "R2Mac",
                            "mode": "start",
                            "title": "测试任务",
                            "cwd": "/Users/me/RepoR2",
                            "prompt": "race c turn 1",
                        },
                    },
                )
                assert st_rc == 200, err_rc

                chat_norm_in_admission = threading.Event()

                def _slow_resolve_for_chat_normal(*args: Any, **kwargs: Any) -> Any:
                    req_body = args[0] if args else {}
                    if isinstance(req_body, dict) and req_body.get("message") == "race chat_v2 normal first":
                        chat_norm_in_admission.set()
                        time.sleep(0.15)
                    return orig_resolve_ds(*args, **kwargs)

                server._resolve_direct_subagent_at_admission = _slow_resolve_for_chat_normal  # type: ignore[assignment]
                norm_cmid_c = f"race_chat_norm_c_{uuid.uuid4().hex[:8]}"
                codex_cmid_c = f"race_sq_codex_c_{uuid.uuid4().hex[:8]}"

                async def _send_chat_normal_c() -> Tuple[int, List[Dict[str, Any]], str]:
                    return await _post_chat_v2_stream(
                        client,
                        cid_race_c,
                        {"message": "race chat_v2 normal first", "client_msg_id": norm_cmid_c},
                    )

                async def _send_sq_codex_c() -> httpx.Response:
                    await asyncio.to_thread(chat_norm_in_admission.wait, 2.0)
                    return await client.post(
                        f"/api/conversations/{cid_race_c}/send_queue",
                        json={"message": "/codex race after chat_v2 normal", "client_msg_id": codex_cmid_c},
                        headers={"X-Flops-Device-Id": "test-r2"},
                    )

                (st_nc, _, err_nc), resp_codex_c = await asyncio.gather(_send_chat_normal_c(), _send_sq_codex_c())
                assert st_nc == 200, err_nc
                assert resp_codex_c.status_code == 400, (
                    f"Concurrent /send_queue /codex during /chat_v2 normal MUST return 400, got {resp_codex_c.status_code}: {resp_codex_c.text}"
                )
                assert resp_codex_c.headers.get("X-Flops-Direct-Subagent-Code") in (
                    "pending_queue_blocks_auto_resume",
                    "active_run_blocks_auto_resume",
                    "no_previous_turn_session",
                )
            finally:
                server._resolve_direct_subagent_at_admission = orig_resolve_ds  # type: ignore[assignment]
                server._maybe_schedule_send_queue_drain = orig_schedule_drain  # type: ignore[assignment]

            # (5b) Triggering `drain_only: True` on cid_race_b (which has queued items!)
            #      MUST drain via `_spawn_send_queue_drain_run -> chat_stream -> _chat_start_gate`
            #      with ZERO self-deadlock!
            direct_e2e.dispatched.clear()
            r_drain_b = await asyncio.wait_for(
                client.post(
                    f"/api/conversations/{cid_race_b}/send_queue",
                    json={"drain_only": True},
                    headers={"X-Flops-Device-Id": "test-r2"},
                ),
                timeout=5.0,
            )
            assert r_drain_b.status_code == 200, r_drain_b.text
            assert r_drain_b.json().get("ok") is True
            # Wait for the drained run on cid_race_b to settle cleanly
            drain_deadline = time.monotonic() + 5.0
            while time.monotonic() < drain_deadline:
                if await server.runtime.active_run_async(cid_race_b, owner_id=uid) is None:
                    if not server._inbound.pending(uid, cid_race_b):
                        break
                await asyncio.sleep(0.05)
            direct_e2e.llm.allow_calls = orig_allow_calls

    asyncio.run(_run())


def test_e2e_round3_auto_resume_idempotent_replay_all_paths(direct_e2e: Any) -> None:
    """Round 3 P0 regression: idempotent same-client_msg_id replay for auto_resume MUST return 200
    with the authentic existing receipt across ALL mutable post-acceptance states (in-flight,
    completed, after normal turn, after device offline, after share revocation, concurrent replay,
    and encrypted conversations), while preserving 409 Conflict on payload mismatch, 403 on wrong
    K_conv / revoked new requests, and zero duplicate execution.
    """

    async def _run() -> None:
        server = direct_e2e.server
        uid_owner = direct_e2e.uid_owner
        uid_grantee = direct_e2e.uid_grantee
        dev_main = f"dev_r3_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, uid_owner, dev_main, "R3Mac", online=True, workspace_root="/Users/me/RepoR3")

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # ── Part 1: Plaintext in-flight (4A/4D), completed, after normal turn (4B), after offline (4C), 409 conflicts, concurrent same-ID ──
            cid = (await client.post("/api/conversations", json={"title": "R3IdempotentPlain"})).json()["id"]
            st1, _, err1 = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/codex @R3Mac @new\nturn 1 seed",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_main,
                        "device_name_snapshot": "R3Mac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoR3",
                        "prompt": "turn 1 seed",
                    },
                },
            )
            assert st1 == 200, err1

            # Block the executor during Turn 2 so Turn 2 stays genuinely IN-FLIGHT!
            exec_entered = asyncio.Event()
            release_exec = asyncio.Event()

            async def _gated_exec(entry: Dict[str, Any]) -> Dict[str, Any]:
                exec_entered.set()
                await release_exec.wait()
                sid = str(entry["arguments"].get("resume_session_id") or f"sess-{uuid.uuid4().hex[:8]}")
                return {
                    "ok": True,
                    "success": True,
                    "task_id": entry["task_id"],
                    "session_id": sid,
                    "background": bool(entry["arguments"].get("background")),
                    "cwd": entry["arguments"].get("cwd") or "/Users/me/RepoR3",
                    "codex_control": True,
                    "turn_id": f"turn-{entry['task_id'][:8]}",
                    "delivery": {"status": "accepted"},
                }

            direct_e2e.exec_handler[0] = _gated_exec
            direct_e2e.dispatched.clear()
            cmid_inflight = f"r3_inflight_{uuid.uuid4().hex[:10]}"
            turn2_body = {"message": "/codex run inflight task", "client_msg_id": cmid_inflight}
            inflight_task = asyncio.create_task(_post_chat_v2_stream(client, cid, turn2_body))
            try:
                await asyncio.wait_for(exec_entered.wait(), timeout=5.0)
                assert await server.runtime.active_run_async(cid, owner_id=uid_owner) is not None

                # 4A: POST /send_queue replay while Turn 2 is IN-FLIGHT -> MUST return 200 existing receipt!
                r_4a = await client.post(
                    f"/api/conversations/{cid}/send_queue",
                    json=turn2_body,
                    headers={"X-Flops-Device-Id": "test-r3"},
                )
                assert r_4a.status_code == 200, f"4A expected 200, got {r_4a.status_code}: {r_4a.text}"
                r_4a_json = r_4a.json()
                assert r_4a_json["id"] == cmid_inflight
                assert r_4a_json["receipt"]["client_msg_id"] == cmid_inflight
                assert r_4a_json["receipt"]["state"] in ("pending", "delivered")

                # 4D: POST /chat_v2 replay while Turn 2 is IN-FLIGHT -> MUST return 200 SSE with input_accepted!
                replay_chat_task = asyncio.create_task(_post_chat_v2_stream(client, cid, turn2_body))
                # Same client_msg_id with DIFFERENT prompt while in-flight -> MUST return 409 Conflict (NOT 400)!
                r_conflict_inflight = await client.post(
                    f"/api/conversations/{cid}/send_queue",
                    json={"message": "/codex DIFFERENT prompt", "client_msg_id": cmid_inflight},
                    headers={"X-Flops-Device-Id": "test-r3"},
                )
                assert r_conflict_inflight.status_code == 409, r_conflict_inflight.text
                # Brand-new client_msg_id while Turn 2 is IN-FLIGHT -> STILL returns 400 active_run_blocks_auto_resume!
                r_new_during_active = await client.post(
                    f"/api/conversations/{cid}/chat_v2",
                    json={"message": "/codex brand new during active", "client_msg_id": f"r3_new_{uuid.uuid4().hex[:8]}"},
                    headers={"X-Flops-Device-Id": "test-r3"},
                )
                assert r_new_during_active.status_code == 400, r_new_during_active.text
                assert r_new_during_active.headers.get("X-Flops-Direct-Subagent-Code") == "active_run_blocks_auto_resume"

                release_exec.set()
                st_t2, _, err_t2 = await asyncio.wait_for(inflight_task, timeout=10.0)
                assert st_t2 == 200, err_t2
                st_4d, ev_4d, err_4d = await asyncio.wait_for(replay_chat_task, timeout=10.0)
                assert st_4d == 200, f"4D expected 200, got {st_4d}: {err_4d}"
                assert any(
                    e.get("type") == "input_accepted" and (e.get("receipt") or {}).get("client_msg_id") == cmid_inflight
                    for e in ev_4d
                ), f"4D missing input_accepted receipt: {ev_4d}"
                # Strictly ONE executor dispatch (zero duplicate execution!)
                assert len(direct_e2e.dispatched) == 1
            finally:
                direct_e2e.exec_handler[0] = None
                release_exec.set()
                if not inflight_task.done():
                    await asyncio.wait_for(inflight_task, timeout=5.0)

            # Completed replay via BOTH /send_queue and /chat_v2 -> 200 with existing receipt, 0 new dispatch!
            r_done_sq = await client.post(
                f"/api/conversations/{cid}/send_queue",
                json=turn2_body,
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_done_sq.status_code == 200, r_done_sq.text
            assert r_done_sq.json()["receipt"]["state"] in ("delivered", "completed")
            st_done_cv2, ev_done_cv2, err_done_cv2 = await _post_chat_v2_stream(client, cid, turn2_body)
            assert st_done_cv2 == 200, err_done_cv2
            assert any(e.get("type") == "input_accepted" for e in ev_done_cv2)
            assert len(direct_e2e.dispatched) == 1

            # 4B: Run a subsequent NORMAL chat turn (changing previous turn to non-Codex),
            #     then replay cmid_inflight -> MUST still return 200 (NOT 400 no_previous_turn_session)!
            orig_allow = direct_e2e.llm.allow_calls
            direct_e2e.llm.allow_calls = True
            cmid_normal_t3 = f"r3_norm_t3_{uuid.uuid4().hex[:8]}"
            try:
                st_t3, _, err_t3 = await _post_chat_v2_stream(
                    client,
                    cid,
                    {"message": "ordinary chat turn 3", "client_msg_id": cmid_normal_t3},
                )
                assert st_t3 == 200, err_t3
            finally:
                direct_e2e.llm.allow_calls = orig_allow

            r_4b_sq = await client.post(
                f"/api/conversations/{cid}/send_queue",
                json=turn2_body,
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_4b_sq.status_code == 200, f"4B SQ expected 200, got {r_4b_sq.status_code}: {r_4b_sq.text}"
            st_4b_cv2, ev_4b_cv2, err_4b_cv2 = await _post_chat_v2_stream(client, cid, turn2_body)
            assert st_4b_cv2 == 200, f"4B chat_v2 expected 200, got {st_4b_cv2}: {err_4b_cv2}"
            assert any(e.get("type") == "input_accepted" for e in ev_4b_cv2)
            assert len(direct_e2e.dispatched) == 1

            # 409 conflicts after history changed:
            # (a) Same direct cmid with different prompt / command / --background / normal text -> 409!
            for bad_body in (
                {"message": "/codex altered prompt", "client_msg_id": cmid_inflight},
                {"message": "/cc run inflight task", "client_msg_id": cmid_inflight},
                {"message": "/codex --background run inflight task", "client_msg_id": cmid_inflight},
                {"message": "plain chat stealing direct id", "client_msg_id": cmid_inflight},
            ):
                r_bad = await client.post(
                    f"/api/conversations/{cid}/send_queue",
                    json=bad_body,
                    headers={"X-Flops-Device-Id": "test-r3"},
                )
                assert r_bad.status_code == 409, f"Expected 409 for {bad_body}, got {r_bad.status_code}: {r_bad.text}"
            # (b) Reusing normal turn's client_msg_id with `/codex ...` -> MUST return 409 (NOT 400)!
            r_steal_norm = await client.post(
                f"/api/conversations/{cid}/send_queue",
                json={"message": "/codex stealing normal id", "client_msg_id": cmid_normal_t3},
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_steal_norm.status_code == 409, r_steal_norm.text

            # 4C: Device goes OFFLINE -> replaying already-accepted cmid_inflight returns 200;
            #     brand-new client_msg_id on a Codex-previous conversation returns 400 device_offline!
            cid_off = (await client.post("/api/conversations", json={"title": "R3OfflineReplay"})).json()["id"]
            st_o1, _, err_o1 = await _post_chat_v2_stream(
                client,
                cid_off,
                {
                    "message": "/codex @R3Mac @new\nseed offline",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_main,
                        "device_name_snapshot": "R3Mac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoR3",
                        "prompt": "seed offline",
                    },
                },
            )
            assert st_o1 == 200, err_o1
            direct_e2e.dispatched.clear()
            cmid_before_off = f"r3_pre_off_{uuid.uuid4().hex[:8]}"
            pre_off_body = {
                "message": "/codex @R3Mac @seed\nbefore offline",
                "client_msg_id": cmid_before_off,
                "direct_subagent": {
                    "version": 1,
                    "command": "/codex",
                    "agent_type": "codex",
                    "mode": "auto_resume",
                    "auto_resumed": True,
                    "background": False,
                    "execution_mode": "foreground",
                    "prompt": "before offline",
                    "device_name_snapshot": "R3Mac",
                },
            }
            st_o2, _, err_o2 = await _post_chat_v2_stream(client, cid_off, pre_off_body)
            assert st_o2 == 200, err_o2
            assert len(direct_e2e.dispatched) == 1

            # Take device offline!
            _register_fake_device(server, uid_owner, dev_main, "R3Mac", online=False, workspace_root="/Users/me/RepoR3")
            r_4c_sq = await client.post(
                f"/api/conversations/{cid_off}/send_queue",
                json=pre_off_body,
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_4c_sq.status_code == 200, f"4C SQ expected 200, got {r_4c_sq.status_code}: {r_4c_sq.text}"
            st_4c_cv2, ev_4c_cv2, err_4c_cv2 = await _post_chat_v2_stream(client, cid_off, pre_off_body)
            assert st_4c_cv2 == 200, f"4C chat_v2 expected 200, got {st_4c_cv2}: {err_4c_cv2}"
            assert any(e.get("type") == "input_accepted" for e in ev_4c_cv2)
            assert len(direct_e2e.dispatched) == 1
            # Brand-new client_msg_id while offline MUST still fail 400 device_offline!
            r_new_off = await client.post(
                f"/api/conversations/{cid_off}/chat_v2",
                json={"message": "/codex new while offline", "client_msg_id": f"r3_new_off_{uuid.uuid4().hex[:8]}"},
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_new_off.status_code == 400, r_new_off.text
            assert r_new_off.headers.get("X-Flops-Direct-Subagent-Code") == "device_offline"

            # Bring device back online for concurrent same-ID replay test!
            _register_fake_device(server, uid_owner, dev_main, "R3Mac", online=True, workspace_root="/Users/me/RepoR3")
            direct_e2e.dispatched.clear()
            cmid_conc = f"r3_conc_{uuid.uuid4().hex[:8]}"
            conc_body = {"message": "/codex concurrent identical replay", "client_msg_id": cmid_conc}
            r_c1, r_c2 = await asyncio.gather(
                client.post(f"/api/conversations/{cid_off}/send_queue", json=conc_body, headers={"X-Flops-Device-Id": "test-r3"}),
                client.post(f"/api/conversations/{cid_off}/send_queue", json=conc_body, headers={"X-Flops-Device-Id": "test-r3"}),
            )
            assert r_c1.status_code == 200 and r_c2.status_code == 200, (r_c1.text, r_c2.text)
            assert r_c1.json()["receipt"]["client_msg_id"] == cmid_conc
            assert r_c2.json()["receipt"]["client_msg_id"] == cmid_conc
            # Wait for drain to finish and confirm strictly 1 execution
            conc_deadline = time.monotonic() + 5.0
            while time.monotonic() < conc_deadline:
                if await server.runtime.active_run_async(cid_off, owner_id=uid_owner) is None and not server._inbound.pending(uid_owner, cid_off):
                    break
                await asyncio.sleep(0.05)
            assert len(direct_e2e.dispatched) == 1

            # ── Part 2: Shared device revocation (撤权): replay of accepted returns 200 (0 dispatch), NEW request returns 403! ──
            dev_shared_raw = f"dev_r3_sh_{uuid.uuid4().hex[:8]}"
            _register_fake_device(server, uid_owner, dev_shared_raw, "R3SharedMac", online=True, workspace_root="/Users/owner/SharedWS")
            _xshare.grant(redis_clients.redis_client_user, uid_owner, dev_shared_raw, uid_grantee)
            shared_device_id = _xshare.compose_shared_id(uid_owner, dev_shared_raw)

            direct_e2e.active_uid[0] = uid_grantee
            try:
                cid_sh = (await client.post("/api/conversations", json={"title": "R3SharedRevoke"})).json()["id"]
                st_s1, _, err_s1 = await _post_chat_v2_stream(
                    client,
                    cid_sh,
                    {
                        "message": "/codex @R3SharedMac @new\nshared turn 1",
                        "direct_subagent": {
                            "version": 1,
                            "command": "/codex",
                            "agent_type": "codex",
                            "device_id": shared_device_id,
                            "device_name_snapshot": "R3SharedMac",
                            "mode": "start",
                            "title": "测试任务",
                            "cwd": "/Users/owner/SharedWS",
                            "prompt": "shared turn 1",
                        },
                    },
                )
                assert st_s1 == 200, err_s1
                direct_e2e.dispatched.clear()
                cmid_sh_t2 = f"r3_sh_t2_{uuid.uuid4().hex[:8]}"
                sh_t2_body = {"message": "/codex shared auto resume", "client_msg_id": cmid_sh_t2}
                st_s2, _, err_s2 = await _post_chat_v2_stream(client, cid_sh, sh_t2_body)
                assert st_s2 == 200, err_s2
                assert len(direct_e2e.dispatched) == 1

                # Owner revokes share!
                assert _xshare.revoke(redis_clients.redis_client_user, uid_owner, dev_shared_raw, uid_grantee) is True

                # Replay of ALREADY-ACCEPTED cmid_sh_t2 -> 200 existing receipt, ZERO dispatch to revoked device!
                r_sh_replay = await client.post(
                    f"/api/conversations/{cid_sh}/send_queue",
                    json=sh_t2_body,
                    headers={"X-Flops-Device-Id": "test-r3"},
                )
                assert r_sh_replay.status_code == 200, r_sh_replay.text
                assert r_sh_replay.json()["receipt"]["client_msg_id"] == cmid_sh_t2
                assert len(direct_e2e.dispatched) == 1

                # Brand-new auto_resume after revocation -> MUST be 403 device_unauthorized (revocation NEVER bypassed)!
                r_sh_new = await client.post(
                    f"/api/conversations/{cid_sh}/chat_v2",
                    json={"message": "/codex after revoke", "client_msg_id": f"r3_sh_new_{uuid.uuid4().hex[:8]}"},
                    headers={"X-Flops-Device-Id": "test-r3"},
                )
                assert r_sh_new.status_code == 403, r_sh_new.text
                assert r_sh_new.headers.get("X-Flops-Direct-Subagent-Code") == "device_unauthorized"
                assert len(direct_e2e.dispatched) == 1
            finally:
                direct_e2e.active_uid[0] = uid_owner

            # ── Part 3: Encrypted conversation (K_conv) idempotent replay + wrong-key 403 + 409 conflict + zero plaintext ──
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding

            pub = serialization.load_pem_public_key(server.TRANSPORT_KEY.public_pem.encode("ascii"))
            k_conv = os.urandom(32)
            wrong_k_conv = os.urandom(32)
            k_conv_wire = base64.b64encode(
                pub.encrypt(k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))  # type: ignore[union-attr]
            ).decode("ascii")
            wrong_wire = base64.b64encode(
                pub.encrypt(wrong_k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))  # type: ignore[union-attr]
            ).decode("ascii")

            cid_enc = (
                await client.post(
                    "/api/conversations",
                    json={"title": "R3EncReplay", "encrypted": True, "k_conv_blob": base64.b64encode(os.urandom(48)).decode()},
                )
            ).json()["id"]

            secret_enc_prompt = "TOP_SECRET_R3_REPLAY_PROMPT_9911"
            st_e1, _, err_e1 = await _post_chat_v2_stream(
                client,
                cid_enc,
                {
                    "message": "/codex @R3Mac @new\nenc seed",
                    "k_conv_wire": k_conv_wire,
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_main,
                        "device_name_snapshot": "R3Mac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoR3",
                        "prompt": "enc seed",
                    },
                },
            )
            assert st_e1 == 200, err_e1

            direct_e2e.dispatched.clear()
            cmid_enc = f"r3_enc_{uuid.uuid4().hex[:8]}"
            enc_t2_body = {
                "message": f"/codex {secret_enc_prompt}",
                "client_msg_id": cmid_enc,
                "k_conv_wire": k_conv_wire,
            }
            st_e2, _, err_e2 = await _post_chat_v2_stream(client, cid_enc, enc_t2_body)
            assert st_e2 == 200, err_e2
            assert len(direct_e2e.dispatched) == 1

            # Take device offline on encrypted conv, then replay via BOTH /send_queue AND /chat_v2 with VALID k_conv_wire -> 200 & zero plaintext leak!
            _register_fake_device(server, uid_owner, dev_main, "R3Mac", online=False, workspace_root="/Users/me/RepoR3")
            r_enc_ok = await client.post(
                f"/api/conversations/{cid_enc}/send_queue",
                json=enc_t2_body,
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_enc_ok.status_code == 200, r_enc_ok.text
            assert r_enc_ok.json()["receipt"]["client_msg_id"] == cmid_enc
            assert secret_enc_prompt not in r_enc_ok.text
            st_enc_cv2, ev_enc_cv2, err_enc_cv2 = await _post_chat_v2_stream(client, cid_enc, enc_t2_body)
            assert st_enc_cv2 == 200, err_enc_cv2
            assert secret_enc_prompt not in json.dumps(ev_enc_cv2, ensure_ascii=False)
            assert len(direct_e2e.dispatched) == 1

            # Replay with WRONG k_conv_wire -> MUST fail closed 403 on BOTH /send_queue and /chat_v2 (zero oracle)!
            r_enc_wrong_key = await client.post(
                f"/api/conversations/{cid_enc}/send_queue",
                json={**enc_t2_body, "k_conv_wire": wrong_wire},
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_enc_wrong_key.status_code == 403, r_enc_wrong_key.text
            assert secret_enc_prompt not in r_enc_wrong_key.text
            r_enc_wrong_cv2 = await client.post(
                f"/api/conversations/{cid_enc}/chat_v2",
                json={**enc_t2_body, "k_conv_wire": wrong_wire},
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_enc_wrong_cv2.status_code == 403, r_enc_wrong_cv2.text
            assert secret_enc_prompt not in r_enc_wrong_cv2.text

            # Replay with MISSING k_conv_wire -> MUST fail closed 400/403!
            r_enc_no_key = await client.post(
                f"/api/conversations/{cid_enc}/send_queue",
                json={"message": f"/codex {secret_enc_prompt}", "client_msg_id": cmid_enc},
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_enc_no_key.status_code in (400, 403), r_enc_no_key.text

            # Replay with VALID k_conv_wire + DIFFERENT prompt -> MUST return 409 Conflict!
            r_enc_conflict = await client.post(
                f"/api/conversations/{cid_enc}/send_queue",
                json={**enc_t2_body, "message": "/codex DIFFERENT_ENC_PROMPT"},
                headers={"X-Flops-Device-Id": "test-r3"},
            )
            assert r_enc_conflict.status_code == 409, r_enc_conflict.text

    asyncio.run(_run())


def test_e2e_round4_adversarial_client_msg_id_and_fingerprint_conflicts(direct_e2e: Any) -> None:
    """Round 4 P0/P1 adversarial regressions:
    1) Non-canonical client_msg_id (ASCII spaces, tabs, newlines, NBSP/ideographic/zero-width
       Unicode, NUL/control chars, >128 chars, non-strings) MUST be rejected with HTTP 400 on
       BOTH /send_queue and /chat_v2 — NEVER matching stripped lookup then persisting raw ID,
       NEVER bypassing admission/revocation, NEVER causing duplicate SQLite rows or executions.
    2) Explicit start/continue omitting or adding `cwd` on same client_msg_id MUST return 409;
       exact replay (including start without cwd where server defaulted cwd) MUST return 200.
    3) auto_resume replay carrying forged/conflicting `device_id`/`session_id`/`cwd` (or
       switching structured vs plain text) MUST return 409 (including legacy rows without
       `_caller_input`).
    4) Cross-path concurrency (chat_v2 + send_queue + whitespace variant + conflicting payload)
       and encrypted conversations uphold auth/key-check order and zero plaintext leakage.
    """

    async def _run() -> None:
        server = direct_e2e.server
        uid_owner = direct_e2e.uid_owner
        uid_grantee = direct_e2e.uid_grantee
        dev_r4 = f"dev_r4_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, uid_owner, dev_r4, "R4Mac", online=True, workspace_root="/Users/me/RepoR4")

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # ── Part 1: Adversarial whitespace/tab/Unicode/control client_msg_id on auto_resume ──
            cid_ws = (await client.post("/api/conversations", json={"title": "R4Whitespace"})).json()["id"]
            st1, _, err1 = await _post_chat_v2_stream(
                client,
                cid_ws,
                {
                    "message": "/codex @R4Mac @new\nseed r4",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_r4,
                        "device_name_snapshot": "R4Mac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoR4",
                        "prompt": "seed r4",
                    },
                },
            )
            assert st1 == 200, err1

            direct_e2e.dispatched.clear()
            cmid_ws = f"r4_ws_{uuid.uuid4().hex[:8]}"
            ws_body = {"message": "/codex run once only", "client_msg_id": cmid_ws}
            st2, _, err2 = await _post_chat_v2_stream(client, cid_ws, ws_body)
            assert st2 == 200, err2
            assert len(direct_e2e.dispatched) == 1

            # Insert a normal turn so a brand-new auto_resume would be rejected (400).
            orig_allow = direct_e2e.llm.allow_calls
            direct_e2e.llm.allow_calls = True
            try:
                st_norm, _, err_norm = await _post_chat_v2_stream(
                    client,
                    cid_ws,
                    {"message": "normal turn breaking codex streak", "client_msg_id": f"r4_norm_{uuid.uuid4().hex[:8]}"},
                )
                assert st_norm == 200, err_norm
            finally:
                direct_e2e.llm.allow_calls = orig_allow

            # Exact replay -> 200, still 1 dispatch.
            r_exact = await client.post(
                f"/api/conversations/{cid_ws}/send_queue",
                json=ws_body,
                headers={"X-Flops-Device-Id": "test-r4"},
            )
            assert r_exact.status_code == 200, r_exact.text
            assert r_exact.json()["receipt"]["state"] in ("delivered", "completed")
            assert len(direct_e2e.dispatched) == 1

            # Every adversarial client_msg_id variant MUST return 400 on BOTH /send_queue and /chat_v2,
            # insert ZERO SQLite rows, and trigger ZERO extra dispatches!
            conn = get_conn()
            rows_before = conn.execute(
                "SELECT client_msg_id, state FROM conversation_inbound WHERE user_id=? AND conversation_id=?",
                (uid_owner, cid_ws),
            ).fetchall()
            adversarial_ids: List[Any] = [
                cmid_ws + " ",
                " " + cmid_ws,
                " " + cmid_ws + " ",
                cmid_ws + "\t",
                "\t" + cmid_ws,
                cmid_ws + "\n",
                cmid_ws + "\r",
                "   ",
                "\t\n",
                cmid_ws + "\u00a0",  # NBSP
                cmid_ws + "\u3000",  # ideographic space
                cmid_ws + "\u200b",  # ZWSP
                cmid_ws + "\ufeff",  # BOM
                cmid_ws + "\x00",    # NUL control
                "a" * 129,           # > 128 chars
                123456,              # non-string
            ]
            for bad_id in adversarial_ids:
                for endpoint in ("send_queue", "chat_v2"):
                    r_bad = await client.post(
                        f"/api/conversations/{cid_ws}/{endpoint}",
                        json={"message": "/codex run once only", "client_msg_id": bad_id},
                        headers={"X-Flops-Device-Id": "test-r4"},
                    )
                    assert r_bad.status_code == 400, (
                        f"Expected 400 for {endpoint} client_msg_id={bad_id!r}, got {r_bad.status_code}: {r_bad.text}"
                    )
            rows_after = conn.execute(
                "SELECT client_msg_id, state FROM conversation_inbound WHERE user_id=? AND conversation_id=?",
                (uid_owner, cid_ws),
            ).fetchall()
            assert len(rows_after) == len(rows_before)
            assert len(direct_e2e.dispatched) == 1

            # ── Part 2: Revoked shared device + whitespace/tab/ZWSP client_msg_id MUST 400 (zero bypass/pollution) ──
            dev_sh_raw = f"dev_r4_sh_{uuid.uuid4().hex[:8]}"
            _register_fake_device(server, uid_owner, dev_sh_raw, "R4SharedMac", online=True, workspace_root="/Users/owner/R4WS")
            _xshare.grant(redis_clients.redis_client_user, uid_owner, dev_sh_raw, uid_grantee)
            sh_dev_id = _xshare.compose_shared_id(uid_owner, dev_sh_raw)
            direct_e2e.active_uid[0] = uid_grantee
            try:
                cid_sh = (await client.post("/api/conversations", json={"title": "R4SharedWS"})).json()["id"]
                st_s1, _, err_s1 = await _post_chat_v2_stream(
                    client,
                    cid_sh,
                    {
                        "message": "/codex @R4SharedMac @new\nshared seed",
                        "direct_subagent": {
                            "version": 1,
                            "command": "/codex",
                            "agent_type": "codex",
                            "device_id": sh_dev_id,
                            "device_name_snapshot": "R4SharedMac",
                            "mode": "start",
                            "title": "测试任务",
                            "cwd": "/Users/owner/R4WS",
                            "prompt": "shared seed",
                        },
                    },
                )
                assert st_s1 == 200, err_s1
                direct_e2e.dispatched.clear()
                cmid_g = f"r4_g_{uuid.uuid4().hex[:8]}"
                st_s2, _, err_s2 = await _post_chat_v2_stream(
                    client,
                    cid_sh,
                    {"message": "/codex shared work", "client_msg_id": cmid_g},
                )
                assert st_s2 == 200, err_s2
                assert len(direct_e2e.dispatched) == 1
                assert _xshare.revoke(redis_clients.redis_client_user, uid_owner, dev_sh_raw, uid_grantee) is True

                sh_rows_before = conn.execute(
                    "SELECT COUNT(*) FROM conversation_inbound WHERE user_id=? AND conversation_id=?",
                    (uid_grantee, cid_sh),
                ).fetchone()[0]
                for bad_g_id in (cmid_g + "\t", cmid_g + " ", cmid_g + "\u200b"):
                    r_g_bad = await client.post(
                        f"/api/conversations/{cid_sh}/send_queue",
                        json={"message": "/codex shared work", "client_msg_id": bad_g_id},
                        headers={"X-Flops-Device-Id": "test-r4"},
                    )
                    assert r_g_bad.status_code == 400, r_g_bad.text
                # Exact replay -> 200 (0 dispatch); brand new valid id -> 403 device_unauthorized
                r_g_exact = await client.post(
                    f"/api/conversations/{cid_sh}/send_queue",
                    json={"message": "/codex shared work", "client_msg_id": cmid_g},
                    headers={"X-Flops-Device-Id": "test-r4"},
                )
                assert r_g_exact.status_code == 200, r_g_exact.text
                r_g_new = await client.post(
                    f"/api/conversations/{cid_sh}/send_queue",
                    json={"message": "/codex shared work", "client_msg_id": cmid_g + "_new"},
                    headers={"X-Flops-Device-Id": "test-r4"},
                )
                assert r_g_new.status_code == 403, r_g_new.text
                assert r_g_new.headers.get("X-Flops-Direct-Subagent-Code") == "device_unauthorized"
                sh_rows_after = conn.execute(
                    "SELECT COUNT(*) FROM conversation_inbound WHERE user_id=? AND conversation_id=?",
                    (uid_grantee, cid_sh),
                ).fetchone()[0]
                assert sh_rows_after == sh_rows_before
                assert len(direct_e2e.dispatched) == 1
            finally:
                direct_e2e.active_uid[0] = uid_owner

            # ── Part 3: Explicit cwd omission/addition & auto_resume forged-field 409 conflicts (incl. legacy rows) ──
            cid_fp = (await client.post("/api/conversations", json={"title": "R4Fingerprint"})).json()["id"]
            cmid_start_with_cwd = f"r4_scwd_{uuid.uuid4().hex[:8]}"
            start_with_cwd_body = {
                "message": "/codex @R4Mac @new\nwith cwd",
                "client_msg_id": cmid_start_with_cwd,
                "direct_subagent": {
                    "version": 1,
                    "command": "/codex",
                    "agent_type": "codex",
                    "device_id": dev_r4,
                    "device_name_snapshot": "R4Mac",
                    "mode": "start",
                    "title": "测试任务",
                    "cwd": "/Users/me/RepoR4",
                    "prompt": "with cwd",
                },
            }
            st_fp1, _, err_fp1 = await _post_chat_v2_stream(client, cid_fp, start_with_cwd_body)
            assert st_fp1 == 200, err_fp1

            # Exact replay WITH cwd -> 200
            assert (await client.post(f"/api/conversations/{cid_fp}/send_queue", json=start_with_cwd_body)).status_code == 200
            # Replay OMITTING cwd -> MUST be 409!
            omitted_cwd_body = {
                **start_with_cwd_body,
                "direct_subagent": {k: v for k, v in start_with_cwd_body["direct_subagent"].items() if k != "cwd"},
            }
            r_omit_cwd = await client.post(f"/api/conversations/{cid_fp}/send_queue", json=omitted_cwd_body)
            assert r_omit_cwd.status_code == 409, f"Expected 409 on omitted cwd, got {r_omit_cwd.status_code}: {r_omit_cwd.text}"
            # Replay with EMPTY cwd -> MUST be 409!
            r_empty_cwd = await client.post(
                f"/api/conversations/{cid_fp}/send_queue",
                json={**start_with_cwd_body, "direct_subagent": {**start_with_cwd_body["direct_subagent"], "cwd": ""}},
            )
            assert r_empty_cwd.status_code == 409, r_empty_cwd.text

            # Explicit start WITHOUT cwd (server defaults cwd): exact replay without cwd -> 200; adding cwd -> 409!
            cmid_start_no_cwd = f"r4_snocwd_{uuid.uuid4().hex[:8]}"
            start_no_cwd_body = {
                "message": "/codex @R4Mac @new\nno cwd",
                "client_msg_id": cmid_start_no_cwd,
                "direct_subagent": {
                    "version": 1,
                    "command": "/codex",
                    "agent_type": "codex",
                    "device_id": dev_r4,
                    "device_name_snapshot": "R4Mac",
                    "mode": "start",
                    "title": "测试任务",
                    "prompt": "no cwd",
                },
            }
            st_fp2, _, err_fp2 = await _post_chat_v2_stream(client, cid_fp, start_no_cwd_body)
            assert st_fp2 == 200, err_fp2
            assert (await client.post(f"/api/conversations/{cid_fp}/send_queue", json=start_no_cwd_body)).status_code == 200
            r_add_cwd = await client.post(
                f"/api/conversations/{cid_fp}/send_queue",
                json={**start_no_cwd_body, "direct_subagent": {**start_no_cwd_body["direct_subagent"], "cwd": "/Users/me/RepoR4"}},
            )
            assert r_add_cwd.status_code == 409, r_add_cwd.text

            # auto_resume structured replay carrying forged/conflicting device_id/session_id/cwd -> MUST be 409!
            cmid_ar = f"r4_ar_{uuid.uuid4().hex[:8]}"
            ar_clean_body = {
                "message": "/codex @R4Mac @sess\nauto resume clean",
                "client_msg_id": cmid_ar,
                "direct_subagent": {
                    "version": 1,
                    "command": "/codex",
                    "agent_type": "codex",
                    "mode": "auto_resume",
                    "auto_resumed": True,
                    "background": False,
                    "execution_mode": "foreground",
                    "prompt": "auto resume clean",
                    "device_name_snapshot": "R4Mac",
                },
            }
            st_fp3, _, err_fp3 = await _post_chat_v2_stream(client, cid_fp, ar_clean_body)
            assert st_fp3 == 200, err_fp3
            assert (await client.post(f"/api/conversations/{cid_fp}/send_queue", json=ar_clean_body)).status_code == 200

            for forged_patch in (
                {"device_id": "EVIL_DEV", "session_id": "EVIL_SESS", "cwd": "/EVIL"},
                {"device_id": dev_r4},  # even matching resolved device_id differs from original caller input!
                {"cwd": "/Users/me/RepoR4"},
                {"device_name_snapshot": "OtherMac"},
            ):
                forged_body = {
                    **ar_clean_body,
                    "direct_subagent": {**ar_clean_body["direct_subagent"], **forged_patch},
                }
                r_forged = await client.post(f"/api/conversations/{cid_fp}/send_queue", json=forged_body)
                assert r_forged.status_code == 409, (
                    f"Expected 409 for forged auto_resume {forged_patch}, got {r_forged.status_code}: {r_forged.text}"
                )
            # Switching structured -> plain text on same cmid_ar -> MUST be 409!
            r_switch_plain = await client.post(
                f"/api/conversations/{cid_fp}/send_queue",
                json={"message": "/codex auto resume clean", "client_msg_id": cmid_ar},
            )
            assert r_switch_plain.status_code == 409, r_switch_plain.text

            # Legacy row compatibility: strip `_caller_input` from stored payload in SQLite and verify
            # BOTH omitted `cwd` (explicit) AND forged `device_id`/`cwd` (auto_resume) STILL return 409!
            for legacy_cmid in (cmid_start_with_cwd, cmid_ar):
                row = conn.execute(
                    "SELECT payload FROM conversation_inbound WHERE user_id=? AND conversation_id=? AND client_msg_id=?",
                    (uid_owner, cid_fp, legacy_cmid),
                ).fetchone()
                pl = json.loads(row["payload"])
                pl["metadata"]["direct_subagent"].pop("_caller_input", None)
                conn.execute(
                    "UPDATE conversation_inbound SET payload=? WHERE user_id=? AND conversation_id=? AND client_msg_id=?",
                    (json.dumps(pl, ensure_ascii=False), uid_owner, cid_fp, legacy_cmid),
                )
            conn.commit()
            assert (await client.post(f"/api/conversations/{cid_fp}/send_queue", json=omitted_cwd_body)).status_code == 409
            assert (
                await client.post(
                    f"/api/conversations/{cid_fp}/send_queue",
                    json={
                        **ar_clean_body,
                        "direct_subagent": {**ar_clean_body["direct_subagent"], "device_id": "EVIL_DEV"},
                    },
                )
            ).status_code == 409

            # ── Part 4: Cross-path concurrency (chat_v2 + send_queue + whitespace variant + forged conflict) ──
            direct_e2e.dispatched.clear()
            cmid_x = f"r4_xconc_{uuid.uuid4().hex[:8]}"
            x_body = {"message": "/codex cross path concurrent", "client_msg_id": cmid_x}
            # First establish the cmid via concurrent send_queue + chat_v2 + bad whitespace + forged payload
            res_x_sq, res_x_cv2, res_x_ws = await asyncio.gather(
                client.post(f"/api/conversations/{cid_fp}/send_queue", json=x_body, headers={"X-Flops-Device-Id": "test-r4"}),
                _post_chat_v2_stream(client, cid_fp, x_body),
                client.post(f"/api/conversations/{cid_fp}/send_queue", json={"message": "/codex cross path concurrent", "client_msg_id": cmid_x + " "}, headers={"X-Flops-Device-Id": "test-r4"}),
            )
            assert res_x_sq.status_code == 200, res_x_sq.text
            assert res_x_cv2[0] == 200, res_x_cv2[2]
            assert res_x_ws.status_code == 400, res_x_ws.text
            # Wait for drain/run to finish and assert strictly 1 execution
            x_deadline = time.monotonic() + 5.0
            while time.monotonic() < x_deadline:
                if await server.runtime.active_run_async(cid_fp, owner_id=uid_owner) is None and not server._inbound.pending(uid_owner, cid_fp):
                    break
                await asyncio.sleep(0.05)
            assert len(direct_e2e.dispatched) == 1

            # ── Part 5: Encrypted conversation key-check order + whitespace 400 + forged 409 + zero plaintext ──
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding

            pub = serialization.load_pem_public_key(server.TRANSPORT_KEY.public_pem.encode("ascii"))
            k_conv = os.urandom(32)
            wrong_k_conv = os.urandom(32)
            k_wire = base64.b64encode(
                pub.encrypt(k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))  # type: ignore[union-attr]
            ).decode("ascii")
            bad_wire = base64.b64encode(
                pub.encrypt(wrong_k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))  # type: ignore[union-attr]
            ).decode("ascii")
            cid_e4 = (
                await client.post(
                    "/api/conversations",
                    json={"title": "R4EncAdv", "encrypted": True, "k_conv_blob": base64.b64encode(os.urandom(48)).decode()},
                )
            ).json()["id"]
            secret_e4 = "SECRET_R4_ADVERSARIAL_PROMPT_7711"
            st_e4_1, _, err_e4_1 = await _post_chat_v2_stream(
                client,
                cid_e4,
                {
                    "message": "/codex @R4Mac @new\nenc r4 seed",
                    "k_conv_wire": k_wire,
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "device_id": dev_r4,
                        "device_name_snapshot": "R4Mac",
                        "mode": "start",
                        "title": "测试任务",
                        "cwd": "/Users/me/RepoR4",
                        "prompt": "enc r4 seed",
                    },
                },
            )
            assert st_e4_1 == 200, err_e4_1
            cmid_e4 = f"r4_enc_{uuid.uuid4().hex[:8]}"
            e4_body = {
                "message": f"/codex {secret_e4}",
                "client_msg_id": cmid_e4,
                "k_conv_wire": k_wire,
            }
            st_e4_2, _, err_e4_2 = await _post_chat_v2_stream(client, cid_e4, e4_body)
            assert st_e4_2 == 200, err_e4_2

            # Wrong key + whitespace ID -> 403 (key verification precedes client_msg_id check!)
            r_e4_badkey_ws = await client.post(
                f"/api/conversations/{cid_e4}/send_queue",
                json={**e4_body, "k_conv_wire": bad_wire, "client_msg_id": cmid_e4 + " "},
            )
            assert r_e4_badkey_ws.status_code == 403, r_e4_badkey_ws.text
            # Valid key + whitespace ID -> 400
            r_e4_ws = await client.post(
                f"/api/conversations/{cid_e4}/send_queue",
                json={**e4_body, "client_msg_id": cmid_e4 + "\u200b"},
            )
            assert r_e4_ws.status_code == 400, r_e4_ws.text
            # Valid key + forged auto_resume fields -> 409 & zero plaintext leak
            r_e4_forged = await client.post(
                f"/api/conversations/{cid_e4}/send_queue",
                json={
                    **e4_body,
                    "direct_subagent": {
                        "version": 1,
                        "command": "/codex",
                        "agent_type": "codex",
                        "mode": "auto_resume",
                        "auto_resumed": True,
                        "device_id": "EVIL_DEV",
                        "prompt": secret_e4,
                    },
                },
            )
            assert r_e4_forged.status_code == 409, r_e4_forged.text
            assert secret_e4 not in r_e4_forged.text
            # Verify raw SQLite inbound row contains zero plaintext of secret_e4 or _caller_input
            raw_enc_rows = conn.execute(
                "SELECT payload FROM conversation_inbound WHERE user_id=? AND conversation_id=?",
                (uid_owner, cid_e4),
            ).fetchall()
            raw_enc_blob = "\n".join(str(r["payload"]) for r in raw_enc_rows)
            assert secret_e4 not in raw_enc_blob
            assert "_caller_input" not in raw_enc_blob

    asyncio.run(_run())


def test_e2e_new_session_required_title_spaces_fingerprint_encryption_and_upgrade_gate(direct_e2e: Any) -> None:
    """Comprehensive E2E regression for `@new:<expected title>` across all 4 agents:
    - Required title (bare `@new`, empty `@new:`, control chars, >200 chars, title-only without prompt rejected 400).
    - Spaces in title preserved verbatim via structured payload, multiline `@new:标题\\n正文`, and single-line `@new:标题 -- 正文`.
    - `continue` & `auto_resume` reject `title` cleanly; continuing existing session requires no title.
    - Same `client_msg_id` with different `title` returns 409; same `title` returns idempotent replay.
    - Encrypted conversation encrypts `title` inside `direct_subagent_ciphertext` (zero plaintext leak in SQLite/meta).
    - Online executor missing `executor.subagent.title.v1` is rejected at admission (`executor_upgrade_required`).
    """
    from agent.tools.direct_subagent import MAX_DIRECT_SUBAGENT_TITLE_LEN, validate_direct_subagent_title

    # 1. Pure title validator edge cases
    assert validate_direct_subagent_title("  排查 OAuth 回调超时  ") == ("排查 OAuth 回调超时", None)
    for bad_title in ("", "   \t  ", None, 123, "line1\nline2", "bad\x00title", "a" * (MAX_DIRECT_SUBAGENT_TITLE_LEN + 1)):
        cleaned, err = validate_direct_subagent_title(bad_title)
        assert cleaned is None and err is not None

    # 2. Plain-text deterministic parsing: bare `@new` rejected, spaces in title supported via `\n` and ` -- `
    for bad_cmd in (
        "/agy @Mac @new fix bug",
        "/agy @Mac @new: fix bug",
        "/agy @Mac @new:   \nfix bug",
        "/agy @Mac @new:只有标题没有正文",
        "/agy @Mac @new:只有标题没有正文\n   ",
        "/agy @Mac @new:只有标题 --   ",
    ):
        d, e = parse_plain_text_direct_subagent(bad_cmd)
        assert d is None and e is not None, f"must reject: {bad_cmd!r}"

    d_ml, e_ml = parse_plain_text_direct_subagent("/agy @Mac @new:排查 OAuth 回调超时\n  verbatim prompt\nline 2")
    assert e_ml is None and d_ml is not None
    assert d_ml["mode"] == "start"
    assert d_ml["title"] == "排查 OAuth 回调超时"
    assert d_ml["prompt"] == "  verbatim prompt\nline 2"

    d_dd, e_dd = parse_plain_text_direct_subagent("/codex --background @Mac @new:Fix login flow --  --background keep literal")
    assert e_dd is None and d_dd is not None
    assert d_dd["mode"] == "start"
    assert d_dd["background"] is True
    assert d_dd["title"] == "Fix login flow"
    assert d_dd["prompt"] == " --background keep literal"

    # Continue & auto_resume MUST reject `title`
    _, err_cont_title = validate_direct_subagent_payload(
        {
            "command": "/codex",
            "agent_type": "codex",
            "device_id": "dev_1",
            "mode": "continue",
            "session_id": "sess-1",
            "title": "should fail",
            "prompt": "hello",
        }
    )
    assert err_cont_title is not None and "title" in err_cont_title

    _, err_auto_title = validate_direct_subagent_payload(
        {
            "command": "/codex",
            "agent_type": "codex",
            "mode": "auto_resume",
            "title": "should fail",
            "prompt": "hello",
        }
    )
    assert err_auto_title is not None and "title" in err_auto_title

    async def _run() -> None:
        server = direct_e2e.server
        uid_owner = direct_e2e.uid_owner
        direct_e2e.active_uid[0] = uid_owner
        dev_ok = f"dev_title_ok_{uuid.uuid4().hex[:8]}"
        dev_old = f"dev_title_old_{uuid.uuid4().hex[:8]}"
        _register_fake_device(server, uid_owner, dev_ok, "TitleMac", workspace_root="/Users/dev/ws")
        _register_fake_device(
            server,
            uid_owner,
            dev_old,
            "OldCoreMac",
            workspace_root="/Users/dev/ws",
            capabilities=["executor.codex.agent", "executor.agy.agent"],  # lacks executor.subagent.title.v1!
        )

        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "Title Gate Conv"})).json()["id"]

            # 3. Missing title -> HTTP 400, zero dispatch, zero LLM
            direct_e2e.dispatched.clear()
            direct_e2e.llm.requests.clear()
            st_no_title, _, _ = await _post_chat_v2_stream(
                client,
                cid,
                {
                    "message": "/agy @TitleMac @new\ndo work",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/agy",
                        "agent_type": "agy",
                        "device_id": dev_ok,
                        "mode": "start",
                        "prompt": "do work",
                    },
                },
            )
            assert st_no_title == 400
            assert len(direct_e2e.dispatched) == 0
            assert len(direct_e2e.llm.requests) == 0

            # 4. Old Core missing `executor.subagent.title.v1` -> HTTP 400 at admission!
            r_old = await client.post(
                f"/api/conversations/{cid}/send_queue",
                json={
                    "message": "/agy @OldCoreMac @new:排查标题能力\ndo work",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/agy",
                        "agent_type": "agy",
                        "device_id": dev_old,
                        "mode": "start",
                        "title": "排查标题能力",
                        "prompt": "do work",
                    },
                },
            )
            assert r_old.status_code == 400, r_old.text
            assert r_old.headers.get("X-Flops-Direct-Subagent-Code") == "executor_upgrade_required"

            # 5. All 4 agents pass exact spaced title through to real executor dispatch!
            for cmd, agent_type, expected_tool in (
                ("/agy", "agy", "local_agy_agent"),
                ("/codex", "codex", "local_codex_agent"),
                ("/cc", "claude", "local_claude_agent"),
                ("/cursor", "cursor", "local_cursor_agent"),
            ):
                direct_e2e.dispatched.clear()
                expected_title = f"排查 {agent_type} OAuth 回调"
                expected_prompt = "请不要把标题混进正文"
                st_ok, _, err_ok = await _post_chat_v2_stream(
                    client,
                    cid,
                    {
                        "message": f"{cmd} @TitleMac @new:{expected_title}\n{expected_prompt}",
                        "direct_subagent": {
                            "version": 1,
                            "command": cmd,
                            "agent_type": agent_type,
                            "device_id": dev_ok,
                            "device_name_snapshot": "TitleMac",
                            "mode": "start",
                            "title": expected_title,
                            "prompt": expected_prompt,
                        },
                    },
                )
                assert st_ok == 200, err_ok
                assert len(direct_e2e.dispatched) == 1
                assert direct_e2e.dispatched[0]["tool_name"] == expected_tool
                assert direct_e2e.dispatched[0]["arguments"]["title"] == expected_title
                assert direct_e2e.dispatched[0]["arguments"]["prompt"] == expected_prompt
                assert direct_e2e.dispatched[0]["arguments"].get("_subagent_title_v1") is True

            # 6. Idempotency & 409 conflict on title mismatch
            cmid_t = f"cmid-title-{uuid.uuid4().hex[:8]}"
            base_body = {
                "client_msg_id": cmid_t,
                "message": "/agy @TitleMac @new:标题A 含空格\nbody",
                "direct_subagent": {
                    "version": 1,
                    "command": "/agy",
                    "agent_type": "agy",
                    "device_id": dev_ok,
                    "mode": "start",
                    "title": "标题A 含空格",
                    "prompt": "body",
                },
            }
            r1 = await client.post(f"/api/conversations/{cid}/send_queue", json=base_body)
            assert r1.status_code == 200, r1.text
            # Exact replay -> 200 idempotent
            r2 = await client.post(f"/api/conversations/{cid}/send_queue", json=base_body)
            assert r2.status_code == 200, r2.text
            # Same client_msg_id, different title -> 409 Conflict!
            diff_title_body = {
                **base_body,
                "message": "/agy @TitleMac @new:标题B 不同\nbody",
                "direct_subagent": {**base_body["direct_subagent"], "title": "标题B 不同"},
            }
            r3 = await client.post(f"/api/conversations/{cid}/send_queue", json=diff_title_body)
            assert r3.status_code == 409, r3.text

            # 7. Encrypted conversation: `title` MUST be encrypted inside direct_subagent_ciphertext (ZERO plaintext in SQLite!)
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding

            secret_title = "SECRET_ENC_TITLE_778899 含空格"
            secret_body = "SECRET_ENC_BODY_778899"
            k_conv = os.urandom(32)
            pub = serialization.load_pem_public_key(server.TRANSPORT_KEY.public_pem.encode("ascii"))
            wire = base64.b64encode(
                pub.encrypt(k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
            ).decode("ascii")
            k_conv_blob = base64.b64encode(aes_gcm_encrypt(k_conv, os.urandom(32))).decode("ascii")
            cid_enc = (
                await client.post(
                    "/api/conversations",
                    json={"title": "Enc Title Conv", "encrypted": True, "k_conv_blob": k_conv_blob},
                )
            ).json()["id"]
            st_enc, _, err_enc = await _post_chat_v2_stream(
                client,
                cid_enc,
                {
                    "k_conv_wire": wire,
                    "message": f"/agy @TitleMac @new:{secret_title}\n{secret_body}",
                    "direct_subagent": {
                        "version": 1,
                        "command": "/agy",
                        "agent_type": "agy",
                        "device_id": dev_ok,
                        "mode": "start",
                        "title": secret_title,
                        "prompt": secret_body,
                    },
                },
            )
            assert st_enc == 200, err_enc
            conn = get_conn()
            raw_rows = conn.execute(
                "SELECT * FROM messages WHERE conversation_id=?",
                (cid_enc,),
            ).fetchall()
            assert len(raw_rows) >= 1
            raw_blob = json.dumps([dict(r) for r in raw_rows], ensure_ascii=False)
            assert secret_title not in raw_blob
            assert secret_body not in raw_blob

    asyncio.run(_run())


def test_e2e_subagent_done_auto_resume_producers_persistence_encryption_permissions_and_guards(
    direct_e2e: Any,
) -> None:
    """Real notification chain + FastAPI E2E for resuming from same-agent `subagent_done` trigger turns:
    1. Real `_subagent_cli_task_finished_push` (AGY) and `record_codex_receipt` (Codex) emit authoritative
       `device_id` (+ plaintext-only `device_name`, stripped on encrypted conversations).
    2. Persisted `subagent_done` (`arrival='trigger'`) + assistant summary allows `/agy <prompt>` auto-resume
       with 0 LLM calls, verbatim prompt, and latest live device name (after rename!).
    3. Encrypted conversation: `title`/`summary`/`device_name` stay 0-plaintext in SQLite/Redis while
       `device_id`/`session_id` survive in `task_event_json`; unlocked `/agy <prompt>` resumes cleanly,
       and locked encrypted conversation refuses with 400 `conversation_locked`.
    4. Shared device `subagent_done` preserves composite `dev@shared:owner` ID, succeeds while authorized,
       and immediately rejects with 403 `device_unauthorized` once access is revoked.
    5. Strict refusals (0 LLM calls, never guesses/fabricates):
       - Legacy `subagent_done` missing `device_id` -> 400 `previous_turn_no_session_id`
       - Wrong agent (`codex` or `flops`) `subagent_done` when sending `/agy` -> 400 `previous_turn_wrong_agent`
       - Non-`subagent_done` `task_event` (`wechat_message`) after AGY -> 400 `no_previous_turn_session`
       - Ordinary user turn after `subagent_done(agy)` -> 400 `no_previous_turn_session`
       - Contiguous batch of 2 distinct AGY `subagent_done` triggers -> 400 `previous_turn_ambiguous`
       - Undelivered failed `subagent_done` (`agent_ok=False`, `delivery.status='not_delivered'`) -> 400 `previous_turn_no_session_id`
    """
    server = direct_e2e.server
    r = server.redis_client_user
    uid = direct_e2e.uid_owner
    direct_e2e.active_uid[0] = uid
    llm = direct_e2e.llm
    dispatches = direct_e2e.dispatched

    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    from agent.conversation_system.task_events import drain_pending_task_events, render_task_events_as_messages
    from agent.tools.subagent.data import record_codex_receipt

    dev_agy = f"dev_done_agy_{uuid.uuid4().hex[:8]}"
    _register_fake_device(
        server,
        uid,
        dev_agy,
        "OldMacName",
        capabilities=["executor.agy.agent", "executor.codex.agent", "executor.subagent.title.v1"],
        workspace_root="/Users/me/AgyRepo",
    )

    def _seed_conv_msgs(cid: str, msgs: List[Dict[str, Any]], owner_uid: Optional[str] = None) -> None:
        base_idx = len(server.hybrid_store.get_conv_messages(cid))
        target_uid = owner_uid or str(direct_e2e.active_uid[0] or uid)
        for offset, m in enumerate(msgs):
            rec = dict(m)
            rec["conversation_id"] = cid
            rec["user_id"] = target_uid
            rec["_msg_id"] = str(rec.get("_msg_id") or f"m-{uuid.uuid4().hex[:12]}")
            rec["_msg_index"] = base_idx + offset
            server.hybrid_store.save_message(rec)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1) Real AGY `_subagent_cli_task_finished_push` -> Redis pending_task_events -> SQLite persistence
            cid_agy = (await client.post("/api/conversations", json={"title": "AGY Done Conv"})).json()["id"]
            sid_agy = f"agy-done-{uuid.uuid4().hex[:8]}"
            tid_agy = f"task-{uuid.uuid4().hex[:8]}"
            upsert_subagent_session(
                r,
                uid,
                sid_agy,
                {
                    "kind": "agy",
                    "session_id": sid_agy,
                    "device_id": dev_agy,
                    "cwd": "/Users/me/AgyRepo",
                    "spawner_conversation_id": cid_agy,
                    "title": "排查 OAuth 回调",
                },
            )
            server._subagent_cli_task_finished_push(
                uid,
                tid_agy,
                {
                    "kind": "agy",
                    "session_id": sid_agy,
                    "device_id": dev_agy,
                    "track": "notify",
                    "spawner_conversation_id": cid_agy,
                },
                {
                    "status": "done",
                    "exit_code": 0,
                    "agent_ok": True,
                    "title": "排查 OAuth 回调",
                    "result_text": "已定位回调状态丢失问题。",
                },
            )
            drained = drain_pending_task_events(r, uid, cid_agy, consume=True)
            assert len(drained) == 1
            assert drained[0]["kind"] == "subagent_done"
            assert drained[0]["subagent_kind"] == "agy"
            assert drained[0]["session_id"] == sid_agy
            assert drained[0]["device_id"] == dev_agy
            assert drained[0]["device_name"] == "OldMacName"

            te_msgs = render_task_events_as_messages(drained, arrival="trigger")
            _seed_conv_msgs(
                cid_agy,
                [
                    {"role": "user", "content": "帮我启动 AGY 排查 OAuth"},
                    {"role": "assistant", "content": "已派发后台 AGY 任务。"},
                    *te_msgs,
                    {"role": "assistant", "content": "AGY 已完成排查，结论见上。"},
                ],
            )

            # Rename live device BEFORE auto-resume -> backend MUST use latest live device name!
            _register_fake_device(
                server,
                uid,
                dev_agy,
                "RenamedMacPro",
                capabilities=["executor.agy.agent", "executor.codex.agent", "executor.subagent.title.v1"],
                workspace_root="/Users/me/AgyRepo",
            )
            llm_before = len(llm.requests)
            disp_before = len(dispatches)
            verbatim_prompt = "  继续修完回调测试\n不要改无关文件  "
            st1, _, err1 = await _post_chat_v2_stream(
                client,
                cid_agy,
                {"message": f"/agy {verbatim_prompt}"},
            )
            assert st1 == 200, err1
            assert len(llm.requests) == llm_before, "Direct auto-resume from subagent_done MUST call 0 LLM!"
            assert len(dispatches) == disp_before + 1
            assert dispatches[-1]["tool_name"] == "local_agy_agent"
            assert dispatches[-1]["device_id"] == dev_agy
            assert dispatches[-1]["arguments"]["resume_session_id"] == sid_agy
            assert dispatches[-1]["arguments"]["prompt"] == verbatim_prompt
            # Persisted user message metadata reflects latest live device name (RenamedMacPro, not OldMacName)
            reloaded = server.hybrid_store.get_conv_messages(cid_agy)
            last_user = [m for m in reloaded if m.get("role") == "user" and not m.get("isMeta")][-1]
            assert last_user["metadata"]["direct_subagent"]["device_name_snapshot"] == "RenamedMacPro"

            # 2) Real Codex `record_codex_receipt` emits authoritative `device_id` & allows `/codex` resume
            cid_codex = (await client.post("/api/conversations", json={"title": "Codex Done Conv"})).json()["id"]
            sid_codex = f"codex-done-{uuid.uuid4().hex[:8]}"
            tid_codex = f"task-c-{uuid.uuid4().hex[:8]}"
            record_codex_receipt(
                r,
                uid,
                dev_agy,
                cid_codex,
                {
                    "session_id": sid_codex,
                    "turn_id": "turn-1",
                    "task_id": tid_codex,
                    "execution_status": "completed",
                    "agent_ok": True,
                    "ok": True,
                    "subagent_track": "notify",
                    "background": True,
                    "title": "修 Codex 单测",
                    "device_name": "RenamedMacPro",
                    "cwd": "/Users/me/AgyRepo",
                    "result_text": "tests green",
                },
                finished=True,
            )
            drained_c = drain_pending_task_events(r, uid, cid_codex, consume=True)
            assert len(drained_c) == 1
            assert drained_c[0]["device_id"] == dev_agy
            assert drained_c[0]["session_id"] == sid_codex
            assert drained_c[0]["device_name"] == "RenamedMacPro"
            _seed_conv_msgs(
                cid_codex,
                [*render_task_events_as_messages(drained_c, arrival="trigger"), {"role": "assistant", "content": "done"}],
            )
            # Wrong agent `/agy` on Codex `subagent_done` -> 400 previous_turn_wrong_agent!
            st_wrong, _, err_wrong = await _post_chat_v2_stream(client, cid_codex, {"message": "/agy wrong agent"})
            assert st_wrong == 400 and "codex" in err_wrong.decode("utf-8", errors="ignore").lower()
            # Same agent `/codex` -> 200 resumes exact Codex session!
            st_c_ok, _, err_c_ok = await _post_chat_v2_stream(client, cid_codex, {"message": "/codex next step"})
            assert st_c_ok == 200, err_c_ok
            assert dispatches[-1]["arguments"].get("resume_session_id") == sid_codex

            # 3) Encrypted conversation: `subagent_done` carries `device_id` + `session_id` cleanly,
            #    while title / summary / device_name are ZERO plaintext in SQLite & Redis!
            import base64
            import os
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding
            from flops_agent.crypto.aes import aes_gcm_encrypt

            pub = serialization.load_pem_public_key(server.TRANSPORT_KEY.public_pem.encode("ascii"))
            k_conv = os.urandom(32)
            wire = base64.b64encode(
                pub.encrypt(k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
            ).decode("ascii")
            k_conv_blob = base64.b64encode(aes_gcm_encrypt(k_conv, os.urandom(32))).decode("ascii")
            cid_enc = (
                await client.post(
                    "/api/conversations",
                    json={"title": "Enc Done Conv", "encrypted": True, "k_conv_blob": k_conv_blob},
                )
            ).json()["id"]
            sid_enc = f"agy-enc-{uuid.uuid4().hex[:8]}"
            tid_enc = f"task-e-{uuid.uuid4().hex[:8]}"
            secret_title = "SECRET_DONE_TITLE_991"
            secret_summary = "SECRET_DONE_SUMMARY_882"
            secret_dev_name = "SECRET_DEVNAME_773"
            _register_fake_device(
                server,
                uid,
                dev_agy,
                secret_dev_name,
                capabilities=["executor.agy.agent", "executor.subagent.title.v1"],
                workspace_root="/Users/me/AgyRepo",
            )
            upsert_subagent_session(
                r,
                uid,
                sid_enc,
                {"kind": "agy", "session_id": sid_enc, "device_id": dev_agy, "spawner_conversation_id": cid_enc, "spawner_encrypted": True},
            )
            server._subagent_cli_task_finished_push(
                uid,
                tid_enc,
                {"kind": "agy", "session_id": sid_enc, "device_id": dev_agy, "track": "notify", "spawner_conversation_id": cid_enc, "spawner_encrypted": True},
                {"status": "done", "exit_code": 0, "agent_ok": True, "title": secret_title, "result_text": secret_summary, "k_conv_wire": wire},
            )
            drained_enc = drain_pending_task_events(r, uid, cid_enc, consume=True)
            assert len(drained_enc) == 1
            assert drained_enc[0]["device_id"] == dev_agy
            assert drained_enc[0]["session_id"] == sid_enc
            assert "device_name" not in drained_enc[0]
            assert secret_title not in json.dumps(drained_enc[0], ensure_ascii=False)
            assert secret_dev_name not in json.dumps(drained_enc[0], ensure_ascii=False)

            enc_te_msg = encrypt_message_for_storage(
                {**render_task_events_as_messages(drained_enc, arrival="trigger")[0], "task_event": {**drained_enc[0], "device_name": secret_dev_name}},
                k_conv,
            )
            assert "device_name" not in enc_te_msg["task_event"]
            _seed_conv_msgs(cid_enc, [enc_te_msg])
            conn = get_conn()
            raw_enc_rows = conn.execute("SELECT * FROM messages WHERE conversation_id=?", (cid_enc,)).fetchall()
            raw_enc_blob = json.dumps([dict(row) for row in raw_enc_rows], ensure_ascii=False)
            assert secret_title not in raw_enc_blob
            assert secret_summary not in raw_enc_blob
            assert secret_dev_name not in raw_enc_blob

            # Locked encrypted conversation (no k_conv_wire) -> 400 conversation_locked!
            st_locked, _, _ = await _post_chat_v2_stream(client, cid_enc, {"message": "/agy locked try"})
            assert st_locked == 400
            # Unlocked encrypted conversation -> 200 auto-resumes exact AGY session!
            st_enc_ok, _, err_enc_ok = await _post_chat_v2_stream(
                client,
                cid_enc,
                {"message": "/agy encrypted followup", "k_conv_wire": wire},
            )
            assert st_enc_ok == 200, err_enc_ok
            assert dispatches[-1]["arguments"]["resume_session_id"] == sid_enc

            # 4) Shared device permission & revocation check (grantee using owner's shared device)
            shared_raw_dev = f"shared_dev_{uuid.uuid4().hex[:8]}"
            _register_fake_device(
                server,
                direct_e2e.uid_owner,
                shared_raw_dev,
                "LabMac",
                capabilities=["executor.agy.agent", "executor.subagent.title.v1"],
                workspace_root="/srv/shared",
            )
            _xshare.grant(r, direct_e2e.uid_owner, shared_raw_dev, direct_e2e.uid_grantee)
            shared_comp_dev = _xshare.compose_shared_id(direct_e2e.uid_owner, shared_raw_dev)
            grantee_uid = direct_e2e.uid_grantee
            direct_e2e.active_uid[0] = grantee_uid

            cid_sh = (await client.post("/api/conversations", json={"title": "Shared Done Conv"})).json()["id"]
            sid_sh = f"agy-sh-{uuid.uuid4().hex[:8]}"
            upsert_subagent_session(
                r,
                grantee_uid,
                sid_sh,
                {"kind": "agy", "session_id": sid_sh, "device_id": shared_comp_dev, "cwd": "/srv/shared", "spawner_conversation_id": cid_sh},
            )
            server._subagent_cli_task_finished_push(
                grantee_uid,
                f"task-sh-{uuid.uuid4().hex[:8]}",
                {"kind": "agy", "session_id": sid_sh, "device_id": shared_comp_dev, "track": "notify", "spawner_conversation_id": cid_sh},
                {"status": "done", "exit_code": 0, "agent_ok": True, "device_id": shared_raw_dev, "title": "共享任务", "result_text": "ok"},
            )
            drained_sh = drain_pending_task_events(r, grantee_uid, cid_sh, consume=True)
            assert drained_sh[0]["device_id"] == shared_comp_dev, "Shared composite device_id MUST NOT be overwritten by raw owner device_id!"
            _seed_conv_msgs(
                cid_sh,
                [*render_task_events_as_messages(drained_sh, arrival="trigger"), {"role": "assistant", "content": "done"}],
            )
            st_sh_ok, _, err_sh_ok = await _post_chat_v2_stream(client, cid_sh, {"message": "/agy shared followup"})
            assert st_sh_ok == 200, err_sh_ok
            assert dispatches[-1]["device_id"] == shared_comp_dev
            # Revoke shared device access -> MUST return 403 immediately!
            _xshare.revoke(r, direct_e2e.uid_owner, shared_raw_dev, grantee_uid)
            _seed_conv_msgs(
                cid_sh,
                [*render_task_events_as_messages(drained_sh, arrival="trigger"), {"role": "assistant", "content": "done"}],
            )
            st_sh_revoked, _, _ = await _post_chat_v2_stream(client, cid_sh, {"message": "/agy after revoke"})
            assert st_sh_revoked == 403
            direct_e2e.active_uid[0] = uid

            # 5) Strict refusal matrix (unit + FastAPI admission):
            # 5a. Legacy subagent_done missing device_id -> 400 (NEVER fabricates!)
            cid_legacy = (await client.post("/api/conversations", json={"title": "Legacy Done"})).json()["id"]
            _seed_conv_msgs(
                cid_legacy,
                [
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "trigger",
                        "content": "done",
                        "task_event": {"kind": "subagent_done", "subagent_kind": "agy", "session_id": "agy-old-1", "status": "done", "agent_ok": True},
                    },
                    {"role": "assistant", "content": "summary"},
                ],
            )
            st_leg, _, _ = await _post_chat_v2_stream(client, cid_legacy, {"message": "/agy legacy try"})
            assert st_leg == 400

            # 5b. Non-subagent_done event (wechat_message) after AGY -> 400 (NEVER crosses other events!)
            cid_other = (await client.post("/api/conversations", json={"title": "Other Event"})).json()["id"]
            _seed_conv_msgs(
                cid_other,
                [
                    *te_msgs,
                    {"role": "assistant", "content": "agy done"},
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "trigger",
                        "content": "wechat msg",
                        "task_event": {"kind": "wechat_message", "sender": "alice"},
                    },
                    {"role": "assistant", "content": "got wechat"},
                ],
            )
            st_other, _, _ = await _post_chat_v2_stream(client, cid_other, {"message": "/agy cross wechat"})
            assert st_other == 400

            # 5c. Ordinary user turn after subagent_done(agy) -> 400 (NEVER crosses ordinary chat!)
            cid_ord = (await client.post("/api/conversations", json={"title": "Ordinary After Done"})).json()["id"]
            _seed_conv_msgs(
                cid_ord,
                [
                    *te_msgs,
                    {"role": "assistant", "content": "agy done"},
                    {"role": "user", "content": "今天天气怎么样"},
                    {"role": "assistant", "content": "晴天"},
                ],
            )
            st_ord, _, _ = await _post_chat_v2_stream(client, cid_ord, {"message": "/agy cross ordinary"})
            assert st_ord == 400

            # 5d. Contiguous batch of 2 distinct AGY subagent_done triggers -> 400 previous_turn_ambiguous!
            cid_amb = (await client.post("/api/conversations", json={"title": "Ambiguous Batch"})).json()["id"]
            _seed_conv_msgs(
                cid_amb,
                [
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "trigger",
                        "content": "done 1",
                        "task_event": {"kind": "subagent_done", "subagent_kind": "agy", "session_id": "agy-s1", "device_id": dev_agy, "status": "done", "agent_ok": True},
                    },
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "trigger",
                        "content": "done 2",
                        "task_event": {"kind": "subagent_done", "subagent_kind": "agy", "session_id": "agy-s2", "device_id": dev_agy, "status": "done", "agent_ok": True},
                    },
                    {"role": "assistant", "content": "both done"},
                ],
            )
            st_amb, _, err_amb = await _post_chat_v2_stream(client, cid_amb, {"message": "/agy ambiguous"})
            assert st_amb == 400 and "多个" in err_amb.decode("utf-8", errors="ignore")

            # 5e. Undelivered failed subagent_done -> 400!
            cid_fail = (await client.post("/api/conversations", json={"title": "Undelivered Done"})).json()["id"]
            _seed_conv_msgs(
                cid_fail,
                [
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "trigger",
                        "content": "failed",
                        "task_event": {
                            "kind": "subagent_done",
                            "subagent_kind": "agy",
                            "session_id": "agy-bad-1",
                            "device_id": dev_agy,
                            "status": "failed",
                            "agent_ok": False,
                            "delivery": {"status": "not_delivered"},
                        },
                    },
                ],
            )
            st_fail, _, _ = await _post_chat_v2_stream(client, cid_fail, {"message": "/agy failed"})
            assert st_fail == 400
            assert len(llm.requests) == llm_before, "NO rejected direct command may EVER fall back to main LLM!"

    asyncio.run(_run())


def test_e2e_c093ed75_subagent_done_blockers_and_edge_regressions(direct_e2e: Any) -> None:
    """Real FastAPI + real notification producer regressions for ALL 4 blockers & 3 edges from c093ed75:
    - Blocker 1 (P1a..P1f):
      * P1a: Claude `_subagent_cli_task_finished_push` with `error_code='session_not_found'` + `delivery={'status':'not_delivered'}`
             preserves both fields in plaintext event and rejects `/cc` with HTTP 400.
      * P1b: AGY `terminal_error={'code':'agy_session_not_found'}` rejects `/agy` with HTTP 400.
      * P1c: Encrypted AGY `terminal_error={'code':'session_not_found'}` (stripped by `encrypt_message_for_storage`,
             0 plaintext in SQLite) rejects unlocked `/agy` with HTTP 400.
      * P1d/P1f: `status='failed', agent_ok=False` with `delivery={'status':'unknown'}` or `launch_failed` rejects with HTTP 400.
      * P1e: Encrypted Codex `record_codex_receipt` with `terminal_error={'code':'session_not_found'}` rejects unlocked `/codex` with HTTP 400.
    - Blocker 3 (P2a): Mid-turn `arrival='injection'` second same-agent `subagent_done` rejects `/agy` with HTTP 400 `previous_turn_ambiguous`.
    - Edge 1 (P2b): `subagent_done(codex, wake=False)` followed by `subagent_done(agy, wake=True)` + assistant:
      `/codex` returns HTTP 400 (`previous_turn_wrong_agent`), `/agy` returns HTTP 200 resuming `agy`.
    - Blocker 4 (P3a): Shared-device `_receive_codex_task_event` ignores untrusted executor `data['device_name']`
      (owner hostname) and records grantee's authoritative personal alias.
    - Edge 3 (Fast-finish writeback): `_subagent_cli_task_finished_push` writes `_done_device_id` into Redis session record
      even when no prior `upsert_subagent_session` exists, preventing false `400 device_mismatch` on subsequent `/agy`.
    """
    import base64
    import os
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from flops_agent.crypto.aes import aes_gcm_encrypt
    from agent.conversation_system.message_crypto import encrypt_message_for_storage
    from agent.conversation_system.task_events import drain_pending_task_events, render_task_events_as_messages
    from agent.tools.subagent.data import record_codex_receipt

    server = direct_e2e.server
    r = server.redis_client_user
    uid = direct_e2e.uid_owner
    grantee_uid = direct_e2e.uid_grantee
    direct_e2e.active_uid[0] = uid
    llm = direct_e2e.llm
    dispatches = direct_e2e.dispatched

    dev_main = f"dev_blk_{uuid.uuid4().hex[:8]}"
    _register_fake_device(
        server,
        uid,
        dev_main,
        "WorkMac",
        capabilities=[
            "executor.agy.agent",
            "executor.codex.agent",
            "executor.claude.agent",
            "executor.subagent.title.v1",
        ],
        workspace_root="/Users/me/Repo",
    )

    def _seed_msgs(cid: str, msgs: List[Dict[str, Any]], owner_uid: Optional[str] = None) -> None:
        base_idx = len(server.hybrid_store.get_conv_messages(cid))
        target_uid = owner_uid or str(direct_e2e.active_uid[0] or uid)
        for offset, m in enumerate(msgs):
            rec = dict(m)
            rec["conversation_id"] = cid
            rec["user_id"] = target_uid
            rec["_msg_id"] = str(rec.get("_msg_id") or f"m-{uuid.uuid4().hex[:12]}")
            rec["_msg_index"] = base_idx + offset
            server.hybrid_store.save_message(rec)

    class _DummyWS:
        def __init__(self) -> None:
            self.sent: List[Dict[str, Any]] = []

        async def send_json(self, payload: Dict[str, Any]) -> None:
            self.sent.append(payload)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            llm_before = len(llm.requests)
            disp_before = len(dispatches)

            # P1a: Claude real CLI failure with error_code='session_not_found' + delivery='not_delivered'
            cid_p1a = (await client.post("/api/conversations", json={"title": "P1a Claude Fail"})).json()["id"]
            sid_p1a = f"cc-fail-{uuid.uuid4().hex[:8]}"
            upsert_subagent_session(r, uid, sid_p1a, {"kind": "claude", "session_id": sid_p1a, "device_id": dev_main, "spawner_conversation_id": cid_p1a})
            server._subagent_cli_task_finished_push(
                uid,
                f"t-p1a-{uuid.uuid4().hex[:8]}",
                {"kind": "claude", "session_id": sid_p1a, "device_id": dev_main, "track": "notify", "spawner_conversation_id": cid_p1a},
                {"status": "failed", "exit_code": 1, "agent_ok": False, "error_code": "session_not_found", "delivery": {"status": "not_delivered"}},
            )
            ev_p1a = drain_pending_task_events(r, uid, cid_p1a, consume=True)
            assert len(ev_p1a) == 1
            assert ev_p1a[0].get("error_code") == "session_not_found"
            assert (ev_p1a[0].get("delivery") or {}).get("status") == "not_delivered"
            _seed_msgs(cid_p1a, [*render_task_events_as_messages(ev_p1a, arrival="trigger"), {"role": "assistant", "content": "cc failed"}])
            st_p1a, _, _ = await _post_chat_v2_stream(client, cid_p1a, {"message": "/cc retry after fail"})
            assert st_p1a == 400

            # P1b: AGY real CLI failure with terminal_error.code='agy_session_not_found'
            cid_p1b = (await client.post("/api/conversations", json={"title": "P1b AGY SNF"})).json()["id"]
            sid_p1b = f"agy-snf-{uuid.uuid4().hex[:8]}"
            upsert_subagent_session(r, uid, sid_p1b, {"kind": "agy", "session_id": sid_p1b, "device_id": dev_main, "spawner_conversation_id": cid_p1b})
            server._subagent_cli_task_finished_push(
                uid,
                f"t-p1b-{uuid.uuid4().hex[:8]}",
                {"kind": "agy", "session_id": sid_p1b, "device_id": dev_main, "track": "notify", "spawner_conversation_id": cid_p1b},
                {"status": "failed", "exit_code": 1, "agent_ok": False, "terminal_error": {"code": "agy_session_not_found", "message": "not found"}},
            )
            ev_p1b = drain_pending_task_events(r, uid, cid_p1b, consume=True)
            _seed_msgs(cid_p1b, [*render_task_events_as_messages(ev_p1b, arrival="trigger"), {"role": "assistant", "content": "agy missing"}])
            st_p1b, _, _ = await _post_chat_v2_stream(client, cid_p1b, {"message": "/agy retry missing"})
            assert st_p1b == 400

            # P1c: Encrypted AGY failure with terminal_error='session_not_found' (stripped in storage -> STILL 400!)
            pub = serialization.load_pem_public_key(server.TRANSPORT_KEY.public_pem.encode("ascii"))
            k_conv = os.urandom(32)
            wire = base64.b64encode(
                pub.encrypt(k_conv, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
            ).decode("ascii")
            k_conv_blob = base64.b64encode(aes_gcm_encrypt(k_conv, os.urandom(32))).decode("ascii")
            cid_p1c = (await client.post("/api/conversations", json={"title": "P1c Enc AGY Fail", "encrypted": True, "k_conv_blob": k_conv_blob})).json()["id"]
            sid_p1c = f"agy-encf-{uuid.uuid4().hex[:8]}"
            upsert_subagent_session(r, uid, sid_p1c, {"kind": "agy", "session_id": sid_p1c, "device_id": dev_main, "spawner_conversation_id": cid_p1c, "spawner_encrypted": True})
            server._subagent_cli_task_finished_push(
                uid,
                f"t-p1c-{uuid.uuid4().hex[:8]}",
                {"kind": "agy", "session_id": sid_p1c, "device_id": dev_main, "track": "notify", "spawner_conversation_id": cid_p1c, "spawner_encrypted": True},
                {"status": "failed", "exit_code": 1, "agent_ok": False, "terminal_error": {"code": "session_not_found", "message": "SECRET_ERR_P1C"}, "k_conv_wire": wire},
            )
            ev_p1c = drain_pending_task_events(r, uid, cid_p1c, consume=True)
            assert "terminal_error" not in ev_p1c[0]
            assert ev_p1c[0].get("agent_ok") is False and ev_p1c[0].get("status") == "failed"
            enc_msg_p1c = encrypt_message_for_storage(render_task_events_as_messages(ev_p1c, arrival="trigger")[0], k_conv)
            _seed_msgs(cid_p1c, [enc_msg_p1c])
            st_p1c, _, _ = await _post_chat_v2_stream(client, cid_p1c, {"message": "/agy enc retry", "k_conv_wire": wire})
            assert st_p1c == 400

            # P1d & P1f: delivery.status='unknown' AND generic launch_failed -> both 400!
            for label, payload_extra in (
                ("unknown", {"status": "failed", "exit_code": 1, "agent_ok": False, "delivery": {"status": "unknown"}}),
                ("launch_failed", {"status": "failed", "exit_code": 1, "agent_ok": False, "terminal_error": {"code": "launch_failed", "message": "spawn failed"}}),
                ("done_but_delivery_unknown", {"status": "done", "exit_code": 0, "agent_ok": True, "delivery": {"status": "unknown"}}),
            ):
                cid_f = (await client.post("/api/conversations", json={"title": f"Fail {label}"})).json()["id"]
                sid_f = f"agy-f-{uuid.uuid4().hex[:8]}"
                upsert_subagent_session(r, uid, sid_f, {"kind": "agy", "session_id": sid_f, "device_id": dev_main, "spawner_conversation_id": cid_f})
                server._subagent_cli_task_finished_push(
                    uid,
                    f"t-{label}-{uuid.uuid4().hex[:8]}",
                    {"kind": "agy", "session_id": sid_f, "device_id": dev_main, "track": "notify", "spawner_conversation_id": cid_f},
                    payload_extra,
                )
                ev_f = drain_pending_task_events(r, uid, cid_f, consume=True)
                _seed_msgs(cid_f, [*render_task_events_as_messages(ev_f, arrival="trigger"), {"role": "assistant", "content": "done"}])
                st_f, _, _ = await _post_chat_v2_stream(client, cid_f, {"message": f"/agy retry {label}"})
                assert st_f == 400, f"Expected 400 for {label}, got {st_f}"

            # P1e: Encrypted Codex record_codex_receipt with terminal_error='session_not_found' -> 400!
            cid_p1e = (await client.post("/api/conversations", json={"title": "P1e Enc Codex Fail", "encrypted": True, "k_conv_blob": k_conv_blob})).json()["id"]
            sid_p1e = f"codex-encf-{uuid.uuid4().hex[:8]}"
            record_codex_receipt(
                r,
                uid,
                dev_main,
                cid_p1e,
                {
                    "session_id": sid_p1e,
                    "turn_id": "turn-fail",
                    "task_id": f"t-p1e-{uuid.uuid4().hex[:8]}",
                    "execution_status": "failed",
                    "agent_ok": False,
                    "ok": False,
                    "subagent_track": "notify",
                    "background": True,
                    "terminal_error": {"code": "session_not_found", "message": "SECRET_CODEX_SNF"},
                },
                finished=True,
                encrypted=True,
                k_conv=k_conv,
            )
            ev_p1e = drain_pending_task_events(r, uid, cid_p1e, consume=True)
            assert "terminal_error" not in ev_p1e[0]
            enc_msg_p1e = encrypt_message_for_storage(render_task_events_as_messages(ev_p1e, arrival="trigger")[0], k_conv)
            _seed_msgs(cid_p1e, [enc_msg_p1e])
            st_p1e, _, _ = await _post_chat_v2_stream(client, cid_p1e, {"message": "/codex enc retry", "k_conv_wire": wire})
            assert st_p1e == 400

            # P2a: Mid-turn arrival='injection' second same-agent subagent_done -> 400 previous_turn_ambiguous!
            cid_p2a = (await client.post("/api/conversations", json={"title": "P2a Mid-Turn Injection Ambiguity"})).json()["id"]
            sid_a1 = f"agy-first-{uuid.uuid4().hex[:8]}"
            sid_a2 = f"agy-second-{uuid.uuid4().hex[:8]}"
            upsert_subagent_session(r, uid, sid_a1, {"kind": "agy", "session_id": sid_a1, "device_id": dev_main, "spawner_conversation_id": cid_p2a})
            upsert_subagent_session(r, uid, sid_a2, {"kind": "agy", "session_id": sid_a2, "device_id": dev_main, "spawner_conversation_id": cid_p2a})
            _seed_msgs(
                cid_p2a,
                [
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "trigger",
                        "content": "first done",
                        "task_event": {"kind": "subagent_done", "subagent_kind": "agy", "session_id": sid_a1, "device_id": dev_main, "status": "done", "agent_ok": True},
                    },
                    {"role": "assistant", "content": "first finished"},
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "injection",
                        "content": "second done",
                        "task_event": {"kind": "subagent_done", "subagent_kind": "agy", "session_id": sid_a2, "device_id": dev_main, "status": "done", "agent_ok": True},
                    },
                    {"role": "assistant", "content": "second also finished"},
                ],
            )
            st_p2a, _, err_p2a = await _post_chat_v2_stream(client, cid_p2a, {"message": "/agy follow up"})
            assert st_p2a == 400 and "多个" in err_p2a.decode("utf-8", errors="ignore")

            # Verify zero dispatches & zero LLM calls for ALL refused cases above!
            assert len(dispatches) == disp_before
            assert len(llm.requests) == llm_before

            # P2b: wake=False quiet notice (codex) followed by waking notice (agy) + assistant ->
            # `/codex` MUST be rejected (400), `/agy` MUST resume agy (200)!
            cid_p2b = (await client.post("/api/conversations", json={"title": "P2b Wake Boundary"})).json()["id"]
            sid_q_codex = f"codex-q-{uuid.uuid4().hex[:8]}"
            sid_w_agy = f"agy-w-{uuid.uuid4().hex[:8]}"
            upsert_subagent_session(r, uid, sid_q_codex, {"kind": "codex", "session_id": sid_q_codex, "device_id": dev_main, "spawner_conversation_id": cid_p2b})
            upsert_subagent_session(r, uid, sid_w_agy, {"kind": "agy", "session_id": sid_w_agy, "device_id": dev_main, "spawner_conversation_id": cid_p2b})
            _seed_msgs(
                cid_p2b,
                [
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "trigger",
                        "content": "codex quiet",
                        "task_event": {"kind": "subagent_done", "subagent_kind": "codex", "session_id": sid_q_codex, "device_id": dev_main, "status": "done", "agent_ok": True, "wake": False},
                    },
                    {
                        "role": "user",
                        "isMeta": True,
                        "kind": "task_event",
                        "arrival": "trigger",
                        "content": "agy wake",
                        "task_event": {"kind": "subagent_done", "subagent_kind": "agy", "session_id": sid_w_agy, "device_id": dev_main, "status": "done", "agent_ok": True},
                    },
                    {"role": "assistant", "content": "agy finished and replied"},
                ],
            )
            st_p2b_codex, _, _ = await _post_chat_v2_stream(client, cid_p2b, {"message": "/codex cross wake"})
            assert st_p2b_codex == 400
            st_p2b_agy, _, err_p2b_agy = await _post_chat_v2_stream(client, cid_p2b, {"message": "/agy continue wake"})
            assert st_p2b_agy == 200, err_p2b_agy
            assert dispatches[-1]["arguments"]["resume_session_id"] == sid_w_agy

            # P3a: Shared device Codex completion MUST ignore untrusted executor data["device_name"]
            #      (owner private hostname) and use grantee's authoritative personal alias!
            raw_sh_dev = f"sh_alias_dev_{uuid.uuid4().hex[:8]}"
            _register_fake_device(
                server,
                uid,
                raw_sh_dev,
                "OwnerPrivateHostName",
                capabilities=["executor.codex.agent", "executor.subagent.title.v1"],
                workspace_root="/srv/owner",
            )
            _xshare.grant(r, uid, raw_sh_dev, grantee_uid)
            _xshare.set_shared_device_alias(r, grantee_uid, uid, raw_sh_dev, "GranteePersonalAlias")
            comp_sh_dev = _xshare.compose_shared_id(uid, raw_sh_dev)
            direct_e2e.active_uid[0] = grantee_uid
            cid_p3a = (await client.post("/api/conversations", json={"title": "P3a Shared Alias"})).json()["id"]
            sid_p3a = f"codex-sh-{uuid.uuid4().hex[:8]}"
            dummy_ws = _DummyWS()
            await server._receive_codex_task_event(
                dummy_ws,
                grantee_uid,
                comp_sh_dev,
                {
                    "type": "task_finished",
                    "conversation_id": cid_p3a,
                    "session_id": sid_p3a,
                    "turn_id": "turn-sh-1",
                    "task_id": f"t-sh-{uuid.uuid4().hex[:8]}",
                    "execution_status": "completed",
                    "agent_ok": True,
                    "ok": True,
                    "subagent_track": "notify",
                    "background": True,
                    "device_name": "OwnerPrivateHostName",
                    "result_text": "shared done",
                },
                shared=True,
            )
            ev_p3a = drain_pending_task_events(r, grantee_uid, cid_p3a, consume=True)
            assert len(ev_p3a) == 1
            assert ev_p3a[0]["device_id"] == comp_sh_dev
            assert ev_p3a[0].get("device_name") == "GranteePersonalAlias"
            assert "OwnerPrivateHostName" not in json.dumps(ev_p3a[0], ensure_ascii=False)
            direct_e2e.active_uid[0] = uid

            # Edge 3: Fast-finish Redis writeback — NO prior upsert_subagent_session exists,
            #         `_subagent_cli_task_finished_push` writes `device_id`, and `/agy` resumes cleanly (200)!
            cid_ff = (await client.post("/api/conversations", json={"title": "Fast Finish Writeback"})).json()["id"]
            sid_ff = f"agy-ff-{uuid.uuid4().hex[:8]}"
            server._subagent_cli_task_finished_push(
                uid,
                f"t-ff-{uuid.uuid4().hex[:8]}",
                {"kind": "agy", "session_id": sid_ff, "device_id": dev_main, "track": "notify", "spawner_conversation_id": cid_ff},
                {"status": "done", "exit_code": 0, "agent_ok": True, "title": "快结束任务", "result_text": "done quickly"},
            )
            rec_ff = server.get_subagent_session(r, uid, sid_ff)
            assert isinstance(rec_ff, dict) and rec_ff.get("device_id") == dev_main
            ev_ff = drain_pending_task_events(r, uid, cid_ff, consume=True)
            _seed_msgs(cid_ff, [*render_task_events_as_messages(ev_ff, arrival="trigger"), {"role": "assistant", "content": "fast done"}])
            st_ff, _, err_ff = await _post_chat_v2_stream(client, cid_ff, {"message": "/agy continue fast finish"})
            assert st_ff == 200, err_ff
            assert dispatches[-1]["arguments"]["resume_session_id"] == sid_ff
            assert len(llm.requests) == llm_before

    asyncio.run(_run())
