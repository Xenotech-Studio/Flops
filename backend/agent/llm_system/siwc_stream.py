"""
SIWC 协议转换层 —— Chat Completions ⇄ OpenAI **Responses** API。

为什么需要它：Sign in with ChatGPT 下发的 OAuth 令牌只开放 ``POST /v1/responses``
（scope ``chatgpt.tokens.use.direct``），而 Flops 整条生成链路（litellm、wire 整形、流式
累积、usage 计量）都是 Chat Completions 口径。协议差异全收敛在这一个文件里。

两个消费者，同一套转换核：
- **生产路径（进程内）**：:func:`open_siwc_stream` —— 产品层 LLM seam
  （``server._FlopsLLMStreamClient._siwc_stream``）直接调它，拿回框架契约的四型
  ``StreamChunk`` 流；不经任何本机 HTTP 跳、也不造 litellm 对象。
- **离线调试**：``agent.llm_system.siwc_proxy`` 的本机 OpenAI 兼容网关，复用本文件的
  :func:`iter_chat_chunks`（dict 形态）做 SSE 转发。生产不再依赖它。

转换层（可扩展，当前阶段只保证文本对话）：
- ``system`` / ``developer`` 消息合并为 ``instructions``；其余消息转 ``input`` 条目；
- ``tools`` / ``tool_calls`` / ``role:"tool"`` 已按 Responses 形态转换；
- 强制 ``store:false`` + ``stream:true``；Responses 不吃的 Chat 参数（temperature /
  top_p / max_tokens …）一律剥掉并记 debug 日志（见 :func:`build_responses_payload`）。
- 出网走 :func:`agent.llm_system.proxy_config.get_proxy_url`（api.openai.com 需代理）；
  httpx 一律 ``trust_env=False``，不吃进程 env 里的 HTTP(S)_PROXY。
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, AsyncGenerator, AsyncIterator, Dict, List, Optional, Tuple, cast

import httpx
from flops_agent.entities.contracts import StreamChunk

from agent.llm_system import siwc_tokens
from agent.llm_system.proxy_config import get_proxy_url
from agent.llm_system.stream_chunks import openai_chunk_to_stream_chunks

logger = logging.getLogger(__name__)

RESPONSES_ENDPOINT = f"{siwc_tokens.API_BASE}/responses"

#: 连上游的超时：读超时要够长（思考模型首 token 可能几十秒），连接超时则短。
_CONNECT_TIMEOUT = 20.0
_WRITE_TIMEOUT = 60.0
_READ_TIMEOUT = 600.0

#: 出错时回给调用方 / 记日志的上游响应体上限（错误体里不含令牌）。
_ERROR_BODY_LIMIT = 800

#: 产品层 LLM seam 的后端分流 sentinel —— ``get_litellm_model_and_kwargs`` 写入、
#: ``_FlopsLLMStreamClient`` pop 掉，**绝不透传给 litellm**。
#: 为什么要 sentinel 而不是看 ``model`` 前缀：siwc 的 market id ``siwc/<slug>`` 在
#: ``get_litellm_model_and_kwargs`` 里已被改写成 ``openai/<slug>``，与 zhipu / suanli /
#: compshare 等一众 OpenAI 兼容供应商同形，靠 model 字符串分不出来。
FLOPS_BACKEND_KWARG = "flops_backend"
SIWC_BACKEND = "siwc"

#: 令牌失效时的门槛文案（与 ``auxiliary_model.SIWC_AUTH_EXPIRED_MESSAGE`` 同口径）。
_AUTH_EXPIRED_PREFIX = "ChatGPT 订阅授权已失效，请到「设置 → 模型」重新登录 ChatGPT。上游响应："


class SiwcUpstreamError(RuntimeError):
    """上游（api.openai.com）在**开始流式输出之前**就返回了 4xx/5xx。

    带 ``status_code`` 是为了让产品层的 ``_is_transient_llm_error`` 能照常判瞬时
    （429 / 5xx 退避重试、401 立即上抛）。
    """

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"HTTP {status_code}: {body[:_ERROR_BODY_LIMIT]}")
        self.status_code = status_code
        self.body = body[:_ERROR_BODY_LIMIT]


def upstream_error_message(exc: SiwcUpstreamError) -> str:
    """上游错误 → 给用户看的文案；401/403 额外点明是授权失效（要重走 OAuth，不是填 key）。"""
    prefix = _AUTH_EXPIRED_PREFIX if exc.status_code in (401, 403) else ""
    return f"{prefix}{exc.body}"


# ── 小工具 ────────────────────────────────────────────────────────────────────
def _as_dict(value: Any) -> Dict[str, Any]:
    return cast(Dict[str, Any], value) if isinstance(value, dict) else {}


def _as_list(value: Any) -> List[Any]:
    return cast(List[Any], value) if isinstance(value, list) else []


def _content_text(content: Any) -> str:
    """把 Chat message 的 content 收敛成纯文本（instructions / tool 结果用）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: List[str] = []
        for raw in _as_list(content):
            if isinstance(raw, str):
                chunks.append(raw)
                continue
            part = _as_dict(raw)
            if str(part.get("type") or "") in ("text", "input_text", "output_text"):
                chunks.append(str(part.get("text") or ""))
        return "".join(chunks)
    if content is None:
        return ""
    return str(content)


