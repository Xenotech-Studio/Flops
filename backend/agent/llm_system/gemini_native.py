"""Google AI Studio Gemini Developer API 原生 REST 后端（纯 BYOK，用户自配官方 API Key）。

与 OpenRouter（``openrouter/google/gemini-*``）及 Vertex AI 严格隔离：
本后端仅服务 ``gemini/*`` 路由，使用用户自配的 Google AI Studio Gemini Developer API Key
（``x-goog-api-key`` 请求头，不放 URL query），不设后台共享 key，不读取服务器环境变量
``GEMINI_API_KEY`` / ``GOOGLE_API_KEY``。

为什么直连原生 Gemini Developer API（``POST /v1beta/models/{model}:streamGenerateContent?alt=sse``）
而不走 Beta 态 OpenAI 兼容口（``/v1beta/openai/``）或 litellm：
- Gemini 3 / Gemini 4 推理模型在多轮工具调用时严格要求原样回传 ``thoughtSignature``，否则返回 400
  INVALID_ARGUMENT；OpenAI 兼容层把该字段藏在非标准 ``extra_content.google.thought_signature``，
  常规 OpenAI/litellm 客户端会剥离导致多轮工具调用失败；原生 REST 配合产品层加密 ``NativeHistory``
  可完整保存并原样回放 ``model`` 轮的 ``parts``（含 ``thought``、``thoughtSignature``、``functionCall``）；
- 原生 ``generationConfig.thinkingConfig`` 同时精准支持 Gemini 4 / 3.x 的 ``thinkingLevel``
  （``minimal`` / ``low`` / ``medium`` / ``high`` / ``xhigh``）与 Gemini 2.5 的 ``thinkingBudget``
  以及 ``includeThoughts: true`` 流式思考输出；
- 原生 ``inlineData`` 多模态、``functionDeclarations`` JSON Schema 清洗与 ``usageMetadata``
  （含 ``thoughtsTokenCount`` / ``cachedContentTokenCount``）均无第三方翻译损耗；
- 出网固定走 ``httpx.AsyncClient(proxy=get_proxy_url(), trust_env=False)``，不污染进程级
  ``HTTP(S)_PROXY`` 环境变量，且在出网前 fail-closed 校验用户 BYOK key。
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
from urllib.parse import quote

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
GEMINI_BACKEND = "gemini"

#: Google Gemini 官方 API 直连的 market id 前缀（``gemini/<slug>``）。
GEMINI_MARKET_PREFIX = "gemini/"

#: Google AI Studio Gemini Developer API base URL（不含尾斜杠）。
GEMINI_API_BASE = (
    os.getenv("GEMINI_API_BASE")
    or "https://generativelanguage.googleapis.com/v1beta"
).strip().rstrip("/")

_CONNECT_TIMEOUT = 20.0
_WRITE_TIMEOUT = 60.0
_DATA_URI_RE = re.compile(r"^data:([^;,]+);base64,(.+)$", re.DOTALL | re.IGNORECASE)

_GEMINI_UNSUPPORTED_SCHEMA_KEYS = frozenset({
    "$schema",
    "$id",
    "$defs",
    "definitions",
    "additionalProperties",
    "patternProperties",
    "unevaluatedProperties",
    "propertyNames",
    "default",
    "examples",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "const",
    "if",
    "then",
    "else",
    "not",
    "dependentRequired",
    "dependentSchemas",
    "contentMediaType",
    "contentEncoding",
})

_GEMINI_LEVEL_BUDGET = {"minimal": 0, "low": 2048, "medium": 8192, "high": 24576, "xhigh": 32768}
_GEMINI_LEVEL_VALUES = frozenset({"minimal", "low", "medium", "high", "xhigh"})


def _as_dict(value: Any) -> Dict[str, Any]:
    return cast(Dict[str, Any], value) if isinstance(value, dict) else {}


def _as_list(value: Any) -> List[Any]:
    return cast(List[Any], value) if isinstance(value, list) else []


def is_gemini_market_id(model_id: str) -> bool:
    """该 model id 是否 Google Gemini 官方 Developer API 直连（剥 owner 后看 market 前缀）。"""
    return market_id_of(str(model_id or "").strip()).startswith(GEMINI_MARKET_PREFIX)


def _uses_thinking_level(bare_model: str) -> bool:
    """Gemini 4 / Gemini 3.x 使用 ``thinkingLevel``；Gemini 2.5 使用 ``thinkingBudget``。"""
    m = (bare_model or "").strip().lower()
    return m.startswith(("gemini-4", "gemini-3"))


def _allows_zero_thinking_budget(bare_model: str) -> bool:
    """仅 Gemini 2.5 Flash 系允许 ``thinkingBudget: 0``；Gemini 3.x / 4.x 已弃用 ``thinkingBudget``。"""
    m = (bare_model or "").strip().lower()
    return m.startswith("gemini-2.5-flash")


def _safe_image_url_to_data_uri(url: str) -> Optional[str]:
    """容错拉取远程图片转 base64 data URI；任何网络/解码异常返回 None，由调用方降级为占位文本。"""
    try:
        return image_url_to_base64_data_uri(url)
    except Exception as exc:
        logger.warning("[gemini] 远程图片转 base64 失败，降级为文本占位: %s", type(exc).__name__)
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
        return {"result": parsed}
    if raw is None:
        return {}
    return {"result": raw}


def sanitize_gemini_schema(schema: Any, *, _defs: Optional[Dict[str, Any]] = None, _seen: Optional[frozenset[str]] = None) -> Dict[str, Any]:
    """将 OpenAI function parameters JSON Schema 清洗为 Gemini Developer API 接受的子集。"""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    src = cast(Dict[str, Any], schema)
    defs: Dict[str, Any] = dict(_defs or {})
    for key in ("$defs", "definitions"):
        raw_defs = src.get(key)
        if isinstance(raw_defs, dict):
            defs.update(cast(Dict[str, Any], raw_defs))
    seen = _seen or frozenset()

    ref = src.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        parts = ref[2:].split("/")
        target_name = parts[-1] if parts else ""
        if target_name and target_name in defs and target_name not in seen:
            merged = dict(_as_dict(defs[target_name]))
            for k, v in src.items():
                if k != "$ref":
                    merged.setdefault(k, v)
            return sanitize_gemini_schema(merged, _defs=defs, _seen=seen | {target_name})
        return {"type": "string"}

    out: Dict[str, Any] = {}
    nullable = bool(src.get("nullable"))

    # anyOf / oneOf 中含 null 分支 → 抽取非空分支并置 nullable=True
    for union_key in ("anyOf", "oneOf"):
        raw_variants = src.get(union_key)
        if isinstance(raw_variants, list) and raw_variants:
            non_null: List[Dict[str, Any]] = []
            for item in cast(List[Any], raw_variants):
                item_d = _as_dict(item)
                if item_d.get("type") == "null":
                    nullable = True
                elif item_d:
                    non_null.append(item_d)
            if len(non_null) == 1:
                chosen = sanitize_gemini_schema(non_null[0], _defs=defs, _seen=seen)
                if nullable:
                    chosen["nullable"] = True
                if isinstance(src.get("description"), str) and "description" not in chosen:
                    chosen["description"] = src["description"]
                return chosen
            if len(non_null) > 1:
                out["anyOf"] = [sanitize_gemini_schema(v, _defs=defs, _seen=seen) for v in non_null]
                if nullable:
                    out["nullable"] = True
                if isinstance(src.get("description"), str):
                    out["description"] = src["description"]
                return out

    raw_type = src.get("type")
    if isinstance(raw_type, list):
        types = [str(t) for t in cast(List[Any], raw_type) if isinstance(t, str)]
        if "null" in types:
            nullable = True
            types = [t for t in types if t != "null"]
        raw_type = types[0] if types else "string"

    if isinstance(raw_type, str) and raw_type:
        out["type"] = raw_type

    if "const" in src and src["const"] is not None:
        out["enum"] = [str(src["const"])]
        out.setdefault("type", "string")

    for k, v in src.items():
        if k in _GEMINI_UNSUPPORTED_SCHEMA_KEYS or k in ("type", "nullable", "anyOf", "oneOf", "$ref"):
            continue
        if k == "properties" and isinstance(v, dict):
            props = {
                str(pk): sanitize_gemini_schema(pv, _defs=defs, _seen=seen)
                for pk, pv in cast(Dict[str, Any], v).items()
            }
            if props:
                out["properties"] = props
        elif k == "items":
            if isinstance(v, dict):
                out["items"] = sanitize_gemini_schema(v, _defs=defs, _seen=seen)
            elif isinstance(v, list) and v:
                out["items"] = sanitize_gemini_schema(cast(List[Any], v)[0], _defs=defs, _seen=seen)
        elif k == "enum" and isinstance(v, list):
            enum_vals = [str(x) for x in cast(List[Any], v) if x is not None]
            if enum_vals:
                out["enum"] = enum_vals
                out.setdefault("type", "string")
        elif k == "required" and isinstance(v, list):
            out["required"] = [str(x) for x in cast(List[Any], v) if isinstance(x, str)]
        elif k in ("description", "format", "title", "minimum", "maximum", "minItems", "maxItems", "minLength", "maxLength"):
            out[k] = v

    if nullable:
        out["nullable"] = True

    if out.get("type") == "array" and "items" not in out:
        out["items"] = {"type": "string"}
    if "required" in out:
        props_map = _as_dict(out.get("properties"))
        filtered_req = [r for r in _as_list(out["required"]) if r in props_map]
        if filtered_req:
            out["required"] = filtered_req
        else:
            out.pop("required", None)
    if out.get("type") == "object" and not out.get("properties"):
        # Gemini 拒绝空 properties 的 object schema 时允许仅保留 type="object"（或按需由上层省略）
        out.pop("properties", None)
    if not out:
        out["type"] = "object"
    return out


def _content_to_gemini_parts(
    content: Any,
    *,
    prefetched_images: Optional[Mapping[str, Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    parts: List[Dict[str, Any]] = []
    if isinstance(content, str):
        if content:
            parts.append({"text": content})
        return parts
    if not isinstance(content, list):
        if content is not None:
            parts.append({"text": str(content)})
        return parts
    for raw in cast(List[Any], content):
        if isinstance(raw, str):
            if raw:
                parts.append({"text": raw})
            continue
        item = _as_dict(raw)
        kind = str(item.get("type") or "")
        if kind in ("text", "input_text", "output_text"):
            text = str(item.get("text") or "")
            if text:
                parts.append({"text": text})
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
                parts.append({"inlineData": {"mimeType": mime, "data": b64}})
            else:
                parts.append({"text": f"[图片无法加载: {url}]"})
    return parts


def _resolve_thinking_config(chat_body: Dict[str, Any], bare_model: str) -> Optional[Dict[str, Any]]:
    extra_body = _as_dict(chat_body.get("extra_body"))
    explicit_raw = chat_body.get("thinkingConfig") or extra_body.get("thinkingConfig")
    uses_level = _uses_thinking_level(bare_model)
    is_flash_lite = "flash-lite" in (bare_model or "").strip().lower()

    if isinstance(explicit_raw, dict):
        tc = dict(cast(Dict[str, Any], explicit_raw))
        out: Dict[str, Any] = {}
        if "thinkingLevel" in tc and isinstance(tc["thinkingLevel"], str):
            lvl = tc["thinkingLevel"].strip().lower()
            if lvl in _GEMINI_LEVEL_VALUES:
                out["thinkingLevel"] = lvl
                if "includeThoughts" in tc:
                    out["includeThoughts"] = bool(tc["includeThoughts"])
                elif lvl != "minimal":
                    out["includeThoughts"] = True
                return out
        if "thinkingBudget" in tc and isinstance(tc["thinkingBudget"], int) and not isinstance(tc["thinkingBudget"], bool):
            budget = tc["thinkingBudget"]
            if uses_level:
                # Gemini 3.x / 4.x 已弃用 thinkingBudget，安全转换到 thinkingLevel
                if budget == 0:
                    return {"thinkingLevel": "minimal"} if is_flash_lite else {"thinkingLevel": "low", "includeThoughts": True}
                return {"thinkingLevel": "medium", "includeThoughts": True}
            out["thinkingBudget"] = budget
            if budget != 0:
                out["includeThoughts"] = bool(tc.get("includeThoughts", True))
            return out
        return out or None

    effort = str(chat_body.get("reasoning_effort") or "").strip().lower()
    if not effort:
        return None
    if uses_level:
        if effort in ("none", "minimal"):
            if is_flash_lite:
                return {"thinkingLevel": "minimal"}
            return {"thinkingLevel": "low", "includeThoughts": True}
        lvl = effort if effort in _GEMINI_LEVEL_VALUES else "medium"
        if lvl == "xhigh" and not bare_model.lower().startswith(("gemini-4-neon", "gemini-4-hydrogen")):
            lvl = "high"
        return {"thinkingLevel": lvl, "includeThoughts": True}
    if effort == "none":
        if _allows_zero_thinking_budget(bare_model):
            return {"thinkingBudget": 0}
        return {"thinkingBudget": 1024, "includeThoughts": True}
    budget = _GEMINI_LEVEL_BUDGET.get(effort, 8192)
    return {"thinkingBudget": budget, "includeThoughts": True}


def build_gemini_payload(
    chat_body: Dict[str, Any],
    *,
    prefetched_images: Optional[Mapping[str, Optional[str]]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """把 Chat Completions 请求体转换为 ``(bare_model, Gemini generateContent payload)``。"""
    raw_model = str(chat_body.get("model") or "").strip()
    for prefix in ("gemini/", "models/"):
        if raw_model.startswith(prefix):
            raw_model = raw_model[len(prefix):]
    bare_model = raw_model.strip()

    system_chunks: List[str] = []
    contents: List[Dict[str, Any]] = []
    call_id_to_name: Dict[str, str] = {}
    call_ids_with_explicit_fc_id: set[str] = set()
    history_started = False

    def append_turn(role: str, parts: List[Dict[str, Any]]) -> None:
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            cast(List[Dict[str, Any]], contents[-1]["parts"]).extend(parts)
        else:
            contents.append({"role": role, "parts": list(parts)})

    for raw_msg in _as_list(chat_body.get("messages")):
        msg = _as_dict(raw_msg)
        role = str(msg.get("role") or "").strip()
        if role in ("system", "developer"):
            text_parts = [
                str(p.get("text") or "")
                for p in _content_to_gemini_parts(msg.get("content"), prefetched_images=prefetched_images)
                if "text" in p
            ]
            joined = "\n".join(t for t in text_parts if t)
            if not joined:
                continue
            if not history_started:
                system_chunks.append(joined)
            else:
                append_turn("user", [{"text": joined}])
            continue

        history_started = True
        if role == "user":
            parts = _content_to_gemini_parts(msg.get("content"), prefetched_images=prefetched_images)
            append_turn("user", parts or [{"text": ""}])
        elif role == "assistant":
            for raw_tc in _as_list(msg.get("tool_calls")):
                tc = _as_dict(raw_tc)
                tc_id = str(tc.get("id") or "").strip()
                fn_name = str(_as_dict(tc.get("function")).get("name") or "").strip()
                if tc_id and fn_name:
                    call_id_to_name[tc_id] = fn_name
            native = msg.get("_responses_history")
            if isinstance(native, NativeHistory) and native.items:
                replayed = copy.deepcopy(native.items)
                for p in replayed:
                    fc = _as_dict(p.get("functionCall"))
                    fc_id = str(fc.get("id") or "").strip()
                    fc_name = str(fc.get("name") or "").strip()
                    if fc_id and fc_name:
                        call_id_to_name[fc_id] = fc_name
                        call_ids_with_explicit_fc_id.add(fc_id)
                append_turn("model", replayed)
                continue
            model_parts = _content_to_gemini_parts(msg.get("content"), prefetched_images=prefetched_images)
            for raw_tc in _as_list(msg.get("tool_calls")):
                tc = _as_dict(raw_tc)
                tc_id = str(tc.get("id") or "").strip()
                fn = _as_dict(tc.get("function"))
                fn_name = str(fn.get("name") or "").strip()
                if not fn_name:
                    continue
                fc_obj: Dict[str, Any] = {
                    "name": fn_name,
                    "args": _parse_json_object(fn.get("arguments")),
                }
                if tc_id:
                    fc_obj["id"] = tc_id
                    call_ids_with_explicit_fc_id.add(tc_id)
                model_parts.append({"functionCall": fc_obj})
            if model_parts:
                append_turn("model", model_parts)
        elif role == "tool":
            call_id = str(msg.get("tool_call_id") or "").strip()
            fn_name = (
                call_id_to_name.get(call_id)
                or str(msg.get("name") or "").strip()
                or "tool"
            )
            fr_obj: Dict[str, Any] = {
                "name": fn_name,
                "response": _parse_json_object(msg.get("content")),
            }
            if call_id and call_id in call_ids_with_explicit_fc_id:
                fr_obj["id"] = call_id
            append_turn("user", [{"functionResponse": fr_obj}])

    if not contents:
        contents = [{"role": "user", "parts": [{"text": ""}]}]
    elif contents[0]["role"] != "user":
        contents.insert(0, {"role": "user", "parts": [{"text": "\u200b"}]})

    payload: Dict[str, Any] = {"contents": contents}
    if system_chunks:
        payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_chunks)}]}

    # Tools & tool_choice
    raw_tools = _as_list(chat_body.get("tools"))
    declarations: List[Dict[str, Any]] = []
    for raw_tool in raw_tools:
        t = _as_dict(raw_tool)
        fn = _as_dict(t.get("function")) if t.get("type") == "function" else t
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        decl: Dict[str, Any] = {"name": name}
        desc = fn.get("description")
        if isinstance(desc, str) and desc:
            decl["description"] = desc
        params = fn.get("parameters")
        if isinstance(params, dict):
            sanitized = sanitize_gemini_schema(params)
            if sanitized.get("properties") or sanitized.get("type") != "object":
                decl["parameters"] = sanitized
        declarations.append(decl)
    if declarations:
        payload["tools"] = [{"functionDeclarations": declarations}]
        tc_raw = chat_body.get("tool_choice")
        if isinstance(tc_raw, str):
            tc_low = tc_raw.strip().lower()
            if tc_low == "none":
                payload["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}
            elif tc_low == "required":
                payload["toolConfig"] = {"functionCallingConfig": {"mode": "ANY"}}
            elif tc_low == "auto":
                payload["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
        elif isinstance(tc_raw, dict):
            tc_d = cast(Dict[str, Any], tc_raw)
            fn_name = str(_as_dict(tc_d.get("function")).get("name") or tc_d.get("name") or "").strip()
            if fn_name:
                payload["toolConfig"] = {
                    "functionCallingConfig": {
                        "mode": "ANY",
                        "allowedFunctionNames": [fn_name],
                    }
                }

    # generationConfig
    gen_cfg: Dict[str, Any] = {}
    for field in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
        val = chat_body.get(field)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            gen_cfg["maxOutputTokens"] = val
            break
    temp = chat_body.get("temperature")
    if isinstance(temp, (int, float)) and not isinstance(temp, bool):
        gen_cfg["temperature"] = float(temp)
    top_p = chat_body.get("top_p")
    if isinstance(top_p, (int, float)) and not isinstance(top_p, bool):
        gen_cfg["topP"] = float(top_p)
    stop = chat_body.get("stop")
    if isinstance(stop, str) and stop:
        gen_cfg["stopSequences"] = [stop]
    elif isinstance(stop, list):
        seqs = [str(s) for s in cast(List[Any], stop) if isinstance(s, str) and s]
        if seqs:
            gen_cfg["stopSequences"] = seqs
    resp_fmt = _as_dict(chat_body.get("response_format"))
    if resp_fmt.get("type") == "json_object":
        gen_cfg["responseMimeType"] = "application/json"

    thinking_cfg = _resolve_thinking_config(chat_body, bare_model)
    if thinking_cfg is not None:
        gen_cfg["thinkingConfig"] = thinking_cfg
    if gen_cfg:
        payload["generationConfig"] = gen_cfg

    return bare_model, payload


def convert_gemini_usage(usage_meta: Mapping[str, Any]) -> Dict[str, Any]:
    """Gemini ``usageMetadata`` → Flops 标准 usage dict。"""
    prompt = int(usage_meta.get("promptTokenCount") or 0)
    cand = int(usage_meta.get("candidatesTokenCount") or 0)
    thoughts = int(usage_meta.get("thoughtsTokenCount") or 0)
    completion = cand + thoughts
    total = int(usage_meta.get("totalTokenCount") or (prompt + completion))
    out: Dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    cached = usage_meta.get("cachedContentTokenCount")
    if isinstance(cached, int) and not isinstance(cached, bool) and cached > 0:
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    if thoughts > 0:
        out["completion_tokens_details"] = {"reasoning_tokens": thoughts}
    return out


def _map_gemini_finish_reason(raw: Optional[str], *, has_tool_calls: bool) -> str:
    r = (raw or "").strip().upper()
    if r == "MAX_TOKENS":
        return "length"
    if r in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"):
        return "content_filter"
    if has_tool_calls:
        return "tool_calls"
    return "stop"


def _append_native_part(native_parts: List[Dict[str, Any]], part: Dict[str, Any]) -> None:
    """无损累积 Gemini ``model`` 轮的 ``parts``：保留所有 ``thoughtSignature`` 与 ``functionCall``。"""
    if (
        native_parts
        and "text" in part
        and "functionCall" not in part
        and "inlineData" not in part
        and "text" in native_parts[-1]
        and "functionCall" not in native_parts[-1]
        and "inlineData" not in native_parts[-1]
        and bool(native_parts[-1].get("thought")) == bool(part.get("thought"))
        and "thoughtSignature" not in native_parts[-1]
    ):
        native_parts[-1]["text"] = str(native_parts[-1]["text"]) + str(part["text"])
        if "thoughtSignature" in part:
            native_parts[-1]["thoughtSignature"] = part["thoughtSignature"]
        return
    native_parts.append(copy.deepcopy(part))


async def iter_gemini_chat_chunks(
    body: Dict[str, Any], access_token: str, config: ResponsesBackendConfig
) -> AsyncGenerator[Dict[str, Any], None]:
    """发流式 ``POST /v1beta/models/{model}:streamGenerateContent?alt=sse`` 并转 chat.completion.chunk。"""
    if not access_token:
        raise ResponsesUpstreamError(401, config.missing_token_message)

    prefetched = await _prefetch_remote_images(body.get("messages"))
    bare_model, payload = build_gemini_payload(body, prefetched_images=prefetched)
    if not bare_model:
        raise ResponsesUpstreamError(400, "缺少 Gemini 模型名")

    endpoint = f"{config.base_url.rstrip('/')}/models/{quote(bare_model, safe='')}:streamGenerateContent?alt=sse"
    headers = {
        "x-goog-api-key": access_token,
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

    native_parts: List[Dict[str, Any]] = []
    tool_call_index = 0
    reasoning_chars = 0
    signature_chars = 0
    saw_text = False
    finish_reason_raw: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    saw_any_event = False

    async with httpx.AsyncClient(
        trust_env=False,
        proxy=proxy,
        timeout=timeout,
        verify=shared_ssl_context(),
        **request_capture.http_options(),
    ) as client:
        async with AsyncExitStack() as stack:
            with auxiliary_observation.endpoint(endpoint, "gemini_generate_content"):
                resp = await stack.enter_async_context(
                    client.stream("POST", endpoint, json=payload, headers=headers),
                )
            if resp.status_code >= 400:
                raw_err = (await resp.aread()).decode("utf-8", "replace")
                retryable: Optional[bool] = None
                low_err = raw_err.lower()
                if resp.status_code == 429:
                    if "quota" in low_err and "exceeded" in low_err and "free_tier" in low_err:
                        retryable = False
                if resp.status_code == 400 and ("api_key_invalid" in low_err or "api key not valid" in low_err):
                    raise ResponsesUpstreamError(
                        400,
                        f"{config.auth_expired_prefix}{raw_err}",
                        retryable=False,
                    )
                raise ResponsesUpstreamError(resp.status_code, raw_err, retryable=retryable)

            data_lines: List[str] = []

            def parse_event_payload(raw_data: str) -> Optional[Dict[str, Any]]:
                text = raw_data.strip()
                if not text or text == "[DONE]":
                    return None
                try:
                    parsed: Any = json.loads(text)
                except ValueError:
                    return None
                if isinstance(parsed, dict):
                    return cast(Dict[str, Any], parsed)
                return None

            async def handle_event(event: Dict[str, Any]) -> List[Dict[str, Any]]:
                nonlocal tool_call_index, reasoning_chars, signature_chars, saw_text, finish_reason_raw, usage, saw_any_event
                saw_any_event = True
                if "error" in event and isinstance(event["error"], dict):
                    err = cast(Dict[str, Any], event["error"])
                    code = err.get("code")
                    status_code = code if isinstance(code, int) and 400 <= code < 600 else 502
                    raise ResponsesUpstreamError(status_code, json.dumps(err, ensure_ascii=False))

                um = event.get("usageMetadata")
                if isinstance(um, dict):
                    usage = convert_gemini_usage(cast(Dict[str, Any], um))

                out_chunks: List[Dict[str, Any]] = []
                candidates = _as_list(event.get("candidates"))
                if not candidates:
                    return out_chunks
                cand0 = _as_dict(candidates[0])
                fr = cand0.get("finishReason")
                if isinstance(fr, str) and fr.strip():
                    finish_reason_raw = fr.strip()
                content = _as_dict(cand0.get("content"))
                for raw_part in _as_list(content.get("parts")):
                    part = _as_dict(raw_part)
                    if not part:
                        continue
                    sig = part.get("thoughtSignature")
                    if isinstance(sig, str) and sig:
                        signature_chars += len(sig)
                    if "functionCall" in part and isinstance(part["functionCall"], dict):
                        fc = cast(Dict[str, Any], part["functionCall"])
                        fn_name = str(fc.get("name") or "").strip()
                        if not fn_name:
                            continue
                        # 原样保留上游 part（不向 native_parts 注入合成 id，避免影响 thoughtSignature 校验）
                        _append_native_part(native_parts, part)
                        call_id = str(fc.get("id") or "").strip() or f"call_{uuid.uuid4().hex[:24]}"
                        args_json = json.dumps(fc.get("args") if isinstance(fc.get("args"), dict) else {}, ensure_ascii=False)
                        out_chunks.append(make_chunk(with_role({
                            "tool_calls": [{
                                "index": tool_call_index,
                                "id": call_id,
                                "type": "function",
                                "function": {"name": fn_name, "arguments": args_json},
                            }]
                        })))
                        tool_call_index += 1
                        continue
                    if "text" in part and isinstance(part["text"], str):
                        text = part["text"]
                        is_thought = part.get("thought") is True
                        _append_native_part(native_parts, part)
                        if is_thought:
                            if text:
                                reasoning_chars += len(text.strip())
                                out_chunks.append(make_chunk(with_role({"reasoning_content": text})))
                        else:
                            if text:
                                saw_text = True
                                out_chunks.append(make_chunk(with_role({"content": text})))
                        continue
                    if sig:
                        _append_native_part(native_parts, part)
                return out_chunks

            async for raw_line in resp.aiter_lines():
                line = raw_line.rstrip("\r")
                if not line:
                    if data_lines:
                        event = parse_event_payload("\n".join(data_lines))
                        data_lines.clear()
                        if event is not None:
                            for piece in await handle_event(event):
                                yield piece
                    continue
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
                elif line.startswith("{"):
                    event = parse_event_payload(line)
                    if event is not None:
                        for piece in await handle_event(event):
                            yield piece
            if data_lines:
                event = parse_event_payload("\n".join(data_lines))
                data_lines.clear()
                if event is not None:
                    for piece in await handle_event(event):
                        yield piece

    if not saw_any_event:
        raise ResponsesUpstreamError(502, "Gemini SSE 流在收到任何事件之前断开")

    finish_reason = _map_gemini_finish_reason(finish_reason_raw, has_tool_calls=tool_call_index > 0)
    truncated = finish_reason == "length"
    terminal = make_chunk({}, finish_reason=finish_reason)
    terminal["_flops_reasoning_evidence"] = {
        "reasoning_summary_chars": reasoning_chars,
        "encrypted_content_chars": signature_chars,
    }
    if config.preserve_response_items and native_parts and not truncated:
        terminal["_flops_response_items"] = native_parts
    yield terminal
    if usage is not None:
        yield {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": bare_model,
            "choices": [],
            "usage": usage,
        }
    if truncated and tool_call_index > 0:
        raise ResponsesUpstreamError(502, f"Incomplete tool response: {finish_reason}")
    if truncated and config.emit_reasoning_summary and not saw_text and reasoning_chars > 0:
        raise ResponsesUpstreamError(502, f"Incomplete summary-only response: {finish_reason}")


GEMINI_BACKEND_CONFIG: ResponsesBackendConfig = _core.register(ResponsesBackendConfig(
    name=GEMINI_BACKEND,
    base_url=GEMINI_API_BASE,
    endpoint_path="/models",
    label="gemini",
    upstream_label="Google Gemini",
    model_prefix_strip=("gemini/",),
    store=False,
    emit_reasoning=False,
    emit_reasoning_summary=True,
    preserve_response_items=True,
    preserve_message_order=True,
    use_proxy=True,
    missing_token_message="缺少 Google Gemini API Key（请到「设置 → 模型」添加并填写你自己的 Google AI Studio API Key）",
    auth_expired_prefix="Google Gemini API Key 鉴权失败，请到「设置 → 模型」检查或更换你的 API Key。上游响应：",
    chat_fallback_ok=False,
    custom_iter_chat_chunks=iter_gemini_chat_chunks,
))


__all__ = [
    "GEMINI_API_BASE",
    "GEMINI_BACKEND",
    "GEMINI_BACKEND_CONFIG",
    "GEMINI_MARKET_PREFIX",
    "build_gemini_payload",
    "convert_gemini_usage",
    "is_gemini_market_id",
    "iter_gemini_chat_chunks",
    "sanitize_gemini_schema",
]
