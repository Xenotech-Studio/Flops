"""End-to-end & unit tests for structured flops_refs pre-LLM auto-open tool packages.

Uses only root conftest's isolated temporary SQLite/Redis environment and a stubbed
LLM stream client (no real credentials or network calls).
"""
from __future__ import annotations

import asyncio
import base64
import json
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest

from agent.conversation_system.data import conversation as conversations
from agent.conversation_system.data import hybrid_store
from agent.conversation_system.data import message as messages_store
from agent.conversation_system.flops_session import FlopsSession
from agent.conversation_system.message_crypto import decrypt_message_for_use, encrypt_message_for_storage
from agent.conversation_system.message_normalize import replay_opened_tool_packages_from_messages
from agent.llm_system.reasoning_wire import wire_assistant_messages_for_model
from agent.tools.ref_auto_open import (
    PROGRAMMATIC_LLM_KIND,
    REF_AUTO_OPEN_CALL_ID_SUFFIX,
    REF_AUTO_OPEN_SOURCE,
    build_programmatic_call_meta,
    extract_trailing_unanswered_user_flops_refs,
    resolve_ref_auto_open_packages,
)
from infra import redis_clients


def _flowtask_task_ref(project_id: str = "proj-1", task_id: str = "task-1", title: str = "完成设计") -> Dict[str, Any]:
    return {
        "key": f"flowtask_task:{project_id}:{task_id}",
        "kind": "flowtask_task",
        "title": title,
        "mention_text": f"@{title}",
        "content_md": "",
        "char_count": 0,
        "source": {"project_id": project_id, "task_id": task_id},
    }


def _flowtask_subtree_ref(project_id: str = "proj-1", task_id: str = "task-2", title: str = "子任务树") -> Dict[str, Any]:
    return {
        "key": f"flowtask_subtree:{project_id}:{task_id}",
        "kind": "flowtask_subtree",
        "title": f"{title} +子树",
        "mention_text": f"@{title} +子树",
        "content_md": "- 子任务树\n  - 子项 A",
        "char_count": 12,
        "source": {"project_id": project_id, "task_id": task_id, "task_count": 2},
    }


def _flowtask_project_ref(project_id: str = "proj-1", title: str = "Q4 规划") -> Dict[str, Any]:
    return {
        "key": f"flowtask_project:{project_id}",
        "kind": "flowtask_project",
        "title": title,
        "mention_text": f"@{title}",
        "content_md": "",
        "char_count": 0,
        "source": {"project_id": project_id},
    }


# ── Pure unit tests: extensible mapping, protocol, replay & encryption safety ─


def test_mapping_flowtask_project_task_subtree_dedup_and_extensibility() -> None:
    refs = [
        _flowtask_project_ref("p1"),
        _flowtask_task_ref("p1", "t1"),
        _flowtask_subtree_ref("p1", "t2"),
    ]
    assert resolve_ref_auto_open_packages(refs) == ["/tools/planning"]
    assert resolve_ref_auto_open_packages(refs, opened_packages=["/tools/planning"]) == []
    assert resolve_ref_auto_open_packages(refs, overlay_packages=["/tools/planning"]) == []

    # Unstructured / plain-text-like junk or no-package kinds must not trigger.
    assert resolve_ref_auto_open_packages([{"kind": "flowtask_project", "source": {}}]) == []
    assert resolve_ref_auto_open_packages([{"kind": "flowtask_task", "source": {}}]) == []
    assert resolve_ref_auto_open_packages([{"kind": "url_full", "source": {"url": "javascript:alert(1)"}}]) == []
    assert resolve_ref_auto_open_packages([{"kind": "shell_selection", "source": {"cwd": "/tmp"}}]) == []
    assert resolve_ref_auto_open_packages([{"kind": "external:hololab:workflow_node", "source": {"external": {"provider": "hololab"}}}]) == []

    # Extensible mapping + custom rule.
    custom_refs = [
        _flowtask_task_ref("p1", "t1"),
        {"kind": "flowdoc_full", "source": {"doc_id": "d1"}},
        {"kind": "custom_ext", "source": {"needs_web": True}},
    ]
    planned = resolve_ref_auto_open_packages(
        custom_refs,
        mapping={"flowtask_task": ("/tools/planning",), "flowdoc_full": ("/tools/flowdoc",)},
        rules=[lambda r: ["/tools/web_search"] if (r.get("source") or {}).get("needs_web") else []],
    )
    assert planned == ["/tools/planning", "/tools/flowdoc", "/tools/web_search"]


