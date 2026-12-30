"""星驰 API（https://api.xingchiapi.com/v1，第三方中转，非 OpenAI 官方）纯 BYOK Responses 后端与模型目录发现。

设计与隔离原则：
- **纯 BYOK、独立供应商**：仅服务 ``xingchiapi/*`` 路由，使用用户在设置中自行配置的 API Key
  （经 ``user_provider_keys`` AES-GCM 加密存储，绑定 ``(user_id, "xingchiapi")``）；
  不设后台共享 key，绝不读取 ``OPENAI_API_KEY`` 或回落 OpenRouter / OpenAI / Codex / SIWC 凭据。
- **仅走 Responses 协议（不静默回落）**：固定 ``POST <base_url>/responses``（``store=false``、
  ``chat_fallback_ok=False``），支持多轮 ``NativeHistory``（加密思考 + ``function_call`` /
  ``function_call_output``）；缺 key 时 fail-closed 401；上游错误经 ``safe_error`` 清洗，
  防止不可信中转回显密钥或任意 HTML。
- **请求头**：标准 ``Authorization: Bearer <api_key>``、``Content-Type``、``Accept`` 之外，``POST /responses``
  额外带 ``User-Agent: codex_cli_rs/<version>`` 与 ``originator: codex_cli_rs`` —— 该站网关对
  ``/v1/responses`` 做客户端门控（否则 403 ``client_not_allowed``），实测只认「较新版本的官方交互式
  Codex 客户端身份」（旧版本号同样被拒）。与仓库既有 ``kimicode`` / ``zhipu-coding`` 的 ``claude-code``
  UA 兼容先例同构；仅作用于星驰渠道，不附加 ``x-openai-actor-authorization`` / ``x-codex-*`` 等私有头。
- **按用户按需发现模型目录**：公开未鉴权 ``GET /v1/models`` 返回 401 ``API_KEY_REQUIRED``，
  因此静态仅保底用户指定的 ``gpt-6.1-sol``；用户配置个人 key 后可按个人 key 请求
  ``GET /v1/models``（同时兼容 Codex catalog ``models[]`` 与标准 OpenAI ``data[]`` 两种返回形态），
  结果按用户隔离缓存（仅存非密钥元数据，写入前校验当前加密槽 Key 指纹防止并发旧请求覆盖，
  删除 key 时同步清理）。
- **未知项如实处理**：第三方目录声明的上下文窗口标记为 ``source="third_party_catalog"``
  （明确区分于官方查询，不展示「官方查询」）；未声明时走默认估算（``source="default", is_fallback=True``），
  不套用 OpenAI 官方 922K 或 LiteLLM 静态表；推理档位优先采信上游目录显式声明，当上游返回不含该字段的标准 OpenAI ``data[]``
  列表（如星驰实测返回）或处于保底态时仅对精确匹配的已知 OpenAI Responses 推理模型开放官方公开档位，其余未知/自定义模型返回空列表；
  不预置视觉能力声明或参考价格。
- **海外/国内网络适配**：默认 ``api.xingchiapi.com`` 为海外节点，遵循 ``proxy_config.get_proxy_url()``
  （国内部署配置 ``PROXY_URL`` 时走代理，海外部署未配 ``PROXY_URL`` 时自动直连；``httpx`` 恒
  ``trust_env=False`` 不污染进程环境变量；支持 ``FLOPS_XINGCHIAPI_USE_PROXY`` 显式覆盖）。
"""
from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Tuple, cast
from urllib.parse import urljoin, urlsplit

import httpx

from agent.llm_system import responses_backend as _core
from agent.llm_system.context_window import ContextWindowInfo, default_context_window_info, window_info
from agent.llm_system.model_identity import OFFICIAL_OWNER, market_id_of, split_owner
from agent.llm_system.proxy_config import coerce_use_proxy, get_proxy_url, is_direct_host
from agent.llm_system.responses_backend import (
    ResponsesBackendConfig,
    ResponsesUpstreamError,
    split_instructions_and_input,
)
from agent.llm_system.responses_metadata import NativeHistory
from agent.llm_system.tls_context import shared_ssl_context
from infra import redis_clients
from infra.paths import logs_dir

logger = logging.getLogger(__name__)
# 持久化最小脱敏诊断日志（避免 screen 缓冲滚动丢失探活/目录状态）；
# 纪律：仅记阶段、HTTP 状态、白名单错误码、代理模式、耗时、脱敏关联 ID/MIME；
# 绝不记录密钥、Authorization 头、请求/响应正文或用户凭据。
_diag_logger = logging.getLogger("flops.xingchiapi.diag")
_diag_logger.setLevel(logging.INFO)
_diag_handler_ready = False


