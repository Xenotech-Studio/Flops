"""LLM 流式中途失败自动重试的契约单测（Issue #6）。

用可脚本化的假 LLM（第 N 次调用产出部分 chunk 后在流中途抛异常）逐条验证：

1. 可重试异常 → 退避后整步重发 → run DONE，事件流含 ``LLMStreamRetrying``，
   正文完整、assistant 消息只落库一份；
2. 不可重试异常（如 400）→ 立即 FAILED，LLM 只调一次；
3. 连续失败耗尽 ``max_attempts`` → FAILED，LLM 恰好调 max_attempts 次；
4. 未配置策略（默认）→ 维持旧行为：失败即终止；
5. 生产 runner（FlopsRunner）真的走框架重试 —— 它曾整个覆写 stream_llm 把重试吃掉，
   而 1-4 全驱动裸 Runner 故一路全绿。

不碰网络与数据库。
"""
import asyncio
import pytest
import os
import sys
import types
from types import SimpleNamespace as SN

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent import (  # noqa: E402
    Query,
    RunStatus,
    Runtime,
    Session,
)
from flops_agent.engine.runtime import LLMStreamRetryPolicy  # noqa: E402
from flops_agent.entities import events as ev  # noqa: E402
from flops_agent.entities.contracts import ProviderStreamChunk  # noqa: E402

from conftest import finish_chunk, reasoning_chunk, text_chunk, tool_chunk  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _StreamBroken(Exception):
    """模拟流中途断开；status_code 供重试分类器识别。"""

    def __init__(self, status_code: int = 503):
        super().__init__(f"stream broken ({status_code})")
        self.status_code = status_code


class _ContextOverflow(RuntimeError):
    status_code = 400
    body = {"error": {"type": "invalid_request_error", "code": "context_length_exceeded"}}

    def __init__(self):
        super().__init__("provider rejected request")


class ScriptedLLM:
    """第 i 次调用回放 scripts[i] = (chunk 列表, 流末尾抛出的异常或 None)。

    脚本耗尽后的调用回放 ``([], None)``（空流，正常收束）—— 防止测试意外多调。
    """

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.calls = 0

    async def acompletion(self, **kw):
        script = self.scripts[self.calls] if self.calls < len(self.scripts) else ([], None)
        self.calls += 1

        async def gen():
            for c in script[0]:
                yield c
            if script[1] is not None:
                raise script[1]
        return gen()


def _drive(runtime, text="hi"):
    """跑完一轮，返回 (run, events, session)。"""

    async def go():
        session = Session("s1")
        run = runtime.start(session, Query.text(text))
        events = []
        async for delivery in run:
            events.append(delivery.event)
        return run, events, session

    return asyncio.new_event_loop().run_until_complete(go())


def _policy(**kw):
    kw.setdefault("backoffs", (0, 0))          # 测试不睡
    return LLMStreamRetryPolicy(**kw)


def test_midstream_retry_completes():
    """503 类中途断开 → 整步重发 → DONE；半截内容被丢弃重产，不重复落库。"""
    llm = ScriptedLLM(
        ([text_chunk("你")], _StreamBroken(503)),
        ([text_chunk("你好"), text_chunk("世界")], None),
    )
    runtime = Runtime(llm=llm, llm_stream_retry=_policy(max_attempts=3))
    run, events, session = _drive(runtime)

    assert run.status is RunStatus.DONE
    assert llm.calls == 2
    retries = [e for e in events if isinstance(e, ev.LLMStreamRetrying)]
    assert len(retries) == 1
    assert retries[0].attempt == 1
    assert retries[0].max_attempts == 3
    assert retries[0].partial_len == 1         # 失败前已投递「你」一个字
    assert retries[0].exc_type == "_StreamBroken"
    # 半截先投递、复位后整步重产 —— 客户端视角的流就是这么长的
    text = "".join(e.text for e in events if isinstance(e, ev.TextDelta))
    assert text == "你你好世界"
    # assistant 消息只落库一份，内容是重发后的完整版
    assistants = [m for m in session.messages if m.get("role") == "assistant"]
    assert len(assistants) == 1
    assert assistants[0]["content"] == "你好世界"


