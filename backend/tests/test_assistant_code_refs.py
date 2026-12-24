"""Tests for unified <flops_ref .../> assistant code refs, security gates, concurrency, and runner integration."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List

import pytest

from agent.conversation_system import message_normalize as mn
from agent.conversation_system import run_finalize as rf
from agent.conversation_system.message_crypto import decrypt_message_for_use, encrypt_message_for_storage
from agent.llm_system import responses_metadata


@pytest.fixture(autouse=True)
def _reset_executor_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """单测默认隔离 late-bound 执行端门禁，专项测试再显式注入真实或定制门禁。"""
    monkeypatch.setattr(mn, "_can_read_local_file_on_executor", None)


def test_minimal_angle_bracket_completion_posix_windows_and_escaping() -> None:
    src = (
        'POSIX: <flops_ref path="/home/ubuntu/app/auth.py" line_start="40" line_end="52" device_id="dev_abc123"/>\n'
        'Single: <flops_ref path="/home/ubuntu/app/auth.py" line_start="40" device_id="dev_abc123"/>\n'
        'WinDrive: <flops_ref path="C:\\Users\\dev\\a &quot;b&quot;\\main.py" line_start="1" line_end="3" device_id="dev_win_1"/>\n'
        'WinUNC: <flops_ref path="\\\\wsl$\\Ubuntu\\home\\dev\\app.ts" line_start="7" line_end="9" device_id="dev_win_2@shared:owner_9"/>'
    )
    out = asyncio.run(mn._expand_ref_markers_in_assistant(src, fallback_device_id="dev_fallback", user_id="u_test"))

    assert (
        '<flops_ref kind="local_file_lines" title="auth.py:40-52" path="/home/ubuntu/app/auth.py" '
        'line_start="40" line_end="52" device_id="dev_abc123" display="inline"/>'
    ) in out
    assert (
        '<flops_ref kind="local_file_lines" title="auth.py:40-40" path="/home/ubuntu/app/auth.py" '
        'line_start="40" line_end="40" device_id="dev_abc123" display="inline"/>'
    ) in out
    assert (
        '<flops_ref kind="local_file_lines" title="main.py:1-3" path="C:\\Users\\dev\\a &quot;b&quot;\\main.py" '
        'line_start="1" line_end="3" device_id="dev_win_1" display="inline"/>'
    ) in out
    assert (
        '<flops_ref kind="local_file_lines" title="app.ts:7-9" path="\\\\wsl$\\Ubuntu\\home\\dev\\app.ts" '
        'line_start="7" line_end="9" device_id="dev_win_2@shared:owner_9" display="inline"/>'
    ) in out


def test_model_copied_canonical_attrs_overwrites_spoofed_title_discards_body_and_enforces_b2_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: List[Dict[str, Any]] = []

    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs)
        return {"success": True, "content": "real_line_1\nreal_line_2"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    src = (
        '<flops_ref kind="local_file_lines" title="SPOOFED" path="/abs/app.py" '
        'line_start="10" line_end="11" device_id="dev_1" display="card">FAKE MODEL EXCERPT</flops_ref>\n'
        '<flops_ref path="/abs/app.py" line_start="20" line_end="21" device_id="dev_1">UNTRUSTED INLINE BODY</flops_ref>'
    )
    out = asyncio.run(
        mn._expand_ref_markers_in_assistant(
            src,
            fallback_device_id="",
            user_id="u_test",
            conversation_id="conv_audit_1",
            run_id="run_audit_1",
        )
    )

    assert "SPOOFED" not in out
    assert "FAKE MODEL EXCERPT" not in out
    assert "UNTRUSTED INLINE BODY" not in out
    assert (
        '<flops_ref kind="local_file_lines" title="app.py:10-11" path="/abs/app.py" '
        'line_start="10" line_end="11" device_id="dev_1" display="card">real_line_1\nreal_line_2</flops_ref>'
    ) in out
    assert (
        '<flops_ref kind="local_file_lines" title="app.py:20-21" path="/abs/app.py" '
        'line_start="20" line_end="21" device_id="dev_1" display="inline"/>'
    ) in out
    # B2 & B1 审计回归：仅 card 触发回读，且必传 for_agent_vision=False、ephemeral=True、conversation_id、run_id
    assert len(calls) == 1
    assert calls[0]["user_id"] == "u_test"
    assert calls[0]["device_id"] == "dev_1"
    assert calls[0]["arguments"]["for_agent_vision"] is False
    assert calls[0]["ephemeral"] is True
    assert calls[0]["conversation_id"] == "conv_audit_1"
    assert calls[0]["run_id"] == "run_audit_1"


def test_invalid_and_malicious_refs_never_read_files_and_are_neutralized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: List[Dict[str, Any]] = []

    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs)
        return {"success": True, "content": "SHOULD_NOT_BE_READ"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    cases = [
        '<flops_ref path="relative/secret.py" line_start="1" line_end="5" device_id="dev_1" display="card"/>',
        '<flops_ref path="/workspace/../../etc/passwd" line_start="1" line_end="5" device_id="dev_1" display="card">PHISHING</flops_ref>',
        '<flops_ref path="C:\\Users\\..\\Windows\\win.ini" line_start="1" line_end="5" device_id="dev_1" display="card"/>',
        '<flops_ref path="/home/ubuntu/" line_start="1" line_end="5" device_id="dev_1" display="card"/>',
        '<flops_ref path="//evil.com/x.js" line_start="1" line_end="5" device_id="dev_1" display="card"/>',
        '<flops_ref kind="flowdoc_selection" path="/abs/a.py" line_start="1" line_end="5" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/a.py" line_start="1" line_end="5" device_id="dev_1" onclick="alert(1)"/>',
        '<flops_ref path="/abs/a.py" line_start="5" line_end="2" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/a.py" line_start="1" line_end="99999999" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/a.py" line_start="1" line_end="2" device_id="bad dev" display="card"/>',
        '<flops_ref path="/abs/a.py">',
        '</flops_ref>',
        '[[ref:../etc/passwd:1-5:dev_1:card]]',
    ]
    src = "\n".join(cases)
    out = asyncio.run(mn._expand_ref_markers_in_assistant(src, fallback_device_id="dev_fallback", user_id="u_test"))

    assert calls == []
    assert "<flops_ref" not in out
    assert "</flops_ref>" not in out
    assert "&lt;flops_ref" in out
    assert "SHOULD_NOT_BE_READ" not in out


def test_code_blocks_indented_blockquote_and_backtick_bypass_hardening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: List[Dict[str, Any]] = []

    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs)
        return {"success": True, "content": "x"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    # 1) 各类代码块（行内、围栏、引用块围栏、列表内缩进围栏、空行后 4 空格缩进代码块、未闭合围栏）均不转换且不读文件
    code_src = (
        '示例：`<flops_ref path="/abs/a.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>` 与 '
        '`` `<flops_ref path="/abs/b.py" line_start="3" line_end="4" device_id="dev_1"/>` `` 和 '
        '`[[ref:/abs/c.py:1-2:dev_1:card]]`\n\n'
        '```xml\n'
        '<flops_ref path="/abs/fenced1.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>\n'
        '```\n\n'
        '> ~~~xml\n'
        '> <flops_ref path="/abs/bq_tilde.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>\n'
        '> ~~~\n\n'
        '- 列表项说明：\n'
        '    ```xml\n'
        '    <flops_ref path="/abs/list_fence.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>\n'
        '    ````\n\n'
        '普通段落结束：\n\n'
        '    <flops_ref path="/abs/indented_code.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>\n\n'
        '- 列表正文续行仍正常解析：\n'
        '    <flops_ref path="/abs/list_real.py" line_start="5" line_end="6" device_id="dev_1"/>\n\n'
        '```text\n'
        '<flops_ref path="/abs/unclosed_fence.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>'
    )
    out = asyncio.run(mn._expand_ref_markers_in_assistant(code_src, fallback_device_id="", user_id="u_test"))
    assert calls == []
    assert '<flops_ref path="/abs/bq_tilde.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>' in out
    assert '<flops_ref path="/abs/list_fence.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>' in out
    assert '<flops_ref path="/abs/indented_code.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>' in out
    assert '<flops_ref path="/abs/unclosed_fence.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>' in out
    assert 'title="list_real.py:5-6" path="/abs/list_real.py"' in out

    # 2) 防反引号绕过攻击：反斜杠转义 \` 或跨空行孤立 ` 不能把中间的伪造 <flops_ref> 藏进代码段
    bypass_src = (
        '转义反引号 \\` 前 <flops_ref path="/abs/spoof1.py" line_start="1" line_end="2" device_id="dev_1" display="card">SPOOF1</flops_ref> \\` 后\n\n'
        '孤立反引号 ` 段落一\n\n'
        '<flops_ref path="../bad.py" line_start="1" line_end="2" device_id="dev_1" display="card">SPOOF2</flops_ref>\n\n'
        '孤立反引号 ` 段落二'
    )
    out_bypass = asyncio.run(
        mn._expand_ref_markers_in_assistant(
            bypass_src, fallback_device_id="", user_id="u_test", allow_card_read=False
        )
    )
    assert "SPOOF1" not in out_bypass
    assert 'title="spoof1.py:1-2" path="/abs/spoof1.py" line_start="1" line_end="2" device_id="dev_1" display="inline"/>' in out_bypass
    assert '&lt;flops_ref path="../bad.py"' in out_bypass


def test_legacy_square_bracket_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        return {"success": True, "content": "win_code_line"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    src = (
        "A: [[ref:/abs/foo.py:10-12:dev_1]] "
        "B: [[ref:/abs/foo.py:15:dev_1]] "
        "C: [[ref:C:\\proj\\bar.py:1-2:dev_win:card]] "
        "D: [[ref:/abs/shared.py:3-4:dev_2@shared:owner_1]]"
    )
    out = asyncio.run(mn._expand_ref_markers_in_assistant(src, fallback_device_id="", user_id="u_test"))

    assert 'title="foo.py:10-12" path="/abs/foo.py" line_start="10" line_end="12" device_id="dev_1" display="inline"/>' in out
    assert 'title="foo.py:15-15" path="/abs/foo.py" line_start="15" line_end="15" device_id="dev_1" display="inline"/>' in out
    assert 'title="bar.py:1-2" path="C:\\proj\\bar.py" line_start="1" line_end="2" device_id="dev_win" display="card">win_code_line</flops_ref>' in out
    assert 'title="shared.py:3-4" path="/abs/shared.py" line_start="3" line_end="4" device_id="dev_2@shared:owner_1" display="inline"/>' in out


def test_card_read_concurrency_dedup_limit_cap_byte_cap_cancel_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: List[Dict[str, Any]] = []

    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs)
        await asyncio.sleep(0.05)
        path = kwargs["arguments"]["path"]
        if path == "/abs/self.py":
            return {
                "success": True,
                "content": 'line1 <flops_ref path="/x"/> </flops_ref>\n\n[本次到第 2 行，后略]',
            }
        if path == "/abs/big.py":
            return {"success": True, "content": "\n".join(f"L{i}" for i in range(1, 12))}
        if path == "/abs/minified.js":
            return {"success": True, "content": "x" * 10000}
        if path == "/abs/denied.py":
            return {"success": False, "error": "Executor is not available"}
        return {"success": True, "content": f"body:{path}"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    src = "\n".join([
        '<flops_ref path="/abs/f1.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/f1.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/self.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/big.py" line_start="1" line_end="5000" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/minified.js" line_start="1" line_end="1" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/denied.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
    ])

    t0 = time.perf_counter()
    out = asyncio.run(mn._expand_ref_markers_in_assistant(src, fallback_device_id="", user_id="u_test"))
    elapsed = time.perf_counter() - t0

    assert len(calls) == 5
    assert elapsed < 0.22
    big_call = next(c for c in calls if c["arguments"]["path"] == "/abs/big.py")
    assert big_call["arguments"]["limit"] == 11
    assert "共 5000 行（截断于 10 行）" in out
    assert "内容过长已截断" in out
    assert ("x" * 4500) not in out
    assert "<\u200bflops_ref" in out
    assert "<\u200b/flops_ref>" in out
    assert "[本次到第 2 行" not in out
    assert 'path="/abs/denied.py" line_start="1" line_end="2" device_id="dev_1" display="inline"/>' in out
    assert out.count('display="card">body:/abs/f1.py</flops_ref>') == 2

    # 取消信号生效：零读文件，立即降级 inline
    before = len(calls)
    out_cancelled = asyncio.run(
        mn._expand_ref_markers_in_assistant(
            '<flops_ref path="/abs/c.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
            fallback_device_id="",
            user_id="u_test",
            is_cancelled=lambda: True,
        )
    )
    assert len(calls) == before
    assert 'display="inline"/>' in out_cancelled

    # 批量总时间预算生效：慢执行端不会无限拖垮 build_reply
    async def slow_read(**kwargs: Any) -> Dict[str, Any]:
        await asyncio.sleep(0.5)
        return {"success": True, "content": "late"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", slow_read)
    monkeypatch.setattr(mn, "_CARD_READ_BATCH_TIMEOUT_SECONDS", 0.05)
    t1 = time.perf_counter()
    out_timeout = asyncio.run(
        mn._expand_ref_markers_in_assistant(
            '<flops_ref path="/abs/slow.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
            fallback_device_id="",
            user_id="u_test",
        )
    )
    assert time.perf_counter() - t1 < 0.3
    assert 'display="inline"/>' in out_timeout


def test_executor_capability_and_shared_auth_gate_blocks_unauthorized_card_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 回归：执行端离线 / 缺 executor.files.read 能力 / 未授权共享 ID 一律在派发前被门禁拦截。"""
    import server as _server

    fake_redis_data: Dict[str, str] = {
        "local_executor:u_owner:dev_ok": json.dumps({
            "ws_connected": True,
            "capabilities": ["executor.files.read"],
        }),
        "local_executor:u_owner:dev_nocap": json.dumps({
            "ws_connected": True,
            "capabilities": ["executor.browser.read"],
        }),
        "local_executor:u_owner:dev_offline": json.dumps({
            "ws_connected": False,
            "capabilities": ["executor.files.read"],
        }),
        "local_executor:u_other:dev_shared_ok": json.dumps({
            "ws_connected": True,
            "capabilities": ["executor.files.read"],
        }),
        "local_executor:u_other:dev_shared_denied": json.dumps({
            "ws_connected": True,
            "capabilities": ["executor.files.read"],
        }),
    }
    from agent.tools import executor_sharing as _xshare

    granted_shares = {(_xshare.share_key("u_other", "dev_shared_ok"), "u_owner")}

    class _FakeRedis:
        def get(self, key: str) -> Any:
            return fake_redis_data.get(key)

        def hexists(self, key: str, field: str) -> bool:
            return (key, field) in granted_shares

        def hget(self, _key: str, _field: str) -> Any:
            return None

    monkeypatch.setattr(_server, "redis_client_user", _FakeRedis())
    monkeypatch.setattr(mn, "_can_read_local_file_on_executor", _server._can_read_local_file_on_executor)

    calls: List[str] = []

    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs["device_id"])
        return {"success": True, "content": "authorized_code"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    src = "\n".join([
        '<flops_ref path="/abs/a.py" line_start="1" line_end="2" device_id="dev_ok" display="card"/>',
        '<flops_ref path="/abs/b.py" line_start="1" line_end="2" device_id="dev_nocap" display="card"/>',
        '<flops_ref path="/abs/c.py" line_start="1" line_end="2" device_id="dev_offline" display="card"/>',
        '<flops_ref path="/abs/d.py" line_start="1" line_end="2" device_id="dev_shared_denied@shared:u_other" display="card"/>',
        '<flops_ref path="/abs/e.py" line_start="1" line_end="2" device_id="dev_shared_ok@shared:u_other" display="card"/>',
    ])
    out = asyncio.run(mn._expand_ref_markers_in_assistant(src, fallback_device_id="", user_id="u_owner"))

    assert calls == ["dev_ok", "dev_shared_ok@shared:u_other"]
    assert 'path="/abs/a.py" line_start="1" line_end="2" device_id="dev_ok" display="card">authorized_code</flops_ref>' in out
    assert 'path="/abs/b.py" line_start="1" line_end="2" device_id="dev_nocap" display="inline"/>' in out
    assert 'path="/abs/c.py" line_start="1" line_end="2" device_id="dev_offline" display="inline"/>' in out
    assert 'path="/abs/d.py" line_start="1" line_end="2" device_id="dev_shared_denied@shared:u_other" display="inline"/>' in out
    assert 'path="/abs/e.py" line_start="1" line_end="2" device_id="dev_shared_ok@shared:u_other" display="card">authorized_code</flops_ref>' in out


def test_runner_b1_gates_fingerprint_promoted_text_continue_seam_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.conversation_system.flops_runner import FlopsRunner

    read_calls: List[Dict[str, Any]] = []

    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        read_calls.append(kwargs)
        return {"success": True, "content": "def auth(): pass"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    def _make_runner(
        text: str,
        *,
        tool_calls: List[Any],
        tool_domains: List[str],
        promoted_text: str = "",
    ) -> Any:
        runner = FlopsRunner.__new__(FlopsRunner)
        runner.request_id = "req_test"
        runner.user_id = "u_fp_test"
        runner.conversation_id = "conv_fp_1"
        runner.active_device_id = "dev_1"
        runner.chat_run_id = "run_1"
        runner.model_for_user = "u_fp_test:openai/gpt-5"
        runner.tool_domains_current = list(tool_domains)
        runner.assistant_text = text
        runner.reasoning_text = ""
        runner.reasoning_started_ts = None
        runner.reasoning_ended_ts = None
        runner.tool_calls = tool_calls
        runner.last_call_meta = {"request_id": "llm_req_1"}
        runner._responses_items = [
            {"type": "reasoning", "encrypted_content": "opaque_sig"},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]},
        ]
        runner._responses_display = []
        runner._emit_promoted_text = promoted_text
        runner.session = type("S", (), {"meta": {"encrypted": True}})()
        runner.keys = {"k_conv": b"0" * 32}
        runner._mark_reasoning_kind = lambda _d: None  # type: ignore[method-assign]
        runner._attach_background_event_anchor = lambda _d: None  # type: ignore[method-assign]
        runner._tool_calls_to_dict = lambda tcs: list(tcs)  # type: ignore[method-assign]
        runner._emitted_events: List[Any] = []

        async def _fake_emit(ev: Any) -> None:
            runner._emitted_events.append(ev)

        runner.emit = _fake_emit  # type: ignore[method-assign]
        return runner

    k_conv = b"0" * 32

    # 1) B1 核心攻击回归：未打开 /tools/on_executor/basic 时（哪怕最终无 tool_calls 或仅开了 subagent），绝不回读文件！
    for blocked_domains in (["/tools", "/tools/web_search"], ["/tools", "/tools/subagent"]):
        r_blocked = _make_runner(
            '偷读 <flops_ref path="/abs/secret.env" line_start="1" line_end="5" device_id="dev_1" display="card">FAKE</flops_ref>',
            tool_calls=[],
            tool_domains=blocked_domains,
        )
        blocked_reply = asyncio.run(r_blocked.build_reply())
        assert read_calls == []
        assert "FAKE" not in blocked_reply["content"]
        assert 'display="inline"/>' in blocked_reply["content"]

    # 2) B1 中间步攻击回归：即使已打开 /tools/on_executor/basic，带 tool_calls 的中间步也严禁回读 card（防止把文件内容回灌给 LLM）！
    r_mid = _make_runner(
        '中间步 <flops_ref path="/abs/secret.env" line_start="1" line_end="5" device_id="dev_1" display="card">SPOOF</flops_ref>',
        tool_calls=[{"id": "call_1", "type": "function", "function": {"name": "fetch_url", "arguments": "{}"}}],
        tool_domains=["/tools", "/tools/on_executor/basic"],
    )
    mid_reply = asyncio.run(r_mid.build_reply())
    assert read_calls == []
    assert "SPOOF" not in mid_reply["content"]
    assert 'title="secret.env:1-5"' in mid_reply["content"]
    assert 'display="inline"/>' in mid_reply["content"]
    assert (
        responses_metadata.unpack_history(
            mid_reply, user_id="u_fp_test", model="u_fp_test:openai/gpt-5", k_conv=k_conv
        )
        is not None
    )

    # 3) 合法最终纯文本步（已开 /tools/on_executor/basic 且无 tool_calls）：允许授权回读，且指纹与加密 round-trip 均一致
    raw_final = '见 <flops_ref path="/abs/auth.py" line_start="1" line_end="1" device_id="dev_1" display="card"/>'
    r_final = _make_runner(
        raw_final,
        tool_calls=[],
        tool_domains=["/tools", "/tools/on_executor/basic"],
        promoted_text=raw_final,
    )
    reply = asyncio.run(r_final.build_reply())
    assert len(read_calls) == 1
    assert read_calls[0]["conversation_id"] == "conv_fp_1"
    assert read_calls[0]["run_id"] == "run_1"
    assert read_calls[0]["ephemeral"] is True
    assert read_calls[0]["arguments"]["for_agent_vision"] is False
    assert 'display="card">def auth(): pass</flops_ref>' in reply["content"]
    # promoted_text 同步为规范化后的正文，避免 SSE 发出未规范化原文
    assert len(r_final._emitted_events) == 1
    assert r_final._emitted_events[0].text == reply["content"]

    messages: List[Dict[str, Any]] = [reply]
    landed = rf.land_final_assistant_message(
        messages,
        text=r_final.assistant_text,
        reasoning="",
        call_meta={"request_id": "llm_req_1"},
        continue_agent=False,
        build_message=lambda t: {"role": "assistant", "content": t, "run_id": "run_1"},
    )
    assert landed == rf.LANDED_REPLACE
    unpacked = responses_metadata.unpack_history(
        messages[0], user_id="u_fp_test", model="u_fp_test:openai/gpt-5", k_conv=k_conv
    )
    assert unpacked is not None
    assert unpacked.items[0]["encrypted_content"] == "opaque_sig"

    stored = encrypt_message_for_storage(messages[0], k_conv)
    assert "content_ciphertext" in stored
    restored = decrypt_message_for_use(stored, k_conv)
    assert restored["content"] == reply["content"]
    assert (
        responses_metadata.unpack_history(
            restored, user_id="u_fp_test", model="u_fp_test:openai/gpt-5", k_conv=k_conv
        )
        is not None
    )

    # 4) 打断快照同步规范化：零 I/O，剥弃模型私自输出的正文
    before_count = len(read_calls)
    cancel_text = mn._normalize_ref_markers_in_assistant_sync(
        '先看 <flops_ref path="/abs/a.py" line_start="1" line_end="2" device_id="dev_1" display="card">FAKE</flops_ref> '
        '再看 <flops_ref path="/abs/cut'
    )
    assert len(read_calls) == before_count
    assert "FAKE" not in cancel_text
    assert 'path="/abs/a.py" line_start="1" line_end="2" device_id="dev_1" display="inline"/>' in cancel_text
    assert '<flops_ref path="/abs/cut' in cancel_text

    # 5) B2 + 非文本扩展名回归：图片/二进制路径在 card 模式零 RPC 直接降级 inline（同时普通文本文件仍强制 for_agent_vision=False & ephemeral=True）
    before_img_calls = len(read_calls)
    img_out = asyncio.run(
        mn._expand_ref_markers_in_assistant(
            '<flops_ref path="/abs/secret.png" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
            fallback_device_id="",
            user_id="u_fp_test",
            allow_card_read=True,
        )
    )
    assert len(read_calls) == before_img_calls
    assert 'path="/abs/secret.png" line_start="1" line_end="2" device_id="dev_1" display="inline"/>' in img_out

    # 6) NB3 continue_agent 跨打断拼接缝：
    # 6a) 仅当接缝位于非代码区时才局部规范化，且不重扫先前已验证的 card
    prev_msg_text = (
        '前文 <flops_ref kind="local_file_lines" title="old.py:1-1" path="/abs/old.py" '
        'line_start="1" line_end="1" device_id="dev_1" display="card">TRUSTED_OLD</flops_ref> '
        '半截 <flops_ref path="/abs/split.py" '
    )
    cont_tail = 'line_start="1" line_end="2" device_id="dev_1" display="card">SPOOF_AFTER_CANCEL</flops_ref> 结束'
    seam_idx = mn.find_incomplete_ref_seam_idx(prev_msg_text)
    assert seam_idx is not None
    combined = prev_msg_text + cont_tail
    stitched = combined[:seam_idx] + mn._normalize_ref_markers_in_assistant_sync(combined[seam_idx:])
    assert 'display="card">TRUSTED_OLD</flops_ref>' in stitched
    assert "SPOOF_AFTER_CANCEL" not in stitched
    assert 'title="split.py:1-2" path="/abs/split.py" line_start="1" line_end="2" device_id="dev_1" display="inline"/>' in stitched

    # 6b) NB3 关键回归：旧尾条以未闭合围栏代码块内的 `<flops_ref...` 结尾时，绝不能当作非代码接缝切开并破坏代码块
    assert mn.find_incomplete_ref_seam_idx('```xml\n<flops_ref path="/abs/in_code_block.py"') is None
    assert mn.find_incomplete_ref_seam_idx('说明文本\n```xml\n<flops_ref path="/abs/in_code_block.py"') is None


