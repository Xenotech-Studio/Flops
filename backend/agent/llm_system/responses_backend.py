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
  思考正文转出；SIWC 使用独立的 ``emit_reasoning_summary`` 转出可展示摘要；
- **出网**：``use_proxy``（api.openai.com 需代理；国内上游必须直连）。httpx 一律
  ``trust_env=False``，不吃进程 env 里的 HTTP(S)_PROXY。

转换范围：开头 ``system``/``developer`` → ``instructions``；SIWC 历史中间的指令
保留原位置并使用 ``developer`` 角色（其余后端保留原兼容行为）；其余消息 → ``input`` 条目；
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

from contextlib import AsyncExitStack, aclosing

from agent.llm_system.stream_lifetime import ClosingStream
from agent.llm_system.cache_diagnostics import CacheProbe, CACHE_DIAGNOSTIC_KWARG
from agent.llm_system.wire_prep import (
    DANGLING_TOOL_CALL_FILLER, match_history_outputs, remap_duplicate_call_id,
)

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field, replace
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
from agent.llm_system.tls_context import shared_ssl_context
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
from agent.llm_system import auxiliary_observation
from agent.llm_system.responses_diagnostics import ResponsesDiagnostics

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

    emit_reasoning_summary: bool = False
    """可展示 reasoning summary 转入 reasoning 通道；不代表隐藏推理正文。"""

    preserve_message_order: bool = False
    """保留历史指令位置；SIWC 仅接受 developer 输入，不接受 system 输入。"""

    legacy_stream_errors: bool = False
    log_diagnostics: bool = True
    """保留既有后端的流中错误日志与 stop 行为（仅 SIWC 兼容）。"""

    use_proxy: bool = False
    """出网是否带 :func:`agent.llm_system.proxy_config.get_proxy_url`。"""

    read_timeout: Optional[float] = _READ_TIMEOUT
    """HTTP read inactivity timeout; None waits for upstream termination or explicit stop."""

    preserve_response_items: bool = False
    """Opt-in native history: retain completed items without turning hosted tools into local calls."""

    hosted_item_types: frozenset[str] = frozenset()
    validate_output_item: Optional[Callable[[Dict[str, Any]], None]] = None
    usage_adapter: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None
    retain_incomplete_items: bool = False
    """Channel opt-ins for hosted items and terminal partial state; legacy behavior stays unchanged."""

    request_headers: Optional[Callable[[str], Mapping[str, str]]] = None
    """Token-derived protocol headers; request-scoped and never part of the JSON body."""

    payload_headers: Optional[Callable[[Mapping[str, Any]], Mapping[str, str]]] = None
    """Optional channel protocol headers derived from its final payload; no global state."""

    safe_error: Optional[Callable[[str], str]] = None
    """Optional safe error projection for credential-bearing subscription channels."""

    auth_header: str = "Authorization"
    auth_scheme: str = "Bearer"

    missing_token_message: str = "缺少 api_key"
    """``api_key`` 为空时回的 401 文案。"""

    auth_expired_prefix: str = ""
    """上游 401/403 时追加在响应体前的门槛文案（空则不加）。"""

    chat_fallback_ok: bool = False
    """该后端遇到 Chat-only 请求（见 :func:`chat_only_reason`）时可否回落 litellm 的
    chat/completions 路。siwc 不行（OAuth 令牌只授权 Responses），国内直连供应商可以。"""

    custom_iter_chat_chunks: Optional[
        Callable[[Dict[str, Any], str, "ResponsesBackendConfig"], AsyncGenerator[Dict[str, Any], None]]
    ] = None
    """可选自定义协议流生成器（如 Google Gemini 原生 REST / Anthropic Messages 原生 REST）。
    设置后 :func:`iter_chat_chunks` 直接委托给它，复用同一套 sentinel、流式/聚合与 NativeHistory 管道。"""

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


_SAFE_CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
_SAFE_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9.+/-]{1,64}$")


