"""通用 **Responses 后端** —— Chat Completions ⇄ OpenAI 风格 ``/responses`` 协议转换核。

为什么要有这一层：Flops 整条生成链路（litellm、wire 整形、流式累积、usage 计量）都是
Chat Completions 口径，而越来越多的上游只在 Responses 口上开新能力（ChatGPT 订阅令牌只
授权 ``POST /v1/responses``；DeepSeek 把 Responses 作为与 Chat 并列的一等入口）。协议差异
全收敛在本文件，供应商差异只剩一份 :class:`ResponsesBackendConfig` 配置。

一个后端 = 一份配置（见 ``siwc_stream.SIWC_BACKEND_CONFIG`` / ``deepseek_responses
.DEEPSEEK_BACKEND_CONFIG``）。配置覆盖的差异维度：

- **端点**：``base_url`` + ``endpoint_path``；
- **鉴权**：``auth_header`` / ``auth_scheme``（Bearer 即可；token 取 completion kwargs
  的 ``api_key``）；
- **model 名**：``model_prefix_strip`` —— 产品层的 ``openai/<slug>`` / ``deepseek/<slug>``
  剥成上游要的裸 slug；
- **store**：``store``（None=不发该字段；False=强制不留痕）；
- **额外必填字段**：``extra_payload``；
- **参数透传**：``forward_params``（Chat 参数名 → Responses 参数名白名单），其余一律剥掉
  并记 debug 日志；``consumed_params`` 声明由 ``payload_adapter`` 自行消费的键（不计入
  "被剥掉"日志）；
- **思考增量**：``emit_reasoning`` —— 上游发 ``response.reasoning_text.delta`` 时是否当
  思考正文转出（OpenAI 不发此事件，故 siwc 关闭以保持历史行为字节不变）；
- **出网**：``use_proxy``（api.openai.com 需代理；国内上游必须直连）。httpx 一律
  ``trust_env=False``，不吃进程 env 里的 HTTP(S)_PROXY。

转换范围：``system``/``developer`` → ``instructions``；其余消息 → ``input`` 条目；
``tools`` 扁平化；assistant ``tool_calls`` → ``function_call``；``role:"tool"`` →
``function_call_output``；SSE 事件 → ``chat.completion.chunk`` → 框架四型 StreamChunk；
usage ``input/output_tokens`` → ``prompt/completion_tokens``。

两个消费者，同一套转换核：
- **生产路径（进程内）**：:func:`open_responses_stream` —— 产品层 LLM seam
  （``server._FlopsLLMStreamClient``）按 :data:`FLOPS_BACKEND_KWARG` sentinel 分流进来，
  拿回框架契约的四型 ``StreamChunk`` 流；不经 litellm、不经任何本机 HTTP 跳。
- **离线调试**：``agent.llm_system.siwc_proxy`` 的本机 OpenAI 兼容网关，复用
  :func:`iter_chat_chunks`（dict 形态）做 SSE 转发。生产不依赖它。
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Tuple,
    cast,
)

import httpx
from agent.llm_system import request_capture
from flops_agent.entities.contracts import StreamChunk

from agent.llm_system.proxy_config import get_proxy_url
from agent.llm_system.stream_chunks import openai_chunk_to_stream_chunks

logger = logging.getLogger(__name__)

#: 连上游的超时：读超时要够长（思考模型首 token 可能几十秒），连接超时则短。
_CONNECT_TIMEOUT = 20.0
_WRITE_TIMEOUT = 60.0
_READ_TIMEOUT = 600.0

#: 出错时回给调用方 / 记日志的上游响应体上限（错误体里不含令牌）。
_ERROR_BODY_LIMIT = 800

#: 产品层 LLM seam 的后端分流 sentinel —— ``get_litellm_model_and_kwargs`` 写入、
#: ``_FlopsLLMStreamClient`` pop 掉，**绝不透传给 litellm**。值是后端名（见 :func:`register`）。
#: 为什么要 sentinel 而不是看 ``model`` 前缀：siwc 的 market id ``siwc/<slug>`` 在
#: ``get_litellm_model_and_kwargs`` 里已被改写成 ``openai/<slug>``，与 zhipu / suanli /
#: compshare 等一众 OpenAI 兼容供应商同形，靠 model 字符串分不出来。
FLOPS_BACKEND_KWARG = "flops_backend"


@dataclass(frozen=True)
class ResponsesBackendConfig:
    """一个 Responses 上游的全部差异。字段语义见模块文档。"""

    name: str
    """后端名；即写进 :data:`FLOPS_BACKEND_KWARG` 的 sentinel 值，也是 completion id 后缀。"""

    base_url: str
    """不含尾斜杠，如 ``https://api.openai.com/v1``。"""

    endpoint_path: str = "/responses"

    label: str = ""
    """日志 / 错误文案里的供应商短名；空则用 ``name``。"""

    upstream_label: str = ""
    """连接失败文案里的目标名（"连接 X 失败"）；空则用 :attr:`label`。"""

    model_prefix_strip: Tuple[str, ...] = ("openai/",)
    """model 字符串上要剥掉的产品层 provider 前缀（按序试，命中即止）。"""

    store: Optional[bool] = False
    """None=不发 ``store`` 字段；否则按值发（默认 False：不在上游留对话痕迹）。"""

    extra_payload: Mapping[str, Any] = field(default_factory=lambda: dict[str, Any]())
    """每次请求都并进 payload 的额外必填字段。"""

    forward_params: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())
    """Chat 参数名 → Responses 参数名；不在表里的一律剥掉。"""

    consumed_params: frozenset[str] = frozenset()
    """由 :attr:`payload_adapter` 自行消费的 Chat 参数名（不计入"被剥掉"日志）。"""

    payload_adapter: Optional[Callable[[Dict[str, Any], Dict[str, Any]], None]] = None
    """``(chat_body, payload) -> None``：payload 组装收尾钩子，原地改 payload。"""

    emit_reasoning: bool = False
    """上游的 ``response.reasoning_text.delta`` 是否当思考增量转出。"""

    legacy_stream_errors: bool = False
    """保留既有后端的流中错误日志与 stop 行为（仅 SIWC 兼容）。"""

    use_proxy: bool = False
    """出网是否带 :func:`agent.llm_system.proxy_config.get_proxy_url`。"""

    auth_header: str = "Authorization"
    auth_scheme: str = "Bearer"

    missing_token_message: str = "缺少 api_key"
    """``api_key`` 为空时回的 401 文案。"""

    auth_expired_prefix: str = ""
    """上游 401/403 时追加在响应体前的门槛文案（空则不加）。"""

    chat_fallback_ok: bool = False
    """该后端遇到 Chat-only 请求（见 :func:`chat_only_reason`）时可否回落 litellm 的
    chat/completions 路。siwc 不行（OAuth 令牌只授权 Responses），国内直连供应商可以。"""

    @property
    def log_label(self) -> str:
        return self.label or self.name

    @property
    def endpoint(self) -> str:
        return f"{self.base_url.rstrip('/')}{self.endpoint_path}"


