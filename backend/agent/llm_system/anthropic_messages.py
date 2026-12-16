"""Anthropic Claude 官方 Messages API 原生 REST 后端（纯 BYOK，用户自配官方 API Key）。

与 OpenRouter（``openrouter/anthropic/claude-*``）严格隔离：
本后端仅服务 ``anthropic/*`` 路由，使用用户自配的 Anthropic Console 官方 API Key
（``x-api-key`` + ``anthropic-version: 2023-06-01``），不设后台共享 key，不读取服务器环境变量
``ANTHROPIC_API_KEY``。

为什么直连原生 Messages API（``POST /v1/messages``）而不走 Anthropic 的 OpenAI 兼容口：
- Anthropic 官方明确说明 OpenAI 兼容口仅适用于轻量对比测试，不支持 Prompt Caching、不返回
  ``thinking`` 块、对 ``thinking: {"type": "adaptive"}`` 直接 400、忽略 ``reasoning_effort``；
- Claude 5.5 / 4.6+ 原生采用自适应思考（``thinking: {"type": "adaptive", "display": "summarized"}``
  + ``output_config: {"effort": ...}``），且在多轮工具调用时严格要求将先前 assistant 轮的完整
  ``thinking`` / ``redacted_thinking`` 块连同加密 ``signature`` 原样回放，否则 400；本后端借助
  产品层加密 ``NativeHistory`` 无损保存并回放完整原生 ``content`` 块；
- Claude 5.5 及 4.7+ 禁用 ``temperature`` / ``top_p`` / ``top_k``（传参即 400），且 Claude 5.5
  不再接受 ``thinking.type="disabled"`` 或 ``budget_tokens``；原生后端按模型代际精准构造请求体；
- 原生支持 ``cache_control: {"type": "ephemeral"}`` 提示词缓存与 ``image`` base64 多模态输入；
- 出网固定走 ``httpx.AsyncClient(proxy=get_proxy_url(), trust_env=False)``，不污染进程级
  ``HTTP(S)_PROXY`` 环境变量，且出网前 fail-closed 校验用户 BYOK key。
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import time
import uuid
from contextlib import AsyncExitStack
from typing import Any, AsyncGenerator, Dict, List, Mapping, Optional, Tuple, cast

import httpx

from agent.llm_system import auxiliary_observation, request_capture
from agent.llm_system import responses_backend as _core
from agent.llm_system.image_prep import image_url_to_base64_data_uri
from agent.llm_system.model_identity import market_id_of
from agent.llm_system.proxy_config import get_proxy_url
from agent.llm_system.responses_backend import (
    ResponsesBackendConfig,
    ResponsesUpstreamError,
)
from agent.llm_system.responses_metadata import NativeHistory
from agent.llm_system.tls_context import shared_ssl_context

logger = logging.getLogger(__name__)

#: 本后端的 sentinel 值（写进 completion kwargs 的 ``flops_backend``）。
ANTHROPIC_BACKEND = "anthropic"

#: Anthropic 官方 API 直连的 market id 前缀（``anthropic/<slug>``）。
ANTHROPIC_MARKET_PREFIX = "anthropic/"

#: Anthropic 官方 API base URL（不含尾斜杠）。
ANTHROPIC_API_BASE = (
    os.getenv("ANTHROPIC_API_BASE")
    or "https://api.anthropic.com"
).strip().rstrip("/")

#: Anthropic Messages API 版本头。
ANTHROPIC_VERSION = "2023-06-01"

_DEFAULT_MAX_TOKENS = 16384
_CONNECT_TIMEOUT = 20.0
_WRITE_TIMEOUT = 60.0
_DATA_URI_RE = re.compile(r"^data:([^;,]+);base64,(.+)$", re.DOTALL | re.IGNORECASE)
_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
_LEGACY_BUDGET_BY_EFFORT = {"low": 2048, "medium": 8192, "high": 24576}


def _as_dict(value: Any) -> Dict[str, Any]:
    return cast(Dict[str, Any], value) if isinstance(value, dict) else {}


def _as_list(value: Any) -> List[Any]:
    return cast(List[Any], value) if isinstance(value, list) else []


def is_anthropic_market_id(model_id: str) -> bool:
    """该 model id 是否 Anthropic Claude 官方 API 直连（剥 owner 后看 market 前缀）。"""
    return market_id_of(str(model_id or "").strip()).startswith(ANTHROPIC_MARKET_PREFIX)


def _is_claude_5_plus(bare_model: str) -> bool:
    norm = (bare_model or "").strip().lower().replace("_", ".").replace("-", ".")
    return any(p in norm for p in ("opus.5", "sonnet.5", "haiku.5", "fable.5"))


def _forbids_thinking_disabled(bare_model: str) -> bool:
    """Opus 5 / Sonnet 5 / Fable 5 不支持 ``thinking.type='disabled'``；Haiku 5.5 支持。"""
    norm = (bare_model or "").strip().lower().replace("_", ".").replace("-", ".")
    return any(p in norm for p in ("opus.5", "sonnet.5", "fable.5"))


def _is_claude_adaptive_4x(bare_model: str) -> bool:
    norm = (bare_model or "").strip().lower().replace("_", ".").replace("-", ".")
    return any(p in norm for p in (
        "opus.4.6", "opus.4.7", "opus.4.8",
        "sonnet.4.6", "sonnet.4.7", "sonnet.4.8",
        "haiku.4.6", "haiku.4.7", "mythos",
    ))


def _forbids_sampling_params(bare_model: str, thinking_active: bool) -> bool:
    if thinking_active or _is_claude_5_plus(bare_model):
        return True
    norm = (bare_model or "").strip().lower().replace("_", ".").replace("-", ".")
    return any(p in norm for p in ("4.7", "4.8", "mythos"))


def _safe_image_url_to_data_uri(url: str) -> Optional[str]:
    """容错拉取远程图片转 base64 data URI；任何异常返回 None，由调用方降级为 ``source.type='url'``。"""
    try:
        return image_url_to_base64_data_uri(url)
    except Exception as exc:
        logger.warning("[anthropic] 远程图片转 base64 失败，降级为 URL 引用: %s", type(exc).__name__)
        return None


def _collect_remote_image_urls(messages: Any) -> List[str]:
    urls: List[str] = []
    seen: set[str] = set()
    for raw_msg in _as_list(messages):
        content = _as_dict(raw_msg).get("content")
        if not isinstance(content, list):
            continue
        for raw in cast(List[Any], content):
            item = _as_dict(raw)
            if str(item.get("type") or "") != "image_url":
                continue
            iu = item.get("image_url")
            url = str(_as_dict(iu).get("url") or "") if isinstance(iu, dict) else str(iu or "")
            if url.startswith(("http://", "https://")) and url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


async def _prefetch_remote_images(messages: Any) -> Dict[str, Optional[str]]:
    """在线程池中异步预取远程图片，避免阻塞主 asyncio 事件循环。"""
    urls = _collect_remote_image_urls(messages)
    if not urls:
        return {}
    results = await asyncio.gather(*(asyncio.to_thread(_safe_image_url_to_data_uri, u) for u in urls))
    return dict(zip(urls, results))


def _extract_data_uri(url: str) -> Optional[Tuple[str, str]]:
    match = _DATA_URI_RE.match((url or "").strip())
    if not match:
        return None
    mime = match.group(1).strip().lower() or "image/png"
    data = match.group(2).strip()
    if not data:
        return None
    return (mime, data)


def _parse_json_object(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return cast(Dict[str, Any], raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed: Any = json.loads(text)
        except ValueError:
            return {"raw": text}
        if isinstance(parsed, dict):
            return cast(Dict[str, Any], parsed)
        return {"value": parsed}
    return {}


def _parse_json_object_strict(raw: Any) -> Optional[Dict[str, Any]]:
    """严格解析工具入参 JSON 对象；截断/非法 JSON 返回 None，避免构造假参数写入 NativeHistory。"""
    if isinstance(raw, dict):
        return cast(Dict[str, Any], raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed: Any = json.loads(text)
        except ValueError:
            return None
        if isinstance(parsed, dict):
            return cast(Dict[str, Any], parsed)
    return None


def _content_to_anthropic_blocks(
    content: Any,
    *,
    prefetched_images: Optional[Mapping[str, Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    if isinstance(content, str):
        if content:
            blocks.append({"type": "text", "text": content})
        return blocks
    if not isinstance(content, list):
        if content is not None:
            text = str(content)
            if text:
                blocks.append({"type": "text", "text": text})
        return blocks
    for raw in cast(List[Any], content):
        if isinstance(raw, str):
            if raw:
                blocks.append({"type": "text", "text": raw})
            continue
        item = _as_dict(raw)
        kind = str(item.get("type") or "")
        if kind in ("text", "input_text", "output_text"):
            text = str(item.get("text") or "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif kind == "image_url":
            iu = item.get("image_url")
            url = str(_as_dict(iu).get("url") or "") if isinstance(iu, dict) else str(iu or "")
            if not url:
                continue
            data_uri = _extract_data_uri(url)
            if data_uri is None and url.startswith(("http://", "https://")):
                if prefetched_images is not None and url in prefetched_images:
                    converted = prefetched_images[url]
                else:
                    converted = _safe_image_url_to_data_uri(url)
                if converted:
                    data_uri = _extract_data_uri(converted)
            if data_uri is not None:
                mime, b64 = data_uri
                blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": mime, "data": b64},
                })
            elif url.startswith(("http://", "https://")):
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
    return blocks


def _tool_result_content(
    content: Any,
    *,
    prefetched_images: Optional[Mapping[str, Optional[str]]] = None,
) -> Any:
    """工具结果支持纯文本或多模态块（含图片时保留完整 content blocks）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        blocks = _content_to_anthropic_blocks(content, prefetched_images=prefetched_images)
        if any(b.get("type") == "image" for b in blocks):
            return blocks
        return "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _resolve_anthropic_thinking(
    chat_body: Dict[str, Any], bare_model: str
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], bool]:
    """返回 ``(thinking_block, output_config, thinking_active)``。"""
    extra_body = _as_dict(chat_body.get("extra_body"))
    raw_thinking = chat_body.get("thinking") or extra_body.get("thinking")
    raw_output_cfg = chat_body.get("output_config") or extra_body.get("output_config")
    effort = str(chat_body.get("reasoning_effort") or "").strip().lower()

    is_5 = _is_claude_5_plus(bare_model)
    forbids_disabled = _forbids_thinking_disabled(bare_model)
    is_adaptive_4x = _is_claude_adaptive_4x(bare_model)

    out_cfg: Optional[Dict[str, Any]] = None
    if isinstance(raw_output_cfg, dict):
        eff = str(cast(Dict[str, Any], raw_output_cfg).get("effort") or "").strip().lower()
        if eff in _VALID_EFFORTS:
            out_cfg = {"effort": eff}

    if isinstance(raw_thinking, dict):
        td = cast(Dict[str, Any], raw_thinking)
        t_type = str(td.get("type") or "").strip().lower()
        if is_5:
            if t_type == "disabled":
                if not forbids_disabled:
                    return ({"type": "disabled"}, None, False)
                return ({"type": "adaptive", "display": "summarized"}, out_cfg or {"effort": "low"}, True)
            display = str(td.get("display") or "summarized").strip().lower()
            return ({"type": "adaptive", "display": display}, out_cfg, True)
        if t_type == "disabled":
            return ({"type": "disabled"}, None, False)
        if t_type == "adaptive":
            display = str(td.get("display") or "summarized").strip().lower()
            return ({"type": "adaptive", "display": display}, out_cfg, True)
        if t_type == "enabled":
            if is_adaptive_4x:
                return ({"type": "adaptive", "display": "summarized"}, out_cfg, True)
            budget = td.get("budget_tokens")
            if not isinstance(budget, int) or isinstance(budget, bool) or budget < 1024:
                budget = 8192
            return ({"type": "enabled", "budget_tokens": budget}, None, True)

    if effort:
        if effort == "none":
            if forbids_disabled:
                return ({"type": "adaptive", "display": "summarized"}, {"effort": "low"}, True)
            return ({"type": "disabled"}, None, False)
        if is_5 or is_adaptive_4x:
            eff = effort if effort in _VALID_EFFORTS else "medium"
            return ({"type": "adaptive", "display": "summarized"}, {"effort": eff}, True)
        budget = _LEGACY_BUDGET_BY_EFFORT.get(effort, 8192)
        return ({"type": "enabled", "budget_tokens": budget}, None, True)

    if out_cfg is not None:
        return ({"type": "adaptive", "display": "summarized"}, out_cfg, True)

    return (None, None, False)