def test_all_18_real_ref_kinds_flowdoc_doc_types_and_no_package_exclusions() -> None:
    """Every real structured ref kind maps to its exact tool package(s), while
    root-tool / snapshot-only / untrusted external / invalid refs stay empty."""
    # FlowDoc variants (both full and selection with attached content_md)
    assert resolve_ref_auto_open_packages([
        {"kind": "flowdoc_full", "source": {"doc_id": "d1"}},
    ]) == ["/tools/flowdoc"]
    assert resolve_ref_auto_open_packages([
        {"kind": "flowdoc_selection", "content_md": "已附带摘录正文", "source": {"doc_id": "d1", "doc_type": "document"}},
    ]) == ["/tools/flowdoc"]
    assert resolve_ref_auto_open_packages([
        {"kind": "flowdoc_full", "source": {"doc_id": "d-web", "doc_type": "webpage"}},
    ]) == ["/tools/flowdoc"]
    assert resolve_ref_auto_open_packages([
        {"kind": "flowdoc_full", "source": {"doc_id": "p1", "doc_type": "paper"}},
    ]) == ["/tools/flowdoc/paper"]
    assert resolve_ref_auto_open_packages([
        {"kind": "flowdoc_selection", "content_md": "论文片段", "source": {"doc_id": "p1", "doc_type": "paper"}},
    ]) == ["/tools/flowdoc/paper"]
    assert resolve_ref_auto_open_packages([
        {"kind": "flowdoc_full", "source": {"doc_id": "t1", "doc_type": "transcription"}},
    ]) == ["/tools/flowdoc/transcription"]
    assert resolve_ref_auto_open_packages([
        {"kind": "flowdoc_selection", "content_md": "转写片段", "source": {"doc_id": "t1", "doc_type": "transcription"}},
    ]) == ["/tools/flowdoc/transcription"]
    assert resolve_ref_auto_open_packages([
        {"kind": "flowdoc_full", "source": {"doc_id": "fb1", "doc_type": "flowbase"}},
    ]) == ["/tools/flowdoc/base"]
    # Embedded subdoc inside a paper: needs both /tools/flowdoc (subdoc) and /tools/flowdoc/paper (host paper)
    assert resolve_ref_auto_open_packages([
        {
            "kind": "flowdoc_selection",
            "content_md": "子笔记摘录",
            "source": {"doc_id": "sub1", "doc_type": "document", "host_doc_id": "p1", "host_doc_type": "paper"},
        },
    ]) == ["/tools/flowdoc", "/tools/flowdoc/paper"]

    # Local code / files / directories -> /tools/on_executor/basic
    assert resolve_ref_auto_open_packages([
        {"kind": "local_file_full", "source": {"path": "/repo/app.py", "device_id": "dev-1"}},
    ]) == ["/tools/on_executor/basic"]
    assert resolve_ref_auto_open_packages([
        {"kind": "local_file_lines", "content_md": "print(1)", "source": {"path": "/repo/app.py", "start_line": 1, "end_line": 5}},
    ]) == ["/tools/on_executor/basic"]
    assert resolve_ref_auto_open_packages([
        {"kind": "local_dir", "source": {"path": "/repo/src"}},
    ]) == ["/tools/on_executor/basic"]

    # Local Git workspace refs -> /tools/on_executor/basic (NEVER /tools/github!)
    git_pkgs = resolve_ref_auto_open_packages([
        {"kind": "git_commit", "source": {"repo_path": "/repo", "sha": "abcdef123456"}},
        {"kind": "git_commit_file", "source": {"repo_path": "/repo", "short_sha": "abcdef1", "rel_path": "a.py"}},
        {"kind": "git_working_file", "source": {"repo_path": "/repo", "rel_path": "b.py"}},
    ])
    assert git_pkgs == ["/tools/on_executor/basic"]
    assert "/tools/github" not in git_pkgs

    # Interactive terminal: ONLY when term_id is present -> /tools/on_executor/cocoder
    assert resolve_ref_auto_open_packages([
        {"kind": "shell_session", "source": {"term_id": "term-1", "device_id": "dev-1"}},
    ]) == ["/tools/on_executor/cocoder"]
    assert resolve_ref_auto_open_packages([
        {"kind": "shell_selection", "content_md": "$ ls", "source": {"term_id": "term-1"}},
    ]) == ["/tools/on_executor/cocoder"]
    assert resolve_ref_auto_open_packages([
        {"kind": "shell_selection", "content_md": "$ ls", "source": {"cwd": "/repo"}},
    ]) == []
    assert resolve_ref_auto_open_packages([
        {"kind": "shell_session", "source": {}},
    ]) == []

    # CoBrowser tabs -> /tools/on_executor/cobrowser
    assert resolve_ref_auto_open_packages([
        {"kind": "browser_tab_full", "source": {"window_id": "win-1"}},
        {"kind": "browser_tab_selection", "content_md": "excerpt", "source": {"window_id": "win-1"}},
    ]) == ["/tools/on_executor/cobrowser"]

    # URL -> /tools/web_search (http/https only)
    assert resolve_ref_auto_open_packages([
        {"kind": "url_full", "source": {"url": "https://example.com/docs"}},
    ]) == ["/tools/web_search"]
    assert resolve_ref_auto_open_packages([
        {"kind": "url_full", "source": {"url": "http://example.com/a"}},
    ]) == ["/tools/web_search"]
    assert resolve_ref_auto_open_packages([
        {"kind": "url_full", "source": {"url": "file:///etc/passwd"}},
    ]) == []

    # Conversation refs -> /tools/subagent
    assert resolve_ref_auto_open_packages([
        {"kind": "conversation_full", "source": {"conversation_id": "conv-1"}},
        {"kind": "conversation_message", "source": {"conversation_id": "conv-1", "msg_id": "m-1"}},
        {"kind": "conversation_message", "source": {"conversation_id": "conv-2", "run_id": "run-1"}},
    ]) == ["/tools/subagent"]

    # Missing required source identity or untrusted external / unknown kinds -> []
    for invalid_ref in [
        {"kind": "flowdoc_full", "source": {}},
        {"kind": "flowdoc_selection", "source": {"doc_id": ""}},
        {"kind": "local_file_full", "source": {}},
        {"kind": "local_file_lines", "source": {"start_line": 1}},
        {"kind": "local_dir", "source": {}},
        {"kind": "git_commit", "source": {"repo_path": "/repo"}},
        {"kind": "git_commit", "source": {"sha": "abc123"}},
        {"kind": "git_commit_file", "source": {"repo_path": "/repo", "sha": "abc123"}},
        {"kind": "git_working_file", "source": {"repo_path": "/repo"}},
        {"kind": "browser_tab_full", "source": {}},
        {"kind": "browser_tab_selection", "source": {}},
        {"kind": "conversation_full", "source": {}},
        {"kind": "conversation_message", "source": {"conversation_id": "c1"}},
        {"kind": "external:hololab:node", "source": {"external": {"provider": "hololab"}}},
        {"kind": "unknown_future_kind", "source": {"id": "123"}},
    ]:
        assert resolve_ref_auto_open_packages([invalid_ref]) == [], f"expected [] for {invalid_ref}"


def test_flowdoc_refetch_hint_respects_doc_type() -> None:
    from agent.conversation_system.message_normalize import _flops_ref_refetch_hint

    assert "doc_paper_get_sections" in _flops_ref_refetch_hint(
        "flowdoc_full", {"doc_id": "p1", "doc_type": "paper"}
    )
    assert "doc_transcription_read" in _flops_ref_refetch_hint(
        "flowdoc_selection", {"doc_id": "t1", "doc_type": "transcription"}
    )
    assert "flowbase_content_list" in _flops_ref_refetch_hint(
        "flowdoc_full", {"doc_id": "fb1", "doc_type": "flowbase"}
    )
    assert "doc_read" in _flops_ref_refetch_hint(
        "flowdoc_full", {"doc_id": "d1", "doc_type": "document"}
    )