#: 后端注册表：sentinel 值 → 配置。由各供应商模块在 import 期 :func:`register`。
_BACKENDS: Dict[str, ResponsesBackendConfig] = {}


def register(config: ResponsesBackendConfig) -> ResponsesBackendConfig:
    """登记一个后端并原样返回（供应商模块写 ``X = register(ResponsesBackendConfig(...))``）。"""
    _BACKENDS[config.name] = config
    return config


def get_backend(name: str) -> Optional[ResponsesBackendConfig]:
    return _BACKENDS.get(str(name or "").strip())


class ResponsesUpstreamError(RuntimeError):
    """上游 HTTP / 业务错误或 Responses 流失败。

    带 ``status_code`` 是为了让产品层的 ``_is_transient_llm_error`` 能照常判瞬时
    （429 / 5xx 退避重试、401 立即上抛）。
    """

    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"HTTP {status_code}: {body[:_ERROR_BODY_LIMIT]}")
        self.status_code = status_code
        self.body = body[:_ERROR_BODY_LIMIT]


def upstream_error_message(exc: ResponsesUpstreamError, config: ResponsesBackendConfig) -> str:
    """上游错误 → 给用户看的文案；401/403 额外带上该后端的门槛文案（如"重新登录"）。"""
    prefix = config.auth_expired_prefix if exc.status_code in (401, 403) else ""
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

    历史 ``reasoning_content``（DeepSeek/GLM 的 tools-thinking 回传协议，见
    ``reasoning_wire.wire_assistant_messages_for_model``）在 Responses 口上**无处安放**，
    这里一律丢弃：Responses 的思考是带 id 的 opaque ``reasoning`` 条目，实测 DeepSeek 对
    input 里的 reasoning 条目直接忽略（带原 id/encrypted_content 也一样，input_tokens
    不变），猜一个形状塞进去只会得到静默无效。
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