def _image_url_of(part: Dict[str, Any]) -> str:
    """Chat 的 ``image_url`` part → URL / data URI（两种历史写法都认）。"""
    raw = part.get("image_url")
    if isinstance(raw, str):
        return raw.strip()
    return str(_as_dict(raw).get("url") or "").strip()


def _input_parts(content: Any, *, assistant: bool) -> List[Dict[str, Any]]:
    """content → Responses 的 content parts。assistant 侧用 ``output_text``（历史回放形态）。"""
    text_type = "output_text" if assistant else "input_text"
    parts: List[Dict[str, Any]] = []

    def push_text(text: str) -> None:
        if text:
            parts.append({"type": text_type, "text": text})

    if isinstance(content, str):
        push_text(content)
        return parts
    if isinstance(content, list):
        for raw in _as_list(content):
            if isinstance(raw, str):
                push_text(raw)
                continue
            part = _as_dict(raw)
            ptype = str(part.get("type") or "")
            if ptype in ("text", "input_text", "output_text"):
                push_text(str(part.get("text") or ""))
            elif ptype == "image_url" and not assistant:
                # 图片通路未实测（第二批）：先原样透传成 Responses 的 input_image。
                url = _image_url_of(part)
                if url:
                    parts.append({"type": "input_image", "image_url": url})
        return parts
    if content:
        push_text(str(content))
    return parts


# ── 请求转换：Chat Completions → Responses ────────────────────────────────────
def split_instructions_and_input(messages: List[Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """``messages`` → ``(instructions, input)``。

    - ``system`` / ``developer``：全部按出现顺序并进 instructions（Responses 没有 system 角色）；
    - ``assistant``：正文转 ``output_text`` 条目，``tool_calls`` 另起 ``function_call`` 条目；
    - ``tool``：``function_call_output``（``call_id`` 取 ``tool_call_id``）；
    - 其余（含 ``user``）：``input_text`` / ``input_image`` 条目。
    """
    instructions: List[str] = []
    items: List[Dict[str, Any]] = []
    for raw in messages:
        msg = _as_dict(raw)
        role = str(msg.get("role") or "").strip()
        content = msg.get("content")
        if role in ("system", "developer"):
            text = _content_text(content)
            if text:
                instructions.append(text)
            continue
        if role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id") or ""),
                "output": _content_text(content),
            })
            continue
        if role == "assistant":
            parts = _input_parts(content, assistant=True)
            if parts:
                items.append({"type": "message", "role": "assistant", "content": parts})
            for raw_call in _as_list(msg.get("tool_calls")):
                call = _as_dict(raw_call)
                fn = _as_dict(call.get("function"))
                items.append({
                    "type": "function_call",
                    "call_id": str(call.get("id") or ""),
                    "name": str(fn.get("name") or ""),
                    "arguments": str(fn.get("arguments") or "{}"),
                })
            continue
        parts = _input_parts(content, assistant=False)
        if parts:
            items.append({"type": "message", "role": "user", "content": parts})
    return ("\n\n".join(instructions), items)