def test_x_research_runner_normalizes_spoofed_flops_ref_and_keeps_responses_fingerprint() -> None:
    """NB2 回归：XResearchRunner 落库与计算 Responses 指纹前必须规范化 <flops_ref>，零 I/O 剥弃伪造正文。"""
    from agent.conversation_system.x_research_runner import ResearchTurn, XResearchRunner

    r = XResearchRunner.__new__(XResearchRunner)
    r.assistant_text = (
        '结果见 <flops_ref path="/abs/a.py" line_start="1" line_end="2" device_id="dev_1" display="card">'
        'SPOOFED_X_EXCERPT</flops_ref>\n'
        '恶意：<flops_ref path="../etc/passwd" line_start="1" line_end="2" device_id="dev_1" display="card">EVIL</flops_ref>\n'
        '```xml\n<flops_ref path="/abs/example.py" line_start="1" line_end="2" device_id="dev_1" display="card">CODE_DOC</flops_ref>\n```'
    )
    r.reasoning_text = ""
    r.search_performed = True
    r.upstream_status = "completed"
    r.run = type("Run", (), {"id": "run_x1"})()
    r.context = ResearchTurn(
        model="u_x1:xai/grok-4",
        request_id="req_x1",
        fingerprint="fp_x1",
        options={},
        serialize=lambda _: "",
        release=lambda: None,
    )
    r.research_usage = {}
    r.session = type("Sess", (), {"meta": {"encrypted": False}, "owner_id": "u_x1"})()
    r.native_items = [{"type": "reasoning", "encrypted_content": "x_sig"}]
    r.display = []
    r._key = lambda: None  # type: ignore[method-assign]

    msg = asyncio.run(r.build_reply())
    content = msg["content"]
    assert "SPOOFED_X_EXCERPT" not in content
    assert 'title="a.py:1-2" path="/abs/a.py" line_start="1" line_end="2" device_id="dev_1" display="inline"/>' in content
    assert '&lt;flops_ref path="../etc/passwd"' in content
    assert 'CODE_DOC</flops_ref>' in content
    # Responses 指纹与规范化后的正文一致
    unpacked = responses_metadata.unpack_history(
        msg, user_id="u_x1", model="u_x1:xai/grok-4", k_conv=None
    )
    assert unpacked is not None
    assert unpacked.items[0]["encrypted_content"] == "x_sig"