#: 本转换层自己认得的 Chat 参数；加上各后端的 ``forward_params`` / ``consumed_params``
#: 之后，其余键一律剥掉（Responses 对未知参数可能直接 400）。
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


def build_responses_payload(
    body: Dict[str, Any], config: ResponsesBackendConfig
) -> Tuple[Dict[str, Any], List[str]]:
    """Chat Completions 请求体 → ``(Responses 请求体, 被剥掉的参数名)``。

    ``stream`` 恒 True（非流式由调用方自己聚合，见 :func:`collect_chat_completion`）；
    ``store`` 按 ``config.store``；``config.forward_params`` 命中的参数改名透传；
    最后调 ``config.payload_adapter`` 收尾（如把 Chat 的 ``thinking`` 块翻成
    ``reasoning.effort``）。
    """
    payload: Dict[str, Any] = {
        "model": str(body.get("model") or "").strip(),
        "stream": True,
    }
    if config.store is not None:
        payload["store"] = config.store
    payload.update(dict(config.extra_payload))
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
    if effort:
        payload["reasoning"] = {"effort": effort}

    for chat_key, responses_key in config.forward_params.items():
        if chat_key in body and body[chat_key] is not None:
            payload[responses_key] = body[chat_key]

    if config.payload_adapter is not None:
        config.payload_adapter(body, payload)

    handled = _HANDLED_CHAT_PARAMS | set(config.forward_params) | set(config.consumed_params)
    dropped = sorted(k for k in body if k not in handled)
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