def convert_tools(tools: Any) -> List[Dict[str, Any]]:
    """OpenAI function 工具 → Responses 工具（扁平 name/parameters，无 ``function`` 包层）。"""
    out: List[Dict[str, Any]] = []
    for raw in _as_list(tools):
        entry = _as_dict(raw)
        etype = str(entry.get("type") or "function")
        if etype != "function":
            # 内建工具（web_search 等）本系统不下发，遇到就跳过而不是硬塞给上游。
            continue
        fn = _as_dict(entry.get("function")) or entry
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        converted: Dict[str, Any] = {
            "type": "function",
            "name": name,
            "description": str(fn.get("description") or ""),
            "parameters": _as_dict(params) if isinstance(params, dict) else {"type": "object", "properties": {}},
        }
        out.append(converted)
    return out


def convert_tool_choice(value: Any) -> Optional[Any]:
    """``tool_choice``：字符串档位原样；指定函数时转 ``{"type":"function","name":...}``。"""
    if isinstance(value, str):
        v = value.strip()
        return v if v in ("auto", "none", "required") else None
    if isinstance(value, dict):
        spec = _as_dict(value)
        name = str(_as_dict(spec.get("function")).get("name") or spec.get("name") or "").strip()
        if name:
            return {"type": "function", "name": name}
    return None


#: 本转换层认得的 Chat 参数；其余键一律剥掉（Responses 对未知参数直接 400）。
_HANDLED_CHAT_PARAMS = frozenset({
    "model",
    "messages",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "reasoning_effort",
    "stream",
    "stream_options",
    "store",
    "metadata",
    "user",
})