def test_cross_layer_mapping_parity_backend_web_desktop_mobile() -> None:
    """Strict parity test: Python backend, flops-chat-ui (Web/Desktop), and FlopsMobile
    TypeScript MUST produce identical auto-open package lists on every test vector."""
    import pathlib
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin, "node is required to verify cross-layer refAutoOpenPackages parity"

    repo_root = pathlib.Path(__file__).resolve().parents[2]
    web_ui_js = repo_root / "FlopsWeb/src/flops-chat-ui/refAutoOpenPackages.js"
    mobile_ts = repo_root / "FlopsMobile/src/chat/refAutoOpenPackages.ts"
    esbuild_js = repo_root / "FlopsWeb/node_modules/esbuild/lib/main.js"
    assert web_ui_js.exists(), f"missing {web_ui_js}"
    assert mobile_ts.exists(), f"missing {mobile_ts}"

    cases: List[Dict[str, Any]] = [
        {"name": "flowtask_project", "refs": [{"kind": "flowtask_project", "source": {"project_id": "p1"}}]},
        {"name": "flowtask_task", "refs": [{"kind": "flowtask_task", "source": {"task_id": "t1"}}]},
        {"name": "flowtask_subtree", "refs": [{"kind": "flowtask_subtree", "source": {"project_id": "p1", "task_id": "t2"}}]},
        {"name": "flowtask_invalid", "refs": [{"kind": "flowtask_project", "source": {}}]},
        {"name": "flowdoc_default", "refs": [{"kind": "flowdoc_full", "source": {"doc_id": "d1"}}]},
        {"name": "flowdoc_document", "refs": [{"kind": "flowdoc_selection", "source": {"doc_id": "d1", "doc_type": "document"}}]},
        {"name": "flowdoc_webpage", "refs": [{"kind": "flowdoc_full", "source": {"doc_id": "d2", "doc_type": "webpage"}}]},
        {"name": "flowdoc_paper", "refs": [{"kind": "flowdoc_full", "source": {"doc_id": "p1", "doc_type": "paper"}}]},
        {"name": "flowdoc_transcription", "refs": [{"kind": "flowdoc_selection", "source": {"doc_id": "t1", "doc_type": "transcription"}}]},
        {"name": "flowdoc_flowbase", "refs": [{"kind": "flowdoc_full", "source": {"doc_id": "fb1", "doc_type": "flowbase"}}]},
        {
            "name": "flowdoc_embedded_subdoc_in_paper",
            "refs": [{"kind": "flowdoc_selection", "source": {"doc_id": "sub1", "doc_type": "document", "host_doc_id": "p1", "host_doc_type": "paper"}}],
        },
        {"name": "flowdoc_missing_id", "refs": [{"kind": "flowdoc_full", "source": {"doc_type": "paper"}}]},
        {"name": "local_file_full", "refs": [{"kind": "local_file_full", "source": {"path": "/a/b.py"}}]},
        {"name": "local_file_lines", "refs": [{"kind": "local_file_lines", "source": {"path": "/a/b.py", "start_line": 1, "end_line": 10}}]},
        {"name": "local_dir", "refs": [{"kind": "local_dir", "source": {"path": "/a"}}]},
        {"name": "local_file_missing_path", "refs": [{"kind": "local_file_lines", "source": {"start_line": 1}}]},
        {"name": "git_commit_sha", "refs": [{"kind": "git_commit", "source": {"repo_path": "/repo", "sha": "abc123"}}]},
        {"name": "git_commit_short_sha", "refs": [{"kind": "git_commit", "source": {"repo_path": "/repo", "short_sha": "abc"}}]},
        {"name": "git_commit_invalid", "refs": [{"kind": "git_commit", "source": {"repo_path": "/repo"}}]},
        {"name": "git_commit_file", "refs": [{"kind": "git_commit_file", "source": {"repo_path": "/repo", "sha": "abc", "rel_path": "x.py"}}]},
        {"name": "git_commit_file_invalid", "refs": [{"kind": "git_commit_file", "source": {"repo_path": "/repo", "sha": "abc"}}]},
        {"name": "git_working_file", "refs": [{"kind": "git_working_file", "source": {"repo_path": "/repo", "rel_path": "y.py"}}]},
        {"name": "git_working_file_invalid", "refs": [{"kind": "git_working_file", "source": {"repo_path": "/repo"}}]},
        {"name": "shell_session_live", "refs": [{"kind": "shell_session", "source": {"term_id": "t-1"}}]},
        {"name": "shell_session_no_term", "refs": [{"kind": "shell_session", "source": {}}]},
        {"name": "shell_selection_live", "refs": [{"kind": "shell_selection", "source": {"term_id": "t-1"}}]},
        {"name": "shell_selection_snapshot_only", "refs": [{"kind": "shell_selection", "source": {"cwd": "/repo"}}]},
        {"name": "browser_tab_full", "refs": [{"kind": "browser_tab_full", "source": {"window_id": "w1"}}]},
        {"name": "browser_tab_selection", "refs": [{"kind": "browser_tab_selection", "source": {"window_id": "w1"}}]},
        {"name": "browser_tab_invalid", "refs": [{"kind": "browser_tab_full", "source": {}}]},
        {"name": "url_https", "refs": [{"kind": "url_full", "source": {"url": "https://example.com"}}]},
        {"name": "url_http", "refs": [{"kind": "url_full", "source": {"url": "http://example.com"}}]},
        {"name": "url_invalid_scheme", "refs": [{"kind": "url_full", "source": {"url": "javascript:void(0)"}}]},
        {"name": "conversation_full", "refs": [{"kind": "conversation_full", "source": {"conversation_id": "c1"}}]},
        {"name": "conversation_message_msgid", "refs": [{"kind": "conversation_message", "source": {"conversation_id": "c1", "msg_id": "m1"}}]},
        {"name": "conversation_message_runid", "refs": [{"kind": "conversation_message", "source": {"conversation_id": "c1", "run_id": "r1"}}]},
        {"name": "conversation_message_invalid", "refs": [{"kind": "conversation_message", "source": {"conversation_id": "c1"}}]},
        {"name": "external_untrusted", "refs": [{"kind": "external:hololab:workflow_node", "source": {"external": {"provider": "hololab"}}}]},
        {
            "name": "multi_combo_with_opened_and_overlay",
            "refs": [
                {"kind": "flowtask_task", "source": {"task_id": "t1"}},
                {"kind": "flowdoc_full", "source": {"doc_id": "d1"}},
                {"kind": "flowdoc_selection", "source": {"doc_id": "p1", "doc_type": "paper"}},
                {"kind": "local_file_lines", "source": {"path": "/repo/a.py"}},
                {"kind": "git_working_file", "source": {"repo_path": "/repo", "rel_path": "a.py"}},
                {"kind": "shell_selection", "source": {"term_id": "term-1"}},
                {"kind": "browser_tab_full", "source": {"window_id": "w1"}},
                {"kind": "url_full", "source": {"url": "https://example.com"}},
                {"kind": "conversation_full", "source": {"conversation_id": "c1"}},
            ],
            "opened": ["/tools/flowdoc", "/tools/web_search"],
            "overlay": ["/tools/planning"],
        },
    ]

    py_results = {
        c["name"]: resolve_ref_auto_open_packages(
            c["refs"],
            opened_packages=c.get("opened"),
            overlay_packages=c.get("overlay"),
        )
        for c in cases
    }

    node_script = r"""
import { pathToFileURL } from 'node:url';
import fs from 'node:fs';
import { createRequire } from 'node:module';

const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
const webMod = await import(pathToFileURL(payload.web_ui_js).href);
const webOut = {};
for (const c of payload.cases) {
  webOut[c.name] = webMod.resolvePendingAutoOpenPackages(c.refs, {
    openedPackages: c.opened || [],
    overlayPackages: c.overlay || [],
  });
}

let mobileOut = null;
if (fs.existsSync(payload.esbuild_js)) {
  const require = createRequire(import.meta.url);
  const esbuild = require(payload.esbuild_js);
  const tsSrc = fs.readFileSync(payload.mobile_ts, 'utf8');
  const transformed = esbuild.transformSync(tsSrc, { loader: 'ts', format: 'esm' });
  const dataUrl = 'data:text/javascript;base64,' + Buffer.from(transformed.code, 'utf8').toString('base64');
  const mobileMod = await import(dataUrl);
  mobileOut = {};
  for (const c of payload.cases) {
    mobileOut[c.name] = mobileMod.resolvePendingAutoOpenPackages(c.refs, {
      openedPackages: c.opened || [],
      overlayPackages: c.overlay || [],
    });
  }
}
process.stdout.write(JSON.stringify({ web: webOut, mobile: mobileOut }));
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", node_script],
        input=json.dumps({
            "web_ui_js": str(web_ui_js),
            "mobile_ts": str(mobile_ts),
            "esbuild_js": str(esbuild_js),
            "cases": cases,
        }),
        text=True,
        capture_output=True,
        check=True,
    )
    js_results = json.loads(proc.stdout)
    assert js_results["web"] == py_results, (
        f"flops-chat-ui mismatch vs Python backend:\n"
        f"py={py_results}\nweb={js_results['web']}"
    )
    assert js_results["mobile"] is not None, "esbuild unavailable to verify FlopsMobile TS parity"
    assert js_results["mobile"] == py_results, (
        f"FlopsMobile TS mismatch vs Python backend:\n"
        f"py={py_results}\nmobile={js_results['mobile']}"
    )


def test_extract_trailing_user_refs_stops_at_assistant_and_handles_encrypted_locked() -> None:
    user_msg = {"role": "user", "_msg_id": "u1", "content": "看下 @完成设计", "metadata": {"flops_refs": [_flowtask_task_ref()]}}
    refs, anchors = extract_trailing_unanswered_user_flops_refs([user_msg])
    assert len(refs) == 1
    assert anchors == ("u1",)

    # After programmatic assistant+tool turn (even failed), extraction returns empty -> idempotent!
    history_after = [
        user_msg,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": f"call_1{REF_AUTO_OPEN_CALL_ID_SUFFIX}", "type": "function", "function": {"name": "open_tool_packages", "arguments": '{"package_paths": ["/tools/planning"]}'}}],
        },
        {"role": "tool", "tool_call_id": f"call_1{REF_AUTO_OPEN_CALL_ID_SUFFIX}", "content": '{"success": false, "error": "boom"}'},
    ]
    assert extract_trailing_unanswered_user_flops_refs(history_after) == ([], ())

    # Undecrypted encrypted user message (ciphertext only) safely returns empty.
    locked_user = {"role": "user", "_msg_id": "u2", "content": "[encrypted]", "metadata": {"flops_refs_ciphertext": "enc-blob"}}
    assert extract_trailing_unanswered_user_flops_refs([locked_user]) == ([], ())


def test_failed_open_tool_packages_is_not_replayed_as_opened() -> None:
    tc_fail = f"call_fail{REF_AUTO_OPEN_CALL_ID_SUFFIX}"
    tc_ok = "call_ok_1"
    msgs = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": tc_fail, "type": "function", "function": {"name": "open_tool_packages", "arguments": '{"package_paths": ["/tools/planning"]}'}}],
        },
        {"role": "tool", "tool_call_id": tc_fail, "content": json.dumps({"success": False, "error": "unavailable"})},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": tc_ok, "type": "function", "function": {"name": "open_tool_packages", "arguments": '{"package_paths": ["/tools/general"]}'}}],
        },
        {"role": "tool", "tool_call_id": tc_ok, "content": json.dumps({"success": True, "opened_tool_packages": ["/tools/general"]})},
    ]
    assert replay_opened_tool_packages_from_messages(msgs) == ["/tools/general"]
    sess = FlopsSession("s-fail-replay", owner_id="u-test", messages=msgs, meta={"opened_tool_packages": []})
    assert sess.replay_opened_tool_packages() == ["/tools/general"]


def test_wire_deepseek_protocol_adds_empty_reasoning_only_for_programmatic_turn() -> None:
    prog_asst = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"call_abc{REF_AUTO_OPEN_CALL_ID_SUFFIX}",
                "type": "function",
                "function": {"name": "open_tool_packages", "arguments": '{"package_paths": ["/tools/planning"]}'},
            }
        ],
    }
    normal_asst = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_normal_1",
                "type": "function",
                "function": {"name": "get_tasks", "arguments": "{}"},
            }
        ],
    }
    wired_ds = wire_assistant_messages_for_model("u:deepseek/deepseek-v4-pro", [prog_asst, normal_asst], has_tools=True)
    assert wired_ds[0].get("reasoning_content") == ""
    assert "reasoning_content" not in wired_ds[1]
    # Non-DeepSeek routes omit reasoning_content completely.
    wired_oai = wire_assistant_messages_for_model("u:openai/gpt-5", [prog_asst], has_tools=True)
    assert "reasoning_content" not in wired_oai[0]


# ── End-to-end server / FlopsRunner tests (no real credentials) ──────────────


class _CapturingFakeLLM:
    """Stub litellm stream client that records every acompletion request payload."""

    def __init__(self, reply_text: str = "已看到任务，准备处理。") -> None:
        self.requests: List[Dict[str, Any]] = []
        self.reply_text = reply_text

    async def acompletion(self, **kw: Any) -> Any:
        from flops_agent.entities.contracts import FinishStreamChunk, TextStreamChunk

        self.requests.append(dict(kw))
        text = self.reply_text

        async def _gen():
            yield TextStreamChunk(text=text)
            yield FinishStreamChunk(
                reason="stop",
                usage={
                    "prompt_tokens": 1200,
                    "completion_tokens": 40,
                    "total_tokens": 1240,
                    "prompt_tokens_details": {"cached_tokens": 300},
                },
            )

        return _gen()


@pytest.fixture
def e2e_server(monkeypatch: pytest.MonkeyPatch):
    """Boot minimal isolated server wiring with stubbed LLM and disposable test user."""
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

    uid_a = f"test-autoopen-a-{uuid.uuid4().hex[:10]}"
    uid_b = f"test-autoopen-b-{uuid.uuid4().hex[:10]}"
    active_uid = {"value": uid_a}

    _upk.set_user_provider_key(uid_a, "deepseek", "sk-test-fake-a")
    _upk.set_user_provider_key(uid_b, "deepseek", "sk-test-fake-b")

    monkeypatch.setattr(_flops_runner_mod, "_suggest_conversation_title_sync", lambda *a, **k: (False, "", None))
    monkeypatch.setattr("agent.conversation_system.flops_memory._steward_enabled", lambda: False)
    monkeypatch.setattr("agent.conversation_system.reply_recommendations.schedule", lambda *a, **k: None)

    async def _noop_summary(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(_flops_runner_mod, "refresh_conversation_summary_after_turn", _noop_summary)
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: active_uid["value"])

    fake_llm = _CapturingFakeLLM()
    prev_client = _chat_dispatch._llm_stream_client
    _chat_dispatch.set_llm_stream_client(fake_llm)

    frames: List[Dict[str, Any]] = []
    prev_tap = _flops_runner_mod._FRAME_TAP

    def _tap(raw_frame: str) -> None:
        s = raw_frame.strip()
        if s.startswith("data: "):
            try:
                frames.append(json.loads(s[len("data: "):]))
            except Exception:
                pass

    _flops_runner_mod._FRAME_TAP = _tap

    try:
        yield SimpleNamespace(
            server=server,
            llm=fake_llm,
            frames=frames,
            uid_a=uid_a,
            uid_b=uid_b,
            active_uid=active_uid,
            model_a=f"{uid_a}:deepseek/deepseek-v4-pro",
            model_b=f"{uid_b}:deepseek/deepseek-v4-pro",
        )
    finally:
        _chat_dispatch.set_llm_stream_client(prev_client)
        _flops_runner_mod._FRAME_TAP = prev_tap
        server.app.dependency_overrides.pop(server.get_current_user_id, None)


def _tool_names(req: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for t in req.get("tools") or []:
        fn = t.get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and fn.get("name"):
            out.append(str(fn["name"]))
    return out


async def _run_chat_v2(
    client: httpx.AsyncClient,
    cid: str,
    payload: Dict[str, Any],
) -> List[Dict[str, Any]]:
    sse_events: List[Dict[str, Any]] = []
    async with client.stream(
        "POST",
        f"/api/conversations/{cid}/chat_v2",
        json=payload,
        headers={"X-Flops-Device-Id": "test-autoopen-dev"},
    ) as resp:
        assert resp.status_code == 200, await resp.aread()
        async for line in resp.aiter_lines():
            if line.startswith("data: "):
                try:
                    sse_events.append(json.loads(line[len("data: "):]))
                except Exception:
                    pass
    return sse_events


def test_e2e_flowtask_ref_auto_opens_planning_before_first_llm_request(e2e_server: Any) -> None:
    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_create = await client.post("/api/conversations", json={"title": "AutoOpen Test"})
            assert r_create.status_code == 200
            cid = r_create.json()["id"]

            # Pre-check: /tools/planning is NOT open initially.
            conv0 = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv0.get("opened_tool_packages") == []

            # Snapshot admin LLM analytics before our 2 real turns (other tests in the
            # same pytest process may share the isolated test Redis DB).
            from subsystems.admin_system import llm_analytics
            analytics_before = llm_analytics.get_llm_analytics(redis_clients.redis_client_user, days=7, force=True)
            req_before = int(analytics_before["overview"]["requests"])
            unknown_before = sum(int(row["requests"]) for row in analytics_before["models"] if row["model"] == "unknown")

            # Send message with duplicate project + task + subtree FlowTask refs.
            e2e_server.frames.clear()
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "请帮我看看 @Q4 规划 @完成设计 @子任务树 +子树",
                    "model": e2e_server.model_a,
                    "flops_refs": [
                        _flowtask_project_ref("proj-1", "Q4 规划"),
                        _flowtask_task_ref("proj-1", "task-1", "完成设计"),
                        _flowtask_subtree_ref("proj-1", "task-2", "子任务树"),
                    ],
                },
            )

            # Exactly ONE real LLM request was made, and its VERY FIRST request already
            # has /tools/planning tool schemas AND the open_tool_packages call+result in messages!
            assert len(e2e_server.llm.requests) == 1
            first_req = e2e_server.llm.requests[0]
            names = _tool_names(first_req)
            assert "get_tasks" in names
            assert "list_flowtask_projects" in names
            assert "show_task_tree_in_project" in names

            wire_msgs = first_req["messages"]
            # System prompt reflects /tools/planning opened
            assert "/tools/planning" in str(wire_msgs[0].get("content") or "")
            # Assistant programmatic call + tool result precede the LLM completion
            asst_open = [
                m for m in wire_msgs
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(asst_open) == 1
            # DeepSeek protocol satisfied on wire (empty string, not fake prose)
            assert asst_open[0].get("reasoning_content") == ""
            open_tc = asst_open[0]["tool_calls"][0]
            assert json.loads(open_tc["function"]["arguments"]) == {"package_paths": ["/tools/planning"]}

            tool_results = [m for m in wire_msgs if m.get("role") == "tool" and m.get("tool_call_id") == open_tc["id"]]
            assert len(tool_results) == 1
            parsed_res = json.loads(tool_results[0]["content"])
            assert parsed_res["success"] is True
            assert "/tools/planning" in parsed_res["opened_tool_packages"]

            # Persisted history & metadata verification
            conv1 = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv1["opened_tool_packages"] == ["/tools/planning"]
            persisted_msgs = conv1["messages"]
            prog_assts = [
                m for m in persisted_msgs
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(prog_assts) == 1
            prog_meta = prog_assts[0]["metadata"]["llm"]
            assert prog_meta["programmatic"] is True
            assert prog_meta["kind"] == PROGRAMMATIC_LLM_KIND
            assert prog_meta["source"] == REF_AUTO_OPEN_SOURCE
            assert prog_meta["model"] is None
            assert prog_meta["prompt_tokens"] is None
            assert prog_meta["completion_tokens"] is None
            assert prog_meta["total_tokens"] is None
            assert prog_meta["cached_tokens"] is None
            # Canonical history stores NO synthetic reasoning_content!
            assert not prog_assts[0].get("reasoning_content")

            # Real LLM assistant message has real model & usage
            real_assts = [
                m for m in persisted_msgs
                if m.get("role") == "assistant" and not m.get("tool_calls")
            ]
            assert len(real_assts) == 1
            real_meta = real_assts[0]["metadata"]["llm"]
            assert real_meta["model"] == e2e_server.model_a
            assert real_meta["prompt_tokens"] == 1200
            assert real_meta["cached_tokens"] == 300
            assert real_meta.get("programmatic") is not True

            # SSE frames: programmatic llm_call_end (model=None) emitted before real LLM llm_call_start
            frame_types = [(f.get("type"), (f.get("metadata") or {}).get("llm", {}).get("programmatic")) for f in e2e_server.frames]
            prog_end_idx = next(i for i, (t, p) in enumerate(frame_types) if t == "llm_call_end" and p is True)
            llm_start_idx = next(i for i, (t, _) in enumerate(frame_types) if t == "llm_call_start")
            assert prog_end_idx < llm_start_idx

            # Second turn with another FlowTask ref: /tools/planning is ALREADY OPEN -> NO duplicate auto-open!
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "再看看 @完成设计",
                    "model": e2e_server.model_a,
                    "flops_refs": [_flowtask_task_ref("proj-1", "task-1", "完成设计")],
                },
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])
            conv2 = (await client.get(f"/api/conversations/{cid}")).json()
            all_open_calls = [
                m for m in conv2["messages"]
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(all_open_calls) == 1

            # Admin LLM analytics must ignore the programmatic round!
            analytics_after = llm_analytics.get_llm_analytics(redis_clients.redis_client_user, days=7, force=True)
            # Only the 2 real LLM turns (turn 1 + turn 2) are counted, never the programmatic step!
            assert int(analytics_after["overview"]["requests"]) - req_before == 2
            unknown_after = sum(int(row["requests"]) for row in analytics_after["models"] if row["model"] == "unknown")
            assert unknown_after == unknown_before

    asyncio.run(_run())


def test_e2e_plain_message_does_not_auto_open(e2e_server: Any) -> None:
    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "Plain"})).json()["id"]
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "我只是随便聊聊 project 和 task，没有引用任何结构化对象",
                    "model": e2e_server.model_a,
                },
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" not in _tool_names(e2e_server.llm.requests[0])
            conv = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv["opened_tool_packages"] == []
            assert all(
                not any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
                for m in conv["messages"]
                if m.get("role") == "assistant"
            )

    asyncio.run(_run())


def test_e2e_open_failure_does_not_pretend_success_or_loop(
    e2e_server: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from flops_agent.engine.runtime import Runtime

    async def _fail_open(self: Any, session: Any, package_paths: Any) -> Dict[str, Any]:
        return {"success": False, "error": "simulated planning package failure"}

    monkeypatch.setattr(Runtime, "open_packages_async", _fail_open)

    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "FailOpen"})).json()["id"]
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "看下 @完成设计",
                    "model": e2e_server.model_a,
                    "flops_refs": [_flowtask_task_ref()],
                },
            )
            # No infinite loop: still makes 1 LLM request after recording the failure!
            assert len(e2e_server.llm.requests) == 1
            first_req = e2e_server.llm.requests[0]
            # Failed open must NOT expose planning tools
            assert "get_tasks" not in _tool_names(first_req)
            # Tool result in wire & persisted history faithfully records failure
            tool_msgs = [m for m in first_req["messages"] if m.get("role") == "tool"]
            assert len(tool_msgs) == 1
            assert json.loads(tool_msgs[0]["content"])["success"] is False

            conv = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv["opened_tool_packages"] == []
            assert replay_opened_tool_packages_from_messages(conv["messages"]) == []

    asyncio.run(_run())


def test_e2e_permission_isolation_and_concurrent_preopened_meta(e2e_server: Any) -> None:
    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # User A creates two conversations; conv_a2 already has /tools/planning opened concurrently.
            cid_a1 = (await client.post("/api/conversations", json={"title": "A1"})).json()["id"]
            cid_a2 = (await client.post("/api/conversations", json={"title": "A2"})).json()["id"]

            # Simulate concurrent meta update opening /tools/planning on cid_a2 before send.
            e2e_server.server.patch_conversation_root_meta(
                redis_clients.redis_client_user,
                f"conversation:{e2e_server.uid_a}:{cid_a2}",
                {"opened_tool_packages": ["/tools/planning"]},
            )
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid_a2,
                {
                    "message": "看下 @完成设计",
                    "model": e2e_server.model_a,
                    "flops_refs": [_flowtask_task_ref()],
                },
            )
            # Already open concurrently -> zero programmatic open_tool_packages!
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])
            conv_a2 = (await client.get(f"/api/conversations/{cid_a2}")).json()
            assert all(
                not any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
                for m in conv_a2["messages"]
                if m.get("role") == "assistant"
            )

            # User A's cid_a1 remains isolated (still closed).
            conv_a1 = (await client.get(f"/api/conversations/{cid_a1}")).json()
            assert conv_a1["opened_tool_packages"] == []

            # Switch to User B: cannot read or trigger auto-open on User A's conversation.
            e2e_server.active_uid["value"] = e2e_server.uid_b
            r_forbid = await client.post(
                f"/api/conversations/{cid_a1}/chat_v2",
                json={"message": "越权 @完成设计", "model": e2e_server.model_b, "flops_refs": [_flowtask_task_ref()]},
            )
            assert r_forbid.status_code in (403, 404)
            # User A's cid_a1 state untouched
            e2e_server.active_uid["value"] = e2e_server.uid_a
            assert (await client.get(f"/api/conversations/{cid_a1}")).json()["opened_tool_packages"] == []

    asyncio.run(_run())


def test_e2e_encrypted_conversation_auto_open_preserves_ciphertext_semantics(
    e2e_server: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Encrypted conversation: auto-open works with k_conv, persists encrypted tool_calls/tool
    content at rest, and leaks zero user plaintext into metadata.llm."""
    from flops_agent.crypto.transport import encrypt_with_transport_pub

    k_conv = b"e" * 32
    k_conv_wire = base64.b64encode(
        encrypt_with_transport_pub(e2e_server.server.TRANSPORT_KEY, k_conv)
    ).decode("ascii")

    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_create = await client.post(
                "/api/conversations",
                json={"title": "加密对话", "encrypted": True, "k_conv_blob": "dummy-blob"},
            )
            assert r_create.status_code == 200
            cid = r_create.json()["id"]

            secret_title = "绝密项目计划XYZ"
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": f"请分析 @{secret_title}",
                    "model": e2e_server.model_a,
                    "k_conv_wire": k_conv_wire,
                    "flops_refs": [_flowtask_project_ref("proj-secret", secret_title)],
                },
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])

            # Inspect raw stored rows in SQLite: tool_calls & tool content must be ciphertext,
            # and metadata.llm must not leak secret_title!
            raw_rows = messages_store.list_conv_messages(cid)
            assert len(raw_rows) >= 4  # user, prog assistant, tool result, real assistant
            prog_rows = [
                row for row in raw_rows
                if row.get("role") == "assistant"
                and isinstance((row.get("metadata") or {}).get("llm"), dict)
                and (row["metadata"]["llm"].get("programmatic") is True)
            ]
            assert len(prog_rows) == 1
            prog_row = prog_rows[0]
            assert prog_row.get("tool_calls_ciphertext")
            assert not prog_row.get("tool_calls")
            assert secret_title not in json.dumps(prog_row.get("metadata"), ensure_ascii=False)
            assert prog_row["metadata"]["llm"]["model"] is None

            # Decrypted view restores exact open_tool_packages call.
            dec = decrypt_message_for_use(prog_row, k_conv)
            assert dec["tool_calls"][0]["function"]["name"] == "open_tool_packages"

    asyncio.run(_run())


