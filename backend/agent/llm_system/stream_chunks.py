"""OpenAI 兼容 chunk（``chat.completion.chunk``）→ 框架声明的四型 ``StreamChunk``。

框架的 LLM seam（``flops_agent.seams.llm_client.LLMStreamClient``）声明
``acompletion`` 返回 ``AsyncIterator[StreamChunk]``，四型即 ``TextStreamChunk`` /
``ReasoningStreamChunk`` / ``ToolCallStreamChunk`` / ``FinishStreamChunk``。但 litellm
回的是 OpenAI 鸭子对象（``chunk.choices[0].delta`` + ``chunk.usage``）。本模块把转换
收敛到 seam 边界上一处：

- ``openai_chunk_to_stream_chunks``：一帧 OpenAI 形状的 chunk → 0..N 个四型 chunk。
  对象（litellm 的 pydantic 模型）与 dict（SIWC 协议转换层 ``iter_chat_chunks`` 的
  口径）同一套取值，故两条后端共用这一个转换核；
- ``adapt_litellm_stream``：把整条 litellm 流包成四型流（异常原样上抛，含
  ``CancelledError``）。SIWC 后端自己就产四型，不经这一层。

**一帧可以拆出多个 chunk**（同时带正文、思考、若干并行工具分片、终止信息），产出顺序
刻意与框架 ``StreamAccumulator`` 兼容分支一致：正文 → 思考 → 工具分片（按供应商给的
顺序）→ 终止帧。``FinishStreamChunk`` 不产出任何事件，排在最后不影响事件时序。

思考字段认 ``INBOUND_REASONING_ALIASES`` 全部三个键（``reasoning_content`` /
``thinking`` / ``reasoning``），而框架那条兼容分支只认 ``reasoning_content``：litellm 对
非一线供应商不做归一化，供应商发 ``reasoning``（OpenRouter 原生键名）或 ``thinking``
时 ``Delta`` 就只带那个属性 —— 于是思考正文整段丢失（既不发 ``ReasoningDelta``、也不
落进助手消息的 ``reasoning_content``，只剩产品层一个计时打点）。这里补认是修这个 bug，
**是一处有意的行为改变**：这类供应商的回合从此会多出 ``ReasoningDelta`` 帧、思考正文
进历史、并按 ``reasoning_history_policy_for_model`` 参与 wire 回放。

空 tool_call 条目刻意**不**过滤：供应商发来一条只有 ``index`` 的分片时，兼容分支也会
``setdefault`` 建槽（于是 ``tool_calls()`` 里多一个空槽），四型照样发一条空的
``ToolCallStreamChunk`` 把这个槽建出来。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any, AsyncIterator, Dict, List, Optional, cast

import httpx
from openai._streaming import SSEDecoder  # pyright: ignore[reportPrivateImportUsage]

from agent.llm_system.reasoning_wire import INBOUND_REASONING_ALIASES
from agent.llm_system.stream_lifetime import ClosingStream
from flops_agent.entities.contracts import (
    FinishStreamChunk,
    ProviderStreamChunk,
    JSONMapping,
    ReasoningStreamChunk,
    StreamChunk,
    TextStreamChunk,
    ToolCallStreamChunk,
)

@dataclass(frozen=True)
class ReasoningEvidenceFinishChunk(FinishStreamChunk):
    """Terminal evidence only; a normal FinishStreamChunk to framework consumers.

    Counts describe upstream summary / encrypted reasoning, never the hidden text
    or a locally encrypted transcript. No encrypted blob crosses this seam.
    """
    reasoning_summary_chars: int = 0
    encrypted_content_chars: int = 0
    response_diagnostics: Dict[str, Any] = field(default_factory=lambda: dict[str, Any](), repr=False)


@dataclass(frozen=True)
class ResponsesStateFinishChunk(ReasoningEvidenceFinishChunk):
    """Optional native items, retained by the product only in encrypted history.

    repr=False prevents accidental opaque-state logging; never pass these to UI.
    """
    output_items: Any = field(default_factory=tuple, repr=False)


#: ``usage`` 既不是 dict 也没有 ``model_dump()`` 时，按名抓取的字段（供应商口径并集：
#: OpenAI/litellm 的 ``*_tokens``、Anthropic 口径的 ``input/output_tokens``、
#: 以及缓存读写计数）。顺序只影响 dict 的键序，不影响取值。
_USAGE_SCRAPE_KEYS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "input_tokens",
    "output_tokens",
    "prompt_tokens_details",
    "input_tokens_details",
    "prompt_cache_hit_tokens",
    "completion_tokens_details",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def _field(obj: Any, name: str) -> Any:
    """按名取值，dict 与对象同一口径（与 ``stream_diagnostics._field`` 同款）。

    litellm 回的是 pydantic 对象，走 ``getattr``；dict 形态的 chunk（SIWC 协议转换层的
    ``iter_chat_chunks`` 口径）走 ``get``。鸭子兼容分支只认对象，这里多认 dict 不影响
    任何现有路径——生产上没有哪条路往 seam 里喂 dict chunk。
    """
    if obj is None:
        return None
    if isinstance(obj, dict):
        return cast(Dict[str, Any], obj).get(name)
    return getattr(obj, name, None)


def _nonempty_str(value: Any) -> Optional[str]:
    """非空字符串原样返回，其余（None / 空串 / 非字符串）一律 None。

    兼容分支的判据是裸真值（``if content:``），对非字符串真值会当场 ``+=`` 炸掉；
    这里收紧成 isinstance 判定，合法输入行为一致、畸形输入不再把整条流带崩。
    """
    return value if isinstance(value, str) and value else None


def _reasoning_text(delta: Any) -> Optional[str]:
    """本帧的思考增量：按 :data:`INBOUND_REASONING_ALIASES` 顺序取第一个非空键。

    一帧不会同时走两条思考通道，所以取首个非空即可（与历史消息侧的
    ``extract_canonical_reasoning_text`` 同口径）。
    """
    for key in INBOUND_REASONING_ALIASES:
        text = _nonempty_str(_field(delta, key))
        if text is not None:
            return text
    return None


def _usage_mapping(raw: Any) -> Optional[JSONMapping]:
    """供应商 ``usage``（pydantic / dict / 裸对象）→ ``FinishStreamChunk.usage`` 的 dict。

    下游两个消费者都吃 dict：``parse_usage_from_chunk_or_response`` 的 dict 分支与
    ``extract_context_cache_stats_from_usage`` 的 dict 分支（后者原先走的
    ``model_dump()`` 分支产出的正是同一份 dict），故转换不丢 ``prompt_tokens_details``
    等缓存统计字段。
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        return cast(JSONMapping, raw)
    dump = getattr(raw, "model_dump", None)
    if callable(dump):
        try:
            dumped = cast(Any, dump)()
            if isinstance(dumped, dict):
                return cast(JSONMapping, dumped)
        except Exception:
            pass  # 非 pydantic 的同名方法 / 序列化失败 → 落到按名抓取
    scraped: Dict[str, Any] = {}
    for key in _USAGE_SCRAPE_KEYS:
        value = getattr(raw, key, None)
        if value is not None:
            scraped[key] = value
    return cast(JSONMapping, scraped) if scraped else None