@request_capture.capture_responses_events
async def iter_responses_events(
    payload: Dict[str, Any], access_token: str, config: ResponsesBackendConfig
) -> AsyncGenerator[Dict[str, Any], None]:
    """发一次流式 ``POST <base_url><endpoint_path>``，逐个 yield 解析后的事件对象。

    上游在**首个事件之前**就 4xx/5xx → 抛 :class:`ResponsesUpstreamError`（调用方据此回
    同状态码的错误 JSON，产品层的瞬时判据才拿得到状态码）。
    """
    headers = {
        config.auth_header: f"{config.auth_scheme} {access_token}".strip(),
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    timeout = httpx.Timeout(
        connect=_CONNECT_TIMEOUT, read=_READ_TIMEOUT, write=_WRITE_TIMEOUT, pool=_CONNECT_TIMEOUT
    )
    proxy = get_proxy_url() if config.use_proxy else None
    async with httpx.AsyncClient(trust_env=False, proxy=proxy, timeout=timeout,
                                 **request_capture.http_options()) as client:
        async with client.stream("POST", config.endpoint, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                raw = await resp.aread()
                raise ResponsesUpstreamError(resp.status_code, raw.decode("utf-8", "replace"))
            if "application/json" in resp.headers.get("content-type", "").lower():
                raw = (await resp.aread()).decode("utf-8", "replace")
                try:
                    obj = _as_dict(json.loads(raw))
                except ValueError:
                    obj = {}
                # 业务码不是 HTTP 状态；保留供应商 code/msg/message。
                if obj.get("success") is False or obj.get("error"):
                    raise ResponsesUpstreamError(400, raw)
                raise ResponsesUpstreamError(502, f"预期 SSE，收到 JSON: {raw}")
            async for line in resp.aiter_lines():
                if line.lstrip().startswith("{"):
                    try:
                        envelope = json.loads(line)
                    except ValueError:
                        envelope = None
                    if isinstance(envelope, dict):
                        obj = cast(Dict[str, Any], envelope)
                        if obj.get("success") is False or obj.get("error"):
                            raise ResponsesUpstreamError(400, line)
                if not line.startswith("data:"):
                    continue  # event: / id: / 心跳空行
                data = line[len("data:") :].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    parsed = json.loads(data)
                except ValueError:
                    logger.debug("[%s] 跳过无法解析的 SSE data（%d 字节）", config.log_label, len(data))
                    continue
                if isinstance(parsed, dict):
                    event = cast(Dict[str, Any], parsed)
                    if not event.get("type") and (event.get("success") is False or event.get("error")):
                        raise ResponsesUpstreamError(400, data)
                    yield event


async def iter_chat_chunks(
    body: Dict[str, Any], access_token: str, config: ResponsesBackendConfig
) -> AsyncGenerator[Dict[str, Any], None]:
    """Chat 请求体 → ``chat.completion.chunk`` 序列（最后一块带 usage，无 ``[DONE]``）。"""
    payload, dropped = build_responses_payload(body, config)
    if dropped:
        logger.debug(
            "[%s] Responses 不支持、已剥掉的参数: %s", config.log_label, ", ".join(dropped)
        )
    model = str(payload.get("model") or "")
    completion_id = f"chatcmpl-{config.name}-" + uuid.uuid4().hex[:24]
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
    terminal_seen = False
    error_seen = False
    finish_reason: Optional[str] = None

    async for event in iter_responses_events(payload, access_token, config):
        etype = str(event.get("type") or "")
        if etype == "response.output_text.delta":
            text = str(event.get("delta") or "")
            if not text:
                continue
            saw_text = True
            yield chunk(with_role({"content": text}))
        elif etype == "response.reasoning_text.delta" and config.emit_reasoning:
            # 思考增量：转 Chat 口径的 reasoning_content，由 stream_chunks 统一映成
            # ReasoningStreamChunk（OpenAI 不发此事件，故 siwc 配置关着这条分支）。
            text = str(event.get("delta") or "")
            if not text:
                continue
            yield chunk(with_role({"reasoning_content": text}))
        elif etype == "response.output_item.added":
            item = _as_dict(event.get("item"))
            if str(item.get("type") or "") != "function_call":
                continue
            index = len(tool_index_by_item)
            # 键用条目自身的 id：后续 arguments 分片的 ``item_id`` 指向它（≠ call_id）。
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
            terminal_seen = True
            usage = convert_usage(_as_dict(_as_dict(event.get("response")).get("usage")))
        elif etype in ("error", "response.failed", "response.incomplete"):
            if error_seen:
                continue
            error_seen = True
            if not config.legacy_stream_errors:
                terminal_seen = True
                response = _as_dict(event.get("response"))
                usage = convert_usage(_as_dict(response.get("usage"))) if response.get("usage") else None
                reason = str(_as_dict(response.get("incomplete_details")).get("reason") or "")
                if etype == "response.incomplete" and reason in ("max_output_tokens", "content_filter"):
                    finish_reason = "length" if reason == "max_output_tokens" else "content_filter"
                    continue
                detail = _as_dict(event.get("error")) or _as_dict(response.get("error"))
                raise ResponsesUpstreamError(502, f"{etype}: {detail or reason or 'upstream stream failed'}")
            # 已经开始流式输出之后才失败：HTTP 状态改不了了，至少把原因留进日志。
            detail = _as_dict(event.get("error")) or _as_dict(_as_dict(event.get("response")).get("error"))
            logger.error(
                "[%s] 上游流中失败 type=%s code=%s message=%s（已发正文=%s）",
                config.log_label, etype, detail.get("code"),
                str(detail.get("message") or "")[:_ERROR_BODY_LIMIT], saw_text,
            )

    if not terminal_seen and not config.legacy_stream_errors:
        raise ResponsesUpstreamError(502, "Responses 流在终止事件之前断开")
    yield chunk({}, finish_reason=finish_reason or ("tool_calls" if tool_index_by_item else "stop"))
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


async def collect_chat_completion(
    body: Dict[str, Any], access_token: str, config: ResponsesBackendConfig
) -> Dict[str, Any]:
    """``stream:false`` 的请求：内部仍走流式，聚合成普通 ``chat.completion`` 响应。"""
    text_parts: List[str] = []
    reasoning_parts: List[str] = []
    tool_calls: Dict[int, Dict[str, Any]] = {}
    finish_reason = "stop"
    usage: Optional[Dict[str, Any]] = None
    head: Dict[str, Any] = {}
    async for piece in iter_chat_chunks(body, access_token, config):
        if not head:
            head = {k: piece[k] for k in ("id", "created", "model") if k in piece}
        if piece.get("usage"):
            usage = _as_dict(piece.get("usage"))
        for raw_choice in _as_list(piece.get("choices")):
            choice = _as_dict(raw_choice)
            delta = _as_dict(choice.get("delta"))
            if delta.get("content"):
                text_parts.append(str(delta["content"]))
            if delta.get("reasoning_content"):
                reasoning_parts.append(str(delta["reasoning_content"]))
            if delta.get("tool_calls"):
                _merge_tool_call_delta(tool_calls, delta)
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
    message: Dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    out: Dict[str, Any] = {
        "id": str(head.get("id") or (f"chatcmpl-{config.name}-" + uuid.uuid4().hex[:24])),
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
def _normalized_base(url: Any) -> str:
    return str(url or "").strip().rstrip("/")


def chat_only_reason(
    completion_kwargs: Mapping[str, Any], config: ResponsesBackendConfig
) -> Optional[str]:
    """这份请求是否用了 **Chat Completions 独占**的能力；是则回原因（调用方回落 chat 路）。

    两类判据：
    - **prefill 续写**：静默救回的 ``content_prefill`` 通道靠给末条 assistant 打
      ``prefix``/``partial`` 标记续写（见 ``thinking_config.reply_rescue_plan_for_model``）。
      Responses 的 ``input`` 没有"接着这段写"的表达，硬转会变成普通历史回放 —— 救回步
      必然失效。
    - **请求级 api_base 覆盖**：救回步同时把端点改到 ``api.deepseek.com/beta``（prefix 只
      在 beta 口可用）。既然调用方点名了另一个 chat 端点，就不该被 Responses 劫走。

    ``chat_fallback_ok=False`` 的后端（siwc：OAuth 令牌只授权 Responses）恒回 None ——
    它没有 chat 路可退，回落只会换来一个 401。
    """
    if not config.chat_fallback_ok:
        return None
    for raw in _as_list(completion_kwargs.get("messages")):
        msg = _as_dict(raw)
        if msg.get("prefix") is True or msg.get("partial") is True:
            return "prefill"
    api_base = _normalized_base(completion_kwargs.get("api_base"))
    if api_base and api_base not in {
        _normalized_base(config.base_url),
        _normalized_base(config.base_url).removesuffix("/v1"),
    }:
        return f"api_base={api_base}"
    return None


def backend_for_completion_kwargs(
    completion_kwargs: Mapping[str, Any],
) -> Optional[ResponsesBackendConfig]:
    """这份 completion kwargs 该走哪个 Responses 后端；None = 走 litellm。

    判据是 :data:`FLOPS_BACKEND_KWARG` sentinel（由 ``get_litellm_model_and_kwargs``
    写入）。命中但该请求用了 Chat 独占能力时回 None（见 :func:`chat_only_reason`）。

    Raises:
        ResponsesUpstreamError: sentinel 指向未注册的后端名 —— 供应商模块没被 import，
            悄悄回落 litellm 会拿着 OAuth token 去打 chat/completions 换一个莫名 401，
            不如当场说清。
    """
    name = str(completion_kwargs.get(FLOPS_BACKEND_KWARG) or "").strip()
    if not name:
        return None
    config = get_backend(name)
    if config is None:
        raise ResponsesUpstreamError(
            501, f"Responses 后端 {name!r} 未注册（供应商模块未被 import）"
        )
    reason = chat_only_reason(completion_kwargs, config)
    if reason is not None:
        logger.info("[%s] 本步回落 chat/completions：%s", config.log_label, reason)
        return None
    return config


def _connect_failure(exc: httpx.HTTPError, config: ResponsesBackendConfig) -> ResponsesUpstreamError:
    """httpx 的连接/读写故障 → 502 形态的 :class:`ResponsesUpstreamError`。

    两件事都要它：
    - **可重试**：裸 ``httpx.ConnectError`` 既不在 ``_TRANSIENT_LLM_EXC_NAMES``（那是 litellm
      的异常名表）里，``str(exc)`` 还常常是空串，产品层的瞬时判据两头都落空 —— 一次代理抖动
      就成了硬错。502 在 ``_TRANSIENT_LLM_STATUS`` 里，退避重试照常生效。
    - **有话可说**：空消息会让用户看到"调用模型 X 时发生错误："后面什么都没有。
    """
    detail = str(exc) or "(无错误详情)"
    target = config.upstream_label or config.log_label
    return ResponsesUpstreamError(502, f"连接 {target} 失败：{type(exc).__name__}: {detail}")


def chat_body_from_completion_kwargs(
    completion_kwargs: Dict[str, Any], config: ResponsesBackendConfig
) -> Tuple[Dict[str, Any], str]:
    """产品层 completion kwargs → ``(Chat 请求体, access_token)``。

    - ``api_key`` 当 Bearer 用（siwc 下它就是 OAuth access_token），从请求体里剔除；
    - sentinel 与 litellm 专用键（``api_base`` / ``extra_headers``）一并剔除 —— 端点由
      ``config`` 定死，``extra_headers`` 是 litellm 的 UA 伪装位，与 Responses 无关；
    - ``model`` 形如 ``openai/<slug>``（见 ``get_litellm_model_and_kwargs``），
      Responses 要的是裸 slug，这里按 ``config.model_prefix_strip`` 剥前缀。
    """
    body = dict(completion_kwargs)
    token = str(body.pop("api_key", "") or "")
    body.pop(FLOPS_BACKEND_KWARG, None)
    body.pop("api_base", None)
    body.pop("extra_headers", None)
    model = str(body.get("model") or "").strip()
    for prefix in config.model_prefix_strip:
        if model.startswith(prefix):
            model = model[len(prefix) :]
            break
    body["model"] = model
    return (body, token)


async def open_responses_stream(
    config: ResponsesBackendConfig, **completion_kwargs: Any
) -> AsyncIterator[StreamChunk]:
    """Responses 后端的流式补全：进程内把 Chat kwargs 翻成 Responses 请求，回四型 chunk 流。

    与 ``litellm.acompletion`` 同约定：**返回之前**就把上游状态码定死 —— 先拉第一块（上游
    4xx/5xx 在首个事件之前出现），这样首字节前的瞬时错误仍落在调用方的退避重试里；拿到流
    之后才失败的，照 litellm 的样子在迭代中抛。

    Raises:
        ResponsesUpstreamError: 上游在首个事件之前拒绝（``status_code`` 供瞬时判据用）。
    """
    body, token = chat_body_from_completion_kwargs(completion_kwargs, config)
    if not token:
        raise ResponsesUpstreamError(401, config.missing_token_message)

    chunks = iter_chat_chunks(body, token, config)
    try:
        first: Optional[Dict[str, Any]] = await chunks.__anext__()
    except StopAsyncIteration:
        first = None
    except ResponsesUpstreamError as exc:
        await chunks.aclose()
        raise ResponsesUpstreamError(exc.status_code, upstream_error_message(exc, config)) from exc
    except httpx.HTTPError as exc:
        await chunks.aclose()
        raise _connect_failure(exc, config) from exc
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
            raise _connect_failure(exc, config) from exc
        finally:
            await chunks.aclose()

    return _iter()


__all__ = [
    "FLOPS_BACKEND_KWARG",
    "ResponsesBackendConfig",
    "ResponsesUpstreamError",
    "backend_for_completion_kwargs",
    "build_responses_payload",
    "chat_body_from_completion_kwargs",
    "chat_only_reason",
    "collect_chat_completion",
    "convert_tool_choice",
    "convert_tools",
    "convert_usage",
    "get_backend",
    "iter_chat_chunks",
    "iter_responses_events",
    "open_responses_stream",
    "register",
    "split_instructions_and_input",
    "upstream_error_message",
]