def test_e2e_retry_continue_idempotency_and_regenerate_reopens_cleanly(e2e_server: Any) -> None:
    """continue_agent must not duplicate auto-open; regenerate rewinds & cleanly auto-opens once."""
    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cid = (await client.post("/api/conversations", json={"title": "RetryRegen"})).json()["id"]
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "分析 @完成设计",
                    "model": e2e_server.model_a,
                    "flops_refs": [_flowtask_task_ref("proj-1", "task-1", "完成设计")],
                },
            )
            # continue_agent must NOT emit a second open_tool_packages
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {"continue_agent": True, "model": e2e_server.model_a},
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])
            conv_cont = (await client.get(f"/api/conversations/{cid}")).json()
            open_calls_after_cont = [
                m for m in conv_cont["messages"]
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(open_calls_after_cont) == 1

            # regenerate after_user_index=0 rewinds opened_tool_packages back to [] and
            # cleanly runs one programmatic auto-open before the regenerated first LLM call.
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {"regenerate": True, "after_user_index": 0, "model": e2e_server.model_a},
            )
            assert len(e2e_server.llm.requests) == 1
            assert "get_tasks" in _tool_names(e2e_server.llm.requests[0])
            conv_regen = (await client.get(f"/api/conversations/{cid}")).json()
            assert conv_regen["opened_tool_packages"] == ["/tools/planning"]
            open_calls_after_regen = [
                m for m in conv_regen["messages"]
                if m.get("role") == "assistant"
                and any((tc.get("function") or {}).get("name") == "open_tool_packages" for tc in (m.get("tool_calls") or []))
            ]
            assert len(open_calls_after_regen) == 1

    asyncio.run(_run())


