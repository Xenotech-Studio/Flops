"""四型 StreamChunk 适配层：供应商 chunk 的转换口径 + usage 保真。

每条测试走同一条链：构造一串 OpenAI 形状的供应商帧 → 转四型 → 喂框架累积器 →
对**事件序列、正文/思考累积、tool_calls 装配结果**断言。

历史形态：这些断言原先是「等价性对拍」——同一串鸭子帧再直接喂一遍框架的兼容分支
（``_feed_legacy``），要求两边逐项相等。兼容分支已删（``feed`` 只接四型、非法输入抛
``TypeError``），对照组不存在了，故改为对显式期望值断言；期望值本来就写在每条测试里。
"""
import asyncio
from types import SimpleNamespace as SN

from flops_agent.engine.stream import StreamAccumulator
from flops_agent.entities.contracts import (
    FinishStreamChunk,
    ReasoningStreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)

from agent.llm_system.stream_chunks import (
    adapt_litellm_stream,
    openai_chunk_to_stream_chunks,
)
from agent.usage_system.metering import (
    extract_context_cache_stats_from_usage,
    parse_usage_from_chunk_or_response,
)


# ── 鸭子 chunk 构造（与 server_golden_harness._chunk 同形） ───────────────────

def chunk(*, finish_reason=None, usage=None, **delta):
    d = {"content": None, "reasoning_content": None, "tool_calls": None, **delta}
    return SN(choices=[SN(delta=SN(**d), finish_reason=finish_reason, index=0)], usage=usage)


def tc(index=0, id=None, name=None, arguments=None):
    return SN(index=index, id=id, type="function", function=SN(name=name, arguments=arguments))


def usage_only(**fields):
    """末尾单发的 usage 块：choices 为空（OpenAI stream_options.include_usage 口径）。"""
    return SN(choices=[], usage=SN(**fields))


def _drain(acc, chunks):
    out = []
    for c in chunks:
        out += list(acc.feed(c))
    return out


def _convert(duck_frames):
    """供应商帧串 → 四型 → 喂累积器；返回 (四型列表, 事件列表, 累积器)。"""
    typed = []
    for frame in duck_frames:
        typed += openai_chunk_to_stream_chunks(frame)
    acc = StreamAccumulator()
    return typed, _drain(acc, typed), acc


# ── 转换口径：六个形态 ─────────────────────────────────────────────────────

def test_plain_text():
    typed, events, acc = _convert([
        chunk(content=None),                       # role-only 开场空帧
        chunk(content="Hello "),
        chunk(content="world."),
        chunk(finish_reason="stop"),
    ])
    assert [type(e).__name__ for e in events] == ["TextDelta", "TextDelta"]
    assert typed == [
        TextStreamChunk("Hello "), TextStreamChunk("world."),
        FinishStreamChunk(reason="stop", usage=None),
    ]
    assert acc.text == "Hello world." and acc.reasoning == "" and acc.tool_calls() == []
    print("test_plain_text OK")


def test_reasoning():
    typed, events, acc = _convert([
        chunk(reasoning_content="think"),
        chunk(reasoning_content=" more"),
        chunk(content="Answer"),
    ])
    assert [type(e).__name__ for e in events] == ["ReasoningDelta", "ReasoningDelta", "TextDelta"]
    assert typed == [
        ReasoningStreamChunk("think"), ReasoningStreamChunk(" more"), TextStreamChunk("Answer"),
    ]
    assert acc.reasoning == "think more" and acc.text == "Answer"
    print("test_reasoning OK")


def test_reasoning_aliases_are_honored():
    """**有意的行为改变**：``thinking`` / ``reasoning`` 两个别名也转成 ReasoningStreamChunk。

    已删的那条框架兼容分支只认 ``reasoning_content``；litellm 对非一线供应商不归一化，
    供应商发 ``reasoning``（OpenRouter 原生键名）时 ``Delta`` 就只带那个属性 —— 于是
    思考正文整段丢失（既不发 ``ReasoningDelta``、也不落进助手消息）。这里三个别名都要
    转出 ``ReasoningStreamChunk``，正是那个 bug 的修复。
    """
    for alias in ("reasoning_content", "thinking", "reasoning"):
        frame = SN(choices=[SN(delta=SN(content=None, tool_calls=None, **{alias: "think"}),
                               finish_reason=None, index=0)], usage=None)
        typed, events, acc = _convert([frame])
        assert typed == [ReasoningStreamChunk("think")], alias
        assert [type(e).__name__ for e in events] == ["ReasoningDelta"], alias
        assert acc.reasoning == "think", alias

    # 多别名同帧（供应商不会这么发，但别炸）：按 reasoning_content → thinking →
    # reasoning 顺序取首个非空，只发一条
    both = SN(choices=[SN(delta=SN(content=None, tool_calls=None,
                                   reasoning_content=None, thinking="b", reasoning="c"),
                          finish_reason=None, index=0)], usage=None)
    assert openai_chunk_to_stream_chunks(both) == [ReasoningStreamChunk("b")]
    print("test_reasoning_aliases_are_honored OK")


