"""
每用户的「Sign in with ChatGPT」（SIWC）OAuth 令牌仓库 —— 用户用自己的 ChatGPT 订阅跑模型。

与 BYOK（``user_provider_keys``）并列的另一种「用户自带额度」：那边存一把长期 API key，
这边存一组 OAuth 令牌（access_token 1 小时过期 + refresh_token 30 天轮换），市面 id 前缀
``siwc/<slug>``（``siwc/gpt-6.1-sol`` …），owner 仍是 user_id（额度属于用户本人）。

存储：Redis（db=7，user 库）key ``user_siwc_tokens:{user_id}`` → JSON（单对象，字段见
``_RECORD_FIELDS``）；OAuth 进行中的 PKCE 暂存在 ``user_siwc_pending:{user_id}:{state}``
（TTL 15 分钟，**按 state 一份一份存**：用户可能连点几次登录、或同时开好几个授权页，
单 key 会互相覆盖，换令牌时按回调里的 state 取回对应那份 code_verifier）。

Web 端的授权流（官方只允许 ``http://127.0.0.1:1455/auth/callback`` 这一个本机回调，服务器
拿不到回调）：生成授权 URL → 用户新窗口登录 → 回调页打不开（正常，本机没在听）→ 用户把地址栏
整条 URL 粘回设置页 → 服务端用其中的 code + 暂存的 code_verifier 换令牌。

换令牌的表单必须与授权请求对齐：``redirect_uri`` 与 ``resource`` 都要带上（缺任一个官方只回
一句 ``{"error": "invalid_request"}``，没有 error_description；实测 2026-11-11：拿一枚假 code
不带 redirect_uri → invalid_request，带上 → invalid_grant，即它在校验授权码之前先查这两个参数）。

安全说明：当前**明文**存储（与 ``user_provider_keys`` 同口径），所有读写集中在本模块，
将来要加密落库只需改 ``_load_record`` / ``_store_record`` 两处。令牌绝不回传客户端、绝不进日志：
对外只暴露 ``get_public_status``（邮箱 + 过期时间 + 模型清单）。

刷新纪律（官方要求串行）：并发刷新会互相把 refresh_token 踢作废，故 ``get_valid_access_token``
走「进程内 per-user 锁 + 双检」，再叠一层 Redis 短锁兜住多进程（多 worker / 脚本）。
响应里的 ``earliest_refresh_at`` 是官方给的「最早可刷新时刻」，未到且当前令牌还能用就不刷。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple, cast
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from infra import redis_clients
from infra.paths import logs_dir
from agent.llm_system.proxy_config import get_proxy_url
from agent.llm_system.context_window import ContextWindowInfo, WindowSource, window_info


logger = logging.getLogger(__name__)
# 普通 logger 只到终端（screen 里滚走就没了），而 OAuth 这条路每枚授权码只有一次机会、
# 出错时非当场抓到日志就无从复现：另落一份 logs/siwc.log 留档。
# 纪律不变——只记非机密信息（error / error_description / 请求参数名），
# access_token / refresh_token / code / code_verifier 一律不进日志。
try:
    if not any(isinstance(h, logging.FileHandler) for h in logger.handlers):
        _siwc_file_handler = logging.FileHandler(str(logs_dir() / "siwc.log"), encoding="utf-8")
        _siwc_file_handler.setFormatter(
            logging.Formatter("%(asctime)s pid=%(process)d %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(_siwc_file_handler)
        logger.setLevel(logging.INFO)
except OSError:  # 日志目录不可写不该挡住登录流程
    pass


# ── OAuth / API 常量（均为实测确认值）──────────────────────────────────────────
#: 动态注册用的引导 client_id；换令牌时官方会下发一枚 ``oaiapp_...`` 的本次安装 client_id，
#: 之后的刷新必须用那枚（见 ``_client_id_from_token_response``）。
BOOTSTRAP_CLIENT_ID = "dynamic_agent_client"
AUTHORIZE_ENDPOINT = "https://auth.openai.com/api/accounts/authorize"
TOKEN_ENDPOINT = "https://auth.openai.com/api/accounts/oauth/token"
#: 官方只认这一个回调地址（本机）。Web 形态下它必然打不开，靠用户复制地址栏回传。
REDIRECT_URI = "http://127.0.0.1:1455/auth/callback"
OAUTH_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
OAUTH_RESOURCE = "https://api.openai.com/v1"
API_BASE = "https://api.openai.com/v1"
MODELS_ENDPOINT = f"{API_BASE}/models"
AGENT_NAME_HINT = "Flops"

#: market_id 前缀：``siwc/gpt-6.1-sol``。与 provider allowlist key 同名（见 model_config）。
SIWC_MARKET_PREFIX = "siwc/"
SIWC_PROVIDER_KEY = "siwc"

#: 令牌剩余寿命低于此值即视为「该刷新了」（秒）。
_REFRESH_SKEW_SECONDS = 120
#: PKCE 暂存的存活时间（秒）：用户得有时间在新窗口登录完再粘回来。
_PENDING_TTL_SECONDS = 15 * 60
#: 跨进程刷新锁的租期 / 等别人刷完的最长等待（秒）。
_REFRESH_LOCK_TTL_SECONDS = 30
_REFRESH_WAIT_SECONDS = 20.0

_HTTP_TIMEOUT = 60.0
#: 本机 Clash 偶发「SSL UNEXPECTED_EOF」（实测 3 次里中一次），连接层失败重试一两次就过。
#: GET /v1/models 幂等，整类 HTTP 错误都可重试；令牌端点只在**连接都没建起来**时重试
#: （code / refresh_token 都是一次性的，请求真发出去了就不能再发一遍）。
_HTTP_ATTEMPTS = 3
_HTTP_RETRY_SLEEP = 0.6

#: 令牌端点回的这些 error 表示**这枚凭据彻底没救了**（授权码过期/用过、refresh_token 被轮换）。
#: 注意 ``invalid_request`` 不在其中——那是「我们的请求本身不合法」，不是用户授权失效。
_TERMINAL_TOKEN_ERRORS = frozenset({
    "invalid_grant",
    "invalid_refresh_token",
    "token_expired",
    "refresh_token_expired",
    "refresh_token_invalidated",
    "refresh_token_reused",
})
#: 换令牌失败时统一追加的指引（授权码是一次性的，重试必须从头拿新链接）。
_RETRY_HINT = '授权码只能用一次、且 10 分钟内有效；请重新点 "登录 ChatGPT" 拿新链接，授权后粘贴新的回调 URL。'
#: 出错时记进日志的响应体上限（错误响应体里不含令牌，可以原样留证）。
_LOG_BODY_LIMIT = 600

#: 落库字段白名单（其余键丢弃，避免把整个令牌响应原样塞进库）。
_RECORD_FIELDS = (
    "client_id",
    "ext_agent_host_id",
    "email",
    "name",
    "sub",
    "access_token",
    "refresh_token",
    "id_token",
    "expires_at",
    "earliest_refresh_at",
    "obtained_at",
    "scope",
    "models",
    "models_at",
    "needs_reauth",
)


class SiwcError(RuntimeError):
    """SIWC 流程中可回报给用户的错误（网络 / 协议 / 参数）。"""


class SiwcAuthExpired(SiwcError):
    """令牌已不可续（refresh_token 作废 / 被他处轮换 / 从未连接）——需用户重新登录。"""


def _redis():
    return redis_clients.redis_client_user


def _key(user_id: str) -> str:
    return f"user_siwc_tokens:{user_id}"


def _pending_key(user_id: str, state: str = "") -> str:
    """进行中授权的暂存 key。``state`` 为空时是**旧版单 key**（只为兼容本次改动前发出的授权链接）。"""
    base = f"user_siwc_pending:{user_id}"
    return f"{base}:{state}" if state else base


def _pending_pattern(user_id: str) -> str:
    return f"user_siwc_pending:{user_id}:*"


def _delete_all_pending(user_id: str) -> None:
    """清掉该用户所有进行中的授权暂存（连上了 / 断开连接后，其余在飞的尝试都没意义了）。"""
    r = _redis()
    if r is None:
        return
    keys = [_pending_key(user_id)]
    try:
        keys.extend(_as_text(k) for k in r.scan_iter(match=_pending_pattern(user_id), count=100))
    except Exception:  # scan 失败不影响主流程（key 自带 TTL 会过期）
        pass
    if keys:
        try:
            r.delete(*keys)
        except Exception:
            pass


def _refresh_lock_key(user_id: str) -> str:
    return f"user_siwc_refresh_lock:{user_id}"


def _as_text(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw or "")


def _load_json_dict(raw: Any) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        data: Any = json.loads(_as_text(raw))
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return cast(Dict[str, Any], data)


# ── 记录读写 ────────────────────────────────────────────────────────────────────
def _load_record(user_id: str) -> Dict[str, Any]:
    """原样读该用户的令牌记录（含 needs_reauth 的失效记录）；无则 {}。"""
    uid = (user_id or "").strip()
    if not uid:
        return {}
    r = _redis()
    if r is None:
        return {}
    return _load_json_dict(r.get(_key(uid)))


def _store_record(user_id: str, record: Dict[str, Any]) -> None:
    uid = (user_id or "").strip()
    if not uid:
        return
    r = _redis()
    if r is None:
        return
    clean: Dict[str, Any] = {k: record[k] for k in _RECORD_FIELDS if k in record}
    r.set(_key(uid), json.dumps(clean, ensure_ascii=False).encode("utf-8"))


def get_user_siwc(user_id: str) -> Optional[Dict[str, Any]]:
    """该用户的 SIWC 令牌记录（含明文令牌，**仅服务端自用，勿回传前端**）。
    未连接、或已失效待重新登录则 None。"""
    rec = _load_record(user_id)
    if not rec or rec.get("needs_reauth"):
        return None
    if not str(rec.get("refresh_token") or "").strip():
        return None
    return rec


def set_user_siwc(user_id: str, data: Dict[str, Any]) -> None:
    """整条写入/覆盖令牌记录（字段按 ``_RECORD_FIELDS`` 过滤）。"""
    if not (user_id or "").strip():
        return
    _store_record(user_id, dict(data or {}))


def delete_user_siwc(user_id: str) -> None:
    """断开连接：清除令牌记录与进行中的 PKCE 暂存。"""
    uid = (user_id or "").strip()
    if not uid:
        return
    r = _redis()
    if r is None:
        return
    r.delete(_key(uid))
    _delete_all_pending(uid)


def has_user_siwc(user_id: str) -> bool:
    """该用户是否有**可用**的 ChatGPT 连接（模型可见性门控就看这个）。"""
    return get_user_siwc(user_id) is not None


def _mark_needs_reauth(user_id: str, reason: str) -> None:
    """令牌不可续：保留记录但打上 needs_reauth，让设置页显示「请重新登录」而不是悄悄消失。"""
    rec = _load_record(user_id)
    if not rec:
        return
    rec["needs_reauth"] = reason or True
    rec["access_token"] = ""
    rec["refresh_token"] = ""
    _store_record(user_id, rec)


# ── 模型清单（随记录缓存，catalog 组装是同步路径，不能临时发网络请求）───────────
def fetch_models(access_token: str) -> List[Dict[str, Any]]:
    """用 access_token 拉一次 ``GET /v1/models``，返回可列出（visibility=="list"）的模型。

    只保留无凭证的模型能力字段；基础窗口与实验上限分别保存。
    """
    token = (access_token or "").strip()
    if not token:
        raise SiwcAuthExpired("没有可用的 access_token")
    last_exc: Optional[httpx.HTTPError] = None
    resp: Optional[httpx.Response] = None
    for attempt in range(_HTTP_ATTEMPTS):
        try:
            with httpx.Client(trust_env=False, proxy=get_proxy_url(), timeout=_HTTP_TIMEOUT) as client:
                resp = client.get(MODELS_ENDPOINT, headers={"Authorization": f"Bearer {token}"})
            break
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt + 1 < _HTTP_ATTEMPTS:
                time.sleep(_HTTP_RETRY_SLEEP)
    if resp is None:
        raise SiwcError(
            f"连接 OpenAI 模型列表失败：{type(last_exc).__name__ if last_exc else 'unknown'}"
        ) from last_exc
    if resp.status_code in (401, 403):
        code, desc = _token_error(_load_json_dict(resp.text), resp.status_code)
        logger.warning("[siwc] 模型列表 401/403 code=%s desc=%s", code, desc or "(无)")
        raise SiwcAuthExpired(f"ChatGPT 授权已失效，请重新登录（{code}{'：' + desc if desc else ''}）")
    if resp.status_code >= 400:
        code, desc = _token_error(_load_json_dict(resp.text), resp.status_code)
        logger.warning("[siwc] 模型列表失败 HTTP %s code=%s desc=%s", resp.status_code, code, desc or "(无)")
        raise SiwcError(f"拉取模型列表失败（HTTP {resp.status_code}，{code}{'：' + desc if desc else ''}）")
    payload = _load_json_dict(resp.text)
    raw_models = payload.get("models")
    out: List[Dict[str, Any]] = []
    if not isinstance(raw_models, list):
        raise SiwcError("供应商模型目录格式无效")
    for item in cast(List[Any], raw_models):
        if not isinstance(item, dict):
            continue
        entry = cast(Dict[str, Any], item)
        if str(entry.get("visibility") or "").strip() != "list":
            continue
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            continue
        out.append({
            "slug": slug,
            "display_name": str(entry.get("display_name") or slug).strip() or slug,
            "context_window": entry.get("context_window"),
            "max_context_window": entry.get("max_context_window"),
            **{key: entry[key] for key in (
                "max_input_tokens", "max_output_tokens", "supported_reasoning_levels",
                "default_reasoning_level", "supports_reasoning_summaries",
                "supports_reasoning_summary_parameter", "default_reasoning_summary",
            ) if key in entry},
        })
    return out


def get_user_siwc_models(user_id: str) -> List[Dict[str, Any]]:
    """该用户缓存的可用模型清单（连接时拉一次；没有缓存则空列表）。"""
    rec = get_user_siwc(user_id)
    if not rec:
        return []
    raw = rec.get("models")
    if not isinstance(raw, list):
        return []
    # Carry the directory timestamp from this same account-record snapshot. Never read it
    # separately after resolving the model: a concurrent refresh could pair two generations.
    queried_at = _positive_int(rec.get("models_at"))
    out: List[Dict[str, Any]] = []
    for item in cast(List[Any], raw):
        if isinstance(item, dict) and str(cast(Dict[str, Any], item).get("slug") or "").strip():
            entry = dict(cast(Dict[str, Any], item))
            entry.pop("_catalog_queried_at", None)
            if queried_at is not None:
                entry["_catalog_queried_at"] = queried_at
            out.append(entry)
    return out


# GET /v1/models 的基础 context_window 实测值（2026-11-12）。只对精确 slug 兜底，
# 不使用 max_context_window，也不把实验窗口或同家族新模型当成已验证能力。
_SIWC_CONTEXT_FALLBACK = {
    "gpt-6.1-sol": 500_000, "gpt-6.1-terra": 500_000,
    "gpt-6-astra": 272_000, "gpt-6-sol": 272_000, "gpt-6-luna": 272_000,
    "gpt-5.6-sol": 272_000, "gpt-5.6-terra": 272_000, "gpt-5.6-luna": 272_000,
}
SIWC_UNKNOWN_CONTEXT_WINDOW = 32_768  # 本地保守预算策略，不宣称是上游窗口。


def model_metadata(model_id: str) -> Dict[str, Any]:
    """仅从显式 owner 的缓存取精确 slug；不读请求全局、不临时联网。"""
    from agent.llm_system.model_identity import split_owner

    owner, market = split_owner(model_id)
    if not owner or not is_siwc_market_id(market):
        return {}
    slug = market[len(SIWC_MARKET_PREFIX):]
    try:
        return next((m for m in get_user_siwc_models(owner) if m.get("slug") == slug), dict[str, Any]())
    except Exception:
        return {}


def _positive_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def model_input_window_info(model_id: str) -> "ContextWindowInfo":
    """Keep the existing input budget, distinguishing provider metadata from local fallbacks."""
    from agent.llm_system.model_identity import market_id_of

    meta = model_metadata(model_id)
    slug = market_id_of(model_id).removeprefix(SIWC_MARKET_PREFIX)
    return input_window_info_from_catalog({**meta, "slug": slug})


def input_window_info_from_catalog(meta: Dict[str, Any]) -> "ContextWindowInfo":
    """One parser for owner budgets and admin directory queries; fallback provenance stays explicit."""
    slug = str(meta.get("slug") or "")
    reported = _positive_int(meta.get("context_window"))
    window = reported or _SIWC_CONTEXT_FALLBACK.get(slug, SIWC_UNKNOWN_CONTEXT_WINDOW)
    source: WindowSource = "provider" if reported else "manual" if slug in _SIWC_CONTEXT_FALLBACK else "default"
    input_limit = _positive_int(meta.get("max_input_tokens"))
    if input_limit and input_limit < window:
        window, source = input_limit, "provider"
    info = window_info(window, source)
    queried_at = _positive_int(meta.get("_catalog_queried_at"))
    if source == "provider" and queried_at is not None:
        info["queried_at"] = queried_at
    return info


def model_input_window(model_id: str) -> int:
    """基础上下文预算；独立输入限制存在时取更小值，输出限制绝不当输入窗口。"""
    return model_input_window_info(model_id)["tokens"]


def model_reasoning_efforts(model_id: str) -> List[str]:
    """能力目录是证据；缺失时不退回通用 effort profile。"""
    raw = model_metadata(model_id).get("supported_reasoning_levels")
    if not isinstance(raw, list):
        return []
    # SIWC HTTP 400 支持列表（2026-11-12）不含目录的 ultra；它需要独立多代理协议。
    allowed = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
    out: List[str] = []
    for item in cast(List[Any], raw):
        if isinstance(item, dict):
            effort = cast(Dict[str, Any], item).get("effort")
            if isinstance(effort, str) and effort in allowed and effort not in out:
                out.append(effort)
    return out


def store_user_siwc_models(user_id: str, models: List[Dict[str, Any]]) -> None:
    """把模型清单并进记录（与令牌同一条，刷新时会原样保留）。"""
    # 与令牌刷新共用串行区；模型网络请求在锁外，锁内重新读最新令牌再合并。
    with _process_lock(user_id):
        deadline = time.monotonic() + _REFRESH_WAIT_SECONDS
        while not _acquire_cross_process_lock(user_id):
            if time.monotonic() >= deadline:
                raise SiwcError("模型缓存更新等待令牌刷新超时，请重试")
            time.sleep(0.3)
        try:
            rec = _load_record(user_id)
            if not rec:
                return
            rec["models"] = list(models or [])
            rec["models_at"] = int(time.time())
            _store_record(user_id, rec)
        finally:
            _release_cross_process_lock(user_id)


def refresh_user_siwc_models(user_id: str) -> List[Dict[str, Any]]:
    """用有效令牌重拉一次模型清单并缓存（授权完成 / 用户手动刷新时调）。"""
    models = fetch_models(get_valid_access_token(user_id))
    store_user_siwc_models(user_id, models)
    return models


def is_siwc_market_id(market_id: str) -> bool:
    """market_id 是否属于 SIWC（``siwc/<slug>``）。"""
    return str(market_id or "").strip().startswith(SIWC_MARKET_PREFIX)


# ── 令牌刷新 ────────────────────────────────────────────────────────────────────
_REFRESH_LOCKS: Dict[str, threading.Lock] = {}
_REFRESH_LOCKS_GUARD = threading.Lock()


def _process_lock(user_id: str) -> threading.Lock:
    with _REFRESH_LOCKS_GUARD:
        lock = _REFRESH_LOCKS.get(user_id)
        if lock is None:
            lock = threading.Lock()
            _REFRESH_LOCKS[user_id] = lock
        return lock


def _token_error(payload: Dict[str, Any], status: int) -> Tuple[str, str]:
    """从令牌端点的错误体里取 ``(error_code, error_description)``。

    官方给过两种形状：``{"error": "invalid_request"}`` 和 ``{"error": {"code": …, "message": …}}``；
    非 JSON（防护页面的 HTML）时 code 退化成 ``http_<状态码>``。
    """
    raw_err: Any = payload.get("error")
    code = ""
    desc = str(payload.get("error_description") or "").strip()
    if isinstance(raw_err, dict):
        err_obj = cast(Dict[str, Any], raw_err)
        code = str(err_obj.get("code") or err_obj.get("type") or "").strip()
        if not desc:
            desc = str(err_obj.get("message") or "").strip()
    elif raw_err is not None:
        code = str(raw_err).strip()
    if not code:
        code = str(payload.get("code") or "").strip()
    if not code:
        code = f"http_{status}"
    if not desc:
        desc = str(payload.get("detail") or payload.get("message") or "").strip()
    return code, desc


def _token_request(form: Dict[str, str], *, purpose: str) -> Dict[str, Any]:
    """POST 令牌端点（必须走代理：服务器直连被 403）。返回解析后的 JSON。

    ``purpose`` 只用于错误文案与日志（``exchange`` 换码 / ``refresh`` 刷新）：同一个 error
    在两条路上含义不同（换码时的 invalid_grant = 这枚授权码废了，刷新时 = 该重新登录了）。
    失败一律把官方给的 error / error_description 原样带进异常消息与日志，别再吞成一句笼统的话。
    """
    last_exc: Optional[httpx.HTTPError] = None
    resp: Optional[httpx.Response] = None
    for attempt in range(_HTTP_ATTEMPTS):
        try:
            with httpx.Client(trust_env=False, proxy=get_proxy_url(), timeout=_HTTP_TIMEOUT) as client:
                resp = client.post(TOKEN_ENDPOINT, data=form)
            break
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # 连接都没建起来 → 这枚 code / refresh_token 肯定没被消费，可以重试。
            last_exc = exc
            if attempt + 1 < _HTTP_ATTEMPTS:
                time.sleep(_HTTP_RETRY_SLEEP)
        except httpx.HTTPError as exc:
            # 已经发出去了（读超时 / 协议错）：不敢重发，一次性凭据可能已被消费。
            raise SiwcError(f"连接 OpenAI 授权服务失败：{type(exc).__name__}") from exc
    if resp is None:
        raise SiwcError(
            f"连接 OpenAI 授权服务失败：{type(last_exc).__name__ if last_exc else 'unknown'}"
        ) from last_exc
    payload = _load_json_dict(resp.text)
    if resp.status_code >= 400:
        code, desc = _token_error(payload, resp.status_code)
        # 错误响应体里不含任何令牌，原样留证；请求侧只记非机密参数（code / verifier / refresh_token 不进日志）。
        logger.warning(
            "[siwc] %s 令牌请求被拒 HTTP %s code=%s desc=%s client_id=%s redirect_uri=%s resource=%s form_keys=%s body=%s",
            purpose, resp.status_code, code, desc or "(无)",
            form.get("client_id") or "(缺)", form.get("redirect_uri") or "(缺)",
            form.get("resource") or "(缺)", sorted(form.keys()),
            (resp.text or "")[:_LOG_BODY_LIMIT].replace("\n", " "),
        )
        detail = code + (f"：{desc}" if desc else "")
        if not payload and resp.status_code in (403, 429):
            raise SiwcError(f"请求被 OpenAI 的防护拦下（HTTP {resp.status_code}），稍后再试或换个代理出口。")
        if resp.status_code >= 500:
            raise SiwcError(f"OpenAI 授权服务暂时不可用（HTTP {resp.status_code}），稍后再试。")
        if purpose == "exchange":
            if code in _TERMINAL_TOKEN_ERRORS:
                raise SiwcError(f"这枚授权码已失效或已被用过（{detail}）。{_RETRY_HINT}")
            raise SiwcError(f"ChatGPT 换取令牌失败（{detail}）。{_RETRY_HINT}")
        if code in _TERMINAL_TOKEN_ERRORS or resp.status_code in (401, 403):
            raise SiwcAuthExpired(f"ChatGPT 授权已失效，请重新登录（{detail}）")
        raise SiwcError(f"刷新 ChatGPT 令牌失败（{detail}）")
    if not payload.get("access_token"):
        logger.warning("[siwc] %s 令牌响应缺 access_token，keys=%s", purpose, sorted(payload.keys()))
        raise SiwcError("OpenAI 授权服务未返回 access_token")
    return payload


def _jwt_claims(token: str) -> Dict[str, Any]:
    """只解 JWT 的 payload 段（不验签——它刚从 TLS 令牌端点拿回来，仅用于读 email/sub/aud）。"""
    parts = str(token or "").split(".")
    if len(parts) < 2:
        return {}
    seg = parts[1]
    seg += "=" * (-len(seg) % 4)
    try:
        return _load_json_dict(base64.urlsafe_b64decode(seg.encode("ascii")))
    except (ValueError, TypeError):
        return {}


def _client_id_from_token_response(payload: Dict[str, Any], fallback: str) -> str:
    """本次安装的 client_id（``oaiapp_...``）：响应里直接给 → id_token 的 aud → 回退引导 id。
    后续刷新必须带它，带引导 id 会被拒。"""
    direct = str(payload.get("client_id") or "").strip()
    if direct:
        return direct
    claims = _jwt_claims(str(payload.get("id_token") or ""))
    aud: Any = claims.get("aud")
    if isinstance(aud, str) and aud.strip():
        return aud.strip()
    if isinstance(aud, list):
        for item in cast(List[Any], aud):
            if isinstance(item, str) and item.strip():
                return item.strip()
    return fallback


def _apply_token_payload(record: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """把令牌响应并进记录（保留 models / ext_agent_host_id 等非令牌字段）。"""
    now = int(time.time())
    expires_in_raw = payload.get("expires_in")
    try:
        expires_in = int(expires_in_raw) if expires_in_raw is not None else 3600
    except (TypeError, ValueError):
        expires_in = 3600
    record["access_token"] = str(payload.get("access_token") or "")
    new_refresh = str(payload.get("refresh_token") or "").strip()
    if new_refresh:
        # 官方每次刷新都换新 refresh_token，旧的立即作废——必须覆盖写回。
        record["refresh_token"] = new_refresh
    record["obtained_at"] = now
    record["expires_at"] = now + expires_in
    earliest_raw = payload.get("earliest_refresh_at")
    try:
        record["earliest_refresh_at"] = int(earliest_raw) if earliest_raw is not None else None
    except (TypeError, ValueError):
        record["earliest_refresh_at"] = None
    scope = str(payload.get("scope") or "").strip()
    if scope:
        record["scope"] = scope
    id_token = str(payload.get("id_token") or "").strip()
    if id_token:
        record["id_token"] = id_token
        claims = _jwt_claims(id_token)
        email = str(claims.get("email") or "").strip()
        if email:
            record["email"] = email
        name = str(claims.get("name") or "").strip()
        if name:
            record["name"] = name
        sub = str(claims.get("sub") or "").strip()
        if sub:
            record["sub"] = sub
    record.pop("needs_reauth", None)
    return record


def _raise_if_unusable(record: Dict[str, Any]) -> None:
    """没连接 → 「尚未连接」；连过但令牌已不可续 → 「请重新登录」（两种情况前端提示不同）。"""
    if not record:
        raise SiwcAuthExpired("尚未连接 ChatGPT 账号")
    if record.get("needs_reauth"):
        raise SiwcAuthExpired("ChatGPT 授权已失效，请重新登录")


def _needs_refresh(record: Dict[str, Any], *, now: float) -> bool:
    """当前记录是否该刷新：没令牌、或剩余寿命 < skew。"""
    if not str(record.get("access_token") or "").strip():
        return True
    try:
        expires_at = float(record.get("expires_at") or 0)
    except (TypeError, ValueError):
        return True
    return expires_at - now <= _REFRESH_SKEW_SECONDS


def _expired(record: Dict[str, Any], *, now: float) -> bool:
    try:
        expires_at = float(record.get("expires_at") or 0)
    except (TypeError, ValueError):
        return True
    return expires_at <= now


def _earliest_refresh_at(record: Dict[str, Any]) -> Optional[int]:
    raw = record.get("earliest_refresh_at")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _acquire_cross_process_lock(user_id: str) -> bool:
    """跨进程刷新锁（SET NX EX）。拿不到 → 别人正在刷，调用方该等它写回。
    Redis 不可用时视为拿到（退化成单进程语义）。"""
    r = _redis()
    if r is None:
        return True
    try:
        return bool(r.set(_refresh_lock_key(user_id), b"1", nx=True, ex=_REFRESH_LOCK_TTL_SECONDS))
    except Exception:
        return True


def _release_cross_process_lock(user_id: str) -> None:
    r = _redis()
    if r is None:
        return
    try:
        r.delete(_refresh_lock_key(user_id))
    except Exception:
        pass


def _wait_for_other_refresh(user_id: str) -> Optional[str]:
    """别的进程正在刷：轮询记录，等到新鲜令牌就用它；超时返回 None（由调用方自己硬刷）。"""
    deadline = time.time() + _REFRESH_WAIT_SECONDS
    while time.time() < deadline:
        time.sleep(0.3)
        rec = _load_record(user_id)
        if rec.get("needs_reauth"):
            raise SiwcAuthExpired("ChatGPT 授权已失效，请重新登录")
        if not _needs_refresh(rec, now=time.time()):
            return str(rec.get("access_token") or "")
        if _acquire_cross_process_lock(user_id):
            _release_cross_process_lock(user_id)
            return None  # 对方已退出（崩了 / 放弃），轮到我们刷
    return None


def _do_refresh(user_id: str) -> str:
    """真正发刷新请求并原子写回（调用方须已持有 per-user 进程锁）。"""
    rec = _load_record(user_id)
    _raise_if_unusable(rec)
    refresh_token = str(rec.get("refresh_token") or "").strip()
    if not refresh_token:
        raise SiwcAuthExpired("没有 refresh_token，请重新登录 ChatGPT")
    client_id = str(rec.get("client_id") or "").strip() or BOOTSTRAP_CLIENT_ID
    try:
        payload = _token_request({
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_token,
            "resource": OAUTH_RESOURCE,
        }, purpose="refresh")
    except SiwcAuthExpired as exc:
        _mark_needs_reauth(user_id, str(exc))
        raise
    # 写回前重读一次：刷新期间别处可能更新过 models 等非令牌字段。
    latest = _load_record(user_id) or rec
    merged = _apply_token_payload(latest, payload)
    _store_record(user_id, merged)
    token = str(merged.get("access_token") or "")
    if not token:
        raise SiwcError("刷新后仍没有 access_token")
    return token


def get_valid_access_token(user_id: str) -> str:
    """返回当前可用的 access_token，必要时串行刷新。

    - 未过期（剩余 > 120s）：直接用；
    - 快过期但还没到官方给的 ``earliest_refresh_at``：继续用（提前刷会被拒）；
    - 已过期 / 到点可刷：进程内 per-user 锁 + 双检（再叠 Redis 短锁兜多进程）后刷新并写回。

    失效（invalid_grant / refresh_token_reused）抛 ``SiwcAuthExpired``，记录打 needs_reauth。
    """
    uid = (user_id or "").strip()
    if not uid:
        raise SiwcAuthExpired("缺少 user_id")
    rec = _load_record(uid)
    _raise_if_unusable(rec)
    now = time.time()
    if not _needs_refresh(rec, now=now):
        return str(rec.get("access_token") or "")
    earliest = _earliest_refresh_at(rec)
    if earliest is not None and now < earliest and not _expired(rec, now=now):
        # 还没到最早可刷新时刻，但手上这枚还能用——先用着，等下一次调用再刷。
        return str(rec.get("access_token") or "")

    with _process_lock(uid):
        rec = _load_record(uid)
        _raise_if_unusable(rec)
        if not _needs_refresh(rec, now=time.time()):
            return str(rec.get("access_token") or "")  # 双检：别的线程已经刷好了
        if not _acquire_cross_process_lock(uid):
            waited = _wait_for_other_refresh(uid)
            if waited:
                return waited
            if not _acquire_cross_process_lock(uid):
                # 等不到也拿不到锁（对方卡住）：硬刷一次，总比把用户卡死好。
                return _do_refresh(uid)
        try:
            return _do_refresh(uid)
        finally:
            _release_cross_process_lock(uid)


# ── OAuth 授权流 ────────────────────────────────────────────────────────────────
def ext_agent_host_id_for_user(user_id: str) -> str:
    """该用户稳定的 ``ext_agent_host_id``（urn:uuid:...）：同一用户重复登录保持同一台「宿主」，
    由 user_id 确定性派生，不用落库。"""
    return "urn:uuid:" + str(uuid.uuid5(uuid.NAMESPACE_URL, f"flops-siwc-host:{user_id}"))


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def new_pkce() -> Tuple[str, str]:
    """生成 PKCE (code_verifier, code_challenge)，challenge 为 S256。"""
    verifier = _b64url(os.urandom(64))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def build_authorize_url(*, challenge: str, state: str, nonce: str, ext_agent_host_id: str) -> str:
    """拼授权 URL（参数顺序固定，便于与实测抓包对照）。"""
    params = {
        "response_type": "code",
        "client_id": BOOTSTRAP_CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": OAUTH_SCOPE,
        "resource": OAUTH_RESOURCE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "nonce": nonce,
        "ext_agent_host_id": ext_agent_host_id,
        "agent_name_hint": AGENT_NAME_HINT,
    }
    return f"{AUTHORIZE_ENDPOINT}?{urlencode(params)}"


def start_authorization(user_id: str) -> Dict[str, Any]:
    """发起授权：生成 PKCE/state/nonce 暂存 Redis（TTL 15min），返回 ``{url, state, expires_in}``。

    暂存 key 带 state（``user_siwc_pending:{uid}:{state}``）：用户连点两次登录、或同时开着两个
    授权页时，各自的 code_verifier 互不覆盖——粘回哪一条回调就用哪一份校验串。
    """
    uid = (user_id or "").strip()
    if not uid:
        raise SiwcError("缺少 user_id")
    r = _redis()
    if r is None:
        raise SiwcError("Redis 未就绪，无法发起授权")
    verifier, challenge = new_pkce()
    state = _b64url(os.urandom(24))
    nonce = _b64url(os.urandom(24))
    host_id = ext_agent_host_id_for_user(uid)
    pending = {
        "code_verifier": verifier,
        "state": state,
        "nonce": nonce,
        "ext_agent_host_id": host_id,
        "created_at": int(time.time()),
    }
    r.setex(
        _pending_key(uid, state),
        _PENDING_TTL_SECONDS,
        json.dumps(pending, ensure_ascii=False).encode("utf-8"),
    )
    logger.info("[siwc] 发起授权 user=%s state=%s…（pending TTL %ds）", uid, state[:8], _PENDING_TTL_SECONDS)
    url = build_authorize_url(challenge=challenge, state=state, nonce=nonce, ext_agent_host_id=host_id)
    return {"url": url, "state": state, "expires_in": _PENDING_TTL_SECONDS, "redirect_uri": REDIRECT_URI}


def cancel_authorization(user_id: str, state: str) -> bool:
    """Remove this dialog's pending PKCE only; never erase a connected account.

    State-specific keys are immutable after creation. A code exchange already in
    progress may finish; cancelling the UI must not undo a completed connection.
    """
    uid = (user_id or "").strip()
    if not uid or not (16 <= len(state) <= 128) or any(
        char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for char in state
    ):
        raise SiwcError("invalid_authorization_state")
    r = _redis()
    if r is None:
        raise SiwcError("authorization_storage_unavailable")
    return bool(r.delete(_pending_key(uid, state)))


def _parse_callback(callback_url: str) -> Dict[str, str]:
    """从用户粘回的回调 URL 里取 code / state / client_id（也认只粘了 ``?code=...`` 查询串的情况）。

    ``client_id`` 是动态注册的产物：首次用 ``dynamic_agent_client`` 发起授权，官方在回调里带回
    这个账号专属的 ``oaiapp_…``，换令牌与后续刷新都该用它（见 ``exchange_code``）。
    """
    raw = (callback_url or "").strip().strip('"').strip("'")
    if not raw:
        raise SiwcError("请粘贴授权完成后浏览器地址栏里的完整 URL")
    query = urlsplit(raw).query or (raw.lstrip("?") if "=" in raw and "://" not in raw else "")
    if not query:
        raise SiwcError("这条 URL 里没有参数，请复制地址栏完整内容（含 ?code=... 部分）")
    parsed = parse_qs(query, keep_blank_values=False)
    err = (parsed.get("error") or [""])[0].strip()
    if err:
        desc = (parsed.get("error_description") or [""])[0].strip()
        raise SiwcError(f"ChatGPT 授权被拒绝：{desc or err}")
    code = (parsed.get("code") or [""])[0].strip()
    state = (parsed.get("state") or [""])[0].strip()
    if not code:
        raise SiwcError("URL 里找不到 code 参数，请确认复制的是授权完成后的回调地址")
    return {"code": code, "state": state, "client_id": (parsed.get("client_id") or [""])[0].strip()}


def exchange_code(*, code: str, code_verifier: str, client_id: str = "") -> Tuple[Dict[str, Any], str]:
    """用 authorization_code 换令牌（走代理）。

    表单必须与授权请求对齐：除 code / code_verifier 外还要带 ``redirect_uri`` 和 ``resource``
    ——缺 redirect_uri 时官方在校验授权码**之前**就回 ``invalid_request``（实测）。

    ``client_id``：动态注册把专属 ``oaiapp_…`` 放在回调参数里，优先用它；回调没带就回退引导
    client（``dynamic_agent_client``）。两者都在候选里，第一个被拒就换第二个再试一次（授权码
    是一次性的，但被拒的那次服务端并没有发出令牌，重试一次比让用户重走一遍授权划算）。

    返回 ``(令牌响应, 真正换成功的那枚 client_id)``——后者要落库给刷新用。
    """
    candidates: List[str] = []
    for cid in (str(client_id or "").strip(), BOOTSTRAP_CLIENT_ID):
        if cid and cid not in candidates:
            candidates.append(cid)
    first_error: Optional[SiwcError] = None
    for cid in candidates:
        try:
            return _token_request({
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": code_verifier,
                "client_id": cid,
                "redirect_uri": REDIRECT_URI,
                "resource": OAUTH_RESOURCE,
            }, purpose="exchange"), cid
        except SiwcError as exc:
            if first_error is None:
                first_error = exc
            if cid != candidates[-1]:
                logger.warning("[siwc] 换令牌用 client_id=%s 被拒，换下一个候选重试", cid)
    raise first_error if first_error else SiwcError("换取 ChatGPT 令牌失败（没有可用的 client_id）")


def _load_pending_for_state(user_id: str, state: str) -> Dict[str, Any]:
    """按回调里的 state 取回对应那次授权的暂存（取不到则 {}）。

    先查 ``…:{state}``；没有再查改动前的旧版单 key（并核对它的 state），让改动前已经发出去、
    用户正在授权中的那条链接仍然能用完。
    """
    r = _redis()
    if r is None:
        return {}
    pending = _load_json_dict(r.get(_pending_key(user_id, state)))
    if pending:
        return pending
    legacy = _load_json_dict(r.get(_pending_key(user_id)))
    if legacy and secrets.compare_digest(str(legacy.get("state") or ""), state):
        return legacy
    return {}


def complete_authorization(user_id: str, callback_url: str) -> Dict[str, Any]:
    """收尾授权：解析回调 URL → 按 state 取回这次的 PKCE → 换令牌 → 落库 → 拉一次模型清单。

    返回对外安全形态（``get_public_status`` 同构，无令牌）。
    """
    uid = (user_id or "").strip()
    if not uid:
        raise SiwcError("缺少 user_id")
    r = _redis()
    if r is None:
        raise SiwcError("Redis 未就绪，无法完成授权")
    parsed = _parse_callback(callback_url)
    got_state = parsed.get("state") or ""
    if not got_state:
        raise SiwcError("回调 URL 里没有 state 参数，请把地址栏整条 URL 原样复制过来（含 ?code=… 之后的全部内容）")
    pending = _load_pending_for_state(uid, got_state)
    if not pending:
        raise SiwcError(f"没找到这条回调对应的登录请求（它可能已过期，授权链接 15 分钟内有效）。{_RETRY_HINT}")
    verifier = str(pending.get("code_verifier") or "")
    if not verifier:
        raise SiwcError(f"本次授权的校验串已丢失。{_RETRY_HINT}")
    payload, used_client_id = exchange_code(
        code=parsed["code"],
        code_verifier=verifier,
        client_id=parsed.get("client_id") or "",
    )
    record: Dict[str, Any] = {
        "client_id": _client_id_from_token_response(payload, used_client_id),
        "ext_agent_host_id": str(pending.get("ext_agent_host_id") or ext_agent_host_id_for_user(uid)),
    }
    _apply_token_payload(record, payload)
    _store_record(uid, record)
    # 连上了：其余在飞的授权尝试（连点登录留下的）一起清掉。
    _delete_all_pending(uid)
    logger.info("[siwc] 连接成功 user=%s client_id=%s", uid, record.get("client_id"))
    # 模型清单：拉不到不算连接失败（状态端点可再刷），但要把原因带回前端。
    warning = ""
    try:
        models = fetch_models(str(record.get("access_token") or ""))
        store_user_siwc_models(uid, models)
    except SiwcError as exc:
        warning = str(exc)
    status = get_public_status(uid)
    if warning:
        status["warning"] = warning
    return status


# ── 对外（前端）安全形态 ────────────────────────────────────────────────────────
def get_public_status(user_id: str) -> Dict[str, Any]:
    """前端可见状态：``{connected, email, name, expires_at, models, needs_reauth}``（无令牌）。"""
    rec = _load_record(user_id)
    if not rec:
        return {"connected": False, "email": "", "models": []}
    needs_reauth = rec.get("needs_reauth")
    connected = not needs_reauth and bool(str(rec.get("refresh_token") or "").strip())
    models_raw = rec.get("models")
    models: List[Dict[str, Any]] = []
    if isinstance(models_raw, list):
        for item in cast(List[Any], models_raw):
            if isinstance(item, dict):
                entry = cast(Dict[str, Any], item)
                slug = str(entry.get("slug") or "").strip()
                if slug:
                    models.append({
                        "slug": slug,
                        "display_name": str(entry.get("display_name") or slug),
                        "model_id": SIWC_MARKET_PREFIX + slug,
                    })
    out: Dict[str, Any] = {
        "connected": connected,
        "email": str(rec.get("email") or ""),
        "name": str(rec.get("name") or ""),
        "expires_at": rec.get("expires_at"),
        "obtained_at": rec.get("obtained_at"),
        "models": models,
        "models_at": rec.get("models_at"),
    }
    if needs_reauth:
        out["needs_reauth"] = True
        out["message"] = "ChatGPT 授权已失效，请重新登录"
    return out


__all__ = [
    "SIWC_MARKET_PREFIX",
    "SIWC_PROVIDER_KEY",
    "SiwcAuthExpired",
    "SiwcError",
    "cancel_authorization",
    "complete_authorization",
    "delete_user_siwc",
    "fetch_models",
    "get_public_status",
    "get_user_siwc",
    "get_user_siwc_models",
    "get_valid_access_token",
    "has_user_siwc",
    "is_siwc_market_id",
    "refresh_user_siwc_models",
    "set_user_siwc",
    "start_authorization",
    "store_user_siwc_models",
]