def test_non_retriable_fails_fast():
    """400 类中途断开 → 不可重试 → 立即 FAILED，LLM 只调一次。"""
    llm = ScriptedLLM(([text_chunk("x")], _StreamBroken(400)))
    runtime = Runtime(llm=llm, llm_stream_retry=_policy(max_attempts=3))
    run, events, _ = _drive(runtime)

    assert run.status is RunStatus.FAILED
    assert llm.calls == 1
    assert not [e for e in events if isinstance(e, ev.LLMStreamRetrying)]


def test_attempts_exhausted_fails():
    """连续中途断开 → 耗尽 max_attempts → FAILED，恰好调 max_attempts 次。"""
    broken = ([text_chunk("x")], _StreamBroken(503))
    llm = ScriptedLLM(broken, broken, broken)
    runtime = Runtime(llm=llm, llm_stream_retry=_policy(max_attempts=3))
    run, events, _ = _drive(runtime)

    assert run.status is RunStatus.FAILED
    assert llm.calls == 3
    retries = [e for e in events if isinstance(e, ev.LLMStreamRetrying)]
    assert [r.attempt for r in retries] == [1, 2]


def test_no_policy_keeps_old_behavior():
    """未配置策略（默认）→ 维持旧行为：中途失败即终止，不重试。"""
    llm = ScriptedLLM(([text_chunk("你")], _StreamBroken(503)))
    runtime = Runtime(llm=llm)
    run, events, _ = _drive(runtime)

    assert run.status is RunStatus.FAILED
    assert llm.calls == 1
    assert not [e for e in events if isinstance(e, ev.LLMStreamRetrying)]


def test_cancelled_error_never_retried():
    """CancelledError 不重试（kernel 契约：原样上抛，取消收尾归调用侧 orchestration）。

    不在 run 迭代层断言「上抛」—— drive 被 CancelledError 打穿时 run 不落终态、
    订阅端会挂住，那正是 orchestration 要接管的形态；这里直接锁死分类器口径。
    """
    policy = _policy(max_attempts=3)
    assert policy.retriable(asyncio.CancelledError()) is False


# ─────────────────────────────────────────────────────────────────────────────
#  生产路径（FlopsRunner）：重试编排必须真的跑到
#
#  上面的用例全驱动裸 Runner —— 而生产挂的是 FlopsRunner。它曾整个覆写
#  stream_llm（无重试的老实现），于是框架的重试循环一次都没执行过：契约测试全绿，
#  线上照样一断就失败。这一节直接驱动 FlopsRunner。
# ─────────────────────────────────────────────────────────────────────────────
import json  # noqa: E402

from flops_agent.engine.runner import Runner  # noqa: E402
from flops_agent.wire import to_sse  # noqa: E402




def _mk_flops_runner(llm, policy=None):
    """裸 FlopsRunner（绕过 __init__，同 test_flops_agent_hooks 的手法）+ 捕获式
    emit：只驱动 stream_llm 这一段，不触 DB / 网络。返回 (runner, emitted)。"""
    from agent.conversation_system.flops_runner import FlopsRunner

    r = FlopsRunner.__new__(FlopsRunner)
    r.scratch = {}
    r.reply_rescue = None
    r.reply_rescue_attempts = 0
    r._init_chat_state()
    r.request_id = "r1"
    r.step = 0
    r.runtime = SN(llm=llm, llm_stream_retry=policy)
    r.run = SN(stop_requested=False)
    emitted = []

    async def _emit(item):
        emitted.append(item)

    async def _build_request():
        return {"messages": [{"role": "user", "content": "hi"}], "stream": True}

    r.emit = _emit
    r.build_request = _build_request
    return r, emitted


def test_flops_runner_uses_kernel_stream_llm():
    """产品 runner 不得覆写 stream_llm / consume_stream —— 覆写即把框架重试整个吃掉（回归护栏）。"""
    from agent.conversation_system.flops_runner import FlopsRunner

    assert FlopsRunner.stream_llm is Runner.stream_llm
    assert FlopsRunner.consume_stream is Runner.consume_stream