def test_parallel_tool_calls():
    """两路并行调用：name 先到起槽，arguments 分片按槽累加（增量语义）。"""
    typed, events, acc = _convert([
        chunk(tool_calls=[tc(0, "call_a", "get_time", ""), tc(1, "call_b", "get_moon", "")]),
        chunk(tool_calls=[tc(0, None, None, '{"tz"')]),
        chunk(tool_calls=[tc(1, None, None, '{"d"')]),
        chunk(tool_calls=[tc(0, None, None, ':"utc"}')]),
        chunk(tool_calls=[tc(1, None, None, ":1}")]),
        chunk(finish_reason="tool_calls"),
    ])
    assert [type(e).__name__ for e in events] == [
        "ToolCallStarted", "ToolCallStarted",
        "ToolCallArgsDelta", "ToolCallArgsDelta", "ToolCallArgsDelta", "ToolCallArgsDelta",
    ]
    assert typed[0] == ToolCallStreamChunk(index=0, id="call_a", name="get_time")
    assert typed[2] == ToolCallStreamChunk(index=0, arguments_delta='{"tz"')
    calls = acc.tool_calls()
    assert [c.id for c in calls] == ["call_a", "call_b"]
    assert calls[0].function.arguments == '{"tz":"utc"}'
    assert calls[1].function.arguments == '{"d":1}'
    print("test_parallel_tool_calls OK")


def test_text_and_tool_in_one_frame():
    """同帧既有正文又有工具分片：拆成两个 chunk，顺序仍是正文先于工具。"""
    typed, events, _acc = _convert([
        chunk(content="let me check", tool_calls=[tc(0, "call_1", "get_time", "{}")]),
    ])
    assert [type(e).__name__ for e in events] == ["TextDelta", "ToolCallStarted", "ToolCallArgsDelta"]
    assert isinstance(typed[0], TextStreamChunk) and isinstance(typed[1], ToolCallStreamChunk)
    print("test_text_and_tool_in_one_frame OK")


def test_empty_delta_and_missing_usage():
    """空 delta / choices 为空 / usage 缺失：不产出任何 chunk，也不发任何事件。"""
    typed, events, _acc = _convert([
        chunk(),                                   # delta 三字段全 None
        SN(choices=[], usage=None),                # choices 为空的心跳帧
        SN(choices=None, usage=None),              # 连 choices 都没有
    ])
    assert typed == [] and events == []
    assert openai_chunk_to_stream_chunks(chunk()) == []
    assert openai_chunk_to_stream_chunks(SN(choices=[], usage=None)) == []
    assert openai_chunk_to_stream_chunks(SN(choices=None, usage=None)) == []
    assert openai_chunk_to_stream_chunks(None) == []
    print("test_empty_delta_and_missing_usage OK")


def test_id_only_tool_call_still_opens_slot():
    """只带 id、没有 function 的分片：也要转出一条空 chunk 把槽建出来（否则槽位错位）。"""
    typed, events, acc = _convert([
        chunk(tool_calls=[SN(index=3, id="call_z", type="function")]),
    ])
    assert typed == [ToolCallStreamChunk(index=3, id="call_z")]
    assert events == []                             # 没有 name，不发 ToolCallStarted
    assert len(acc.tool_calls()) == 1 and acc.tool_calls()[0].id == "call_z"
    print("test_id_only_tool_call_still_opens_slot OK")


def test_missing_tool_index_falls_back_to_slot_zero():
    typed, _events, _acc = _convert([
        chunk(tool_calls=[SN(index=None, id="c1", type="function",
                             function=SN(name="f", arguments="{}"))]),
    ])
    assert typed[0] == ToolCallStreamChunk(index=0, id="c1", name="f", arguments_delta="{}")
    print("test_missing_tool_index_falls_back_to_slot_zero OK")


# ── 终止帧：finish_reason + usage ────────────────────────────────────────────

def test_finish_chunk_carries_reason_and_usage():
    chunks = openai_chunk_to_stream_chunks(usage_only(
        prompt_tokens=321, completion_tokens=12, total_tokens=333,
    ))
    assert len(chunks) == 1 and isinstance(chunks[0], FinishStreamChunk)
    assert chunks[0].reason is None
    assert chunks[0].usage == {"prompt_tokens": 321, "completion_tokens": 12, "total_tokens": 333}

    # 终止帧同时携带 content delta：正文在前、Finish 在后（Finish 不产事件，不影响时序）
    both = openai_chunk_to_stream_chunks(chunk(content="tail", finish_reason="stop"))
    assert isinstance(both[0], TextStreamChunk) and isinstance(both[1], FinishStreamChunk)
    assert both[1].reason == "stop"

    # 空串 finish_reason 不算终止（与产品层 ``if fr:`` 同判据）
    assert openai_chunk_to_stream_chunks(chunk(finish_reason="")) == []
    print("test_finish_chunk_carries_reason_and_usage OK")