def _ensure_diag_file_handler() -> None:
    global _diag_handler_ready
    if _diag_handler_ready or os.getenv("PYTEST_CURRENT_TEST"):
        return
    try:
        if not any(isinstance(h, RotatingFileHandler) for h in _diag_logger.handlers):
            path = str(logs_dir() / "xingchiapi.log")
            handler = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
            handler.setFormatter(
                logging.Formatter("%(asctime)s pid=%(process)d %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            )
            _diag_logger.addHandler(handler)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        _diag_handler_ready = True
    except OSError:
        pass


def _emit_diag(event: Mapping[str, Any]) -> None:
    """发出结构化脱敏诊断事件（同时进 logger 与持久 logs/xingchiapi.log）。"""
    _ensure_diag_file_handler()
    payload = json.dumps(dict(event), ensure_ascii=False, separators=(",", ":"))
    _diag_logger.info("XINGCHIAPI_DIAG %s", payload)

#: 本后端 sentinel 值（写进 completion kwargs 的 ``flops_backend``）。
XINGCHIAPI_BACKEND = "xingchiapi"

#: 供应商 key 与 market 前缀（``xingchiapi/<slug>``）。
XINGCHIAPI_PROVIDER_KEY = "xingchiapi"
XINGCHIAPI_MARKET_PREFIX = "xingchiapi/"

#: 未能从 /v1/models 发现目录时的静态保底模型（用户明确指定的最小模型）。
XINGCHIAPI_DEFAULT_MODEL_SLUG = "gpt-6.1-sol"
XINGCHIAPI_DEFAULT_MARKET_ID = f"{XINGCHIAPI_MARKET_PREFIX}{XINGCHIAPI_DEFAULT_MODEL_SLUG}"

#: 星驰 API base URL（不含尾斜杠，默认 ``https://api.xingchiapi.com/v1``）。
XINGCHIAPI_API_BASE = (
    os.getenv("XINGCHIAPI_API_BASE") or "https://api.xingchiapi.com/v1"
).strip().rstrip("/")

#: 星驰网关对 ``/v1/responses`` 做客户端门控：非「较新的官方交互式 Codex 客户端」一律
#: 403 ``client_not_allowed``（实测 UA 版本号过低同样被拒）。仅作用于本渠道的客户端标识兼容。
XINGCHIAPI_CLIENT_ORIGINATOR = "codex_cli_rs"
XINGCHIAPI_CLIENT_VERSION = "0.180.0"
XINGCHIAPI_CLIENT_USER_AGENT = (
    f"{XINGCHIAPI_CLIENT_ORIGINATOR}/{XINGCHIAPI_CLIENT_VERSION} "
    f"(Ubuntu 22.4.0; x86_64) unknown "
    f"({XINGCHIAPI_CLIENT_ORIGINATOR}; {XINGCHIAPI_CLIENT_VERSION})"
)


def _client_compat_headers(_api_key: str) -> Mapping[str, str]:
    """请求作用域的客户端标识兼容头（仅星驰渠道，不含任何动态或派生凭据）。"""
    return {
        "User-Agent": XINGCHIAPI_CLIENT_USER_AGENT,
        "originator": XINGCHIAPI_CLIENT_ORIGINATOR,
    }


#: Responses API 最小输出 token 下限（与 OpenAI Responses 约束一致）。
_MIN_RESPONSES_MAX_OUTPUT_TOKENS = 16
#: 探活默认输出预算：留足推理模型的思维链空间，避免 16 token 下确定性 incomplete 502。
_PROBE_MAX_OUTPUT_TOKENS = 256

_VALID_REASONING_SUMMARIES = frozenset({"auto", "concise", "detailed"})
_ALLOWED_EFFORTS: Tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_ALLOWED_EFFORT_SET = frozenset(_ALLOWED_EFFORTS)
_DATED_SNAPSHOT_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")

# 当星驰 /v1/models 返回标准 OpenAI data[] 列表（协议本身不含 supported_reasoning_levels）
# 或尚未刷新目录处于静态保底态时，仅对精确匹配的已知 OpenAI Responses 推理模型启用其官方公开的
# reasoning.effort 档位（与 thinking_config._openai_direct_supported_strengths 对齐；
# 明确排除 gpt-6.1-sol 不支持的 none/minimal 以及需独立多代理协议的 ultra）。
# 对任何未知/自定义/非 OpenAI slug 一律返回空列表，绝不编造思考旋钮。
_KNOWN_OPENAI_RESPONSES_EFFORTS: Dict[str, Tuple[str, ...]] = {
    "gpt-6.3-astra": ("low", "medium", "high", "xhigh", "max"),
    "gpt-6.2-astra": ("low", "medium", "high", "xhigh", "max"),
    "gpt-6.2-sol": ("low", "medium", "high", "xhigh", "max"),
    "gpt-6.1-sol": ("low", "medium", "high", "xhigh", "max"),
    "gpt-6.1-terra": ("none", "low", "medium", "high", "xhigh", "max"),
    "gpt-6-luna": ("none", "low", "medium", "high", "xhigh", "max"),
    "gpt-5.4": ("none", "low", "medium", "high", "xhigh"),
    "gpt-5.4-mini": ("none", "low", "medium", "high", "xhigh"),
    "gpt-5.4-nano": ("none", "low", "medium", "high", "xhigh"),
    "gpt-5.2": ("none", "low", "medium", "high", "xhigh"),
    "gpt-5.2-pro": ("none", "low", "medium", "high", "xhigh"),
    "gpt-5.2-codex": ("none", "low", "medium", "high", "xhigh"),
    "gpt-5": ("minimal", "low", "medium", "high"),
    "gpt-5-mini": ("minimal", "low", "medium", "high"),
    "gpt-5-nano": ("minimal", "low", "medium", "high"),
    "o1": ("low", "medium", "high"),
    "o3": ("low", "medium", "high"),
    "o3-mini": ("low", "medium", "high"),
    "o3-pro": ("low", "medium", "high"),
    "o4-mini": ("low", "medium", "high"),
}


def _known_openai_responses_efforts(slug: str) -> List[str]:
    norm = (slug or "").strip().lower()
    if "/" in norm:
        prefix, tail = norm.rsplit("/", 1)
        if prefix != "openai":
            return []
        norm = tail
    base = _DATED_SNAPSHOT_RE.sub("", norm)
    tiers = _KNOWN_OPENAI_RESPONSES_EFFORTS.get(base)
    return list(tiers) if tiers else []

#: 模型目录拉取上限与超时：保存 Key 路径用更短预算，避免撞客户端超时。
_CATALOG_CONNECT_TIMEOUT = 5.0
_CATALOG_READ_TIMEOUT = 10.0
_SAVE_DISCOVERY_TIMEOUT = 4.0
_CATALOG_MAX_BYTES = 4 * 1024 * 1024
_CATALOG_MAX_MODELS = 500
# 禁止冒号 ':'，避免干扰 `<owner>:<market_id>` 拆分与前端 `split(':')` 展示逻辑。
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+-]{0,199}$")
_BIDI_AND_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]+")

_SAFE_KEY_INVALID_CODES = frozenset({
    "API_KEY_REQUIRED",
    "invalid_api_key",
    "authentication_error",
    "unauthorized",
    "invalid_token",
    "token_expired",
    "account_deactivated",
})

_SAFE_FORBIDDEN_CODES = frozenset({
    "forbidden",
    "access_denied",
    "permission_denied",
    "model_not_allowed",
    "unsupported_country_region_territory",
    "client_not_allowed",
    "user_agent_blocked",
    "waf_blocked",
})

_SAFE_UPSTREAM_ERROR_CODES = _SAFE_KEY_INVALID_CODES | _SAFE_FORBIDDEN_CODES | frozenset({
    "rate_limit_exceeded",
    "insufficient_quota",
    "usage_limit_reached",
    "model_not_found",
    "invalid_request_error",
    "context_length_exceeded",
    "invalid_encrypted_content",
    "server_error",
    "service_unavailable",
    "upstream_error",
})

_SAFE_UPSTREAM_CODE_CANONICAL: Dict[str, str] = {c.lower(): c for c in _SAFE_UPSTREAM_ERROR_CODES}
_SAFE_CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")
_SAFE_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9.+/-]{1,64}$")
_ERROR_SNIPPET_MAX_BYTES = 8192


def _extract_safe_error_code(raw: str) -> Optional[str]:
    """仅从 JSON 错误体中匹配白名单机器码（大小写归一化后返回本地常量，绝不透出任意上游文本）。"""
    code: Any = None
    try:
        data: Any = json.loads(raw)
        if isinstance(data, dict):
            doc = cast(Dict[str, Any], data)
            detail = doc.get("error")
            if isinstance(detail, dict):
                detail_dict = cast(Dict[str, Any], detail)
                code = detail_dict.get("code") or detail_dict.get("type")
            else:
                code = doc.get("code") or doc.get("type")
    except (ValueError, TypeError):
        code = None
    if isinstance(code, str):
        return _SAFE_UPSTREAM_CODE_CANONICAL.get(code.strip().lower())
    return None


def _extract_safe_header_meta(headers: Any, *, http_status: Optional[int] = None) -> Dict[str, Any]:
    """提取脱敏上游响应头元信息（仅 MIME 类型与严格字符集关联 ID/WAF 迹象）。"""
    meta: Dict[str, Any] = {}
    if headers is not None and hasattr(headers, "get"):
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
    meta["waf_suspected"] = _is_waf_suspected(http_status, meta)
    return meta


def _is_waf_suspected(http_status: Optional[int], meta: Mapping[str, Any]) -> bool:
    if http_status != 403:
        return False
    if meta.get("cf_mitigated") is True:
        return True
    ct = str(meta.get("content_type") or "")
    if ct == "text/html":
        return True
    if meta.get("cf_ray") and ct != "application/json":
        return True
    return False


def _read_bounded_error_text(response: Any) -> str:
    body = bytearray()
    try:
        for part in response.iter_bytes():
            if not isinstance(part, (bytes, bytearray)):
                continue
            body.extend(part)
            if len(body) >= _ERROR_SNIPPET_MAX_BYTES:
                break
    except Exception:
        return ""
    return bytes(body[:_ERROR_SNIPPET_MAX_BYTES]).decode("utf-8", errors="replace")


def is_valid_api_key_format(api_key: str) -> bool:
    """校验星驰 API Key 为合法可打印 ASCII（防非 ASCII 触发 httpx UnicodeEncodeError 与头注入）。"""
    if len(api_key) > 4096:
        return False
    return all(32 <= ord(c) < 127 for c in api_key)


def safe_error(raw: str) -> str:
    """清洗第三方中转的错误体，仅透出白名单机器码，绝不把上游 HTML 或回显密钥写入日志/前端。"""
    code = _extract_safe_error_code(raw)
    if code is not None:
        return f"星驰 API: {code}"
    return "星驰 API: upstream_request_failed"