def _chunk_usage(chunk: Any, choice0: Any) -> Optional[JSONMapping]:
    """本帧携带的 usage。三处取值顺序与 ``parse_usage_from_chunk_or_response`` 一致：
    ``chunk.usage`` → dict 形态的 ``chunk["usage"]`` → 少数路由挂在 ``choices[0]`` 上的那份。
    """
    raw = _field(chunk, "usage")
    if raw is None:
        raw = _field(choice0, "usage")
    return _usage_mapping(raw)


def _tool_call_chunks(delta: Any) -> List[StreamChunk]:
    raw_calls = _field(delta, "tool_calls")
    if not isinstance(raw_calls, (list, tuple)):
        return []
    out: List[StreamChunk] = []
    for call in list(cast(Any, raw_calls)):
        raw_index = _field(call, "index")
        function = _field(call, "function")
        out.append(ToolCallStreamChunk(
            # 兼容分支的 ``index or 0``：供应商省略 index（单工具调用常见）时归 0 槽。
            index=raw_index if isinstance(raw_index, int) else 0,
            id=_nonempty_str(_field(call, "id")),
            # name 先于 arguments 到达是既定时序：累积器靠「name 第一次出现」发
            # ToolCallStarted，所以 name 与 arguments 必须同帧原样转出、不许重排。
            name=_nonempty_str(_field(function, "name")),
            arguments_delta=_nonempty_str(_field(function, "arguments")),
        ))
    return out