def test_usage_on_choice_is_picked_up():
    """少数路由把 usage 挂在 choices[0] 上 —— 与 parse_usage_from_chunk_or_response 同口径。"""
    raw = SN(choices=[SN(delta=SN(content=None), finish_reason=None,
                         usage=SN(prompt_tokens=7, completion_tokens=3, total_tokens=10))],
             usage=None)
    chunks = openai_chunk_to_stream_chunks(raw)
    assert len(chunks) == 1 and isinstance(chunks[0], FinishStreamChunk)
    assert parse_usage_from_chunk_or_response({"usage": chunks[0].usage}) == \
        parse_usage_from_chunk_or_response(raw)
    print("test_usage_on_choice_is_picked_up OK")


def test_usage_shapes_round_trip():
    """三种 usage 形态（dict / pydantic / 裸对象）转成 dict 后，两个下游解析口径不变。"""
    from litellm.types.utils import Usage

    cases = [
        SN(prompt_tokens=100, completion_tokens=20, total_tokens=120),
        Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
        {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    ]
    for raw in cases:
        chunks = openai_chunk_to_stream_chunks(SN(choices=[], usage=raw))
        assert len(chunks) == 1, f"{type(raw).__name__}: expected one finish chunk"
        converted = chunks[0].usage
        assert parse_usage_from_chunk_or_response({"usage": converted}) == \
            {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}, type(raw).__name__
        assert extract_context_cache_stats_from_usage(converted) == \
            extract_context_cache_stats_from_usage(raw), type(raw).__name__
    print("test_usage_shapes_round_trip OK")


def test_cache_stats_survive_conversion():
    """prompt_tokens_details（DashScope 缓存命中）不能在 dict 化时丢。"""
    from litellm.types.utils import PromptTokensDetailsWrapper, Usage

    raw = Usage(prompt_tokens=1000, completion_tokens=10, total_tokens=1010,
                prompt_tokens_details=PromptTokensDetailsWrapper(cached_tokens=768))
    chunks = openai_chunk_to_stream_chunks(SN(choices=[], usage=raw))
    stats = extract_context_cache_stats_from_usage(chunks[0].usage)
    assert stats["cached_tokens"] == 768, stats
    assert stats == extract_context_cache_stats_from_usage(raw)

    # 裸对象（无 model_dump）走按名抓取，缓存字段同样带出来
    bare = SN(prompt_tokens=1000, completion_tokens=10, total_tokens=1010,
              prompt_tokens_details={"cached_tokens": 768})
    bare_chunks = openai_chunk_to_stream_chunks(SN(choices=[], usage=bare))
    assert extract_context_cache_stats_from_usage(bare_chunks[0].usage)["cached_tokens"] == 768
    print("test_cache_stats_survive_conversion OK")


# ── 真 litellm 对象形状 ─────────────────────────────────────────────────────

def test_real_litellm_chunk_shape():
    from litellm.types.utils import (
        ChatCompletionDeltaToolCall, Delta, Function, ModelResponseStream, StreamingChoices,
    )

    frame = ModelResponseStream(
        id="chatcmpl-x", created=0, model="m",
        choices=[StreamingChoices(
            index=0,
            delta=Delta(role="assistant", content="hi", tool_calls=[ChatCompletionDeltaToolCall(
                index=0, id="c1", type="function", function=Function(name="f", arguments=""),
            )]),
            finish_reason=None,
        )],
    )
    typed = openai_chunk_to_stream_chunks(frame)
    assert typed[0] == TextStreamChunk("hi")
    assert typed[1] == ToolCallStreamChunk(index=0, id="c1", name="f")
    print("test_real_litellm_chunk_shape OK")


# ── 流包装 ─────────────────────────────────────────────────────────────────

def test_adapt_stream_flattens_and_propagates():
    async def _src(frames):
        for f in frames:
            yield f

    async def _run():
        got = []
        async for c in adapt_litellm_stream(_src([
            chunk(content="a", tool_calls=[tc(0, "c1", "f", "{}")]),
            usage_only(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        ])):
            got.append(c)
        return got

    got = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(_run())
    assert [type(c).__name__ for c in got] == [
        "TextStreamChunk", "ToolCallStreamChunk", "FinishStreamChunk",
    ]

    class Boom(RuntimeError):
        pass

    async def _failing():
        yield chunk(content="partial")
        raise Boom("mid-stream")

    async def _run_fail():
        seen = 0
        try:
            async for _ in adapt_litellm_stream(_failing()):
                seen += 1
        except Boom:
            return seen
        raise AssertionError("exception was swallowed")

    assert asyncio.get_event_loop_policy().new_event_loop().run_until_complete(_run_fail()) == 1
    print("test_adapt_stream_flattens_and_propagates OK")


_TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
if __name__ == "__main__":
    for t in _TESTS:
        t()
    print(f"\nALL {len(_TESTS)} STREAM-CHUNK-ADAPTER TESTS PASSED")