def test_flops_runner_retries_midstream_drop():
    """生产 runner 走框架重试：整步重发 + llm_retrying 帧 + 正文取重发后的完整版。"""
    llm = ScriptedLLM(
        ([text_chunk("你")], _StreamBroken(503)),
        ([text_chunk("你好"), text_chunk("世界")], None),
    )
    r, emitted = _mk_flops_runner(llm, _policy(max_attempts=3))

    assert _run(r.stream_llm()) is True
    assert llm.calls == 2
    retries = [e for e in emitted if isinstance(e, ev.LLMStreamRetrying)]
    assert len(retries) == 1
    assert retries[0].attempt == 1 and retries[0].partial_len == 1
    # 客户端拿到的就是 llm_retrying 帧
    assert '"llm_retrying"' in to_sse(retries[0])
    # 框架落位 + 活体累积器都只剩重发后的完整正文（半截「你」已被复位丢弃——
    # 框架 stream_llm 每次重试都换新 StreamAccumulator，不需要产品层另外复位）。
    assert r.assistant_text == "你好世界"
    assert r.stream_acc is not None and r.stream_acc.text == "你好世界"


def _stub_provider_overflow_recovery(r, outcome="ok:generation=2"):
    calls = []

    async def force(self):
        calls.append("force")
        return outcome

    async def rebuild(self, **kwargs):
        calls.append(("rebuild", kwargs))
        return {"messages": [{"role": "user", "content": "compacted-wire"}], "stream": True}

    r._force_compaction_after_provider_overflow = types.MethodType(force, r)
    r._build_completion_kw = types.MethodType(rebuild, r)
    return calls


def test_provider_overflow_before_output_forces_once_rebuilds_and_resends():
    llm = ScriptedLLM(([], _ContextOverflow()), ([text_chunk("完成")], None))
    r, _events = _mk_flops_runner(llm, _policy(max_attempts=3))
    calls = _stub_provider_overflow_recovery(r)

    assert _run(r.stream_llm()) is True
    assert llm.calls == 2
    assert calls == [
        "force",
        ("rebuild", {"backfill": True, "compaction_retry": False, "context_prepared": True}),
    ]
    assert r._context_overflow_recovery_attempted is True
    assert r._context_overflow_recovery_status == "retried"
    assert r.assistant_text == "完成"


@pytest.mark.parametrize("chunks", [
    [text_chunk("已输出")],
    [tool_chunk("read_file", cid="call-overflow", args='{"path":"/tmp/a"}')],
    [ProviderStreamChunk("hosted_tool", {"id": "remote-search"}, True)],
])
def test_provider_overflow_after_output_or_tool_evidence_never_replays(chunks):
    llm = ScriptedLLM((chunks, _ContextOverflow()))
    r, _events = _mk_flops_runner(llm, _policy(max_attempts=3))
    calls = _stub_provider_overflow_recovery(r)

    with pytest.raises(_ContextOverflow) as raised:
        _run(r.stream_llm())

    assert llm.calls == 1
    assert calls == []
    assert r._context_overflow_recovery_status == "unsafe_after_output"
    message = r.describe_error(raised.value)
    assert "避免重复执行" in message and "立刻压缩" in message


def test_provider_overflow_compaction_refusal_does_not_resend_or_loop():
    llm = ScriptedLLM(([], _ContextOverflow()))
    r, _events = _mk_flops_runner(llm, _policy(max_attempts=3))
    calls = _stub_provider_overflow_recovery(r, "skip:summary_segment_indivisible")

    with pytest.raises(_ContextOverflow) as raised:
        _run(r.stream_llm())

    assert llm.calls == 1 and calls == ["force"]
    assert r._context_overflow_recovery_status == "compaction_failed"
    message = r.describe_error(raised.value)
    assert "自动压缩未能完成" in message and "立刻压缩" in message