def resolve_catalog_url(base_url: Optional[str] = None) -> str:
    """解析模型目录发现 URL（默认 ``<base_url>/models``，支持相对路径如 ``/v1/models`` 或完整 URL）。"""
    base = (base_url or XINGCHIAPI_API_BASE).strip().rstrip("/")
    override = (os.getenv("XINGCHIAPI_MODEL_CATALOG_URL") or "").strip()
    if not override:
        return f"{base}/models"
    if override.startswith(("http://", "https://")):
        return override
    parsed = urlsplit(base)
    if override.startswith("/") and parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}{override}"
    return urljoin(base + "/", override.lstrip("/"))


def model_discovery_enabled() -> bool:
    """是否允许在配置/刷新个人 key 时向 /v1/models 发现目录（默认开启，可设 0 关闭）。"""
    raw = (os.getenv("FLOPS_XINGCHIAPI_MODEL_DISCOVERY", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def resolve_use_proxy(base_url: Optional[str] = None) -> bool:
    """解析出网是否走 PROXY_URL：优先显式环境变量覆盖，否则对非直连海外域名启用代理。

    注：在海外部署中若 ``config.PROXY_URL`` 为空，``get_proxy_url()`` 返回 ``None``，
    即便 ``use_proxy=True`` 也会自然直连；国内部署配了 ``PROXY_URL`` 时则经代理稳定访问海外节点。
    """
    explicit = coerce_use_proxy(os.getenv("FLOPS_XINGCHIAPI_USE_PROXY"))
    if explicit is not None:
        return explicit
    target = (base_url or XINGCHIAPI_API_BASE).strip()
    return not is_direct_host(target)


def _probe_direct_flag_path() -> Optional[str]:
    """仅用于受控单次直连对照实验的探活标志文件路径（位于 gitignored logs/，带 TTL 自动失效）。"""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    try:
        return str(logs_dir() / "xingchiapi_probe_direct.flag")
    except OSError:
        return None


def _resolve_probe_use_proxy(base_url: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """仅影响 ``probe_api_key()`` 的可逆代理覆写；绝不修改全局网络、其他供应商或正常对话路由。"""
    explicit_probe = coerce_use_proxy(os.getenv("FLOPS_XINGCHIAPI_PROBE_USE_PROXY"))
    if explicit_probe is not None:
        return (explicit_probe, "env")
    flag_path = _probe_direct_flag_path()
    if flag_path:
        try:
            with open(flag_path, "r", encoding="utf-8") as fh:
                raw = fh.read(512)
            data: Any = json.loads(raw)
            if isinstance(data, dict):
                doc = cast(Dict[str, Any], data)
                expires_at = doc.get("expires_at")
                use_proxy_val = doc.get("use_proxy")
                if (
                    use_proxy_val is False
                    and isinstance(expires_at, (int, float))
                    and not isinstance(expires_at, bool)
                    and float(expires_at) > time.time()
                ):
                    return (False, "direct_flag")
        except (OSError, ValueError, TypeError):
            pass
    return (resolve_use_proxy(base_url), None)


def _configured_reasoning_summary() -> str:
    raw = str(os.getenv("FLOPS_XINGCHIAPI_REASONING_SUMMARY", "") or "").strip().lower()
    return raw if raw in _VALID_REASONING_SUMMARIES else ""


def _is_openai_reasoning_slug(bare_model: str) -> bool:
    """仅对已知 OpenAI 推理家族自动启用 encrypted_content 并门控 temperature/top_p，
    避免第三方目录返回的非 OpenAI slug（如 claude/gemini/qwen/gpt-4）被误塞推理字段而 400。"""
    m = (bare_model or "").strip().lower()
    tail = m.rsplit("/", 1)[-1]
    return tail.startswith(("gpt-6", "gpt-5", "o1", "o3", "o4"))


def _payload_adapter(chat_body: Dict[str, Any], payload: Dict[str, Any]) -> None:
    """适配 Responses API 参数约束与无状态多轮 NativeHistory 回放。"""
    for field in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
        requested = chat_body.get(field)
        if isinstance(requested, int) and not isinstance(requested, bool) and requested > 0:
            payload["max_output_tokens"] = max(_MIN_RESPONSES_MAX_OUTPUT_TOKENS, requested)
            break

    # 兼容要求非空 instructions 的 Codex 风格 Responses 网关；已有 system 提示词时原样保留。
    payload.setdefault("instructions", "You are a helpful assistant.")

    bare_model = str(payload.get("model") or "").strip().lower()
    reasoning_raw = payload.get("reasoning")
    reasoning: Dict[str, Any] = cast(Dict[str, Any], reasoning_raw) if isinstance(reasoning_raw, dict) else {}
    effort = str(reasoning.get("effort") or "").strip().lower()

    is_reasoning_family = _is_openai_reasoning_slug(bare_model)
    reasoning_active = (effort != "none") and (bool(effort) or is_reasoning_family)
    if reasoning_active:
        include = list(payload.get("include") or [])
        if "reasoning.encrypted_content" not in include:
            include.append("reasoning.encrypted_content")
        payload["include"] = include

        # 默认不主动注入 reasoning.summary，避免不支持摘要的上游 400；仅显式请求或环境 opt-in 附带。
        req_summary = str(chat_body.get("reasoning_summary") or "").strip().lower()
        chosen_summary = (
            req_summary
            if req_summary in _VALID_REASONING_SUMMARIES
            else _configured_reasoning_summary()
        )
        if chosen_summary:
            reasoning["summary"] = chosen_summary
            payload["reasoning"] = reasoning

    allow_sampling = (effort == "none") or (not effort and not is_reasoning_family)
    if allow_sampling:
        for key in ("temperature", "top_p"):
            val = chat_body.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                payload[key] = val

    # 无状态（store: false）多轮原样回放产品层解密的 NativeHistory（含 encrypted_content / function_call）；
    # 展示用摘要绝不进入此路径。未挂载 NativeHistory 的消息沿用共享转换器。
    raw_messages = chat_body.get("messages")
    if isinstance(raw_messages, list):
        native_input: List[Dict[str, Any]] = []
        history_started = False
        for raw_message in cast(List[Any], raw_messages):
            message = cast(Dict[str, Any], raw_message) if isinstance(raw_message, dict) else {}
            if str(message.get("role") or "").strip() in ("system", "developer"):
                text, _ = split_instructions_and_input([message])
                if history_started and text:
                    native_input.append({
                        "type": "message",
                        "role": "developer",
                        "content": [{"type": "input_text", "text": text}],
                    })
                continue
            history_started = True
            history = message.get("_responses_history")
            if isinstance(history, NativeHistory):
                native_input.extend(copy.deepcopy(history.items))
            else:
                _, converted = split_instructions_and_input([message])
                native_input.extend(converted)
        for item in native_input:
            item.pop("id", None)
            if item.get("type") in {"message", "reasoning"}:
                item.pop("status", None)
            call_id = item.get("call_id")
            if isinstance(call_id, str) and len(call_id) > 64:
                item["call_id"] = hashlib.sha256(call_id.encode()).hexdigest()
        payload["input"] = native_input


XINGCHIAPI_BACKEND_CONFIG: ResponsesBackendConfig = _core.register(ResponsesBackendConfig(
    name=XINGCHIAPI_BACKEND,
    base_url=XINGCHIAPI_API_BASE,
    endpoint_path="/responses",
    label="xingchiapi",
    upstream_label="星驰 API",
    model_prefix_strip=("xingchiapi/", "openai/"),
    store=False,
    forward_params={"include": "include"},
    consumed_params=frozenset({
        "reasoning_summary",
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
        "temperature",
        "top_p",
        "drop_params",
    }),
    payload_adapter=_payload_adapter,
    safe_error=safe_error,
    emit_reasoning=False,
    emit_reasoning_summary=True,
    preserve_response_items=True,
    preserve_message_order=True,
    use_proxy=resolve_use_proxy(XINGCHIAPI_API_BASE),
    missing_token_message="缺少星驰 API Key（请到「设置 → 模型」添加并填写你自己的星驰 API Key）",
    auth_expired_prefix="星驰 API Key 鉴权失败，请到「设置 → 模型」检查或更换你的 API Key。",
    chat_fallback_ok=False,
    request_headers=_client_compat_headers,
))


def is_xingchiapi_market_id(model_id: str) -> bool:
    """该 model id 是否属于星驰 API（剥 owner 后看 market 前缀）。"""
    return market_id_of(str(model_id or "").strip()).startswith(XINGCHIAPI_MARKET_PREFIX)


# ── 模型目录解析与按用户隔离缓存 ─────────────────────────────────────────────
class XingchiCatalogError(RuntimeError):
    """模型目录发现失败的固定本地错误码（不回显密钥或上游敏感文本）。"""

    def __init__(
        self,
        code: str,
        status: int = 502,
        *,
        http_status: Optional[int] = None,
        safe_upstream_code: Optional[str] = None,
        response_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.http_status = http_status
        self.safe_upstream_code = safe_upstream_code
        self.response_meta: Dict[str, Any] = dict(response_meta) if response_meta else {}


def _positive_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _is_safe_slug(slug: Any) -> bool:
    if not isinstance(slug, str):
        return False
    s = slug.strip()
    if not s or s != slug or len(s) > 200:
        return False
    if s.startswith("/") or s.endswith("/") or "//" in s or ".." in s or ":" in s:
        return False
    return bool(_SAFE_SLUG_RE.fullmatch(s))


def _sanitize_display_name(raw: Any, fallback: str) -> str:
    if not isinstance(raw, str):
        return fallback
    cleaned = re.sub(r"[\r\n\t]+", " ", raw)
    cleaned = _BIDI_AND_CONTROL_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip()[:120]
    return cleaned or fallback


def _parse_reasoning_levels(raw: Any) -> List[str]:
    if not isinstance(raw, list):
        return []
    found: set[str] = set()
    for item in cast(List[Any], raw):
        effort: Any = None
        if isinstance(item, dict):
            effort = cast(Dict[str, Any], item).get("effort")
        elif isinstance(item, str):
            effort = item
        if isinstance(effort, str):
            norm = effort.strip().lower()
            if norm in _ALLOWED_EFFORT_SET:
                found.add(norm)
    return [e for e in _ALLOWED_EFFORTS if e in found]


def parse_models_catalog(payload: Any) -> Tuple[List[Dict[str, Any]], str]:
    """解析上游 ``GET /v1/models`` 响应，同时兼容 Codex catalog 与标准 OpenAI list 格式。

    返回 ``(models, source_format)``，``source_format`` 为 ``"codex"`` 或 ``"openai"``。
    仅提取无密钥的安全字段；未提供的能力、窗口或推理档位一律留空，绝不猜测。
    """
    if not isinstance(payload, dict):
        raise XingchiCatalogError("invalid_catalog", 502)
    doc = cast(Dict[str, Any], payload)
    if doc.get("error"):
        raise XingchiCatalogError("catalog_unavailable", 502)

    raw_codex = doc.get("models")
    raw_openai = doc.get("data")
    if isinstance(raw_codex, list):
        source_format = "codex"
        items = cast(List[Any], raw_codex)
    elif isinstance(raw_openai, list):
        source_format = "openai"
        items = cast(List[Any], raw_openai)
    else:
        raise XingchiCatalogError("invalid_catalog", 502)

    models: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in items:
        if not isinstance(candidate, dict):
            continue
        row = cast(Dict[str, Any], candidate)
        if source_format == "codex":
            vis = str(row.get("visibility") or "").strip().lower()
            if vis in ("hide", "hidden"):
                continue
            raw_slug = row.get("slug") or row.get("id")
        else:
            raw_slug = row.get("id") or row.get("slug")
        if not _is_safe_slug(raw_slug):
            continue
        slug = str(raw_slug)
        if slug in seen:
            continue
        seen.add(slug)

        display_name = _sanitize_display_name(row.get("display_name") or row.get("name"), slug)
        safe: Dict[str, Any] = {"slug": slug, "display_name": display_name}

        # 仅采信显式正整数字段；不套用底模官方值。
        for field_name in ("context_window", "max_context_window", "max_input_tokens", "max_output_tokens"):
            val = _positive_int(row.get(field_name))
            if val is not None:
                safe[field_name] = val
        if "context_window" not in safe:
            ctx_len = _positive_int(row.get("context_length"))
            if ctx_len is not None:
                safe["context_window"] = ctx_len

        raw_levels = row.get("supported_reasoning_levels")
        if isinstance(raw_levels, list):
            levels = _parse_reasoning_levels(raw_levels)
            safe["supported_reasoning_levels"] = levels
            default_lvl = row.get("default_reasoning_level")
            if levels and isinstance(default_lvl, str) and default_lvl.strip().lower() in levels:
                safe["default_reasoning_level"] = default_lvl.strip().lower()

        # 第三方网关未显式声明支持 reasoning summary 时一律不默认开启。
        if row.get("supports_reasoning_summary_parameter") is True or row.get("supports_reasoning_summaries") is True:
            safe["supports_reasoning_summaries"] = True

        modalities = row.get("input_modalities")
        if isinstance(modalities, list):
            safe["input_modalities"] = [
                v for v in cast(List[Any], modalities) if v in ("text", "image")
            ]

        models.append(safe)
        if len(models) >= _CATALOG_MAX_MODELS:
            break

    if not models:
        raise XingchiCatalogError("catalog_empty", 502)
    return (models, source_format)


def fetch_models(
    api_key: str,
    *,
    catalog_url: Optional[str] = None,
    use_proxy: Optional[bool] = None,
    timeout: Optional[float] = None,
    trace_id: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], str]:
    """用用户自己的 API Key 请求一次 ``GET /v1/models`` 并解析模型目录。

    仅发标准 ``Authorization: Bearer <api_key>`` 与 ``Accept: application/json``，
    不附带任何第三方私有扩展头，不跟随重定向，限制响应体大小。
    """
    key = (api_key or "").strip()
    if not key:
        raise XingchiCatalogError("missing_api_key", 400)
    if not is_valid_api_key_format(key):
        raise XingchiCatalogError("invalid_api_key", 400)
    url = catalog_url or resolve_catalog_url(XINGCHIAPI_BACKEND_CONFIG.base_url)
    effective_use_proxy = resolve_use_proxy(url) if use_proxy is None else use_proxy
    proxy = get_proxy_url() if effective_use_proxy else None
    proxy_mode = "proxy" if (effective_use_proxy and proxy) else "direct"
    diag_trace = trace_id or uuid.uuid4().hex[:12]
    t0 = time.monotonic()
    read_timeout = float(timeout) if timeout is not None and timeout > 0 else _CATALOG_READ_TIMEOUT
    connect_timeout = min(_CATALOG_CONNECT_TIMEOUT, read_timeout)
    http_timeout = httpx.Timeout(
        connect=connect_timeout,
        read=read_timeout,
        write=connect_timeout,
        pool=connect_timeout,
    )
    headers = {
        "Authorization": f"Bearer {key}",
        "Accept": "application/json",
    }
    try:
        with httpx.Client(
            proxy=proxy,
            trust_env=False,
            timeout=http_timeout,
            follow_redirects=False,
            verify=shared_ssl_context(),
        ) as client:
            with client.stream("GET", url, headers=headers) as response:
                meta = _extract_safe_header_meta(response.headers, http_status=response.status_code)
                if response.status_code != 200:
                    code = (
                        "catalog_unauthorized" if response.status_code == 401 else
                        "catalog_access_denied" if response.status_code == 403 else
                        "provider_rate_limited" if response.status_code == 429 else
                        "catalog_unavailable"
                    )
                    # HTTP 映射避开 401，防止与 Flops 自身登录态 401 混淆。
                    mapped_status = (
                        422 if response.status_code in (401, 403) else
                        429 if response.status_code == 429 else
                        502
                    )
                    ct = str(meta.get("content_type") or "")
                    upstream_code = (
                        _extract_safe_error_code(_read_bounded_error_text(response))
                        if (ct == "application/json" or ct.endswith("+json"))
                        else None
                    )
                    _emit_diag({
                        "trace_id": diag_trace,
                        "phase": "models",
                        "outcome": "http_error",
                        "http_status": response.status_code,
                        "safe_error_code": upstream_code or code,
                        "content_type": meta.get("content_type"),
                        "waf_suspected": bool(meta.get("waf_suspected")),
                        "upstream_request_id": meta.get("request_id"),
                        "cf_ray": meta.get("cf_ray"),
                        "proxy_mode": proxy_mode,
                        "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    })
                    raise XingchiCatalogError(
                        code,
                        mapped_status,
                        http_status=response.status_code,
                        safe_upstream_code=upstream_code,
                        response_meta=meta,
                    )
                media_type = str(meta.get("content_type") or "")
                if media_type != "application/json" and not media_type.endswith("+json"):
                    _emit_diag({
                        "trace_id": diag_trace,
                        "phase": "models",
                        "outcome": "catalog_error",
                        "http_status": response.status_code,
                        "safe_error_code": "invalid_catalog",
                        "content_type": meta.get("content_type"),
                        "waf_suspected": False,
                        "upstream_request_id": meta.get("request_id"),
                        "cf_ray": meta.get("cf_ray"),
                        "proxy_mode": proxy_mode,
                        "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    })
                    raise XingchiCatalogError("invalid_catalog", 502, http_status=response.status_code, response_meta=meta)
                body = bytearray()
                for part in response.iter_bytes():
                    body.extend(part)
                    if len(body) > _CATALOG_MAX_BYTES:
                        _emit_diag({
                            "trace_id": diag_trace,
                            "phase": "models",
                            "outcome": "catalog_error",
                            "http_status": response.status_code,
                            "safe_error_code": "invalid_catalog",
                            "content_type": meta.get("content_type"),
                            "waf_suspected": False,
                            "upstream_request_id": meta.get("request_id"),
                            "cf_ray": meta.get("cf_ray"),
                            "proxy_mode": proxy_mode,
                            "elapsed_ms": int((time.monotonic() - t0) * 1000),
                        })
                        raise XingchiCatalogError("invalid_catalog", 502, http_status=response.status_code, response_meta=meta)
                parsed: Any = json.loads(body)
                try:
                    models, source_format = parse_models_catalog(parsed)
                except XingchiCatalogError as parse_exc:
                    _emit_diag({
                        "trace_id": diag_trace,
                        "phase": "models",
                        "outcome": "catalog_error",
                        "http_status": response.status_code,
                        "safe_error_code": parse_exc.code,
                        "content_type": meta.get("content_type"),
                        "waf_suspected": False,
                        "upstream_request_id": meta.get("request_id"),
                        "cf_ray": meta.get("cf_ray"),
                        "proxy_mode": proxy_mode,
                        "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    })
                    raise XingchiCatalogError(
                        parse_exc.code,
                        parse_exc.status,
                        http_status=response.status_code,
                        response_meta=meta,
                    ) from None
                _emit_diag({
                    "trace_id": diag_trace,
                    "phase": "models",
                    "outcome": "ok",
                    "http_status": response.status_code,
                    "safe_error_code": None,
                    "content_type": meta.get("content_type"),
                    "waf_suspected": False,
                    "upstream_request_id": meta.get("request_id"),
                    "cf_ray": meta.get("cf_ray"),
                    "proxy_mode": proxy_mode,
                    "model_count": len(models),
                    "source_format": source_format,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                })
                return (models, source_format)
    except XingchiCatalogError:
        raise
    except httpx.TimeoutException:
        _emit_diag({
            "trace_id": diag_trace,
            "phase": "models",
            "outcome": "timeout",
            "http_status": None,
            "safe_error_code": "catalog_unavailable",
            "proxy_mode": proxy_mode,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        })
        raise XingchiCatalogError("catalog_unavailable", 502) from None
    except (httpx.HTTPError, ValueError) as exc:
        _emit_diag({
            "trace_id": diag_trace,
            "phase": "models",
            "outcome": "network_error" if isinstance(exc, httpx.HTTPError) else "catalog_error",
            "http_status": None,
            "safe_error_code": "catalog_unavailable",
            "error_type": type(exc).__name__,
            "proxy_mode": proxy_mode,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        })
        raise XingchiCatalogError("catalog_unavailable", 502) from None


def _key_digest(api_key: str) -> str:
    return hashlib.sha256((api_key or "").strip().encode("utf-8")).hexdigest()


def _catalog_redis_key(user_id: str) -> str:
    return f"user_provider_models:{user_id}:{XINGCHIAPI_PROVIDER_KEY}"


def _read_catalog_record(user_id: str) -> Dict[str, Any]:
    uid = (user_id or "").strip()
    if not uid or uid == OFFICIAL_OWNER:
        return {}
    r = redis_clients.redis_client_user
    if r is None:
        return {}
    raw = r.get(_catalog_redis_key(uid))
    if not raw:
        return {}
    try:
        value: Any = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except (ValueError, TypeError):
        return {}
    return cast(Dict[str, Any], value) if isinstance(value, dict) else {}


def _write_catalog_record(user_id: str, record: Mapping[str, Any]) -> None:
    uid = (user_id or "").strip()
    r = redis_clients.redis_client_user
    if not uid or uid == OFFICIAL_OWNER or r is None:
        return
    r.set(_catalog_redis_key(uid), json.dumps(dict(record), ensure_ascii=False))


def _ensure_saved_key_unchanged(user_id: str, expected_digest: str) -> None:
    """并发 CAS 守卫：写缓存前确认该用户的星驰加密槽仍持有本次拉取所用的同一把 Key。"""
    from agent.llm_system import user_provider_keys

    current = (user_provider_keys.get_user_provider_key(user_id, XINGCHIAPI_PROVIDER_KEY) or "").strip()
    if not current or _key_digest(current) != expected_digest:
        raise XingchiCatalogError("provider_key_changed", 409)


def clear_user_models(user_id: str) -> None:
    """删除某用户的星驰发现目录缓存（清除 key 时同步调用，避免遗留旧目录）。"""
    uid = (user_id or "").strip()
    r = redis_clients.redis_client_user
    if not uid or r is None:
        return
    try:
        r.delete(_catalog_redis_key(uid))
    except Exception:
        pass


def store_user_models(
    user_id: str,
    models: List[Dict[str, Any]],
    *,
    source_format: str = "codex",
    key_digest: str = "",
) -> int:
    now = int(time.time())
    effective_digest = key_digest
    if not effective_digest:
        from agent.llm_system import user_provider_keys
        current = (user_provider_keys.get_user_provider_key(user_id, XINGCHIAPI_PROVIDER_KEY) or "").strip()
        if current:
            effective_digest = _key_digest(current)
    rec: Dict[str, Any] = {
        "models": list(models),
        "models_at": now,
        "source_format": source_format,
        "catalog_checked_at": now,
    }
    if effective_digest:
        rec["key_digest"] = effective_digest
    _write_catalog_record(user_id, rec)
    return now


def refresh_user_models(
    user_id: str,
    api_key: Optional[str] = None,
    *,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """用该用户自己的星驰 API Key 拉取并缓存 /v1/models 目录（带并发 Key 一致性校验）。"""
    uid = (user_id or "").strip()
    if not uid or uid == OFFICIAL_OWNER:
        raise XingchiCatalogError("missing_api_key", 400)
    key = (api_key or "").strip()
    if not key:
        from agent.llm_system import user_provider_keys
        key = (user_provider_keys.get_user_provider_key(uid, XINGCHIAPI_PROVIDER_KEY) or "").strip()
    if not key:
        raise XingchiCatalogError("missing_api_key", 400)
    if not is_valid_api_key_format(key):
        raise XingchiCatalogError("invalid_api_key", 400)
    digest = _key_digest(key)
    try:
        models, source_format = fetch_models(key, timeout=timeout)
    except XingchiCatalogError as exc:
        # 并发保护：若外网期间用户已换 Key 或删除 Key，绝不写脏缓存。
        _ensure_saved_key_unchanged(uid, digest)
        prev = _read_catalog_record(uid)
        prev_digest = str(prev.get("key_digest") or "")
        # 若仍是同一把 Key 且仅遇瞬时网络/限流故障，保留上次成功目录只记错误码；
        # 若 Key 已更换或上游返回鉴权失败（422），清空旧目录防止跨 Key 串流。
        keep_prev = (
            bool(prev_digest)
            and prev_digest == digest
            and exc.code not in ("catalog_unauthorized", "catalog_access_denied", "invalid_api_key")
            and isinstance(prev.get("models"), list)
        )
        _write_catalog_record(uid, {
            "models": list(cast(List[Any], prev.get("models") or [])) if keep_prev else [],
            "models_at": prev.get("models_at") if keep_prev else None,
            "source_format": prev.get("source_format") if keep_prev else None,
            "key_digest": digest,
            "catalog_error": exc.code,
            "catalog_error_status": exc.status,
            "catalog_checked_at": int(time.time()),
        })
        raise
    _ensure_saved_key_unchanged(uid, digest)
    queried_at = store_user_models(uid, models, source_format=source_format, key_digest=digest)
    return {"models": models, "queried_at": queried_at, "source_format": source_format}


def refresh_user_models_best_effort(
    user_id: str,
    api_key: str,
    *,
    timeout: float = _SAVE_DISCOVERY_TIMEOUT,
) -> Dict[str, Any]:
    """保存个人 key 时的短超时尽力目录发现：失败不阻断保存，返回结构化状态供前端提示。"""
    if not model_discovery_enabled():
        return {"status": "skipped", "error": None, "model_count": 0, "source_format": None}
    try:
        res = refresh_user_models(user_id, api_key, timeout=timeout)
        models = cast(List[Any], res.get("models") or [])
        return {
            "status": "ok",
            "error": None,
            "model_count": len(models),
            "source_format": res.get("source_format"),
            "models_at": res.get("queried_at"),
        }
    except XingchiCatalogError as exc:
        logger.info("[xingchiapi] model discovery skipped/failed code=%s status=%s", exc.code, exc.status)
        return {
            "status": "failed",
            "error": exc.code,
            "model_count": 0,
            "source_format": None,
        }
    except Exception:
        logger.info("[xingchiapi] model discovery unexpected failure")
        return {
            "status": "failed",
            "error": "catalog_unavailable",
            "model_count": 0,
            "source_format": None,
        }


def _extract_safe_code_from_body(body: str) -> Optional[str]:
    marker = "星驰 API: "
    marker_idx = body.find(marker)
    if marker_idx >= 0:
        tail = body[marker_idx + len(marker):].strip()
        code = tail.split()[0] if tail else ""
        if code in _SAFE_UPSTREAM_ERROR_CODES:
            return code
    return _extract_safe_error_code(body)


def probe_api_key(api_key: str, *, timeout: float = 15.0) -> Tuple[bool, str]:
    """测试用户提供的星驰 API Key（不落库、不回显密钥/原始错误体）。

    策略：
    1. 在单一总时间预算（上限 20s，低于桌面端 30s 超时）内先用 ``GET /v1/models`` 快速鉴权
       （401 零 token 消耗即时失败，403 与 WAF 明确区分不误归为 Key 无效，并挑出用户实际有权的模型 slug）；
    2. 再用 ``POST /v1/responses`` 在剩余预算内跑最小流式探活（``max_output_tokens=256``），
       仅在真实收到非空正文/思考摘要或正数输出 token 时才将 ``response.incomplete(max_output_tokens)``
       视为连通成功；对 0 输出空 incomplete 一律判失败；完整区分 401（Key 鉴权失败）与 403（权限/WAF/风控拒绝），
       并在 ``logs/xingchiapi.log`` 记录脱敏阶段/状态/错误码/代理/耗时/关联 ID。
    """
    key = (api_key or "").strip()
    if not key:
        return (False, "API Key 为空")
    if not is_valid_api_key_format(key):
        return (False, "API Key 格式无效（仅允许可打印 ASCII 字符）")

    trace_id = uuid.uuid4().hex[:12]
    t_probe_start = time.monotonic()
    total_budget = max(1.0, min(float(timeout), 20.0))
    deadline = t_probe_start + total_budget
    catalog_budget = min(5.0, max(1.0, total_budget * 0.35))
    probe_use_proxy, proxy_override = _resolve_probe_use_proxy(XINGCHIAPI_BACKEND_CONFIG.base_url)
    proxy_mode = "proxy" if (probe_use_proxy and get_proxy_url()) else "direct"
    mode_tag = "，直连对照" if proxy_override == "direct_flag" else ""

    discovered: List[Dict[str, Any]] = []
    catalog_ok = False
    try:
        discovered, _ = fetch_models(
            key,
            use_proxy=probe_use_proxy,
            timeout=catalog_budget,
            trace_id=trace_id,
        )
        catalog_ok = True
    except XingchiCatalogError as exc:
        if exc.code == "catalog_unauthorized":
            code_note = f"/{exc.safe_upstream_code}" if exc.safe_upstream_code else ""
            return (False, f"星驰 API Key 鉴权失败（/v1/models HTTP 401{code_note}{mode_tag}），请检查 Key 是否有效。[id:{trace_id}]")
        if exc.code == "catalog_access_denied":
            if exc.response_meta.get("waf_suspected"):
                return (
                    False,
                    f"星驰 API /v1/models 请求被上游网关/WAF 拦截（HTTP 403{mode_tag}，不一定是 Key 无效；可能与代理出口或风控策略有关）。[id:{trace_id}]",
                )
            code_note = f"/{exc.safe_upstream_code}" if exc.safe_upstream_code else ""
            return (
                False,
                f"星驰 API /v1/models 拒绝访问（HTTP 403{code_note}{mode_tag}，可能为权限/分组/风控限制，不一定是 Key 无效）。[id:{trace_id}]",
            )
        if exc.code == "provider_rate_limited":
            return (False, f"星驰 API 请求过于频繁（/v1/models HTTP 429{mode_tag}），请稍后重试。[id:{trace_id}]")
        # 其余非鉴权目录异常（如网关关闭 /v1/models）：继续用保底模型直测 /v1/responses。

    remaining = deadline - time.monotonic()
    if remaining <= 0.5:
        _emit_diag({
            "trace_id": trace_id,
            "phase": "responses",
            "outcome": "timeout",
            "http_status": None,
            "safe_error_code": "probe_budget_exhausted",
            "proxy_mode": proxy_mode,
            "probe_proxy_override": proxy_override,
            "elapsed_ms": int((time.monotonic() - t_probe_start) * 1000),
        })
        return (False, f"连接星驰 API 超时（{proxy_mode}），请检查网络或稍后重试。[id:{trace_id}]")

    chosen_entry: Optional[Dict[str, Any]] = None
    for row in discovered:
        if row.get("slug") == XINGCHIAPI_DEFAULT_MODEL_SLUG:
            chosen_entry = row
            break
    if chosen_entry is None and discovered:
        chosen_entry = discovered[0]

    probe_slug = str(chosen_entry.get("slug")) if chosen_entry else XINGCHIAPI_DEFAULT_MODEL_SLUG
    probe_request: Dict[str, Any] = {
        "model": f"{XINGCHIAPI_MARKET_PREFIX}{probe_slug}",
        "messages": [{"role": "user", "content": "hi"}],
        "max_output_tokens": _PROBE_MAX_OUTPUT_TOKENS,
        "api_key": key,
    }
    if chosen_entry is not None:
        levels = _parse_reasoning_levels(chosen_entry.get("supported_reasoning_levels"))
        for preferred in ("none", "minimal", "low"):
            if preferred in levels:
                probe_request["reasoning_effort"] = preferred
                break

    body, token = _core.chat_body_from_completion_kwargs(probe_request, XINGCHIAPI_BACKEND_CONFIG)
    probe_cfg = replace(
        XINGCHIAPI_BACKEND_CONFIG,
        use_proxy=probe_use_proxy,
        read_timeout=remaining,
    )
    stream_state: Dict[str, bool] = {"saw_output": False}

    async def _consume_probe_stream() -> None:
        async for piece in _core.iter_chat_chunks(body, token, probe_cfg):
            usage_raw = piece.get("usage")
            if isinstance(usage_raw, dict):
                usage_dict = cast(Dict[str, Any], usage_raw)
                ct = usage_dict.get("completion_tokens")
                if isinstance(ct, int) and not isinstance(ct, bool) and ct > 0:
                    stream_state["saw_output"] = True
                details_raw = usage_dict.get("completion_tokens_details")
                if isinstance(details_raw, dict):
                    rt = cast(Dict[str, Any], details_raw).get("reasoning_tokens")
                    if isinstance(rt, int) and not isinstance(rt, bool) and rt > 0:
                        stream_state["saw_output"] = True
            choices_raw = piece.get("choices")
            if isinstance(choices_raw, list):
                for raw_choice in cast(List[Any], choices_raw):
                    if not isinstance(raw_choice, dict):
                        continue
                    delta_raw = cast(Dict[str, Any], raw_choice).get("delta")
                    if not isinstance(delta_raw, dict):
                        continue
                    delta_dict = cast(Dict[str, Any], delta_raw)
                    c_val = delta_dict.get("content")
                    if isinstance(c_val, str) and c_val.strip():
                        stream_state["saw_output"] = True
                    r_val = delta_dict.get("reasoning_content")
                    if isinstance(r_val, str) and r_val.strip():
                        stream_state["saw_output"] = True

    t_resp_start = time.monotonic()
    try:
        asyncio.run(asyncio.wait_for(_consume_probe_stream(), timeout=remaining))
        _emit_diag({
            "trace_id": trace_id,
            "phase": "responses",
            "outcome": "ok",
            "http_status": 200,
            "safe_error_code": None,
            "probe_slug": probe_slug,
            "catalog_ok": catalog_ok,
            "proxy_mode": proxy_mode,
            "probe_proxy_override": proxy_override,
            "elapsed_ms": int((time.monotonic() - t_resp_start) * 1000),
            "total_elapsed_ms": int((time.monotonic() - t_probe_start) * 1000),
        })
        if catalog_ok:
            return (True, f"连接成功（已验证 /v1/responses{mode_tag}，发现 {len(discovered)} 个模型）")
        return (True, "连接成功（直连对照）" if mode_tag else "连接成功")
    except asyncio.TimeoutError:
        _emit_diag({
            "trace_id": trace_id,
            "phase": "responses",
            "outcome": "timeout",
            "http_status": None,
            "safe_error_code": "responses_timeout",
            "probe_slug": probe_slug,
            "catalog_ok": catalog_ok,
            "proxy_mode": proxy_mode,
            "probe_proxy_override": proxy_override,
            "elapsed_ms": int((time.monotonic() - t_resp_start) * 1000),
            "total_elapsed_ms": int((time.monotonic() - t_probe_start) * 1000),
        })
        return (False, f"连接星驰 API 超时（{proxy_mode}），请检查网络或稍后重试。[id:{trace_id}]")
    except ResponsesUpstreamError as exc:
        resp_meta = exc.response_meta if isinstance(getattr(exc, "response_meta", None), dict) else {}
        waf_suspected = _is_waf_suspected(exc.status_code, resp_meta)
        safe_code = _extract_safe_code_from_body(exc.body)
        is_incomplete = "Incomplete summary-only response: length" in exc.body
        outcome = (
            "ok_incomplete_reasoning" if (is_incomplete and stream_state["saw_output"]) else
            "empty_incomplete" if is_incomplete else
            "http_error" if exc.status_code != 502 or not exc.body.startswith(("response.", "error:")) else
            "stream_error"
        )
        _emit_diag({
            "trace_id": trace_id,
            "phase": "responses",
            "outcome": outcome,
            "http_status": exc.status_code,
            "safe_error_code": (
                "incomplete_reasoning_ok" if (is_incomplete and stream_state["saw_output"]) else
                "empty_incomplete_response" if is_incomplete else
                safe_code or "upstream_request_failed"
            ),
            "content_type": resp_meta.get("content_type"),
            "waf_suspected": waf_suspected,
            "upstream_request_id": resp_meta.get("request_id"),
            "cf_ray": resp_meta.get("cf_ray"),
            "probe_slug": probe_slug,
            "catalog_ok": catalog_ok,
            "proxy_mode": proxy_mode,
            "probe_proxy_override": proxy_override,
            "elapsed_ms": int((time.monotonic() - t_resp_start) * 1000),
            "total_elapsed_ms": int((time.monotonic() - t_probe_start) * 1000),
        })
        # 仅当推理模型真实产出非空摘要/正文或正数输出 token 时，才将 max_output_tokens 截断视为连通成功。
        if is_incomplete:
            if stream_state["saw_output"]:
                if catalog_ok:
                    return (True, f"连接成功（/v1/responses 已鉴权响应{mode_tag}，发现 {len(discovered)} 个模型）")
                return (True, f"连接成功（/v1/responses 已鉴权响应{mode_tag}）")
            return (False, "星驰 API: empty_incomplete_response")
        if exc.status_code == 401:
            code_note = f"/{safe_code}" if safe_code else ""
            return (False, f"星驰 API Key 鉴权失败（/v1/responses HTTP 401{code_note}{mode_tag}），请检查 Key 是否有效。[id:{trace_id}]")
        if exc.status_code == 403:
            if waf_suspected:
                return (
                    False,
                    f"星驰 API /v1/responses 请求被上游 WAF/网关拦截（HTTP 403{mode_tag}，不一定是 Key 无效；可能与代理出口或风控策略有关）。[id:{trace_id}]",
                )
            code_note = f"/{safe_code}" if safe_code else ""
            return (
                False,
                f"星驰 API /v1/responses 拒绝访问（HTTP 403{code_note}{mode_tag}，可能为客户端限制、模型权限或风控拦截，不一定是 Key 无效）。[id:{trace_id}]",
            )
        if safe_code in _SAFE_KEY_INVALID_CODES:
            return (False, f"星驰 API Key 鉴权失败（/v1/responses，错误码：{safe_code}{mode_tag}），请检查 Key 是否有效。[id:{trace_id}]")
        if safe_code in _SAFE_FORBIDDEN_CODES:
            return (
                False,
                f"星驰 API /v1/responses 拒绝访问（错误码：{safe_code}{mode_tag}，可能为客户端限制、模型权限或风控限制，不一定是 Key 无效）。[id:{trace_id}]",
            )
        if safe_code is not None:
            return (False, f"星驰 API: {safe_code}")
        return (False, safe_error(exc.body))
    except Exception as exc:
        _emit_diag({
            "trace_id": trace_id,
            "phase": "responses",
            "outcome": "network_error",
            "http_status": None,
            "safe_error_code": "connection_failed",
            "error_type": type(exc).__name__,
            "probe_slug": probe_slug,
            "catalog_ok": catalog_ok,
            "proxy_mode": proxy_mode,
            "probe_proxy_override": proxy_override,
            "elapsed_ms": int((time.monotonic() - t_resp_start) * 1000),
            "total_elapsed_ms": int((time.monotonic() - t_probe_start) * 1000),
        })
        return (False, f"连接星驰 API 失败（{proxy_mode}），请检查网络或稍后重试。[id:{trace_id}]")


def _read_matching_catalog_record(user_id: str) -> Tuple[bool, Dict[str, Any]]:
    """读取并校验与该用户当前加密槽 Key 指纹一致的目录记录。

    返回 ``(key_configured, record)``；若未配 Key 返回 ``(False, {})``；
    若缓存缺少 ``key_digest`` 或与当前 Key 指纹不匹配，一律视为无效（返回 ``(True, {})``），
    防止旧 Key 缓存或异常写入记录在读侧被误用。
    """
    uid = (user_id or "").strip()
    if not uid or uid == OFFICIAL_OWNER:
        return (False, {})
    from agent.llm_system import user_provider_keys
    current = (user_provider_keys.get_user_provider_key(uid, XINGCHIAPI_PROVIDER_KEY) or "").strip()
    if not current:
        return (False, {})
    rec = _read_catalog_record(uid)
    stored_digest = rec.get("key_digest")
    if not isinstance(stored_digest, str) or not stored_digest or stored_digest != _key_digest(current):
        return (True, {})
    return (True, rec)


def catalog_status(user_id: str) -> Dict[str, Any]:
    """对外（前端）安全的目录发现状态摘要（无密钥、无敏感上游正文，且校验当前 Key 指纹）。"""
    configured, rec = _read_matching_catalog_record(user_id)
    if not configured:
        return {}
    raw_models = rec.get("models")
    count = len(cast(List[Any], raw_models)) if isinstance(raw_models, list) else 0
    return {
        "models_at": _positive_int(rec.get("models_at")),
        "checked_at": _positive_int(rec.get("catalog_checked_at")),
        "error": rec.get("catalog_error") if isinstance(rec.get("catalog_error"), str) else None,
        "model_count": count,
        "source_format": rec.get("source_format") if isinstance(rec.get("source_format"), str) else None,
    }


def cached_models(user_id: str) -> List[Dict[str, Any]]:
    """返回该用户当前 Key 对应的星驰发现目录；未配置 key 或指纹不一致时一律返回空。"""
    configured, rec = _read_matching_catalog_record(user_id)
    if not configured or not rec:
        return []
    raw = rec.get("models")
    if not isinstance(raw, list):
        return []
    queried_at = _positive_int(rec.get("models_at"))
    source_format = rec.get("source_format") if isinstance(rec.get("source_format"), str) else None
    out: List[Dict[str, Any]] = []
    for item in cast(List[Any], raw):
        if isinstance(item, dict) and _is_safe_slug(cast(Dict[str, Any], item).get("slug")):
            entry = dict(cast(Dict[str, Any], item))
            entry.pop("_catalog_queried_at", None)
            entry.pop("_catalog_source_format", None)
            if queried_at is not None:
                entry["_catalog_queried_at"] = queried_at
            if source_format is not None:
                entry["_catalog_source_format"] = source_format
            out.append(entry)
    return out


def model_metadata(model_id: str) -> Dict[str, Any]:
    """仅从显式 owner 的星驰发现目录按精确 slug 取元数据；不联网、不跨账号。"""
    owner, market = split_owner(str(model_id or "").strip())
    if not owner or owner == OFFICIAL_OWNER or not market.startswith(XINGCHIAPI_MARKET_PREFIX):
        return {}
    slug = market[len(XINGCHIAPI_MARKET_PREFIX):]
    return next((dict(row) for row in cached_models(owner) if row.get("slug") == slug), dict[str, Any]())


def model_reasoning_efforts(model_id: str) -> List[str]:
    """解析星驰模型可用的推理强度档位：
    1. 上游目录显式声明 ``supported_reasoning_levels``（含显式空列表）时，严格以上游声明为准；
    2. 上游目录为 Codex 格式（支持该字段）但该条目未声明时，返回空列表（不编造）；
    3. 上游目录为标准 OpenAI ``data[]`` 列表（该协议不含推理档位字段）或处于静态保底态时，
       仅对精确匹配的已知 OpenAI Responses 推理模型启用官方公开档位；其余未知模型返回空列表。
    """
    _, market = split_owner(str(model_id or "").strip())
    if not market.startswith(XINGCHIAPI_MARKET_PREFIX):
        return []
    slug = market[len(XINGCHIAPI_MARKET_PREFIX):]
    meta = model_metadata(model_id)
    if "supported_reasoning_levels" in meta:
        return _parse_reasoning_levels(meta.get("supported_reasoning_levels"))
    if meta.get("_catalog_source_format") == "codex":
        return []
    return _known_openai_responses_efforts(slug)


def default_reasoning_effort(model_id: str) -> Optional[str]:
    """返回星驰模型默认推理档位：优先上游显式 ``default_reasoning_level``；
    走已知 OpenAI Responses 推理回退时默认 ``medium``（与 OpenAI Responses 默认及前端一致）。"""
    efforts = model_reasoning_efforts(model_id)
    if not efforts:
        return None
    meta = model_metadata(model_id)
    explicit = meta.get("default_reasoning_level")
    if isinstance(explicit, str) and explicit in efforts:
        return explicit
    if "supported_reasoning_levels" not in meta and "medium" in efforts:
        return "medium"
    return None


def model_window_info(model_id: str) -> ContextWindowInfo:
    """按该用户目录中的显式上下文声明解析窗口（标为 third_party_catalog，非官方查询）；
    未声明时如实回退默认估算（不套用 OpenAI/LiteLLM）。"""
    meta = model_metadata(model_id)
    base_win = _positive_int(meta.get("context_window")) or _positive_int(meta.get("max_context_window"))
    input_limit = _positive_int(meta.get("max_input_tokens"))
    if base_win and input_limit:
        tokens = min(base_win, input_limit)
    else:
        tokens = base_win or input_limit
    if not tokens:
        return default_context_window_info()
    info = window_info(tokens, "third_party_catalog")
    queried_at = _positive_int(meta.get("_catalog_queried_at"))
    if queried_at is not None:
        info["queried_at"] = queried_at
    return info


__all__ = [
    "XINGCHIAPI_API_BASE",
    "XINGCHIAPI_BACKEND",
    "XINGCHIAPI_BACKEND_CONFIG",
    "XINGCHIAPI_DEFAULT_MARKET_ID",
    "XINGCHIAPI_DEFAULT_MODEL_SLUG",
    "XINGCHIAPI_MARKET_PREFIX",
    "XINGCHIAPI_PROVIDER_KEY",
    "XingchiCatalogError",
    "cached_models",
    "catalog_status",
    "clear_user_models",
    "default_reasoning_effort",
    "fetch_models",
    "is_valid_api_key_format",
    "is_xingchiapi_market_id",
    "model_discovery_enabled",
    "model_metadata",
    "model_reasoning_efforts",
    "model_window_info",
    "parse_models_catalog",
    "probe_api_key",
    "refresh_user_models",
    "refresh_user_models_best_effort",
    "resolve_catalog_url",
    "resolve_use_proxy",
    "safe_error",
    "store_user_models",
]