def build_responses_payload(body: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Chat Completions 请求体 → ``(Responses 请求体, 被剥掉的参数名)``。

    ``store`` 恒 False（不在 OpenAI 侧留对话痕迹）、``stream`` 恒 True（非流式由本代理
    自己聚合，见 :func:`collect_chat_completion`）。
    """
    payload: Dict[str, Any] = {
        "model": str(body.get("model") or "").strip(),
        "store": False,
        "stream": True,
    }
    instructions, items = split_instructions_and_input(_as_list(body.get("messages")))
    if instructions:
        payload["instructions"] = instructions
    payload["input"] = items

    tools = convert_tools(body.get("tools"))
    if tools:
        payload["tools"] = tools
        choice = convert_tool_choice(body.get("tool_choice"))
        if choice is not None:
            payload["tool_choice"] = choice
        if isinstance(body.get("parallel_tool_calls"), bool):
            payload["parallel_tool_calls"] = body["parallel_tool_calls"]

    effort = str(body.get("reasoning_effort") or "").strip()
    if effort and effort != "none":
        payload["reasoning"] = {"effort": effort}

    dropped = sorted(k for k in body if k not in _HANDLED_CHAT_PARAMS)
    return (payload, dropped)


# ── 响应转换：Responses 事件流 → chat.completion.chunk ────────────────────────
def convert_usage(usage: Dict[str, Any]) -> Dict[str, Any]:
    """Responses usage → Chat usage（含 cached / reasoning 细项，计量链路要用）。"""
    prompt = int(usage.get("input_tokens") or 0)
    completion = int(usage.get("output_tokens") or 0)
    total = int(usage.get("total_tokens") or (prompt + completion))
    out: Dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    cached = _as_dict(usage.get("input_tokens_details")).get("cached_tokens")
    if isinstance(cached, int):
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    reasoning = _as_dict(usage.get("output_tokens_details")).get("reasoning_tokens")
    if isinstance(reasoning, int):
        out["completion_tokens_details"] = {"reasoning_tokens": reasoning}
    return out


async def iter_responses_events(
    payload: Dict[str, Any], access_token: str
) -> AsyncGenerator[Dict[str, Any], None]:
    """发一次流式 ``POST /v1/responses``，逐个 yield 解析后的事件对象。

    上游在**首个事件之前**就 4xx/5xx → 抛 :class:`SiwcUpstreamError`（调用方据此回
    同状态码的错误 JSON，litellm 才能把原因透给用户）。
    """
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    timeout = httpx.Timeout(
        connect=_CONNECT_TIMEOUT, read=_READ_TIMEOUT, write=_WRITE_TIMEOUT, pool=_CONNECT_TIMEOUT
    )
    async with httpx.AsyncClient(trust_env=False, proxy=get_proxy_url(), timeout=timeout) as client:
        async with client.stream("POST", RESPONSES_ENDPOINT, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                raw = await resp.aread()
                raise SiwcUpstreamError(resp.status_code, raw.decode("utf-8", "replace"))
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue  # event: / id: / 心跳空行
                data = line[len("data:") :].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    parsed = json.loads(data)
                except ValueError:
                    logger.debug("[siwc] 跳过无法解析的 SSE data（%d 字节）", len(data))
                    continue
                if isinstance(parsed, dict):
                    yield cast(Dict[str, Any], parsed)


async def iter_chat_chunks(
    body: Dict[str, Any], access_token: str
) -> AsyncGenerator[Dict[str, Any], None]:
    """Chat 请求体 → ``chat.completion.chunk`` 序列（最后一块带 usage，无 ``[DONE]``）。"""
    payload, dropped = build_responses_payload(body)
    if dropped:
        logger.debug("[siwc] Responses 不支持、已剥掉的参数: %s", ", ".join(dropped))
    model = str(payload.get("model") or "")
    completion_id = "chatcmpl-siwc-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    def chunk(delta: Dict[str, Any], *, finish_reason: Optional[str] = None) -> Dict[str, Any]:
        return {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    role_sent = False

    def with_role(delta: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal role_sent
        if not role_sent:
            role_sent = True
            return {"role": "assistant", **delta}
        return delta

    tool_index_by_item: Dict[str, int] = {}
    usage: Optional[Dict[str, Any]] = None
    saw_text = False

    async for event in iter_responses_events(payload, access_token):
        etype = str(event.get("type") or "")
        if etype == "response.output_text.delta":
            text = str(event.get("delta") or "")
            if not text:
                continue
            saw_text = True
            yield chunk(with_role({"content": text}))
        elif etype == "response.output_item.added":
            # 工具调用通路未实测（第二批）：结构已按 Responses → Chat 对齐，先一并转出来。
            item = _as_dict(event.get("item"))
            if str(item.get("type") or "") != "function_call":
                continue
            index = len(tool_index_by_item)
            tool_index_by_item[str(item.get("id") or "")] = index
            yield chunk(with_role({"tool_calls": [{
                "index": index,
                "id": str(item.get("call_id") or item.get("id") or ""),
                "type": "function",
                "function": {"name": str(item.get("name") or ""), "arguments": ""},
            }]}))
        elif etype == "response.function_call_arguments.delta":
            index = tool_index_by_item.get(str(event.get("item_id") or ""), 0)
            fragment = str(event.get("delta") or "")
            if not fragment:
                continue
            yield chunk(with_role({"tool_calls": [{
                "index": index,
                "function": {"arguments": fragment},
            }]}))
        elif etype == "response.completed":
            usage = convert_usage(_as_dict(_as_dict(event.get("response")).get("usage")))
        elif etype in ("error", "response.failed", "response.incomplete"):
            # 已经开始流式输出之后才失败：HTTP 状态改不了了，至少把原因留进日志。
            detail = _as_dict(event.get("error")) or _as_dict(_as_dict(event.get("response")).get("error"))
            logger.error(
                "[siwc] 上游流中失败 type=%s code=%s message=%s（已发正文=%s）",
                etype, detail.get("code"), str(detail.get("message") or "")[:_ERROR_BODY_LIMIT], saw_text,
            )

    yield chunk({}, finish_reason="tool_calls" if tool_index_by_item else "stop")
    if usage is not None:
        # 与 OpenAI 的 stream_options.include_usage 一致：末尾单发一块 choices 为空、只带 usage。
        yield {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [],
            "usage": usage,
        }


def _merge_tool_call_delta(acc: Dict[int, Dict[str, Any]], delta: Dict[str, Any]) -> None:
    for raw in _as_list(delta.get("tool_calls")):
        piece = _as_dict(raw)
        index = int(piece.get("index") or 0)
        slot = acc.setdefault(index, {
            "id": "", "type": "function", "function": {"name": "", "arguments": ""},
        })
        if piece.get("id"):
            slot["id"] = str(piece["id"])
        fn = _as_dict(piece.get("function"))
        slot_fn = _as_dict(slot.get("function"))
        if fn.get("name"):
            slot_fn["name"] = str(fn["name"])
        if fn.get("arguments"):
            slot_fn["arguments"] = str(slot_fn.get("arguments") or "") + str(fn["arguments"])


async def collect_chat_completion(body: Dict[str, Any], access_token: str) -> Dict[str, Any]:
    """``stream:false`` 的请求：内部仍走流式，聚合成普通 ``chat.completion`` 响应。"""
    text_parts: List[str] = []
    tool_calls: Dict[int, Dict[str, Any]] = {}
    finish_reason = "stop"
    usage: Optional[Dict[str, Any]] = None
    head: Dict[str, Any] = {}
    async for piece in iter_chat_chunks(body, access_token):
        if not head:
            head = {k: piece[k] for k in ("id", "created", "model") if k in piece}
        if piece.get("usage"):
            usage = _as_dict(piece.get("usage"))
        for raw_choice in _as_list(piece.get("choices")):
            choice = _as_dict(raw_choice)
            delta = _as_dict(choice.get("delta"))
            if delta.get("content"):
                text_parts.append(str(delta["content"]))
            if delta.get("tool_calls"):
                _merge_tool_call_delta(tool_calls, delta)
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
    message: Dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    out: Dict[str, Any] = {
        "id": str(head.get("id") or ("chatcmpl-siwc-" + uuid.uuid4().hex[:24])),
        "object": "chat.completion",
        "created": int(head.get("created") or time.time()),
        "model": str(head.get("model") or body.get("model") or ""),
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    }
    out["usage"] = usage if usage is not None else {
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
    }
    return out


# ── 进程内生产路径：四型 StreamChunk 流 ─────────────────────────────────────
def is_siwc_completion_kwargs(kwargs: Dict[str, Any]) -> bool:
    """这份 completion kwargs 是否该走 SIWC 后端（看 :data:`FLOPS_BACKEND_KWARG` sentinel）。"""
    return str(kwargs.get(FLOPS_BACKEND_KWARG) or "") == SIWC_BACKEND


def _connect_failure(exc: httpx.HTTPError) -> SiwcUpstreamError:
    """httpx 的连接/读写故障 → 502 形态的 :class:`SiwcUpstreamError`。

    两件事都要它：
    - **可重试**：裸 ``httpx.ConnectError`` 既不在 ``_TRANSIENT_LLM_EXC_NAMES``（那是 litellm
      的异常名表）里，``str(exc)`` 还常常是空串，产品层的瞬时判据两头都落空 —— 一次代理抖动
      就成了硬错。502 在 ``_TRANSIENT_LLM_STATUS`` 里，退避重试照常生效。
    - **有话可说**：空消息会让用户看到"调用模型 X 时发生错误："后面什么都没有。
    文案与本机调试网关的 502 分支同口径（见 ``siwc_proxy.chat_completions``）。
    """
    detail = str(exc) or "(无错误详情)"
    return SiwcUpstreamError(502, f"连接 OpenAI 失败：{type(exc).__name__}: {detail}")


def _chat_body_from_completion_kwargs(kwargs: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """产品层 completion kwargs → ``(Chat 请求体, access_token)``。

    - ``api_key`` 即 SIWC 的 OAuth access_token（原样当 Bearer 用），从请求体里剔除；
    - sentinel 与 litellm 专用键（``api_base`` / ``extra_headers`` …）一并剔除；
    - ``model`` 形如 ``openai/<slug>``（见 ``get_litellm_model_and_kwargs``），
      Responses 要的是裸 slug，这里剥掉 provider 前缀。
    """
    body = dict(kwargs)
    token = str(body.pop("api_key", "") or "")
    body.pop(FLOPS_BACKEND_KWARG, None)
    body.pop("api_base", None)
    body.pop("extra_headers", None)
    model = str(body.get("model") or "").strip()
    if model.startswith("openai/"):
        model = model[len("openai/") :]
    body["model"] = model
    return (body, token)


async def open_siwc_stream(**completion_kwargs: Any) -> AsyncIterator[StreamChunk]:
    """SIWC 后端的流式补全：进程内把 Chat kwargs 翻成 Responses 请求，回四型 chunk 流。

    与 ``litellm.acompletion`` 同约定：**返回之前**就把上游状态码定死 —— 先拉第一块（上游
    4xx/5xx 在首个事件之前出现），这样首字节前的瞬时错误仍落在调用方的退避重试里；拿到流
    之后才失败的，照 litellm 的样子在迭代中抛。

    Raises:
        SiwcUpstreamError: 上游在首个事件之前拒绝（``status_code`` 供瞬时判据用）。
    """
    body, token = _chat_body_from_completion_kwargs(completion_kwargs)
    if not token:
        raise SiwcUpstreamError(401, "缺少 ChatGPT access_token（请到「设置 → 模型」重新登录 ChatGPT）")

    chunks = iter_chat_chunks(body, token)
    try:
        first: Optional[Dict[str, Any]] = await chunks.__anext__()
    except StopAsyncIteration:
        first = None
    except SiwcUpstreamError as exc:
        await chunks.aclose()
        raise SiwcUpstreamError(exc.status_code, upstream_error_message(exc)) from exc
    except httpx.HTTPError as exc:
        await chunks.aclose()
        raise _connect_failure(exc) from exc
    except BaseException:
        await chunks.aclose()
        raise

    async def _iter() -> AsyncIterator[StreamChunk]:
        # iter_chat_chunks 产的就是标准 ``chat.completion.chunk`` dict，直接过共用转换核
        # 转四型；不再回头造 litellm 的 ModelResponseStream（下游早就只认四型了）。
        try:
            if first is not None:
                for typed in openai_chunk_to_stream_chunks(first):
                    yield typed
            async for piece in chunks:
                for typed in openai_chunk_to_stream_chunks(piece):
                    yield typed
        except httpx.HTTPError as exc:
            raise _connect_failure(exc) from exc
        finally:
            await chunks.aclose()

    return _iter()


__all__ = [
    "FLOPS_BACKEND_KWARG",
    "RESPONSES_ENDPOINT",
    "SIWC_BACKEND",
    "SiwcUpstreamError",
    "build_responses_payload",
    "collect_chat_completion",
    "convert_tool_choice",
    "convert_tools",
    "convert_usage",
    "is_siwc_completion_kwargs",
    "iter_chat_chunks",
    "iter_responses_events",
    "open_siwc_stream",
    "split_instructions_and_input",
    "upstream_error_message",
]