def _sanitized_response_meta(headers: Any) -> Dict[str, Any]:
    """提取脱敏上游响应元信息（仅 MIME 类型与严格字符集关联 ID，绝不含正文/密钥/敏感头）。"""
    if headers is None or not hasattr(headers, "get"):
        return {}
    meta: Dict[str, Any] = {}
    raw_ct = str(headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if raw_ct and _SAFE_MEDIA_TYPE_RE.fullmatch(raw_ct):
        meta["content_type"] = raw_ct
    for hdr in ("x-request-id", "request-id", "openai-request-id", "x-trace-id"):
        val = str(headers.get(hdr) or "").strip()
        if val and _SAFE_CORRELATION_ID_RE.fullmatch(val):
            meta["request_id"] = val
            break
    cf_ray = str(headers.get("cf-ray") or "").strip()
    if cf_ray and _SAFE_CORRELATION_ID_RE.fullmatch(cf_ray):
        meta["cf_ray"] = cf_ray
    if str(headers.get("cf-mitigated") or "").strip():
        meta["cf_mitigated"] = True
    return meta


class ResponsesUpstreamError(RuntimeError):
    """上游 HTTP / 业务错误或 Responses 流失败。

    带 ``status_code`` 是为了让产品层的 ``_is_transient_llm_error`` 能照常判瞬时
    （429 / 5xx 退避重试、401 立即上抛）。
    """

    def __init__(
        self,
        status_code: int,
        body: str,
        *,
        retryable: Optional[bool] = None,
        response_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(f"HTTP {status_code}: {body[:_ERROR_BODY_LIMIT]}")
        self.status_code = status_code
        # HTTP auth/validation failures cannot turn transient through text hints.
        self.retryable = False if status_code in (400, 401, 403, 404, 422) else retryable
        self.response_diagnostics: Dict[str, Any] = {}
        self.response_meta: Dict[str, Any] = dict(response_meta) if response_meta else {}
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
def split_instructions_and_input(
    messages: List[Any], *, preserve_message_order: bool = False
) -> Tuple[str, List[Dict[str, Any]]]:
    """``messages`` → ``(instructions, input)``。

    - 默认将 ``system`` / ``developer`` 合并进 instructions，兼容现有非 OpenAI 后端；
    - ``preserve_message_order`` 保留历史中间的 instruction 消息位置（system 映射到 developer），只将开头连续块
      放进 instructions，避免把新轮次元信息搬到所有历史之前。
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
    history_started = False
    for raw in messages:
        msg = _as_dict(raw)
        role = str(msg.get("role") or "").strip()
        content = msg.get("content")
        if role in ("system", "developer"):
            text = _content_text(content)
            if text:
                if preserve_message_order and history_started:
                    items.append({"type": "message", "role": "developer",
                                  "content": [{"type": "input_text", "text": text}]})
                else:
                    instructions.append(text)
            continue
        history_started = True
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
        if isinstance(fn.get("strict"), bool):
            converted["strict"] = fn["strict"]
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
    instructions, items = split_instructions_and_input(
        _as_list(body.get("messages")), preserve_message_order=config.preserve_message_order
    )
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

    final_input = payload.get("input")
    if isinstance(final_input, list):
        payload["input"] = _ensure_unique_responses_call_ids(cast(List[Dict[str, Any]], final_input))

    handled = _HANDLED_CHAT_PARAMS | set(config.forward_params) | set(config.consumed_params)
    dropped = sorted(k for k in body if k not in handled)
    return (payload, dropped)


def _ensure_unique_responses_call_ids(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Responses API 出口最后一道 call_id 唯一性防线。

    正常路径（无重复）：单遍 O(K) 集合扫描直接原样返回，零拷贝、零 JSON 解析。
    慢路径（仅当有调用方绕过 balance_tool_calls_for_wire 或原生 _responses_history 泄漏重复时）：
    使用原始位置确定归属与配对。保留归属不明确的原始输出，缺失响应的调用使用占位。
    """
    seen_fc: set[str] = set()
    seen_fco: set[str] = set()
    has_dup = False
    for item in items:
        itype = item.get("type")
        if itype == "function_call":
            cid = str(item.get("call_id") or "").strip()
            if cid:
                if cid in seen_fc or cid in seen_fco:
                    has_dup = True
                    break
                seen_fc.add(cid)
        elif itype == "function_call_output":
            cid = str(item.get("call_id") or "").strip()
            if cid:
                if cid in seen_fco:
                    has_dup = True
                    break
                seen_fco.add(cid)
    if not has_dup and seen_fc == seen_fco:
        return items

    batches_by_id: Dict[str, Dict[int, List[int]]] = {}
    outputs_by_id: Dict[str, List[int]] = {}
    batch_starts: Dict[int, int] = {}
    batch_start = 0
    length = len(items)
    for index, item in enumerate(items):
        kind = item.get("type")
        if kind == "function_call":
            cid = str(item.get("call_id") or "").strip()
            if cid:
                batches_by_id.setdefault(cid, {}).setdefault(batch_start, []).append(index)
                batch_starts[batch_start] = index
        else:
            batch_start = index + 1
            if kind == "function_call_output":
                cid = str(item.get("call_id") or "").strip()
                if cid:
                    outputs_by_id.setdefault(cid, []).append(index)

    matches: Dict[int, int] = {}
    consumed: set[int] = set()
    for cid, batches in batches_by_id.items():
        positions = outputs_by_id.get(cid, [])
        boundaries = [*batches, length]
        for start, end in zip(boundaries, boundaries[1:]):
            calls = batches[start]
            outputs = match_history_outputs(positions, batch_starts[start] + 1, end, end, len(calls))
            matches.update(zip(calls, outputs))
            consumed.update(outputs)

    used_ids = set(batches_by_id) | set(outputs_by_id)
    emitted: set[str] = set()
    seq_hints: Dict[str, int] = {}
    out: List[Dict[str, Any]] = []
    pending_outputs: List[Dict[str, Any]] = []
    for index, item in enumerate(items):
        kind = item.get("type")
        if kind == "function_call":
            cid = str(item.get("call_id") or "").strip()
            if cid:
                mapped = remap_duplicate_call_id(cid, used_ids, seq_hints) if cid in emitted else cid
                emitted.add(mapped)
                if item.get("call_id") != mapped:
                    item = {**item, "call_id": mapped}
                pos = matches.get(index)
                output = items[pos] if pos is not None else {
                    "type": "function_call_output", "output": DANGLING_TOOL_CALL_FILLER,
                }
                pending_outputs.append(output if output.get("call_id") == mapped
                                       else {**output, "call_id": mapped})
        else:
            out.extend(pending_outputs)
            pending_outputs.clear()
            if index in consumed:
                continue
            if kind == "function_call_output" and item.get("call_id"):
                cid = str(item["call_id"])
                raw_out = item.get("output")
                text = raw_out if isinstance(raw_out, str) else json.dumps(raw_out, ensure_ascii=False)
                item = {"type": "message", "role": "user", "content": [{
                    "type": "input_text",
                    "text": f"[历史工具输出保留（归属不明确），原 call_id={cid}]\n{text}",
                }]}
        out.append(item)
    out.extend(pending_outputs)
    logger.warning("RESPONSES_DUPLICATE_CALL_ID_GUARD")
    return out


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
    if not isinstance(usage.get("input_tokens"), int) or isinstance(usage.get("input_tokens"), bool) or usage["input_tokens"] < 0:
        out["_input_tokens_missing"] = True
    cached = _as_dict(usage.get("input_tokens_details")).get("cached_tokens")
    if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0:
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    written = _as_dict(usage.get("input_tokens_details")).get("cache_write_tokens")
    if isinstance(written, int) and not isinstance(written, bool) and written >= 0:
        out["cache_creation_input_tokens"] = written
    write_details = _as_dict(_as_dict(usage.get("input_tokens_details")).get("cache_write_tokens_details"))
    safe_writes = {key: value for key, value in write_details.items()
                   if key in ("ttl_30m_tokens", "ttl_12h_tokens")
                   and isinstance(value, int) and not isinstance(value, bool) and value >= 0}
    if safe_writes:
        out.setdefault("prompt_tokens_details", {})["cache_write_tokens_details"] = safe_writes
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
    if config.request_headers is not None:
        headers.update(config.request_headers(access_token))
    if config.payload_headers is not None:
        headers.update(config.payload_headers(payload))
    def safe_error(raw: str) -> str:
        return config.safe_error(raw) if config.safe_error is not None else raw
    timeout = httpx.Timeout(
        connect=_CONNECT_TIMEOUT, read=config.read_timeout, write=_WRITE_TIMEOUT, pool=_CONNECT_TIMEOUT
    )
    proxy = get_proxy_url() if config.use_proxy else None
    async with httpx.AsyncClient(trust_env=False, proxy=proxy, timeout=timeout,
                                 verify=shared_ssl_context(),
                                 **request_capture.http_options()) as client:
        async with AsyncExitStack() as stack:
            with auxiliary_observation.endpoint(config.endpoint, "responses"):
                resp = await stack.enter_async_context(
                    client.stream("POST", config.endpoint, json=payload, headers=headers),
                )
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", "replace")
                retryable: Optional[bool] = None
                if resp.status_code == 429:
                    try:
                        data = _as_dict(json.loads(raw))
                        detail = _as_dict(data.get("error")) or data
                        if (detail.get("code") or detail.get("type")) in ("insufficient_quota", "usage_limit_reached"):
                            retryable = False
                    except ValueError:
                        pass
                raise ResponsesUpstreamError(
                    resp.status_code,
                    safe_error(raw),
                    retryable=retryable,
                    response_meta=_sanitized_response_meta(resp.headers),
                )
            if "application/json" in resp.headers.get("content-type", "").lower():
                raw = (await resp.aread()).decode("utf-8", "replace")
                try:
                    obj = _as_dict(json.loads(raw))
                except ValueError:
                    obj = {}
                # 业务码不是 HTTP 状态；保留供应商 code/msg/message。
                resp_meta = _sanitized_response_meta(resp.headers)
                if obj.get("success") is False or obj.get("error"):
                    raise ResponsesUpstreamError(400, safe_error(raw), response_meta=resp_meta)
                raise ResponsesUpstreamError(502, f"预期 SSE，收到 JSON: {safe_error(raw)}", response_meta=resp_meta)
            async for line in resp.aiter_lines():
                if line.lstrip().startswith("{"):
                    try:
                        envelope = json.loads(line)
                    except ValueError:
                        envelope = None
                    if isinstance(envelope, dict):
                        obj = cast(Dict[str, Any], envelope)
                        if obj.get("success") is False or obj.get("error"):
                            raise ResponsesUpstreamError(400, safe_error(line))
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
                        raise ResponsesUpstreamError(400, safe_error(data))
                    yield event


async def iter_chat_chunks(
    body: Dict[str, Any], access_token: str, config: ResponsesBackendConfig
) -> AsyncGenerator[Dict[str, Any], None]:
    """Chat 请求体 → ``chat.completion.chunk`` 序列（最后一块带 usage，无 ``[DONE]``）。"""
    from agent.conversation_system.agent_run_crypto import active_agent_run_crypto

    protected = active_agent_run_crypto.get() is not None
    if protected:
        config = replace(config, log_diagnostics=False, store=False)
    probe = body.pop(CACHE_DIAGNOSTIC_KWARG, None)
    if protected:
        probe = None
    if config.custom_iter_chat_chunks is not None:
        async for piece in config.custom_iter_chat_chunks(body, access_token, config):
            yield piece
        return
    probe = probe if (config.name in ("siwc", "codex") and isinstance(probe, CacheProbe)
                      and probe.model.startswith(config.name + "/")) else None
    payload, dropped = build_responses_payload(body, config)
    if probe is not None:
        probe.request(payload)
    if dropped:
        logger.debug(
            "[%s] Responses 不支持、已剥掉的参数: %s", config.log_label, ", ".join(dropped)
        )
    model = str(payload.get("model") or "")
    completion_id = f"chatcmpl-{config.name}-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    diagnostics = ResponsesDiagnostics(completion_id, config.name)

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
    tool_arguments: Dict[str, str] = {}
    native_items: Dict[int, Dict[str, Any]] = {}
    native_text: Dict[str, str] = {}
    item_indexes: Dict[str, int] = {}
    reasoning_text: Dict[Tuple[str, int], str] = {}
    hosted_observed = False

    def event_item_key(event: Dict[str, Any]) -> str:
        index = item_indexes.get(str(event.get("item_id") or ""), int(event.get("output_index") or 0))
        return str(index)

    hosted_types = {"web_search_call", "file_search_call", "code_interpreter_call", "image_generation_call", "mcp_call", "mcp_list_tools"} | config.hosted_item_types

    def provider_event(kind: str, data: Dict[str, Any], commits: bool = False) -> Dict[str, Any]:
        nonlocal hosted_observed
        hosted_observed = hosted_observed or commits
        return {"_flops_provider_event": {"event": kind, "data": data, "commits_output": commits}}

    def complete_text(text: str, key: str) -> List[Dict[str, Any]]:
        nonlocal saw_text
        prior = native_text.get(key, "")
        if not text:
            return []
        if not text.startswith(prior):
            raise ResponsesUpstreamError(422, "inconsistent completed output text", retryable=False)
        suffix = text[len(prior):]
        native_text[key] = text
        if not suffix:
            return []
        saw_text = True
        return [chunk(with_role({"content": suffix}))]

    def observe_native_item(item: Dict[str, Any], index: int) -> List[Dict[str, Any]]:
        # Parsing is common to all Responses channels; preserving native history
        # and exposing hosted activities remain separate opt-in capabilities.
        if config.validate_output_item is not None:
            config.validate_output_item(item)
        kind = str(item.get("type") or "")
        if kind not in hosted_types | {"message", "reasoning", "function_call"}:
            raise ResponsesUpstreamError(422, "unsupported native Responses output item", retryable=False)
        if item.get("id"):
            item_indexes[str(item["id"])] = index
        if config.preserve_response_items:
            native_items[index] = item
        emitted: List[Dict[str, Any]] = []
        if kind in hosted_types:
            if not config.preserve_response_items:
                raise ResponsesUpstreamError(422, "unsupported hosted tool output; automatic replay disabled", retryable=False)
            from agent.llm_system.responses_metadata import hosted_display
            emitted.append(provider_event("hosted_tool", hosted_display(item, index), True))
        elif kind == "message":
            for part_index, raw in enumerate(_as_list(item.get("content"))):
                part = _as_dict(raw)
                if part.get("type") not in ("output_text", "refusal"):
                    raise ResponsesUpstreamError(422, "unsupported Responses message content", retryable=False)
                if part.get("type") == "refusal" and str(part.get("refusal") or ""):
                    emitted.append(provider_event("refusal", {}, False))
                text = str(part.get("text") or part.get("refusal") or "")
                emitted.extend(complete_text(text, f"{index}:{part_index}"))
            if config.preserve_response_items:
                from agent.llm_system.responses_metadata import citation_display
                citations = citation_display(item)
                if citations:
                    emitted.append(provider_event("citations", {"item_id": str(item.get("id") or index), "citations": citations}))
        elif kind == "function_call":
            key = str(index)
            if key not in tool_index_by_item:
                tool_index_by_item[key] = len(tool_index_by_item)
                emitted.append(chunk(with_role({"tool_calls": [{"index": tool_index_by_item[key],
                    "id": str(item.get("call_id") or item.get("id") or ""), "type": "function",
                    "function": {"name": str(item.get("name") or ""), "arguments": ""}}]})))
            previous = tool_arguments.get(key, "")
            full = str(item.get("arguments") or "")
            if full and not full.startswith(previous):
                raise ResponsesUpstreamError(422, "inconsistent function arguments", retryable=False)
            suffix = full[len(previous):]
            if suffix:
                tool_arguments[key] = full
                emitted.append(chunk(with_role({"tool_calls": [{"index": tool_index_by_item[key], "function": {"arguments": suffix}}]})))
        return emitted
    usage: Optional[Dict[str, Any]] = None
    saw_text = False
    summary_text: Dict[Tuple[str, int], str] = {}
    # Only completed reasoning items are evidence: output_item.added can carry
    # partial encrypted content. Store counts, never retain/forward the blob.
    encrypted_lengths: Dict[str, int] = {}

    def observe_reasoning_item(item: Dict[str, Any], index: Any) -> List[Dict[str, Any]]:
        if item.get("type") != "reasoning":
            return []
        item_key = str(index)
        encrypted = item.get("encrypted_content")
        if isinstance(encrypted, str) and encrypted.strip():
            encrypted_lengths[item_key] = max(encrypted_lengths.get(item_key, 0), len(encrypted.strip()))
        missing: List[Dict[str, Any]] = []
        if config.emit_reasoning_summary:
            for summary_index, raw in enumerate(_as_list(item.get("summary"))):
                part = _as_dict(raw)
                text = part.get("text")
                if part.get("type") != "summary_text" or not isinstance(text, str):
                    continue
                key = (item_key, summary_index)
                previous = summary_text.get(key, "")
                suffix = text[len(previous):] if text.startswith(previous) else ""
                if suffix:
                    summary_text[key] = text
                    missing.append(chunk(with_role({"reasoning_content": suffix})))
        if config.emit_reasoning:
            for content_index, raw in enumerate(_as_list(item.get("content"))):
                part = _as_dict(raw)
                if part.get("type") != "reasoning_text" or not isinstance(part.get("text"), str):
                    continue
                text = str(part["text"])
                key = (item_key, content_index)
                previous = reasoning_text.get(key, "")
                suffix = text[len(previous):] if text.startswith(previous) else ""
                if suffix:
                    reasoning_text[key] = text
                    missing.append(chunk(with_role({"reasoning_content": suffix})))
        return missing

    terminal_seen = False
    error_seen = False
    finish_reason: Optional[str] = None

    try:
        async with aclosing(iter_responses_events(payload, access_token, config)) as events:
            async for event in events:
                diagnostics.observe(event)
                if probe is not None:
                    probe.terminal(event)
                etype = str(event.get("type") or "")
                if etype == "response.completed":
                    response_status = _as_dict(event.get("response")).get("status")
                    if response_status in ("failed", "cancelled", "incomplete"):
                        etype = "response.incomplete" if response_status == "incomplete" else "response.failed"
                if config.preserve_response_items:
                    # Hosted inputs remain provider data; never route their argument
                    # deltas through the local function-call execution channel.
                    event_index = event.get("output_index")
                    hosted_index = item_indexes.get(str(event.get("item_id") or ""),
                        event_index if isinstance(event_index, int) and not isinstance(event_index, bool) else None)
                    hosted_item = native_items.get(hosted_index, {}) if hosted_index is not None else {}
                    hosted_input_field = ("input" if etype in ("response.custom_tool_call_input.delta", "response.custom_tool_call_input.done")
                        else "arguments" if etype in ("response.function_call_arguments.delta", "response.function_call_arguments.done") else None)
                    if hosted_input_field is not None and hosted_index is not None and hosted_item.get("type") in hosted_types:
                        value = event.get("delta" if etype.endswith(".delta") else hosted_input_field)
                        if isinstance(value, str):
                            updated_item = {**hosted_item, hosted_input_field:
                                str(hosted_item.get(hosted_input_field) or "") + value if etype.endswith(".delta") else value}
                            for native in observe_native_item(updated_item, hosted_index):
                                yield native
                        continue
                    if any(etype.startswith("response." + kind + ".") for kind in hosted_types):
                        identity = event.get("item_id") or hosted_item.get("id") or hosted_item.get("call_id")
                        yield provider_event("hosted_tool", {**({"id": str(identity)} if identity else {}),
                            **({"output_index": hosted_index} if hosted_index is not None else {}),
                            "type": etype.split(".")[1], "status": etype.rsplit(".", 1)[-1]}, True)
                        continue
                if etype in ("response.output_text.delta", "response.refusal.delta"):
                    text = str(event.get("delta") or "")
                    if not text:
                        continue
                    if etype == "response.refusal.delta":
                        yield provider_event("refusal", {}, False)
                    saw_text = True
                    key = event_item_key(event) + ":" + str(int(event.get("content_index") or 0))
                    native_text[key] = native_text.get(key, "") + text
                    yield chunk(with_role({"content": text}))
                elif etype in ("response.output_text.done", "response.refusal.done"):
                    if etype == "response.refusal.done" and str(event.get("refusal") or ""):
                        yield provider_event("refusal", {}, False)
                    key = event_item_key(event) + ":" + str(int(event.get("content_index") or 0))
                    for missing in complete_text(str(event.get("text") or event.get("refusal") or ""), key):
                        yield missing
                elif etype in ("response.reasoning_text.delta", "response.reasoning_text.done") and config.emit_reasoning:
                    # 思考增量：转 Chat 口径的 reasoning_content，由 stream_chunks 统一映成
                    # ReasoningStreamChunk（OpenAI 不发此事件，故 siwc 配置关着这条分支）。
                    key = (event_item_key(event), int(event.get("content_index") or 0))
                    previous = reasoning_text.get(key, "")
                    text = str(event.get("delta" if etype.endswith(".delta") else "text") or "")
                    if etype.endswith(".done"):
                        text = text[len(previous):] if text.startswith(previous) else ""
                    if not text:
                        continue
                    reasoning_text[key] = previous + text
                    yield chunk(with_role({"reasoning_content": text}))
                elif config.emit_reasoning_summary and etype in (
                    "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done",
                ):
                    key = (event_item_key(event),
                           int(event.get("summary_index") or 0))
                    previous = summary_text.get(key, "")
                    text = str(event.get("delta" if etype.endswith(".delta") else "text") or "")
                    if etype.endswith(".done"):
                        # done 包含完整文本；仅补尚未流出的后缀，不重复 delta。
                        text = text[len(previous):] if text.startswith(previous) else ""
                    if text:
                        summary_text[key] = previous + text
                        yield chunk(with_role({"reasoning_content": text}))
                elif etype == "response.output_item.added":
                    item = _as_dict(event.get("item"))
                    if config.validate_output_item is not None:
                        config.validate_output_item(item)
                    index = int(event.get("output_index") or 0)
                    if item.get("id"):
                        item_indexes[str(item["id"])] = index
                    if item.get("type") == "function_call" or item.get("type") in hosted_types:
                        for native in observe_native_item(item, index):
                            yield native
                    elif item.get("type") not in {"message", "reasoning"}:
                        raise ResponsesUpstreamError(422, "unsupported native Responses output item", retryable=False)
                elif etype == "response.output_item.done":
                    for native in observe_native_item(_as_dict(event.get("item")), int(event.get("output_index") or 0)):
                        if _as_dict(_as_dict(_as_list(native.get("choices"))[0] if native.get("choices") else {}).get("delta")).get("content"):
                            saw_text = True
                        yield native
                    for missing in observe_reasoning_item(_as_dict(event.get("item")), event.get("output_index", "")):
                        yield missing
                elif etype == "response.function_call_arguments.delta":
                    key = event_item_key(event)
                    if key not in tool_index_by_item:
                        raise ResponsesUpstreamError(422, "function arguments before call identity", retryable=False)
                    index = tool_index_by_item[key]
                    fragment = str(event.get("delta") or "")
                    tool_arguments[key] = tool_arguments.get(key, "") + fragment
                    if not fragment:
                        continue
                    yield chunk(with_role({"tool_calls": [{
                        "index": index,
                        "function": {"arguments": fragment},
                    }]}))
                elif etype == "response.function_call_arguments.done":
                    key = event_item_key(event)
                    if key not in tool_index_by_item:
                        raise ResponsesUpstreamError(502, "function arguments before call identity")
                    previous = tool_arguments.get(key, "")
                    full = str(event.get("arguments") or "")
                    if not full.startswith(previous):
                        raise ResponsesUpstreamError(422, "inconsistent function arguments", retryable=False)
                    tool_arguments[key] = full
                    if full[len(previous):]:
                        yield chunk(with_role({"tool_calls": [{"index": tool_index_by_item[key],
                            "function": {"arguments": full[len(previous):]}}]}))
                elif etype == "response.completed":
                    terminal_seen = True
                    response = _as_dict(event.get("response"))
                    usage = convert_usage(_as_dict(response.get("usage")))
                    if config.usage_adapter is not None:
                        usage.update(config.usage_adapter(_as_dict(response.get("usage"))))
                        yield provider_event("research_usage", {**usage, "upstream_status": "completed"})
                    for index, raw in enumerate(_as_list(response.get("output"))):
                        for native in observe_native_item(_as_dict(raw), index):
                            yield native
                        for missing in observe_reasoning_item(_as_dict(raw), index):
                            yield missing
                    if config.preserve_response_items:
                        break  # Codex terminal is sufficient; do not wait for socket EOF.
                elif etype in ("error", "response.failed", "response.incomplete"):
                    if error_seen:
                        continue
                    error_seen = True
                    if not config.legacy_stream_errors:
                        terminal_seen = True
                        response = _as_dict(event.get("response"))
                        usage = convert_usage(_as_dict(response.get("usage"))) if response.get("usage") else None
                        if config.usage_adapter is not None:
                            usage = usage or {}
                            usage.update(config.usage_adapter(_as_dict(response.get("usage"))))
                            yield provider_event("research_usage", {**usage, "upstream_status": response.get("status") or etype.split(".")[-1]})
                        if config.retain_incomplete_items:
                            for index, raw in enumerate(_as_list(response.get("output"))):
                                for native in observe_native_item(_as_dict(raw), index):
                                    yield native
                                for missing in observe_reasoning_item(_as_dict(raw), index):
                                    yield missing
                        reason = str(_as_dict(response.get("incomplete_details")).get("reason") or "")
                        if etype == "response.incomplete" and (reason in ("max_output_tokens", "content_filter") or config.retain_incomplete_items):
                            finish_reason = "length" if reason == "max_output_tokens" else "content_filter"
                            if config.retain_incomplete_items:
                                finish_reason = "length" if reason != "content_filter" else "content_filter"
                                break
                            continue
                        detail = _as_dict(event.get("error")) or _as_dict(response.get("error"))
                        detail_text = json.dumps(detail) if config.safe_error is not None else str(detail or reason or 'upstream stream failed')
                        if config.safe_error is not None:
                            detail_text = config.safe_error(detail_text)
                        code = str(detail.get("code") or detail.get("type") or "")
                        permanent = code in {"insufficient_quota", "usage_limit_reached", "context_length_exceeded",
                            "invalid_api_key", "invalid_request_error", "authentication_error", "permission_denied",
                            "token_expired", "account_deactivated", "access_denied", "model_not_found", "invalid_encrypted_content"} or response.get("status") == "cancelled"
                        raise ResponsesUpstreamError(502, f"{etype}: {detail_text}", retryable=False if permanent else None)
                    # 已经开始流式输出之后才失败：HTTP 状态改不了了，至少把原因留进日志。
                    detail = _as_dict(event.get("error")) or _as_dict(_as_dict(event.get("response")).get("error"))
                    if config.log_diagnostics and not auxiliary_observation.is_observing():
                        logger.error(
                            "[%s] 上游流中失败 type=%s code=%s message=%s（已发正文=%s）",
                            config.log_label, etype, detail.get("code"),
                            str(detail.get("message") or "")[:_ERROR_BODY_LIMIT], saw_text,
                        )
        if not terminal_seen and not config.legacy_stream_errors:
            raise ResponsesUpstreamError(502, "Responses 流在终止事件之前断开")
        terminal = chunk({}, finish_reason=finish_reason or ("tool_calls" if tool_index_by_item else "stop"))
        if terminal_seen and not error_seen and (config.emit_reasoning_summary or encrypted_lengths):
            terminal["_flops_reasoning_evidence"] = {
                "reasoning_summary_chars": sum(len(text.strip()) for text in summary_text.values()),
                "encrypted_content_chars": sum(encrypted_lengths.values()),
            }
        if config.preserve_response_items and terminal_seen and (not error_seen or config.retain_incomplete_items):
            terminal["_flops_response_items"] = [native_items[i] for i in sorted(native_items)]
            terminal.setdefault("_flops_reasoning_evidence", {})
        diagnostics.terminal["finish_reason"] = finish_reason or ("tool_calls" if tool_index_by_item else "stop")
        terminal["_flops_response_diagnostics"] = diagnostics.snapshot()
        terminal.setdefault("_flops_reasoning_evidence", {})
        yield terminal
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

        if finish_reason is not None and tool_index_by_item:
            raise ResponsesUpstreamError(502, f"Incomplete tool response: {finish_reason}")
        if finish_reason is not None and config.emit_reasoning_summary and not saw_text:
            # 只有半截摘要时不能让产品层的 reasoning-only rescue 把它提升成成功正文。
            raise ResponsesUpstreamError(502, f"Incomplete summary-only response: {finish_reason}")
    except BaseException as exc:
        diagnostics.terminal["local_end"] = type(exc).__name__
        if isinstance(exc, (ResponsesUpstreamError, httpx.HTTPError)):
            setattr(exc, "response_diagnostics", diagnostics.snapshot())
            if hosted_observed or any(v.get("type") in hosted_types for v in diagnostics.items.values()):
                setattr(exc, "retryable", False)  # An upstream tool may already have run.
        raise
    finally:
        if config.log_diagnostics and not auxiliary_observation.is_observing():
            logger.info("RESPONSES_ATTEMPT_END %s", json.dumps(diagnostics.snapshot(), ensure_ascii=False))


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
    wrapped = ResponsesUpstreamError(502, f"连接 {target} 失败：{type(exc).__name__}: {detail}",
        retryable=getattr(exc, "retryable", None))
    wrapped.response_diagnostics = getattr(exc, "response_diagnostics", {})
    return wrapped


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
        wrapped = ResponsesUpstreamError(exc.status_code, upstream_error_message(exc, config), retryable=exc.retryable)
        wrapped.response_diagnostics = exc.response_diagnostics
        raise wrapped from exc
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

    return ClosingStream(_iter(), chunks)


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