def build_anthropic_payload(
    chat_body: Dict[str, Any],
    *,
    prefetched_images: Optional[Mapping[str, Optional[str]]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """把 Chat Completions 请求体转换为 ``(bare_model, Anthropic Messages payload)``。"""
    raw_model = str(chat_body.get("model") or "").strip()
    if raw_model.startswith(ANTHROPIC_MARKET_PREFIX):
        raw_model = raw_model[len(ANTHROPIC_MARKET_PREFIX):]
    bare_model = raw_model.strip()

    system_chunks: List[str] = []
    messages: List[Dict[str, Any]] = []
    history_started = False

    def append_msg(role: str, blocks: List[Dict[str, Any]]) -> None:
        if not blocks:
            return
        if messages and messages[-1]["role"] == role:
            cast(List[Dict[str, Any]], messages[-1]["content"]).extend(blocks)
        else:
            messages.append({"role": role, "content": list(blocks)})

    for raw_msg in _as_list(chat_body.get("messages")):
        msg = _as_dict(raw_msg)
        role = str(msg.get("role") or "").strip()
        if role in ("system", "developer"):
            blocks = _content_to_anthropic_blocks(msg.get("content"), prefetched_images=prefetched_images)
            text = "\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
            if not text:
                continue
            if not history_started:
                system_chunks.append(text)
            else:
                append_msg("user", [{"type": "text", "text": text}])
            continue

        history_started = True
        if role == "user":
            blocks = _content_to_anthropic_blocks(msg.get("content"), prefetched_images=prefetched_images)
            append_msg("user", blocks or [{"type": "text", "text": "\u200b"}])
        elif role == "assistant":
            native = msg.get("_responses_history")
            if isinstance(native, NativeHistory) and native.items:
                append_msg("assistant", copy.deepcopy(native.items))
                continue
            asst_blocks = _content_to_anthropic_blocks(msg.get("content"), prefetched_images=prefetched_images)
            for raw_tc in _as_list(msg.get("tool_calls")):
                tc = _as_dict(raw_tc)
                fn = _as_dict(tc.get("function"))
                name = str(fn.get("name") or "").strip()
                if not name:
                    continue
                tc_id = str(tc.get("id") or "").strip() or f"toolu_{uuid.uuid4().hex[:24]}"
                asst_blocks.append({
                    "type": "tool_use",
                    "id": tc_id,
                    "name": name,
                    "input": _parse_json_object(fn.get("arguments")),
                })
            if asst_blocks:
                append_msg("assistant", asst_blocks)
        elif role == "tool":
            call_id = str(msg.get("tool_call_id") or "").strip()
            if not call_id:
                continue
            append_msg("user", [{
                "type": "tool_result",
                "tool_use_id": call_id,
                "content": _tool_result_content(msg.get("content"), prefetched_images=prefetched_images),
            }])

    if not messages:
        messages = [{"role": "user", "content": [{"type": "text", "text": "\u200b"}]}]
    elif messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "\u200b"}]})

    # 多轮对话在最近一条 user 轮尾块设置第三个缓存断点（system + tools + 历史尾 ≤ 4 上限）
    if len(messages) >= 3:
        for m in reversed(messages):
            if m.get("role") == "user":
                m_blocks = cast(List[Dict[str, Any]], m.get("content") or [])
                if m_blocks:
                    m_blocks[-1]["cache_control"] = {"type": "ephemeral"}
                break

    thinking_block, output_cfg, thinking_active = _resolve_anthropic_thinking(chat_body, bare_model)

    requested_max = _DEFAULT_MAX_TOKENS
    for field in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
        val = chat_body.get(field)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            requested_max = val
            break
    if isinstance(thinking_block, dict) and thinking_block.get("type") == "enabled":
        budget = int(thinking_block.get("budget_tokens") or 0)
        if requested_max <= budget:
            requested_max = budget + 4096

    payload: Dict[str, Any] = {
        "model": bare_model,
        "max_tokens": requested_max,
        "messages": messages,
        "stream": True,
    }
    if system_chunks:
        payload["system"] = [{
            "type": "text",
            "text": "\n\n".join(system_chunks),
            "cache_control": {"type": "ephemeral"},
        }]
    if thinking_block is not None:
        payload["thinking"] = thinking_block
    if output_cfg is not None:
        payload["output_config"] = output_cfg

    # 工具定义与 tool_choice
    raw_tools = _as_list(chat_body.get("tools"))
    tools: List[Dict[str, Any]] = []
    for raw_tool in raw_tools:
        t = _as_dict(raw_tool)
        fn = _as_dict(t.get("function")) if t.get("type") == "function" else t
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        input_schema: Dict[str, Any] = (
            copy.deepcopy(cast(Dict[str, Any], params))
            if isinstance(params, dict) and params
            else {"type": "object", "properties": {}}
        )
        input_schema.setdefault("type", "object")
        tool_entry: Dict[str, Any] = {
            "name": name,
            "input_schema": input_schema,
        }
        desc = fn.get("description")
        if isinstance(desc, str) and desc:
            tool_entry["description"] = desc
        tools.append(tool_entry)
    if tools:
        tools[-1]["cache_control"] = {"type": "ephemeral"}
        payload["tools"] = tools
        tc_raw = chat_body.get("tool_choice")
        if isinstance(tc_raw, str):
            tc_low = tc_raw.strip().lower()
            if tc_low == "none":
                payload["tool_choice"] = {"type": "none"}
            elif tc_low == "required":
                # 启用思考时 Anthropic 仅允许 auto / none
                payload["tool_choice"] = {"type": "auto"} if thinking_active else {"type": "any"}
            elif tc_low == "auto":
                payload["tool_choice"] = {"type": "auto"}
        elif isinstance(tc_raw, dict):
            tc_d = cast(Dict[str, Any], tc_raw)
            fn_name = str(_as_dict(tc_d.get("function")).get("name") or tc_d.get("name") or "").strip()
            if fn_name:
                payload["tool_choice"] = (
                    {"type": "auto"} if thinking_active else {"type": "tool", "name": fn_name}
                )

    if not _forbids_sampling_params(bare_model, thinking_active):
        temp = chat_body.get("temperature")
        if isinstance(temp, (int, float)) and not isinstance(temp, bool):
            payload["temperature"] = float(temp)
        top_p = chat_body.get("top_p")
        if isinstance(top_p, (int, float)) and not isinstance(top_p, bool):
            payload["top_p"] = float(top_p)

    stop = chat_body.get("stop")
    if isinstance(stop, str) and stop:
        payload["stop_sequences"] = [stop]
    elif isinstance(stop, list):
        seqs = [str(s) for s in cast(List[Any], stop) if isinstance(s, str) and s]
        if seqs:
            payload["stop_sequences"] = seqs

    return bare_model, payload


