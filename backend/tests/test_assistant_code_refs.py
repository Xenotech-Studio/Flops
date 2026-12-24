"""Tests for unified <flops_ref .../> assistant code refs, security, concurrency, and runner integration."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List

import pytest

from agent.conversation_system import message_normalize as mn
from agent.conversation_system import run_finalize as rf
from agent.conversation_system.message_crypto import decrypt_message_for_use, encrypt_message_for_storage
from agent.llm_system import responses_metadata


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


def test_model_copied_canonical_attrs_overwrites_spoofed_title_and_discards_body(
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
    out = asyncio.run(mn._expand_ref_markers_in_assistant(src, fallback_device_id="", user_id="u_test"))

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
    # 仅 card 模式触发一次回读，inline 不读文件
    assert len(calls) == 1
    assert calls[0]["user_id"] == "u_test"
    assert calls[0]["device_id"] == "dev_1"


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


def test_code_blocks_and_inline_code_are_never_converted(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Dict[str, Any]] = []

    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs)
        return {"success": True, "content": "x"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    src = (
        '示例：`<flops_ref path="/abs/a.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>` 与 '
        '`` `<flops_ref path="/abs/b.py" line_start="3" line_end="4" device_id="dev_1"/>` `` 和 '
        '`[[ref:/abs/c.py:1-2:dev_1:card]]`\n\n'
        '```xml\n'
        '<flops_ref path="/abs/fenced1.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>\n'
        '[[ref:/abs/fenced2.py:1-2:dev_1:card]]\n'
        '```\n\n'
        '~~~markdown\n'
        '<flops_ref path="/abs/tilde.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>\n'
        '~~~\n\n'
        '真实引用：<flops_ref path="/abs/real.py" line_start="5" line_end="6" device_id="dev_1"/>\n\n'
        '```text\n'
        '<flops_ref path="/abs/unclosed_fence.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>'
    )
    out = asyncio.run(mn._expand_ref_markers_in_assistant(src, fallback_device_id="", user_id="u_test"))

    assert calls == []
    assert '`<flops_ref path="/abs/a.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>`' in out
    assert '`` `<flops_ref path="/abs/b.py" line_start="3" line_end="4" device_id="dev_1"/>` ``' in out
    assert '`[[ref:/abs/c.py:1-2:dev_1:card]]`' in out
    assert '<flops_ref path="/abs/fenced1.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>' in out
    assert '[[ref:/abs/fenced2.py:1-2:dev_1:card]]' in out
    assert '<flops_ref path="/abs/tilde.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>' in out
    assert '<flops_ref path="/abs/unclosed_fence.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>' in out
    assert (
        '真实引用：<flops_ref kind="local_file_lines" title="real.py:5-6" path="/abs/real.py" '
        'line_start="5" line_end="6" device_id="dev_1" display="inline"/>'
    ) in out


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


def test_card_read_concurrency_dedup_limit_cap_and_excerpt_sanitization(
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
        if path == "/abs/denied.py":
            return {"success": False, "error": "Executor is not available"}
        return {"success": True, "content": f"body:{path}"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    src = "\n".join([
        '<flops_ref path="/abs/f1.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/f1.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',  # 重复应去重
        '<flops_ref path="/abs/self.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/big.py" line_start="1" line_end="5000" device_id="dev_1" display="card"/>',
        '<flops_ref path="/abs/denied.py" line_start="1" line_end="2" device_id="dev_1" display="card"/>',
    ])

    t0 = time.perf_counter()
    out = asyncio.run(mn._expand_ref_markers_in_assistant(src, fallback_device_id="", user_id="u_test"))
    elapsed = time.perf_counter() - t0

    # 4 个唯一 card 并发执行（单次 50ms），显著快于 4*50ms 串行
    assert len(calls) == 4
    assert elapsed < 0.16
    # big.py 请求 5000 行，RPC limit 被收口到 _MAX_CARD_LINES + 1 = 11
    big_call = next(c for c in calls if c["arguments"]["path"] == "/abs/big.py")
    assert big_call["arguments"]["limit"] == 11
    assert "共 5000 行（截断于 10 行）" in out
    # self.py 内嵌标签已隔离且导航尾注已剥除
    assert "<\u200bflops_ref" in out
    assert "<\u200b/flops_ref>" in out
    assert "[本次到第 2 行" not in out
    # denied.py 优雅退化为 inline pill
    assert 'path="/abs/denied.py" line_start="1" line_end="2" device_id="dev_1" display="inline"/>' in out
    # 重复 f1.py 两处都复用同一次读取结果
    assert out.count('display="card">body:/abs/f1.py</flops_ref>') == 2


def test_card_read_per_message_cap_degrades_excess_to_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[str] = []

    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs["arguments"]["path"])
        return {"success": True, "content": "ok"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    total = mn._MAX_CARD_READS_PER_MESSAGE + 2
    src = "\n".join(
        f'<flops_ref path="/abs/f{i}.py" line_start="1" line_end="1" device_id="dev_1" display="card"/>'
        for i in range(total)
    )
    out = asyncio.run(mn._expand_ref_markers_in_assistant(src, fallback_device_id="", user_id="u_test"))

    assert len(calls) == mn._MAX_CARD_READS_PER_MESSAGE
    assert out.count('display="card">ok</flops_ref>') == mn._MAX_CARD_READS_PER_MESSAGE
    assert out.count('display="inline"/>') == 2


def test_runner_build_reply_tool_step_fingerprint_continue_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.conversation_system.flops_runner import FlopsRunner

    read_calls: List[Dict[str, Any]] = []

    async def fake_read(**kwargs: Any) -> Dict[str, Any]:
        read_calls.append(kwargs)
        return {"success": True, "content": "def auth(): pass"}

    monkeypatch.setattr(mn, "_send_run_tool_and_wait_stream", fake_read)

    def _make_runner(text: str, *, tool_calls: List[Any]) -> Any:
        runner = FlopsRunner.__new__(FlopsRunner)
        runner.request_id = "req_test"
        runner.user_id = "u_fp_test"
        runner.active_device_id = "dev_1"
        runner.chat_run_id = "run_1"
        runner.model_for_user = "u_fp_test:openai/gpt-5"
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
        runner._emit_promoted_text = ""
        runner.session = type("S", (), {"meta": {"encrypted": True}})()
        runner.keys = {"k_conv": b"0" * 32}
        runner._mark_reasoning_kind = lambda _d: None  # type: ignore[method-assign]
        runner._attach_background_event_anchor = lambda _d: None  # type: ignore[method-assign]
        runner._tool_calls_to_dict = lambda tcs: list(tcs)  # type: ignore[method-assign]
        return runner

    # 1) 最终纯文本步：规范化先于 pack_history，落位后指纹依然匹配
    k_conv = b"0" * 32
    r_final = _make_runner(
        '见 <flops_ref path="/abs/auth.py" line_start="1" line_end="1" device_id="dev_1" display="card"/>',
        tool_calls=[],
    )
    reply = asyncio.run(r_final.build_reply())
    assert len(read_calls) == 1
    assert 'display="card">def auth(): pass</flops_ref>' in reply["content"]
    assert r_final.assistant_text == reply["content"]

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

    # 2) 中间带 tool_calls 的步也一并规范化并保留指纹
    r_mid = _make_runner(
        '准备修改 <flops_ref path="/abs/mid.py" line_start="3" line_end="4" device_id="dev_1"/>',
        tool_calls=[{"id": "call_1", "type": "function", "function": {"name": "local_read_file", "arguments": "{}"}}],
    )
    mid_reply = asyncio.run(r_mid.build_reply())
    assert 'title="mid.py:3-4"' in mid_reply["content"]
    assert (
        responses_metadata.unpack_history(
            mid_reply, user_id="u_fp_test", model="u_fp_test:openai/gpt-5", k_conv=k_conv
        )
        is not None
    )

    # 3) 加密存储与授权解密 round-trip 保持一致且指纹有效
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

    # 4) continue_agent (LANDED_CONCAT) 不重扫前半段已落库 card 快照，仅拼接新规范化后缀
    existing_prefix = (
        '<flops_ref kind="local_file_lines" title="old.py:1-1" path="/abs/old.py" '
        'line_start="1" line_end="1" device_id="dev_offline" display="card">OLD_SNAPSHOT</flops_ref>'
    )
    cont_msgs: List[Dict[str, Any]] = [{"role": "assistant", "content": existing_prefix, "run_id": "run_1"}]
    r_cont = _make_runner(
        '\n续写 <flops_ref path="/abs/new.py" line_start="2" line_end="2" device_id="dev_1"/>',
        tool_calls=[],
    )
    asyncio.run(r_cont.build_reply())
    landed_cont = rf.land_final_assistant_message(
        cont_msgs,
        text=r_cont.assistant_text,
        reasoning="",
        call_meta=None,
        continue_agent=True,
        build_message=lambda t: {"role": "assistant", "content": t, "run_id": "run_1"},
    )
    assert landed_cont == rf.LANDED_CONCAT
    assert "OLD_SNAPSHOT" in cont_msgs[0]["content"]
    assert 'title="new.py:2-2"' in cont_msgs[0]["content"]

    # 5) 打断快照同步规范化：零 I/O，剥弃模型私自输出的正文，不误解析未闭合尾段
    before_count = len(read_calls)
    cancel_text = mn._normalize_ref_markers_in_assistant_sync(
        '先看 <flops_ref path="/abs/a.py" line_start="1" line_end="2" device_id="dev_1" display="card">FAKE</flops_ref> '
        '再看 <flops_ref path="/abs/cut'
    )
    assert len(read_calls) == before_count
    assert "FAKE" not in cancel_text
    assert 'path="/abs/a.py" line_start="1" line_end="2" device_id="dev_1" display="inline"/>' in cancel_text
    assert '<flops_ref path="/abs/cut' in cancel_text