def openai_chunk_to_stream_chunks(chunk: Any) -> List[StreamChunk]:
    """一帧 litellm 鸭子 chunk → 0..N 个四型 chunk（见模块文档的产出顺序）。

    空帧（role-only 开场帧、choices 为空且无 usage 的心跳帧）返回空列表——与兼容分支
    「什么都不累积、什么事件都不发」等价。
    """
    choices = _field(chunk, "choices")
    choice0: Any = None
    if isinstance(choices, (list, tuple)) and len(cast(Any, choices)) > 0:
        choice0 = list(cast(Any, choices))[0]

    out: List[StreamChunk] = []
    provider = _field(chunk, "_flops_provider_event")
    if isinstance(provider, dict):
        event = cast(Dict[str, Any], provider)
        out.append(ProviderStreamChunk(event=str(event.get("event") or ""),
            data=cast(JSONMapping, event.get("data") or {}),
            commits_output=event.get("commits_output") is True))
    delta = _field(choice0, "delta")
    if delta is not None:
        text = _nonempty_str(_field(delta, "content"))
        if text is not None:
            out.append(TextStreamChunk(text))
        refusal = _nonempty_str(_field(delta, "refusal"))
        if refusal is not None:
            out.append(ProviderStreamChunk(event="refusal", data={}, commits_output=False))
        reasoning = _reasoning_text(delta)
        if reasoning is not None:
            out.append(ReasoningStreamChunk(reasoning))
        out.extend(_tool_call_chunks(delta))

    reason = _nonempty_str(_field(choice0, "finish_reason"))
    usage = _chunk_usage(chunk, choice0)
    if reason is not None or usage is not None:
        evidence = _field(chunk, "_flops_reasoning_evidence")
        if reason is not None and isinstance(evidence, dict):
            counts = cast(Dict[str, Any], evidence)
            def count(key: str) -> int:
                value = counts.get(key)
                return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
            items = _field(chunk, "_flops_response_items")
            finish_type = ResponsesStateFinishChunk if isinstance(items, list) else ReasoningEvidenceFinishChunk
            extra: Dict[str, Any] = {"output_items": tuple(cast(List[Any], items))} if isinstance(items, list) else {}
            out.append(finish_type(
                reason=reason, usage=usage,
                reasoning_summary_chars=count("reasoning_summary_chars"),
                encrypted_content_chars=count("encrypted_content_chars"),
                response_diagnostics=dict(_field(chunk, "_flops_response_diagnostics") or {}), **extra,
            ))
        else:
            out.append(FinishStreamChunk(reason=reason, usage=usage))
    return out


async def _adapt_litellm_stream(stream: Any) -> AsyncIterator[StreamChunk]:
    """整条 litellm 鸭子流 → 四型流。

    异常（含 ``CancelledError``）原样上抛：重试与取消收尾都在上游，这里只做形状转换。
    """
    async for chunk in cast(AsyncIterator[Any], stream):
        for typed in openai_chunk_to_stream_chunks(chunk):
            yield typed


def adapt_litellm_stream(stream: Any) -> AsyncIterator[StreamChunk]:
    return ClosingStream(_adapt_litellm_stream(stream), stream)


_SSE_LINE_LIMIT = 65536
_SSE_EVENT_LIMIT = 262144