def test_provider_overflow_after_successful_recovery_stops_after_one_resend():
    llm = ScriptedLLM(([], _ContextOverflow()), ([], _ContextOverflow()))
    r, _events = _mk_flops_runner(llm, _policy(max_attempts=3))
    calls = _stub_provider_overflow_recovery(r)

    with pytest.raises(_ContextOverflow) as raised:
        _run(r.stream_llm())

    assert llm.calls == 2
    assert calls[0] == "force" and sum(item == "force" for item in calls) == 1
    message = r.describe_error(raised.value)
    assert "已自动压缩并重试一次" in message and "不会继续重复调用" in message


@pytest.mark.parametrize("exc", [
    _StreamBroken(429),
    _StreamBroken(500),
    TimeoutError("read timeout"),
])
def test_non_context_provider_failures_never_trigger_compaction(exc):
    llm = ScriptedLLM(([], exc))
    r, _events = _mk_flops_runner(llm, None)
    calls = _stub_provider_overflow_recovery(r)

    with pytest.raises(type(exc)):
        _run(r.stream_llm())

    assert llm.calls == 1 and calls == []


def test_cancelled_provider_call_never_triggers_context_compaction():
    llm = ScriptedLLM(([], asyncio.CancelledError()))
    r, _events = _mk_flops_runner(llm, _policy(max_attempts=3))
    calls = _stub_provider_overflow_recovery(r)

    async def go():
        try:
            await r.stream_llm()
        finally:
            await r._stop_prefill_progress()

    with pytest.raises(asyncio.CancelledError):
        _run(go())

    assert llm.calls == 1 and calls == []


def test_flops_runner_retry_resets_dirty_state():
    """重发前复位思考文本与半截 tool_call 分片：否则思考重复拼接、参数拼成非法 JSON。"""
    llm = ScriptedLLM(
        (
            [
                reasoning_chunk("先想"),
                tool_chunk("read_file", cid="call_1", args='{"path":"/a'),
            ],
            _StreamBroken(503),
        ),
        (
            [
                reasoning_chunk("先想一下"),
                tool_chunk("read_file", cid="call_1", args='{"path":"/a.txt"}'),
                text_chunk("好了"),
            ],
            None,
        ),
    )
    r, _emitted = _mk_flops_runner(llm, _policy(max_attempts=3))
    tts = SN(aborted=False, fed=[])
    tts.abort = lambda: setattr(tts, "aborted", True)
    tts.feed = lambda t: tts.fed.append(t)
    r.tts_synth = tts

    assert _run(r.stream_llm()) is True
    assert llm.calls == 2
    assert r.reasoning_text == "先想一下"          # 不是「先想先想一下」
    assert r.assistant_text == "好了"
    tool_calls = r.tool_calls
    assert len(tool_calls) == 1
    assert tool_calls[0].function.name == "read_file"          # 不是「read_fileread_file」
    assert json.loads(tool_calls[0].function.arguments) == {"path": "/a.txt"}
    # TTS：半截音频作废（abort + 卸下合成器），重发的正文不再喂给它
    assert tts.aborted is True and r.tts_synth is None and tts.fed == []


@pytest.mark.parametrize("chunks", [
    [],                                                       # 空流
    [finish_chunk(usage={"prompt_tokens": 321, "completion_tokens": 0, "total_tokens": 321})],
    [finish_chunk("stop")],                                   # 只有终止帧、零实质输出
])
def test_flops_runner_empty_response_is_an_error(chunks, caplog):
    from agent.llm_system.stream_diagnostics import EmptyLLMResponseError

    llm = ScriptedLLM((chunks, None))
    r, _ = _mk_flops_runner(llm, _policy())
    with pytest.raises(EmptyLLMResponseError, match="诊断请求 ID：r1"):
        _run(r.stream_llm())
    assert llm.calls == 1  # Deterministic empty responses must not become an endless retry.
    assert "LLM_STEP_END" in caplog.text and '"empty": true' in caplog.text
    assert r._prefill_progress_task is None


def test_flops_runner_reasoning_only_still_reaches_rescue():
    r, _ = _mk_flops_runner(ScriptedLLM(([reasoning_chunk("thinking")], None)))
    assert _run(r.stream_llm()) is True
    assert r.reasoning_text == "thinking"