def test_e2e_multi_ref_docs_code_git_browser_conversation_with_online_executor(
    e2e_server: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-ref E2E across FlowDoc (doc/paper/transcription/flowbase), local code/files,
    local Git workspace, snapshot-only vs live terminal, CoBrowser tab, URL, conversation,
    and untrusted external ref:
    - Single programmatic open_tool_packages opens the exact deduplicated package set.
    - First LLM request tools[] genuinely contains the real schemas for all opened packages.
    - Local Git workspace NEVER opens /tools/github or exposes github_* tools.
    - Device refs NEVER switch session_default_device_id / active_executor_id.
    - Zero resource-reading tools are auto-executed (only open_tool_packages).
    """
    from agent.conversation_system import flops_runner as _flops_runner_mod
    from flops_agent.tools import DEFAULT_REGISTRY as _default_registry

    all_local_caps = sorted({
        str(cap)
        for pkg, defs in _default_registry.tools.items()
        if pkg.startswith("/tools/on_executor")
        for tdef in defs.values()
        for cap in (tdef.get("_requires") or [])
        if isinstance(cap, str)
    })
    fake_executors = [
        {
            "device_id": "exec-dev-1",
            "name": "Test MacBook",
            "os": "darwin",
            "capabilities": all_local_caps,
            "online": True,
        }
    ]
    monkeypatch.setattr(
        _flops_runner_mod,
        "_list_online_local_executors",
        lambda _uid: list(fake_executors),
    )

    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Create a real prior conversation owned by uid_a so conversation_message ref
            # passes real cross-conversation authorization & anchor validation.
            cid_prev = (await client.post("/api/conversations", json={"title": "Prior Conv"})).json()["id"]
            await _run_chat_v2(
                client,
                cid_prev,
                {"message": "之前的讨论记录", "model": e2e_server.model_a},
            )
            prev_conv = (await client.get(f"/api/conversations/{cid_prev}")).json()
            prev_user_msg = next(m for m in prev_conv["messages"] if m.get("role") == "user")
            prev_msg_id = str(prev_user_msg.get("_msg_id") or prev_user_msg.get("msg_id") or prev_user_msg.get("id"))
            assert prev_msg_id

            cid = (await client.post("/api/conversations", json={"title": "MultiRef E2E"})).json()["id"]
            e2e_server.llm.requests.clear()

            # Turn 1: mix all major ref categories (including excerpt with content_md,
            # local git, snapshot-only shell_selection without term_id, and untrusted external ref).
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "请综合分析这些引用内容",
                    "model": e2e_server.model_a,
                    "flops_refs": [
                        {
                            "key": "flowdoc_selection:d1:1",
                            "kind": "flowdoc_selection",
                            "title": "设计文档",
                            "mention_text": "@设计文档",
                            "content_md": "已附带正文摘录",
                            "char_count": 7,
                            "source": {"doc_id": "d1", "doc_type": "document"},
                        },
                        {
                            "key": "flowdoc_full:p1",
                            "kind": "flowdoc_full",
                            "title": "Attention Paper",
                            "mention_text": "@Attention Paper",
                            "content_md": "",
                            "char_count": 0,
                            "source": {"doc_id": "p1", "doc_type": "paper"},
                        },
                        {
                            "key": "flowdoc_selection:t1:1",
                            "kind": "flowdoc_selection",
                            "title": "会议转写",
                            "mention_text": "@会议转写",
                            "content_md": "会议要点",
                            "char_count": 4,
                            "source": {"doc_id": "t1", "doc_type": "transcription"},
                        },
                        {
                            "key": "flowdoc_full:fb1",
                            "kind": "flowdoc_full",
                            "title": "客户库",
                            "mention_text": "@客户库",
                            "content_md": "",
                            "char_count": 0,
                            "source": {"doc_id": "fb1", "doc_type": "flowbase"},
                        },
                        {
                            "key": "local_file_lines:exec-dev-1:/repo/app.py:10-20",
                            "kind": "local_file_lines",
                            "title": "app.py:10-20",
                            "mention_text": "@app.py:10-20",
                            "content_md": "def run(): pass",
                            "char_count": 15,
                            "source": {"device_id": "exec-dev-1", "path": "/repo/app.py", "start_line": 10, "end_line": 20},
                        },
                        {
                            "key": "git_working_file:exec-dev-1:/repo:app.py",
                            "kind": "git_working_file",
                            "title": "app.py (diff)",
                            "mention_text": "@app.py (diff)",
                            "content_md": "+print('hi')",
                            "char_count": 12,
                            "source": {"device_id": "exec-dev-1", "repo_path": "/repo", "rel_path": "app.py"},
                        },
                        {
                            "key": "git_commit:exec-dev-1:/repo:abcdef1",
                            "kind": "git_commit",
                            "title": "abcdef1",
                            "mention_text": "@abcdef1",
                            "content_md": "",
                            "char_count": 0,
                            "source": {"device_id": "exec-dev-1", "repo_path": "/repo", "sha": "abcdef123456"},
                        },
                        {
                            "key": "shell_selection:snapshot-only",
                            "kind": "shell_selection",
                            "title": "terminal snapshot",
                            "mention_text": "@terminal snapshot",
                            "content_md": "$ pytest",
                            "char_count": 8,
                            "source": {"cwd": "/repo"},
                        },
                        {
                            "key": "browser_tab_selection:exec-dev-1:win-1",
                            "kind": "browser_tab_selection",
                            "title": "Docs Tab",
                            "mention_text": "@Docs Tab",
                            "content_md": "API docs excerpt",
                            "char_count": 16,
                            "source": {"device_id": "exec-dev-1", "window_id": "win-1", "url": "https://docs.example.com"},
                        },
                        {
                            "key": "url_full:https://example.com/spec",
                            "kind": "url_full",
                            "title": "Spec",
                            "mention_text": "@Spec",
                            "content_md": "",
                            "char_count": 0,
                            "source": {"url": "https://example.com/spec"},
                        },
                        {
                            "key": f"conversation_message:{cid_prev}:user:{prev_msg_id}",
                            "kind": "conversation_message",
                            "title": "用户消息",
                            "mention_text": "@消息",
                            "content_md": "",
                            "char_count": 0,
                            "source": {
                                "conversation_id": cid_prev,
                                "message_role": "user",
                                "msg_id": prev_msg_id,
                            },
                        },
                        {
                            "key": "external:hololab:node-1",
                            "kind": "external:hololab:workflow_node",
                            "title": "External Node",
                            "mention_text": "@External Node",
                            "content_md": "untrusted",
                            "char_count": 9,
                            "source": {"external": {"provider": "hololab", "type": "workflow_node"}},
                        },
                    ],
                },
            )

            assert len(e2e_server.llm.requests) == 1
            first_req = e2e_server.llm.requests[0]
            names = set(_tool_names(first_req))

            # Every expected package's real tool schemas are present on the VERY FIRST LLM request!
            assert "doc_read" in names
            assert "doc_paper_read" in names
            assert "doc_transcription_read" in names
            assert "flowbase_content_list" in names
            assert "local_read_file" in names
            assert "local_exec_command" in names
            assert "local_browser_read" in names
            assert "fetch_url" in names
            assert "subagent_get_session" in names

            # Critical exclusions: NO github tools, NO cocoder terminal tools (snapshot-only ref)
            assert not any(n.startswith("github_") for n in names), f"unexpected github tools: {names}"
            assert "local_terminal_read" not in names

            # Verify single programmatic open_tool_packages call & zero auto-read tool calls
            wire_msgs = first_req["messages"]
            prog_calls = [
                tc
                for m in wire_msgs
                if m.get("role") == "assistant"
                for tc in (m.get("tool_calls") or [])
            ]
            assert len(prog_calls) == 1
            assert prog_calls[0]["function"]["name"] == "open_tool_packages"
            assert json.loads(prog_calls[0]["function"]["arguments"]) == {
                "package_paths": [
                    "/tools/flowdoc",
                    "/tools/flowdoc/paper",
                    "/tools/flowdoc/transcription",
                    "/tools/flowdoc/base",
                    "/tools/on_executor/basic",
                    "/tools/on_executor/cobrowser",
                    "/tools/web_search",
                    "/tools/subagent",
                ]
            }

            # Verify persisted conversation state & device isolation (no default device switch!)
            conv1 = (await client.get(f"/api/conversations/{cid}")).json()
            assert sorted(conv1["opened_tool_packages"]) == sorted([
                "/tools/flowdoc",
                "/tools/flowdoc/paper",
                "/tools/flowdoc/transcription",
                "/tools/flowdoc/base",
                "/tools/on_executor/basic",
                "/tools/on_executor/cobrowser",
                "/tools/web_search",
                "/tools/subagent",
            ])
            assert "/tools/github" not in conv1["opened_tool_packages"]
            assert "/tools/on_executor/cocoder" not in conv1["opened_tool_packages"]
            assert not conv1.get("session_default_device_id")
            assert not conv1.get("active_executor_id")

            # Turn 2: send live shell_session (with term_id) + already-opened local_file_full ->
            # opens ONLY /tools/on_executor/cocoder and exposes local_terminal_read!
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": "再看一下终端输出",
                    "model": e2e_server.model_a,
                    "flops_refs": [
                        {
                            "key": "local_file_full:exec-dev-1:/repo/app.py",
                            "kind": "local_file_full",
                            "title": "app.py",
                            "mention_text": "@app.py",
                            "content_md": "",
                            "char_count": 0,
                            "source": {"device_id": "exec-dev-1", "path": "/repo/app.py"},
                        },
                        {
                            "key": "shell_session:exec-dev-1:term-9",
                            "kind": "shell_session",
                            "title": "zsh #9",
                            "mention_text": "@zsh #9",
                            "content_md": "",
                            "char_count": 0,
                            "source": {"device_id": "exec-dev-1", "term_id": "term-9"},
                        },
                    ],
                },
            )
            assert len(e2e_server.llm.requests) == 1
            turn2_names = set(_tool_names(e2e_server.llm.requests[0]))
            assert "local_terminal_read" in turn2_names
            turn2_open_calls = [
                json.loads(tc["function"]["arguments"])["package_paths"]
                for m in e2e_server.llm.requests[0]["messages"]
                if m.get("role") == "assistant"
                for tc in (m.get("tool_calls") or [])
                if (tc.get("function") or {}).get("name") == "open_tool_packages"
            ]
            assert turn2_open_calls[-1] == ["/tools/on_executor/cocoder"]

    asyncio.run(_run())


def test_e2e_encrypted_multi_ref_docs_code_git_preserves_ciphertext(e2e_server: Any) -> None:
    """Encrypted conversation with doc + code + git refs keeps tool_calls/tool results
    encrypted at rest and never leaks filenames/doc titles into metadata.llm."""
    from flops_agent.crypto.transport import encrypt_with_transport_pub

    k_conv = b"m" * 32
    k_conv_wire = base64.b64encode(
        encrypt_with_transport_pub(e2e_server.server.TRANSPORT_KEY, k_conv)
    ).decode("ascii")

    async def _run() -> None:
        transport = httpx.ASGITransport(app=e2e_server.server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_create = await client.post(
                "/api/conversations",
                json={"title": "加密多引用", "encrypted": True, "k_conv_blob": "dummy-blob"},
            )
            assert r_create.status_code == 200
            cid = r_create.json()["id"]

            secret_path = "/Users/alice/secret_algo_99.py"
            secret_doc = "机密白皮书Draft99"
            e2e_server.llm.requests.clear()
            await _run_chat_v2(
                client,
                cid,
                {
                    "message": f"核对 @{secret_doc} 和 @{secret_path}",
                    "model": e2e_server.model_a,
                    "k_conv_wire": k_conv_wire,
                    "flops_refs": [
                        {
                            "key": "flowdoc_selection:doc-sec:1",
                            "kind": "flowdoc_selection",
                            "title": secret_doc,
                            "mention_text": f"@{secret_doc}",
                            "content_md": "密文摘录",
                            "char_count": 4,
                            "source": {"doc_id": "doc-sec", "doc_type": "paper"},
                        },
                        {
                            "key": f"local_file_lines:dev-1:{secret_path}:1-5",
                            "kind": "local_file_lines",
                            "title": secret_path,
                            "mention_text": f"@{secret_path}",
                            "content_md": "secret = 42",
                            "char_count": 11,
                            "source": {"device_id": "dev-1", "path": secret_path, "start_line": 1, "end_line": 5},
                        },
                        {
                            "key": "git_commit:dev-1:/Users/alice/secret_repo:deadbeef",
                            "kind": "git_commit",
                            "title": "deadbeef",
                            "mention_text": "@deadbeef",
                            "content_md": "",
                            "char_count": 0,
                            "source": {"device_id": "dev-1", "repo_path": "/Users/alice/secret_repo", "sha": "deadbeef1234"},
                        },
                    ],
                },
            )
            assert len(e2e_server.llm.requests) == 1
            assert "doc_paper_read" in _tool_names(e2e_server.llm.requests[0])

            raw_rows = messages_store.list_conv_messages(cid)
            prog_rows = [
                row for row in raw_rows
                if row.get("role") == "assistant"
                and isinstance((row.get("metadata") or {}).get("llm"), dict)
                and (row["metadata"]["llm"].get("programmatic") is True)
            ]
            assert len(prog_rows) == 1
            prog_row = prog_rows[0]
            assert prog_row.get("tool_calls_ciphertext")
            assert not prog_row.get("tool_calls")
            meta_json = json.dumps(prog_row.get("metadata"), ensure_ascii=False)
            assert secret_doc not in meta_json
            assert secret_path not in meta_json
            assert "secret_repo" not in meta_json
            dec = decrypt_message_for_use(prog_row, k_conv)
            assert json.loads(dec["tool_calls"][0]["function"]["arguments"]) == {
                "package_paths": ["/tools/flowdoc/paper", "/tools/on_executor/basic"]
            }

    asyncio.run(_run())