class RecommendationSseObserver:
    """Scoped SSE observer for recommendation HTTP responses.

    Wraps ``response.aiter_bytes`` so ``httpx``'s own Content-Encoding decoders (gzip, deflate,
    br, identity, stacked) run first, then feeds decoded bytes through incremental CR/LF/CRLF
    line splitting into ``openai._streaming.SSEDecoder`` (WHATWG multi-line ``data:`` events).
    Recovers ``delta.refusal`` signals that LiteLLM strips without touching general chat.
    """

    def __init__(self) -> None:
        self.refusal_seen: bool = False
        self.overflow_seen: bool = False
        self._sse = SSEDecoder()
        self._buf = bytearray()
        self._trailing_cr = False
        self._event_bytes = 0

    def _inspect_event(self, event: Any) -> None:
        raw_data = getattr(event, "data", None)
        payload = raw_data.strip() if isinstance(raw_data, str) else ""
        if not payload or payload == "[DONE]":
            return
        try:
            obj: Any = json.loads(payload)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        data = cast(Dict[str, Any], obj)
        choices = data.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            choice0 = cast(Dict[str, Any], choices[0])
            for key in ("delta", "message"):
                part = choice0.get(key)
                if isinstance(part, dict):
                    refusal = cast(Dict[str, Any], part).get("refusal")
                    if isinstance(refusal, str) and refusal:
                        self.refusal_seen = True
                        return
        etype = data.get("type") or getattr(event, "event", None)
        if etype == "message_delta":
            delta = data.get("delta")
            if isinstance(delta, dict) and cast(Dict[str, Any], delta).get("stop_reason") == "refusal":
                self.refusal_seen = True
        elif etype in ("response.refusal.delta", "response.refusal.done"):
            val = data.get("delta" if etype.endswith(".delta") else "refusal")
            if isinstance(val, str) and val:
                self.refusal_seen = True

    def _mark_overflow(self) -> None:
        self.overflow_seen = True
        self._buf.clear()
        self._trailing_cr = False

    def _feed_line(self, raw_line: bytes) -> None:
        if self.refusal_seen or self.overflow_seen:
            return
        line = raw_line.decode("utf-8", errors="replace")
        if not line:
            event = self._sse.decode("")
            self._event_bytes = 0
            if event is not None:
                self._inspect_event(event)
            return
        self._event_bytes += len(raw_line)
        if self._event_bytes > _SSE_EVENT_LIMIT:
            self._mark_overflow()
            return
        event = self._sse.decode(line)
        if event is not None:
            self._event_bytes = 0
            self._inspect_event(event)

    def feed(self, chunk: bytes) -> None:
        if self.refusal_seen or self.overflow_seen or not chunk:
            return
        if self._trailing_cr:
            self._trailing_cr = False
            if chunk.startswith(b"\n"):
                chunk = chunk[1:]
                if not chunk:
                    return
        segments = chunk.splitlines(keepends=True)
        last_idx = len(segments) - 1
        for idx, seg in enumerate(segments):
            if self.refusal_seen or self.overflow_seen:
                return
            if seg.endswith(b"\r\n"):
                piece = seg[:-2]
                terminated = True
            elif seg.endswith(b"\n"):
                piece = seg[:-1]
                terminated = True
            elif seg.endswith(b"\r"):
                piece = seg[:-1]
                terminated = True
                if idx == last_idx:
                    self._trailing_cr = True
            else:
                piece = seg
                terminated = False
            if not terminated:
                if len(self._buf) + len(piece) > _SSE_LINE_LIMIT:
                    self._mark_overflow()
                    return
                self._buf.extend(piece)
                continue
            if self._buf:
                if len(self._buf) + len(piece) > _SSE_LINE_LIMIT:
                    self._mark_overflow()
                    return
                self._buf.extend(piece)
                self._feed_line(bytes(self._buf))
                self._buf.clear()
            elif len(piece) > _SSE_LINE_LIMIT:
                self._mark_overflow()
                return
            else:
                self._feed_line(piece)

    def finish(self) -> None:
        self._trailing_cr = False
        if not self.refusal_seen and not self.overflow_seen:
            if self._buf:
                self._feed_line(bytes(self._buf))
            self._feed_line(b"")
        self._buf.clear()

    async def on_response(self, response: httpx.Response) -> None:
        if response.status_code != 200:
            return
        orig_aiter_bytes = response.aiter_bytes

        async def _observing_aiter_bytes(chunk_size: Optional[int] = None) -> AsyncIterator[bytes]:
            async for decoded_chunk in orig_aiter_bytes(chunk_size=chunk_size):
                self.feed(decoded_chunk)
                if self.overflow_seen:
                    # The SDK may wait for the rest of this SSE event indefinitely.
                    await response.aclose()
                    return
                yield decoded_chunk
            self.finish()

        setattr(response, "aiter_bytes", _observing_aiter_bytes)


def _is_litellm_synthetic_eof(source: Any) -> bool:
    """True when LiteLLM CustomStreamWrapper synthesized a finish_reason on EOF without upstream terminal."""
    return (
        hasattr(source, "received_finish_reason")
        and hasattr(source, "intermittent_finish_reason")
        and getattr(source, "received_finish_reason", None) is None
        and getattr(source, "intermittent_finish_reason", None) is None
    )


async def _adapt_recommendation_litellm_stream(
    stream: Any,
    sse_observer: RecommendationSseObserver,
) -> AsyncIterator[StreamChunk]:
    refusal_emitted = False
    overflow_emitted = False
    async for chunk in cast(AsyncIterator[Any], stream):
        if sse_observer.refusal_seen and not refusal_emitted:
            refusal_emitted = True
            yield ProviderStreamChunk(event="refusal", data={}, commits_output=False)
        if sse_observer.overflow_seen and not overflow_emitted:
            overflow_emitted = True
            yield ProviderStreamChunk(event="observer_overflow", data={}, commits_output=False)
        for typed in openai_chunk_to_stream_chunks(chunk):
            if isinstance(typed, ProviderStreamChunk) and typed.event == "refusal":
                if refusal_emitted:
                    continue
                refusal_emitted = True
            if (isinstance(typed, FinishStreamChunk) and typed.reason is not None
                    and _is_litellm_synthetic_eof(stream)):
                if typed.usage is not None:
                    yield FinishStreamChunk(reason=None, usage=typed.usage)
                continue
            yield typed
    if sse_observer.refusal_seen and not refusal_emitted:
        yield ProviderStreamChunk(event="refusal", data={}, commits_output=False)
    if sse_observer.overflow_seen and not overflow_emitted:
        yield ProviderStreamChunk(event="observer_overflow", data={}, commits_output=False)


def adapt_recommendation_litellm_stream(
    stream: Any,
    sse_observer: RecommendationSseObserver,
) -> AsyncIterator[StreamChunk]:
    return ClosingStream(_adapt_recommendation_litellm_stream(stream, sse_observer), stream)


__all__ = [
    "ReasoningEvidenceFinishChunk",
    "RecommendationSseObserver",
    "adapt_litellm_stream",
    "adapt_recommendation_litellm_stream",
    "openai_chunk_to_stream_chunks",
]