def _map_anthropic_stop_reason(raw: Optional[str], *, has_tool_calls: bool) -> str:
    r = (raw or "").strip().lower()
    if r in ("max_tokens", "model_context_window_exceeded"):
        return "length"
    if r == "refusal":
        return "content_filter"
    if r == "tool_use" or has_tool_calls:
        return "tool_calls"
    return "stop"


def _native_blocks_replayable(blocks: List[Dict[str, Any]]) -> bool:
    """仅当全部 ``thinking`` 块都带有非空加密 ``signature`` 时才可安全回放，防止下轮 400。"""
    if not blocks:
        return False
    for blk in blocks:
        if blk.get("type") == "thinking":
            sig = blk.get("signature")
            if not isinstance(sig, str) or not sig.strip():
                return False
    return True


def _anthropic_endpoint(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def convert_anthropic_usage(
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
) -> Dict[str, Any]:
    """Anthropic usage → Flops 标准 usage dict（保留缓存读写计数与总输入口径）。"""
    prompt_total = input_tokens + cache_read_tokens + cache_creation_tokens
    out: Dict[str, Any] = {
        "prompt_tokens": prompt_total,
        "completion_tokens": output_tokens,
        "total_tokens": prompt_total + output_tokens,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    if cache_read_tokens > 0:
        out["cache_read_input_tokens"] = cache_read_tokens
        out["prompt_tokens_details"] = {"cached_tokens": cache_read_tokens}
    if cache_creation_tokens > 0:
        out["cache_creation_input_tokens"] = cache_creation_tokens
    return out


async def iter_anthropic_chat_chunks(
    body: Dict[str, Any], access_token: str, config: ResponsesBackendConfig
) -> AsyncGenerator[Dict[str, Any], None]:
    """发流式 ``POST /v1/messages`` 并将 Anthropic SSE 事件转为 chat.completion.chunk。"""
    if not access_token:
        raise ResponsesUpstreamError(401, config.missing_token_message)

    prefetched = await _prefetch_remote_images(body.get("messages"))
    bare_model, payload = build_anthropic_payload(body, prefetched_images=prefetched)
    if not bare_model:
        raise ResponsesUpstreamError(400, "缺少 Anthropic 模型名")

    endpoint = _anthropic_endpoint(config.base_url)
    headers = {
        "x-api-key": access_token,
        "anthropic-version": ANTHROPIC_VERSION,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    timeout = httpx.Timeout(
        connect=_CONNECT_TIMEOUT,
        read=config.read_timeout,
        write=_WRITE_TIMEOUT,
        pool=_CONNECT_TIMEOUT,
    )
    proxy = get_proxy_url() if config.use_proxy else None
    completion_id = f"chatcmpl-{config.name}-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    role_sent = False

    def make_chunk(delta: Dict[str, Any], *, finish_reason: Optional[str] = None) -> Dict[str, Any]:
        return {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": bare_model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    def with_role(delta: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal role_sent
        if not role_sent:
            role_sent = True
            return {"role": "assistant", **delta}
        return delta

    active_blocks: Dict[int, Dict[str, Any]] = {}
    native_blocks: Dict[int, Dict[str, Any]] = {}
    tool_index_by_block: Dict[int, int] = {}
    tool_json_by_block: Dict[int, List[str]] = {}
    next_tool_index = 0
    stop_reason_raw: Optional[str] = None
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    saw_usage = False
    saw_terminal = False
    saw_text = False
    malformed_tool_json = False
    reasoning_chars = 0
    signature_chars = 0

    async with httpx.AsyncClient(
        trust_env=False,
        proxy=proxy,
        timeout=timeout,
        verify=shared_ssl_context(),
        **request_capture.http_options(),
    ) as client:
        async with AsyncExitStack() as stack:
            with auxiliary_observation.endpoint(endpoint, "anthropic_messages"):
                resp = await stack.enter_async_context(
                    client.stream("POST", endpoint, json=payload, headers=headers),
                )
            if resp.status_code >= 400:
                raw_err = (await resp.aread()).decode("utf-8", "replace")
                retryable: Optional[bool] = None
                if resp.status_code == 529:
                    retryable = True
                raise ResponsesUpstreamError(resp.status_code, raw_err, retryable=retryable)

            event_name = ""
            data_lines: List[str] = []

            def process_sse_event(ev_type: str, raw_data: str) -> List[Dict[str, Any]]:
                nonlocal next_tool_index, stop_reason_raw
                nonlocal input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens
                nonlocal saw_usage, saw_terminal, saw_text, malformed_tool_json, reasoning_chars, signature_chars

                text = raw_data.strip()
                if not text:
                    return []
                try:
                    parsed: Any = json.loads(text)
                except ValueError:
                    return []
                if not isinstance(parsed, dict):
                    return []
                ev = cast(Dict[str, Any], parsed)
                kind = str(ev.get("type") or ev_type or "").strip()

                if kind == "error":
                    err = _as_dict(ev.get("error"))
                    err_type = str(err.get("type") or "")
                    permanent = err_type in ("invalid_request_error", "authentication_error", "permission_error", "not_found_error")
                    status = 401 if err_type == "authentication_error" else 400 if permanent else 502
                    raise ResponsesUpstreamError(status, json.dumps(ev, ensure_ascii=False), retryable=False if permanent else None)

                if kind == "message_start":
                    msg_obj = _as_dict(ev.get("message"))
                    um = _as_dict(msg_obj.get("usage"))
                    if um:
                        saw_usage = True
                        input_tokens = int(um.get("input_tokens") or 0)
                        output_tokens = int(um.get("output_tokens") or 0)
                        cache_read_tokens = int(um.get("cache_read_input_tokens") or 0)
                        cache_creation_tokens = int(um.get("cache_creation_input_tokens") or 0)
                    return []

                if kind == "content_block_start":
                    idx = int(ev.get("index") or 0)
                    blk = _as_dict(ev.get("content_block"))
                    btype = str(blk.get("type") or "")
                    if btype == "thinking":
                        active_blocks[idx] = {
                            "type": "thinking",
                            "thinking": str(blk.get("thinking") or ""),
                            "signature": str(blk.get("signature") or ""),
                        }
                    elif btype == "redacted_thinking":
                        data_val = str(blk.get("data") or "")
                        signature_chars += len(data_val)
                        active_blocks[idx] = {"type": "redacted_thinking", "data": data_val}
                    elif btype == "text":
                        active_blocks[idx] = {"type": "text", "text": str(blk.get("text") or "")}
                    elif btype == "tool_use":
                        t_idx = next_tool_index
                        next_tool_index += 1
                        tool_index_by_block[idx] = t_idx
                        tool_json_by_block[idx] = []
                        tc_id = str(blk.get("id") or "").strip() or f"toolu_{uuid.uuid4().hex[:24]}"
                        tc_name = str(blk.get("name") or "").strip()
                        active_blocks[idx] = {"type": "tool_use", "id": tc_id, "name": tc_name, "input": {}}
                        return [make_chunk(with_role({
                            "tool_calls": [{
                                "index": t_idx,
                                "id": tc_id,
                                "type": "function",
                                "function": {"name": tc_name, "arguments": ""},
                            }]
                        }))]
                    return []

                if kind == "content_block_delta":
                    idx = int(ev.get("index") or 0)
                    delta = _as_dict(ev.get("delta"))
                    dtype = str(delta.get("type") or "")
                    blk_state = active_blocks.get(idx)
                    if dtype == "text_delta":
                        piece = str(delta.get("text") or "")
                        if blk_state is not None and blk_state.get("type") == "text":
                            blk_state["text"] = str(blk_state.get("text") or "") + piece
                        if piece:
                            saw_text = True
                            return [make_chunk(with_role({"content": piece}))]
                    elif dtype == "thinking_delta":
                        piece = str(delta.get("thinking") or "")
                        if blk_state is not None and blk_state.get("type") == "thinking":
                            blk_state["thinking"] = str(blk_state.get("thinking") or "") + piece
                        if piece:
                            reasoning_chars += len(piece.strip())
                            return [make_chunk(with_role({"reasoning_content": piece}))]
                    elif dtype == "signature_delta":
                        sig = str(delta.get("signature") or "")
                        if sig:
                            signature_chars += len(sig)
                            if blk_state is not None and blk_state.get("type") == "thinking":
                                blk_state["signature"] = str(blk_state.get("signature") or "") + sig
                    elif dtype == "input_json_delta":
                        part_json = str(delta.get("partial_json") or "")
                        if idx in tool_json_by_block:
                            tool_json_by_block[idx].append(part_json)
                        if part_json and idx in tool_index_by_block:
                            return [make_chunk(with_role({
                                "tool_calls": [{
                                    "index": tool_index_by_block[idx],
                                    "function": {"arguments": part_json},
                                }]
                            }))]
                    return []

                if kind == "content_block_stop":
                    idx = int(ev.get("index") or 0)
                    blk_state = active_blocks.pop(idx, None)
                    if blk_state is not None:
                        if blk_state.get("type") == "tool_use":
                            raw_json = "".join(tool_json_by_block.pop(idx, []))
                            parsed_input = _parse_json_object_strict(raw_json)
                            if parsed_input is None:
                                malformed_tool_json = True
                                return []
                            blk_state["input"] = parsed_input
                        native_blocks[idx] = blk_state
                    return []

                if kind == "message_delta":
                    delta = _as_dict(ev.get("delta"))
                    sr = delta.get("stop_reason")
                    if isinstance(sr, str) and sr.strip():
                        stop_reason_raw = sr.strip()
                    um = _as_dict(ev.get("usage"))
                    if um:
                        saw_usage = True
                        if isinstance(um.get("output_tokens"), int):
                            output_tokens = int(um["output_tokens"])
                        if isinstance(um.get("input_tokens"), int):
                            input_tokens = int(um["input_tokens"])
                        if isinstance(um.get("cache_read_input_tokens"), int):
                            cache_read_tokens = int(um["cache_read_input_tokens"])
                        if isinstance(um.get("cache_creation_input_tokens"), int):
                            cache_creation_tokens = int(um["cache_creation_input_tokens"])
                    return []

                if kind == "message_stop":
                    saw_terminal = True
                    return []

                return []

            async for raw_line in resp.aiter_lines():
                line = raw_line.rstrip("\r")
                if not line:
                    if data_lines:
                        for piece in process_sse_event(event_name, "\n".join(data_lines)):
                            yield piece
                        data_lines.clear()
                    event_name = ""
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if data_lines:
                for piece in process_sse_event(event_name, "\n".join(data_lines)):
                    yield piece

    if not saw_terminal:
        raise ResponsesUpstreamError(502, "Anthropic Messages 流在 message_stop 之前断开")

    finish_reason = _map_anthropic_stop_reason(stop_reason_raw, has_tool_calls=next_tool_index > 0)
    truncated = finish_reason == "length"
    terminal = make_chunk({}, finish_reason=finish_reason)
    terminal["_flops_reasoning_evidence"] = {
        "reasoning_summary_chars": reasoning_chars,
        "encrypted_content_chars": signature_chars,
    }
    ordered_native = [native_blocks[i] for i in sorted(native_blocks)]
    if (
        config.preserve_response_items
        and not truncated
        and not malformed_tool_json
        and not active_blocks
        and _native_blocks_replayable(ordered_native)
    ):
        terminal["_flops_response_items"] = ordered_native
    yield terminal
    if saw_usage:
        yield {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": bare_model,
            "choices": [],
            "usage": convert_anthropic_usage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_creation_tokens=cache_creation_tokens,
            ),
        }
    if (truncated or malformed_tool_json) and next_tool_index > 0:
        raise ResponsesUpstreamError(502, f"Incomplete tool response: {finish_reason}")
    if truncated and config.emit_reasoning_summary and not saw_text and reasoning_chars > 0:
        raise ResponsesUpstreamError(502, f"Incomplete summary-only response: {finish_reason}")


ANTHROPIC_BACKEND_CONFIG: ResponsesBackendConfig = _core.register(ResponsesBackendConfig(
    name=ANTHROPIC_BACKEND,
    base_url=ANTHROPIC_API_BASE,
    endpoint_path="/v1/messages",
    label="anthropic",
    upstream_label="Anthropic",
    model_prefix_strip=("anthropic/",),
    store=False,
    emit_reasoning=False,
    emit_reasoning_summary=True,
    preserve_response_items=True,
    preserve_message_order=True,
    use_proxy=True,
    missing_token_message="缺少 Anthropic API Key（请到「设置 → 模型」添加并填写你自己的 Anthropic 官方 API Key）",
    auth_expired_prefix="Anthropic API Key 鉴权失败，请到「设置 → 模型」检查或更换你的 API Key。上游响应：",
    chat_fallback_ok=False,
    custom_iter_chat_chunks=iter_anthropic_chat_chunks,
))


__all__ = [
    "ANTHROPIC_API_BASE",
    "ANTHROPIC_BACKEND",
    "ANTHROPIC_BACKEND_CONFIG",
    "ANTHROPIC_MARKET_PREFIX",
    "ANTHROPIC_VERSION",
    "build_anthropic_payload",
    "convert_anthropic_usage",
    "is_anthropic_market_id",
    "iter_anthropic_chat_chunks",
]
