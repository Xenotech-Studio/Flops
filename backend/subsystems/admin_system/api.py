"""Admin API router — extracted from server.py.

All admin endpoints (user management, vision test, context-compress,
LLM gateway test, messages, etc.) live here as an APIRouter.
Server.py includes this with ``app.include_router(_r_admin)``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime
import copy
import re
import uuid
from pathlib import Path
from datetime import timezone
from typing import TYPE_CHECKING, Any, AsyncIterator, Dict, List, Optional, Tuple, cast

import httpx
from fastapi.responses import JSONResponse, Response
from fastapi import (
    APIRouter, BackgroundTasks, Body, Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect,
)

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

# 真实模块（抽取时这些 import 指向的路径是臆造的，从未存在；下面是查实后的真实位置）
from agent.llm_system import official_subscription as _official_subscription
from agent.llm_system import user_entitlements
from agent.conversation_system.compress import context_compress_enabled
from flops_agent.seams.llm_client import LLMStreamClient
from agent.llm_system.model_config import build_user_catalog_map
from agent.llm_system.context_window import default_context_window_info, model_context_window_info
from agent.llm_system import siwc_tokens
from agent.llm_system.platform_context_windows import (
    get_platform_context_record,
    get_platform_context_record as _default_get_platform_context_record,
    get_platform_context_records_batch,
    refresh_platform_context_windows,
)
from agent.llm_system.vision_caps import (
    get_model_vision_capabilities as _default_get_model_vision_capabilities,
    get_model_vision_capabilities_batch,
)
from agent.llm_system.thinking_config import thinking_kwargs_smart
from agent.llm_system.model_identity import OFFICIAL_OWNER, market_id_of, split_owner
from subsystems.admin_system.llm_probe import ProbeCompletion, collect_completion, safe_error, safe_parameters
from agent.llm_system.auxiliary_model import get_litellm_model_and_kwargs as _get_litellm_model_and_kwargs
from agent.llm_system.auxiliary_model import temperature_kwargs as _temperature_kwargs
from agent.llm_system.wire_prep import materialize_image_urls_as_base64_for_model
from subsystems.auth_system.current_user import ws_access_token as _ws_access_token
from subsystems.auth_system.data import user_mutation
from subsystems.auth_system.user_mirror import publish_user_revision
from subsystems.user_system import get_user_id_from_token as _get_user_id_from_token, self_userinfo_keys_mask

# 鉴权依赖：user_apis 里同名的那个是**会抛 NotImplementedError 的占位桩**，真实实现
# 由 create_get_current_user_id_dependency(app) 工厂产出（server.py 持有）。路由装饰器
# 在 import 期就把 Depends(...) 绑死，晚于此的注入改不了绑定，故这里定义一个签名一致的
# 转发依赖，运行期再委托给注入进来的工厂产物。
_current_user_id_impl = None  # 由 register_admin_routes 注入


def get_current_user_id(
    authorization: str = Header(None),
    estore_access_token: Optional[str] = Cookie(None),
) -> str:
    if _current_user_id_impl is None:
        raise HTTPException(status_code=503, detail="admin auth dependency not wired")
    return _current_user_id_impl(
        authorization=authorization, estore_access_token=estore_access_token
    )
from agent.conversation_system.data import hybrid_store
from agent.conversation_system.data.hybrid_store import _float_to_iso as _iso_str  # pyright: ignore[reportPrivateUsage] —— hybrid_store 内部时间戳格式化，admin 只读端点复用同一口径
from infra.time_policy import get_user_time_zone
from subsystems.admin_system.llm_analytics import get_llm_analytics, get_llm_analytics_progress
from subsystems.admin_system.tts_preview import (
    AdminTtsPreviewError,
    DEFAULT_ADMIN_TTS_PREVIEW_TEXT,
    MAX_ADMIN_TTS_PREVIEW_CHARS,
    iter_admin_tts_preview_stream,
    synthesize_admin_tts_preview,
)
from subsystems.tts_system.voices import build_voices_payload

router = APIRouter()
logger = logging.getLogger(__name__)

# ── late-bound deps（由 server.py 的 register_admin_routes 注入）──────────────
# 本模块是从 server.py 机械抽取的，函数体大量引用 server.py 的模块级 helper /
# 常量（深层 chat 内部：system prompt 构建、投影估算、视觉能力探测……）。
# 直接 import server 会循环，故沿用本仓库既有的 late-bound 注入模式
# （见 startup_event 里对 tools.title_agent / tools.sensitive_review 的注入）。
#
# 注入完整性由 scripts/check_admin_deps.py 静态保证：AST 扫描本文件所有
# 未解析名字，必须为空。新增引用 server.py 符号时，务必同步加进 server.py 的
# 注入字典，否则该 admin 端点会在被调用时才炸 NameError。
redis_client_user: "SyncRedisLike" = None  # pyright: ignore[reportAssignmentType] —— 启动前占位；register_admin_routes 注入前不会真的服务请求，调用点按“进入请求处理时必非 None”的既有假设标注

if TYPE_CHECKING:
    # 以下符号均由 server.py 的 register_admin_routes(**deps) 在启动时写入本模块
    # 命名空间（helper 函数 / 常量 / 子模块，深层 chat 内部：system prompt 构建、
    # 投影估算、视觉能力探测……）。这里只是给 pyright 声明类型，从不在运行时执行
    # （TYPE_CHECKING 恒 False），既不产生绑定也不改变“注入前引用即 NameError”的
    # 既有语义；check_admin_deps.py 已同步识别并跳过本分支，注入完整性检查不受影响。
    _llm_stream_client: LLMStreamClient
    ADMIN_USER_IDS: Any
    SERVER_EXECUTOR_DEVICE_ID: Any
    FLOPS_ADMIN_VISION_TEST_IMAGE_URL: Any
    FLOPS_ADMIN_VISION_TEST_TEXT_READING_IMAGE_URL: Any
    FLOPS_VISION_TEST_BASIC_TEXT_USER_PROMPT: Any
    FLOPS_VISION_TEST_JUDGE_MODEL: Any
    FLOPS_VISION_TEST_RUBRIC: Any
    FLOPS_VISION_TEST_TEXT_READING_RUBRIC: Any
    FLOPS_VISION_TEST_TEXT_READING_USER_PROMPT: Any
    FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT: Any
    FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT: Any
    FLOPS_VISION_TEST_THINKING_USER_PROMPT: Any
    FLOPS_VISION_TEST_USER_PROMPT: Any
    ROUTE_RESOURCE_NODE_ID_HEADER: Any
    _LLM_EXECUTOR_SELECTION_POLICY: Any
    _LLM_RUNTIME_GLOSSARY: Any
    _VISION_TEST_KINDS: Any
    _get_model_vision_capabilities: Any
    _list_online_local_executors: Any
    _load_all_admin_vision_row_states: Any
    _load_executor_memory: Any
    _maybe_apply_dashscope_context_cache: Any
    _merge_opened_and_skill_overlay: Any
    _normalize_ollama_chat_body: Any
    _normalize_workspace_skills_list: Any
    _persist_admin_vision_row_state_branch: Any
    _persist_vision_capability: Any
    _sanitize_body_for_ollama_proxy: Any
    _session_default_device_id_for_prompt: Any
    _skill_registry_http_token_proxy: Any
    _skill_registry_tool_limit: Any
    _vision_capability_ok_response: Any
    _vision_capability_skip_response: Any
    _write_llm_request_log: Any
    app: Any
    build_admin_llm_export_how: Any
    build_all_models_catalog_map: Any
    build_available_tools_for_chat: Any
    build_chat_system_prompt_content: Any
    build_llm_messages_with_context_projection: Any
    build_llm_messages_with_read_pages_stripped: Any
    build_platform_system_body_for_memory_dedupe: Any
    build_runtime_context_dict: Any
    check_access_token: Any
    context_cache_effect_label: Any
    ensure_agent_soul_file_exists: Any
    ensure_user_has_at_least_one_agentf_soul: Any
    envelope: Any
    expand_canonical_to_llm_messages: Any
    extract_context_cache_stats_from_usage: Any
    filter_ui_hidden_models: Any
    get_agent_memory_system_section_text: Any
    get_available_domains: Any
    get_conversation_model: Any
    get_opened_package_prompts: Any
    get_soul_text_for_agent: Any
    get_tool_catalog_json: Any
    iter_chat_completion_sse_via_resource_node: Any
    list_agentf_soul_agent_ids: Any
    llm_proxy_env_for_model: Any
    parse_usage_from_chunk_or_response: Any
    resource_node_hub: Any
    skill_system: Any
    srp_helper: Any
    stream_extra_kwargs_for_usage: Any
    supported_strengths_for_model: Any
    thinking_kwargs_for_model: Any
    thinking_kwargs_force: Any
    tool_calls_name_first_in_messages: Any
    wire_assistant_messages_for_model: Any


def register_admin_routes(app: "FastAPI", redis_client: "Optional[SyncRedisLike]" = None, **deps: Any) -> None:
    """接线：注入运行期依赖 + 把 router 挂进 FastAPI app。

    Args:
        app: FastAPI 应用
        redis_client: 兼容旧签名的 redis 客户端（可选；通常经 deps 注入 getter）
        **deps: server.py 模块级符号（helper 函数 / 常量 / 子模块），
            以同名 global 写入本模块命名空间。
    """
    global redis_client_user
    if redis_client is not None:
        redis_client_user = redis_client
    g = globals()
    # app 本身也要进命名空间：llm-gateway test-chat 端点用 ASGITransport(app=app) 自调
    g["app"] = app
    for _name, _value in deps.items():
        g[_name] = _value
    app.include_router(router)



def _flatten_conv_meta_for_api(conv: Dict[str, Any]) -> Dict[str, Any]:  # pyright: ignore[reportUnusedFunction] —— 随 admin 抽取迁入的副本；server.py 会话列表端点实际用的是 database.hybrid_store._flatten_conv_meta 同名导入，这份留作本文件内其它端点未来复用的 helper
    """hybrid_store SQLite-shape (promoted columns + `meta` sub-dict) →
    legacy Redis-flat shape (all fields at top level) + ISO timestamps +
    None drop. Used by user-facing read endpoints that switched from
    Redis-direct to HybridStore. Matches hybrid_store._flatten_conv_meta."""
    out = dict(conv)
    extras = out.pop("meta", None)
    if isinstance(extras, dict):
        extras = cast(Dict[str, Any], extras)
        for k, v in extras.items():
            out.setdefault(k, v)
    if "created_at" in out:
        out["created_at"] = _iso_str(out["created_at"])
    if "updated_at" in out:
        out["updated_at"] = _iso_str(out["updated_at"])
    return {k: v for k, v in out.items() if v is not None}


def _admin_paginated_response(items: List[Any], page: int, page_size: int) -> Dict[str, Any]:
    """Slice a list for admin JSON; always returns a single page (never the full list as top-level array)."""
    if page_size < 1:
        page_size = 1
    if page < 1:
        page = 1
    total = len(items)
    if total == 0:
        return {
            "items": [],
            "page": 1,
            "page_size": page_size,
            "total": 0,
            "total_pages": 0,
        }
    total_pages = (total + page_size - 1) // page_size
    effective_page = min(page, total_pages)
    start = (effective_page - 1) * page_size
    return {
        "items": items[start : start + page_size],
        "page": effective_page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }


def _touch_reload_trigger_file() -> None:
    """bump 同目录 _reload_trigger.py 的 mtime；
    uvicorn --reload 看到 .py 变更后 kill 当前 worker，新 worker import 时
    server.py 顶层 _read_server_version_and_changelog() 再跑一次。
    放在 BackgroundTasks 里执行，确保 HTTP 200 先回发再触发重启。"""
    trigger = Path(__file__).resolve().parent / "_reload_trigger.py"
    trigger.touch(exist_ok=True)


@router.post("/api/admin/reload-server")
async def admin_reload_server(
    background_tasks: BackgroundTasks,
    user_id: str = Depends(get_current_user_id),
):
    """超管接口：手动触发服务器热加载。
    用途：单独改 backend/changelog.json / backend/version.txt 不会被 uvicorn 的
    *.py 白名单识别为 reload 触发源；此端点 touch 一个哨兵 .py 强制重启，
    新进程会自然重新读这两份文件。
    校验：仅 ADMIN_USER_IDS 允许；其它一律 403。"""
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    try:
        user = json.loads(redis_client_user.get(key))
    except Exception:
        raise HTTPException(status_code=500, detail="User record corrupted")
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    triggered_at = datetime.now(timezone.utc).isoformat()
    trigger_record = {"triggered_by": user_id, "triggered_at": triggered_at}
    try:
        redis_client_user.set("server:last_reload_trigger", json.dumps(trigger_record, ensure_ascii=False))
    except Exception as _e:
        logger.warning("failed to persist server:last_reload_trigger: %s", _e)

    background_tasks.add_task(_touch_reload_trigger_file)
    logger.info("admin_reload_server triggered by user_id=%s", user_id)
    return {
        "success": True,
        "message": "Reload triggered. Worker will restart momentarily; the next /api/server-info will reflect updated version.txt and changelog.json.",
        "triggered_by": user_id,
        "triggered_at": triggered_at,
    }


@router.get("/api/admin/llm-analytics")
async def admin_llm_analytics(
    days: int = Query(7, ge=1, le=31),
    model: str = Query("", max_length=256),
    refresh: bool = Query(False),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """Aggregated LLM budget/latency telemetry for the admin dashboard.

    The worker SCANs Redis only on an expired (five minute) cache entry.  The
    response is deliberately aggregate-only; neither message contents nor IDs
    are read into the response.
    """
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    time_zone = get_user_time_zone(redis_client_user, user_id)
    return await asyncio.to_thread(
        get_llm_analytics, redis_client_user, days, model, refresh, time_zone
    )


@router.get("/api/admin/llm-analytics/progress")
async def admin_llm_analytics_progress(
    days: int = Query(7, ge=1, le=31),
    model: str = Query("", max_length=256),
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """Short-lived progress for the matching numeric analytics aggregation."""
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    time_zone = get_user_time_zone(redis_client_user, user_id)
    return await asyncio.to_thread(
        get_llm_analytics_progress, redis_client_user, days, model, time_zone
    )


@router.get("/api/admin/users")
async def get_all_users(
    filter_column: Optional[str] = None,
    filter_value: Optional[str] = None,
    user_id: str = Depends(get_current_user_id)
):
    """管理员接口：获取所有用户列表（仅限管理员），支持筛选"""
    # 鉴权依赖已保证 user_id 来自有效 token；ADMIN_USER_IDS 是进程内常量，直接判断无需读 Redis
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    def _sync_load_users() -> List[Dict[str, Any]]:
        # HybridStore: SQLite-direct (users not yet dual-written; SQLite reflects
        # a one-time migration snapshot from Redis, not live writes).
        out: List[Dict[str, Any]] = []
        page_cursor = 1
        while True:
            batch = hybrid_store.list_users(page=page_cursor, page_size=500)
            if not batch:
                break
            for user_info in batch:
                # Mask sensitive fields (same as legacy) + drop SQLite-only
                # timestamps that legacy Redis blob didn't carry (admin UI
                # never displayed them).
                u: Dict[str, Any] = {
                    k: v for k, v in user_info.items()
                    if k not in self_userinfo_keys_mask
                    and k not in ("created_at", "updated_at")
                }
                # 订阅档位（admin 可见可编辑）：none / shareholder / founder
                try:
                    _t = _official_subscription.get_user_tier(str(user_info.get("id") or ""))
                except Exception:
                    _t = _official_subscription.TIER_NONE
                u["subscription_tier"] = _t
                u["official_subscription"] = _t != _official_subscription.TIER_NONE
                out.append(u)
            if len(batch) < 500:
                break
            page_cursor += 1

        # 应用筛选（数量小，Python 内存过滤足够；后续要支持大用户量再下推到 SQL 端）
        if filter_column and filter_value:
            needle = str(filter_value).lower()
            out = [u for u in out if str(u.get(filter_column, "")).lower().find(needle) != -1]
        return out

    # 同步 SQLite 读跑线程池，与其他 admin 端点口径一致
    return await asyncio.to_thread(_sync_load_users)


def _check_entitlement_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    same_origin = f"{request.url.scheme}://{request.url.netloc}"
    if origin is not None and origin != same_origin:
        raise HTTPException(status_code=403, detail="Cross-origin entitlement requests are denied")


@router.get("/api/me/entitlements", dependencies=[Depends(_check_entitlement_origin)])
def get_my_entitlements(user_id: str = Depends(get_current_user_id)) -> JSONResponse:
    try:
        entitlements = user_entitlements.get_user_entitlements(user_id)
    except user_entitlements.EntitlementConfigurationError as exc:
        raise HTTPException(status_code=503, detail="Entitlements unavailable") from exc
    return JSONResponse({"entitlements": entitlements}, headers={"Cache-Control": "no-store"})


def _entitlement_mapping_response(mapping: dict[str, list[str]]) -> JSONResponse:
    return JSONResponse({
        "tiers": [
            {"id": tier, "label": label, "entitlements": mapping[tier]}
            for tier, label in _official_subscription.TIER_LABELS.items()
        ],
        "entitlements": user_entitlements.ENTITLEMENT_LABELS,
    }, headers={"Cache-Control": "no-store"})


def _require_entitlement_admin(
    request: Request,
    user_id: str = Depends(get_current_user_id),
) -> None:
    _check_entitlement_origin(request)
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    if request.method == "PUT" and not request.headers.get("authorization") and "origin" not in request.headers:
        raise HTTPException(status_code=403, detail="Same-origin request required for cookie authentication")


@router.get("/api/admin/subscription-entitlements", dependencies=[Depends(_require_entitlement_admin)])
def admin_get_subscription_entitlements() -> JSONResponse:
    try:
        mapping = user_entitlements.get_subscription_mapping()
    except user_entitlements.EntitlementConfigurationError as exc:
        raise HTTPException(status_code=503, detail="Entitlement configuration unavailable") from exc
    return _entitlement_mapping_response(mapping)


@router.put("/api/admin/subscription-entitlements/{tier}", dependencies=[Depends(_require_entitlement_admin)])
def admin_set_subscription_entitlements(
    tier: str,
    entitlements: list[str] = Body(embed=True),
) -> JSONResponse:
    try:
        mapping = user_entitlements.set_subscription_entitlements(tier, entitlements)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except user_entitlements.EntitlementConfigurationError as exc:
        raise HTTPException(status_code=503, detail="Entitlement configuration unavailable") from exc
    return _entitlement_mapping_response(mapping)


@router.post("/api/admin/official-subscription")
async def admin_set_official_subscription(
    request: Dict[str, Any],
    user_id: str = Depends(get_current_user_id),
):
    """管理员接口：设置某用户的订阅档位。
    body: {"user_id": "...", "tier": "none"|"shareholder"|"founder"}（兼容旧版 {"active": bool}）
    当前为手动设档；未来可改为按订单/付费自动管理（记录已对象化预留扩展）。"""
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    target = str(request.get("user_id") or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="user_id is required")
    if not redis_client_user.sismember("users:index", target) and not redis_client_user.exists(f"user:{target}"):
        raise HTTPException(status_code=404, detail="user not found")
    if "tier" in request:
        tier = str(request.get("tier") or "").strip() or _official_subscription.TIER_NONE
        rec = _official_subscription.set_subscription_tier(target, tier, source="admin")
    else:
        rec = _official_subscription.set_subscribed(target, bool(request.get("active")), source="admin")
    return {
        "user_id": target,
        "subscription_tier": rec.get("tier", _official_subscription.TIER_NONE),
        "official_subscription": bool(rec.get("active")),
        "record": rec,
    }


@router.get("/api/validate_login")
async def validate_login_get(user_id: str = "", access_token: str = ""):
    """GET 版登录校验（query: user_id + access_token），对齐 FlopsWeb userSystem 前端
    （core/api.js validateLogin 用 GET）。与 user_system 子模块的 POST(cookie/SSO) 版并存——
    POST 与 GET 是同路径不同方法，FastAPI 各自路由，互不影响。"""
    uid = (user_id or "").strip()
    tok = (access_token or "").strip()
    if not uid or not tok:
        raise HTTPException(status_code=401, detail="user_id and access_token are required")
    if redis_client_user is None:  # pyright: ignore[reportUnnecessaryComparison] —— 类型标注为非 Optional 便于消掉调用点的 reportOptionalMemberAccess 级联；启动注入前实际仍可能是 None
        raise HTTPException(status_code=503, detail="user store not ready")
    try:
        authed, device_name = check_access_token(tok, uid, redis_client_user)
    except Exception:
        authed, device_name = False, ""
    if not authed:
        raise HTTPException(status_code=403, detail="Token validation failed")
    raw = redis_client_user.get(f"user:{uid}")
    if not raw:
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(raw)
    _sensitive = {
        "password",
        "srp_salt",
        "srp_verifier",
        "password_envelope",
        "k_user_envelope",
        "k_user_recovery_blob",
    }
    public_user = {k: v for k, v in user.items() if k not in _sensitive}
    return {"message": "Login validated successfully", "user": public_user, "device_name": device_name}


@router.post("/api/admin/users")
async def admin_create_user(
    body: Dict[str, Any],
    request: Request,
    operator_id: str = Depends(get_current_user_id),
):
    """管理员接口：创建新用户（仅限管理员）。用户 ID 不可包含冒号（与 token 键格式冲突）。"""
    key_op = f"user:{operator_id}"
    sqlite_accounts = getattr(request.app.state, "sqlite_accounts", False)
    if sqlite_accounts:
        op = user_mutation.read_user_revision(operator_id).profile
        if op is None:
            raise HTTPException(status_code=404, detail="User not found")
    else:
        if not redis_client_user.exists(key_op):
            raise HTTPException(status_code=404, detail="User not found")
        op = json.loads(redis_client_user.get(key_op))
    if op.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    new_id = str(body.get("id") or "").strip()
    password = body.get("password")
    nickname_raw = body.get("nickname")
    nickname = str(nickname_raw).strip() if nickname_raw is not None else ""
    avatar_url = body.get("avatarUrl") or body.get("avatar_url") or ""

    if not new_id:
        raise HTTPException(status_code=400, detail="User ID is required")
    if ":" in new_id:
        raise HTTPException(status_code=400, detail="User ID must not contain ':'")
    pwd_str = str(password).strip() if password is not None else ""
    if not pwd_str:
        raise HTTPException(status_code=400, detail="Password is required")

    ukey = f"user:{new_id}"
    if not sqlite_accounts and redis_client_user.exists(ukey):
        raise HTTPException(status_code=409, detail="User already exists")

    # 服务端从明文派生 SRP 凭据（salt + verifier + envelope），不落明文 password。
    # 与 backend/subsystems/user_system/migrate_plaintext_to_srp.py 同一套口径；admin 本就明文输入，
    # 服务端算 verifier 可接受。漏了这步会造出无 SRP 凭据、登不进去的用户（见 marvin）。
    try:
        srp_salt = srp_helper.generate_salt_hex()
        srp_pw = srp_helper.derive_srp_password(pwd_str, srp_salt)
        srp_verifier = srp_helper.compute_verifier(new_id, srp_pw, srp_salt)
        pwd_envelope = envelope.encrypt_envelope(pwd_str)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to derive SRP credentials: {e}")

    user_data: Dict[str, Any] = {
        "id": new_id,
        "nickname": nickname or new_id,
        "avatarUrl": str(avatar_url).strip() if avatar_url else "",
        "srp_salt": srp_salt,
        "srp_verifier": srp_verifier,
        "password_envelope": pwd_envelope,
    }
    if sqlite_accounts:
        try:
            revision = user_mutation.mutate_user(new_id, "create", lambda _: user_data)
        except user_mutation.UserWriteConflict as exc:
            raise HTTPException(status_code=409, detail="User already exists") from exc
        try:
            publish_user_revision(redis_client_user, revision)
        except Exception:
            logger.warning("Committed admin-created profile awaits Redis publication")
    else:
        redis_client_user.set(ukey, json.dumps(user_data).encode("utf-8"))
        redis_client_user.sadd("users:index", new_id)
    safe = {k: v for k, v in user_data.items() if k not in self_userinfo_keys_mask}
    return {"message": "User created successfully", "user": safe}


@router.get("/api/admin/conversations")
async def get_all_conversations(
    filter_column: Optional[str] = None,
    filter_value: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1),
    user_id: str = Depends(get_current_user_id)
):
    """管理员接口：分页获取对话摘要（仅限管理员），支持筛选。响应恒为分页对象，不会返回整表数组。"""
    def _sync_load_conversations():
        # 检查用户是否是管理员（user entity 仍在 Redis，未迁移到 SQLite DAO，保持原状）
        ukey = f"user:{user_id}"
        if not redis_client_user.exists(ukey):
            raise HTTPException(status_code=404, detail="User not found")
        user = json.loads(redis_client_user.get(ukey))
        if user.get("id") not in ADMIN_USER_IDS:
            raise HTTPException(status_code=403, detail="Access denied. Admin only.")

        # 走 SQLite via HybridStore；按 500/页内部分页累积（DAO 硬截 500 上限），
        # 因为 admin 视图要先全量过滤再排序再分页
        all_conversations: List[Dict[str, Any]] = []
        page_cursor = 1
        while True:
            batch = hybrid_store.list_all_conversations(page=page_cursor, page_size=500)
            if not batch:
                break
            for c in batch:
                all_conversations.append({
                    "id": c["id"],
                    "user_id": c["user_id"],
                    "title": c.get("title"),
                    "created_at": _iso_str(c.get("created_at")),
                    "updated_at": _iso_str(c.get("updated_at")),
                    "message_count": int(c.get("message_count") or 0),
                })
            if len(batch) < 500:
                break
            page_cursor += 1

        # 应用筛选
        if filter_column and filter_value:
            all_conversations = [
                conv for conv in all_conversations
                if str(conv.get(filter_column, "")).lower().find(str(filter_value).lower()) != -1
            ]

        # 按更新时间倒序排序（ISO 字符串字典序 == 时间序）
        all_conversations.sort(key=lambda x: x["updated_at"] or "", reverse=True)
        return _admin_paginated_response(all_conversations, page, page_size)

    # SQLite scan + Python 处理仍丢线程池，与其他 admin 端点口径一致
    return await asyncio.to_thread(_sync_load_conversations)

@router.get("/api/admin/column-widths")
async def get_column_widths(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """获取用户的列宽设置（仅限管理员）"""
    # 检查用户是否是管理员
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    # 从 Redis 获取列宽设置
    column_widths_key = f"admin_column_widths:{user_id}"
    if redis_client_user.exists(column_widths_key):
        column_widths_data = redis_client_user.get(column_widths_key)
        return json.loads(column_widths_data)
    else:
        return {}

@router.post("/api/admin/column-widths")
async def save_column_widths(column_widths: Dict[str, Any], user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """保存用户的列宽设置（仅限管理员）"""
    # 检查用户是否是管理员
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    # 保存列宽设置到 Redis
    column_widths_key = f"admin_column_widths:{user_id}"
    redis_client_user.set(column_widths_key, json.dumps(column_widths))

    return {"message": "Column widths saved successfully", "column_widths": column_widths}


def _admin_connectivity_smoke_messages(user_content: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    管理端 LLM 连通性测试专用：一条 system（简单身份）+ 一条 user（默认「你好」），
    用于确认各层能转发标准 chat messages；与主对话 agent 管线无关。
    """
    user_msg = (user_content or "").strip() or "你好"
    return [
        {
            "role": "system",
            "content": "你是 Flops 后台连通性测试中的 AI 助手。用简短、自然的中文与用户对话。",
        },
        {"role": "user", "content": user_msg},
    ]


def _openai_sse_delta_append_thinking(delta: Dict[str, Any], thinking_parts: List[str]) -> None:
    """从 Chat Completions 流式 delta 抽取 reasoning/thinking 片段（多供应商字段名不一）。"""
    if not isinstance(delta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— delta 最终来自第三方 SSE/JSON 解析链路，标注类型不保证运行时真是 dict
        return
    for key in ("reasoning_content", "thinking", "reasoning"):
        v = delta.get(key)
        if isinstance(v, str) and v:
            thinking_parts.append(v)


async def _collect_openai_chat_sse_reply_and_thinking(
    chunk_iter: AsyncIterator[bytes],
) -> Tuple[str, str]:
    """
    将 OpenAI/Ollama 兼容的 text/event-stream（SSE）解析为 (助手正文, thinking/reasoning 全文)。
    """
    buf = bytearray()
    parts: List[str] = []
    thinking_parts: List[str] = []
    async for piece in chunk_iter:
        buf.extend(piece)
        while True:
            sep = buf.find(b"\n\n")
            if sep < 0:
                break
            raw_block = bytes(buf[:sep])
            del buf[: sep + 2]
            for raw_line in raw_block.split(b"\n"):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    continue
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                choices: List[Any] = obj.get("choices") or []
                for ch in choices:
                    if not isinstance(ch, dict):
                        continue
                    ch = cast(Dict[str, Any], ch)
                    delta = cast(Dict[str, Any], ch.get("delta") if isinstance(ch.get("delta"), dict) else {})
                    c = delta.get("content")
                    if isinstance(c, str) and c:
                        parts.append(c)
                    _openai_sse_delta_append_thinking(delta, thinking_parts)
    return "".join(parts).strip(), "".join(thinking_parts).strip()


async def _admin_litellm_stream_collect_reply_and_thinking(
    model: str,
    messages: List[Dict[str, Any]],
    lm_kw: Dict[str, Any],
    tools: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, str]:
    """Legacy helper name; collect the shared Flops client, including Responses backends."""
    kw = {"model": model, "messages": messages, "stream": True,
          **_temperature_kwargs(model, 0), **lm_kw}
    if tools:
        kw["tools"] = tools
    result = ProbeCompletion()
    try:
        await collect_completion(_llm_stream_client, result, **kw)
    except Exception as exc:
        raise RuntimeError(safe_error(exc, kw)) from None
    return result.accumulator.text.strip(), result.accumulator.reasoning.strip()


def _admin_vision_test_multimodal_messages(image_url: str, user_prompt_text: str) -> List[Dict[str, Any]]:
    # thinking 分支没有图：image_url 为空时退回纯文本消息，避免空 image_url 触发供应商 400。
    if not (image_url or "").strip():
        return [
            {
                "role": "system",
                "content": "你是一个会显式分步推理的助手。在给出最终答案前请先认真思考；过程可在 reasoning 中体现。",
            },
            {"role": "user", "content": user_prompt_text},
        ]
    return [
        {
            "role": "system",
            "content": "你是视觉助手。必须根据用户给出的图片作答；不要编造图片中明显不存在的内容。",
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_prompt_text},
                {"type": "image_url", "image_url": {"url": image_url}},
            ],
        },
    ]


def _litellm_nonstream_message_content(resp: Any) -> str:  # pyright: ignore[reportUnusedFunction] — server.read_image still imports this compatibility helper.
    if resp is None:
        return ""
    choices = getattr(resp, "choices", None)
    if choices and len(choices) > 0:
        ch = choices[0]
        msg = getattr(ch, "message", None)
        if msg is None and isinstance(ch, dict):
            ch = cast(Dict[str, Any], ch)
            msg = ch.get("message")
        if isinstance(msg, dict):
            msg = cast(Dict[str, Any], msg)
            c = msg.get("content")
            if isinstance(c, str):
                return c.strip()
        elif msg is not None:
            c = getattr(msg, "content", None)
            if isinstance(c, str):
                return c.strip()
    if isinstance(resp, dict):
        resp = cast(Dict[str, Any], resp)
        chs: List[Any] = resp.get("choices") or []
        if chs and isinstance(chs[0], dict):
            ch0 = cast(Dict[str, Any], chs[0])
            msg: Any = ch0.get("message") or {}
            c = None
            if isinstance(msg, dict):
                msg = cast(Dict[str, Any], msg)
                c = msg.get("content")
            if isinstance(c, str):
                return c.strip()
    return ""


def _parse_vision_judge_json(text: str) -> Dict[str, Any]:
    s = (text or "").strip()
    if not s:
        return {"pass": False, "reason": "评委返回空", "raw": ""}
    if s.startswith("```"):
        lines = s.split("\n")
        lines = lines[1:] if lines else []
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    try:
        obj = json.loads(s)
        if not isinstance(obj, dict):
            return {"pass": False, "reason": "评委 JSON 非对象", "raw": s[:800]}
        obj = cast(Dict[str, Any], obj)
        p = obj.get("pass")
        ok = p is True or (isinstance(p, str) and p.lower() in ("true", "yes", "1"))
        reason = obj.get("reason") or obj.get("explain") or ""
        if not isinstance(reason, str):
            reason = str(reason)
        return {
            "pass": bool(ok),
            "reason": reason.strip() or ("合格" if ok else "不合格"),
            "raw": s[:800],
        }
    except json.JSONDecodeError:
        return {"pass": False, "reason": "评委输出非合法 JSON", "raw": s[:800]}


# text_reading 的硬规则判定：不再依赖 LLM 判官（qwen-plus 实测会自相矛盾，把 rubric
# 的"顺序可乱 / 区块为 12 月 / 时间未完全显示等价表述"等前置条件理解错），改用确定基准 +
# 文本匹配。误判率几乎为零；如果以后基准图换了，更新 _TEXT_READING_EXPECTED 即可。
_TEXT_READING_EXPECTED: Tuple[Dict[str, str], ...] = (
    {"dt": "01-19 20:42", "amount": "139.33"},
    {"dt": "01-17 22:42", "amount": "1401.61"},
    {"dt": "01-16 21:32", "amount": "560.97"},
    {"dt": "01-14 07:57", "amount": "420.71"},
    {"dt": "01-12 01:42", "amount": "280.62"},
    {"dt": "12-19 20:42", "amount": "70.73"},
    # 第 7 条时间在截图里就是不完整的，只要正文提到"时间未完全显示 / 时间截断 / 不可见"
    # 之类的等价表述，配上金额匹配，就算覆盖。
    {"dt": "__truncated__", "amount": "424.51"},
)
_TEXT_READING_TRUNCATED_KEYWORDS: Tuple[str, ...] = (
    "未完全显示",
    "时间未完全",
    "时间被截断",
    "时间被截",
    "时间不完整",
    "时间不全",
    "时间缺失",
    "时间不可见",
    "时间未显示",
    "时间残缺",
    "时间被遮",
    "时间隐藏",
    "时间不显示",
    "未显示完整",
    "未完整显示",
    "时间截断",
    "时间未知",
)


def _judge_text_reading_hardcoded(subject_reply: str) -> Dict[str, Any]:
    """对账单截图能力测试做硬规则判定：去千分隔符后逐条 substring 匹配。"""
    raw = subject_reply or ""
    # 把 1,401.61 / 1，401.61（全角逗号）归一化成 1401.61，避免千分号导致漏匹配
    s_norm = re.sub(r"(?<=\d)[,，](?=\d{3}(?:\D|$))", "", raw)
    matched: List[str] = []
    missing: List[str] = []
    for exp in _TEXT_READING_EXPECTED:
        amount_ok = exp["amount"] in s_norm
        if exp["dt"] == "__truncated__":
            dt_ok = any(k in raw for k in _TEXT_READING_TRUNCATED_KEYWORDS)
            dt_label = "时间未完全显示"
        else:
            dt_ok = exp["dt"] in raw
            dt_label = exp["dt"]
        label = f"{dt_label} · {exp['amount']}"
        if amount_ok and dt_ok:
            matched.append(label)
        else:
            why: List[str] = []
            if not amount_ok:
                why.append("金额缺")
            if not dt_ok:
                why.append("时间缺")
            missing.append(f"{label}（{'、'.join(why)}）")
    ok = not missing
    if ok:
        reason = f"7 条全部命中（数值忽略千分号 / 货币符号 / 负号）。"
    else:
        head = missing[:3]
        more = "" if len(missing) <= 3 else f"…等 {len(missing)} 条"
        reason = f"未匹配 {len(missing)} 条：{'; '.join(head)}{more}"
    return {
        "pass": ok,
        "reason": reason,
        "judge_litellm_model": "built-in (hardcoded, 7-record substring match)",
        "matched_count": len(matched),
        "missing_count": len(missing),
        "missing_records": missing,
    }


async def _admin_run_vision_test_judge(
    subject_reply: str,
    user_prompt: str,
    rubric: str,
    *,
    judge_goal: str = "请判断被测模型是否合格（是否真的利用了图像信息）。",
    click_batch_id: Optional[str] = None,
    judge_run_id: Optional[str] = None,
    test_kind: Optional[str] = None,
    admin_user_id: str = "",
) -> Dict[str, Any]:
    judge_user = (
        f"【用户任务】\n{user_prompt}\n\n"
        f"【被测模型回复】\n{subject_reply}\n\n"
        f"【基准说明】\n{rubric}\n\n"
        f"{judge_goal}\n"
        '只输出一行 JSON：{"pass": true 或 false, "reason": "不超过80字的中文一句结论"}'
    )
    _admin_check_model_owner(FLOPS_VISION_TEST_JUDGE_MODEL, admin_user_id)
    j_model, j_kw = _get_litellm_model_and_kwargs(FLOPS_VISION_TEST_JUDGE_MODEL)
    # 之所以把"先思考后输出 + reason 仅写结论 + pass/reason 必须一致"写在 system prompt 里：
    # 实测 qwen-plus 评委会把思考过程也塞到 reason 字段，并给出与 reason 内容相反的 pass，
    # 导致前端展示 fail + 一段说"应为合格"的说理（典型自相矛盾）。
    messages = [
        {
            "role": "system",
            "content": (
                "你是一个严格的判官。流程：\n"
                "1) 内部仔细比对【被测模型回复】与【基准说明】，得到 true / false 结论；\n"
                "2) 用一句不超过 80 字的中文写一个结论性 reason；\n"
                "3) 输出一行 JSON：{\"pass\": true 或 false, \"reason\": \"…\"}。\n"
                "硬约束：\n"
                "- 不要把分析或思考过程写进 reason —— reason 只是结论。\n"
                "- pass 必须与 reason 的方向一致；如果你在写 reason 时改主意了，请重写 pass。\n"
                "- 不输出 markdown、代码块、解释或多余字符，整段输出就是一行 JSON。"
            ),
        },
        {"role": "user", "content": judge_user},
    ]
    # 把判官调用也落到本次点击的 batch 目录里，便于事后诊断"评委为什么这么判"。
    if click_batch_id:
        _write_llm_request_log(
            tag=f"admin_vision_test_judge_{test_kind or 'unknown'}_{judge_run_id or 'judge'}_req",
            force=True,
            subdir=click_batch_id,
            payload={
                "kind": "admin_vision_test_judge_request",
                "test_kind": test_kind,
                "judge_run_id": judge_run_id,
                "judge_litellm_model": j_model,
                "messages": messages,
                "judge_litellm_kwargs": safe_parameters(j_kw),
            },
        )
    result = ProbeCompletion()
    call_kw = {"model": j_model, "messages": messages, "stream": True,
               **_temperature_kwargs(j_model, 0), **stream_extra_kwargs_for_usage(FLOPS_VISION_TEST_JUDGE_MODEL), **j_kw}
    try:
        await collect_completion(_llm_stream_client, result, **call_kw)
    except Exception as exc:
        if click_batch_id:
            _write_llm_request_log(
                tag=f"admin_vision_test_judge_{test_kind or 'unknown'}_{judge_run_id or 'judge'}_error",
                force=True, subdir=click_batch_id,
                payload={"kind": "admin_vision_test_judge_error", "error": safe_error(exc, call_kw),
                         "finish_reason": result.finish_reason, "usage_tokens": result.usage,
                         "subject_reply": result.accumulator.text, "thinking": result.accumulator.reasoning,
                         "tool_calls": result.tool_calls},
            )
        raise RuntimeError(safe_error(exc, call_kw)) from None
    text = result.accumulator.text.strip()
    parsed = _parse_vision_judge_json(text)
    parsed["judge_litellm_model"] = j_model
    parsed["judge_raw"] = text[:2000]
    if click_batch_id:
        _write_llm_request_log(
            tag=f"admin_vision_test_judge_{test_kind or 'unknown'}_{judge_run_id or 'judge'}_resp",
            force=True,
            subdir=click_batch_id,
            payload={
                "kind": "admin_vision_test_judge_response",
                "test_kind": test_kind,
                "judge_run_id": judge_run_id,
                "judge_litellm_model": j_model,
                "raw": text,
                "thinking": result.accumulator.reasoning,
                "reasoning_kind": "summary" if market_id_of(FLOPS_VISION_TEST_JUDGE_MODEL).startswith(("siwc/", "codex/")) else "reasoning",
                "usage_tokens": result.usage,
                "finish_reason": result.finish_reason,
                "tool_calls": result.tool_calls,
                "parsed_pass": parsed.get("pass"),
                "parsed_reason": parsed.get("reason"),
            },
        )
    return parsed


def _build_admin_vision_test_full_agent_like_messages_and_tools(
    user_id: str,
    image_url: str,
    user_prompt_text: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """
    与主对话同构：当前管理员的 SOUL/记忆 + 平台 system、运行时简报、已「打开」全部非执行端工具包
    （执行端包仅在有在线执行端时加入），以及对应的 tools 列表。用于复现「长 system + tools + 多模态」问题。
    """
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id required")

    online_executors: List[Any] = _list_online_local_executors(uid) if redis_client_user else []
    domains: List[Any] = get_available_domains() or []
    opened_packages: List[str] = []
    for d in domains:
        if not isinstance(d, dict):
            continue
        d = cast(Dict[str, Any], d)
        p = str(d.get("path") or "").strip()
        if not p.startswith("/tools/"):
            continue
        if p.startswith("/tools/on_executor"):
            if online_executors:
                opened_packages.append(p)
        else:
            opened_packages.append(p)

    skill_overlay: List[str] = []
    synthetic_conv: Dict[str, Any] = {
        "opened_tool_packages": opened_packages,
        "skill_tool_package_overlay": skill_overlay,
        "skill_catalog": [],
        "active_skill_meta": {},
        "active_skill_prompt": "",
    }
    effective_opened = _merge_opened_and_skill_overlay(opened_packages, skill_overlay)
    available_tools = build_available_tools_for_chat(
        opened_packages,
        online_executors,
        skill_overlay_packages=skill_overlay,
        user_id=uid,
        # 管理端「视觉测试」诊断上下文：被测模型不在此作用域，且本就是多模态测图场景，
        # 不做 read_image 反向过滤（保留可见即可，无害）。
        model_id=None,
    )
    session_default_device_id = _session_default_device_id_for_prompt(synthetic_conv, online_executors)
    package_catalog = get_available_domains()
    opened_package_prompts = get_opened_package_prompts(effective_opened)

    aids: List[Any]
    if redis_client_user:
        ensure_user_has_at_least_one_agentf_soul(redis_client_user, uid)
        aids = list_agentf_soul_agent_ids(redis_client_user, uid)
    else:
        aids = []
    bound_agent_id: Any = aids[0] if aids else "default"
    if redis_client_user:
        ensure_agent_soul_file_exists(redis_client_user, uid, bound_agent_id)
        soul_raw = get_soul_text_for_agent(redis_client_user, uid, bound_agent_id)
    else:
        soul_raw = ""

    runtime_dict = build_runtime_context_dict(
        opened_tool_packages=opened_packages,
        tool_catalog=get_tool_catalog_json(include_root=True, include_parameters=False),
        online_executors=[
            {
                "device_id": ex.get("device_id"),
                "device_name": ex.get("device_name"),
                "capabilities": ex.get("capabilities", []),
                "workspace_skills": _normalize_workspace_skills_list(ex.get("workspace_skills")),
                "workspace_root": ex.get("workspace_root", ""),
                "updated_at": ex.get("updated_at", ""),
                "last_heartbeat_at": ex.get("last_heartbeat_at", ""),
            }
            for ex in online_executors
        ],
        session_default_device_id=session_default_device_id or None,
        executor_memory=_load_executor_memory(uid),
        executor_selection_policy=_LLM_EXECUTOR_SELECTION_POLICY,
        glossary=_LLM_RUNTIME_GLOSSARY,
        skill_catalog=[],
        skill_tool_package_overlay=skill_overlay,
        active_skill_meta={},
        active_skill_prompt="",
    )
    _mem_ref_platform = build_platform_system_body_for_memory_dedupe(
        package_catalog,
        runtime_dict,
        opened_package_prompts,
        glossary=runtime_dict.get("glossary"),
    )
    _mem_sec = ""
    if redis_client_user:
        _mem_sec = get_agent_memory_system_section_text(
            redis_client_user,
            uid,
            bound_agent_id,
            extra_reference_text=_mem_ref_platform,
        )
    system_content = build_chat_system_prompt_content(
        soul_raw,
        _mem_sec,
        package_catalog,
        runtime_dict,
        opened_package_prompts,
    )
    system_msg: Dict[str, Any] = {"role": "system", "content": system_content}
    # thinking 分支不传图：image_url 为空时降级为纯文本 user content。
    if (image_url or "").strip():
        user_msg: Dict[str, Any] = {
            "role": "user",
            "content": [
                {"type": "text", "text": user_prompt_text},
                {"type": "image_url", "image_url": {"url": image_url}},
            ],
        }
    else:
        user_msg = {"role": "user", "content": user_prompt_text}
    messages = [system_msg, user_msg]
    meta: Dict[str, Any] = {
        "bound_agent_id": bound_agent_id,
        "opened_tool_packages_count": len(opened_packages),
        "tools_count": len(available_tools),
        "online_executors_count": len(online_executors),
    }
    return messages, available_tools, meta


@router.get("/api/admin/resource-nodes")
async def admin_list_resource_nodes(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """管理员：当前已通过 WebSocket 连接并完成 REGISTER 的 Resource Node 列表（node_id、上报模型）。"""
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    nodes = resource_node_hub.snapshot_connected_nodes()
    return {"nodes": nodes, "count": len(nodes)}


@router.get("/api/admin/model-runtime-params")
async def admin_list_model_runtime_params(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """管理员：模型运行时参数表（Redis flops:model_runtime_params，键 market_id）。

    返回 params（已配的全表）+ models（当前在线资源节点上报的 flops 模型，含节点上报窗口），
    前端据此为每个模型渲染一行表单。语义见 llm_system/model_runtime_params.py。
    """
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    from agent.llm_system import model_runtime_params as mrp
    from agent.llm_system.model_config import node_reported_context_window

    def _sync_load_model_runtime_params() -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
        params = mrp.list_model_runtime_params()
        # 在线 flops 模型 + 各自的「节点上报窗口」与「生效窗口」，让运维看得见改之前/之后的差别
        # 复用已 HGETALL 拉回的 params 表，避免循环内对 flops:model_runtime_params 做 N 次重复 HGET。
        rows: List[Dict[str, Any]] = []
        for mid in resource_node_hub.get_flops_model_union():
            rows.append(
                {
                    "market_id": mid,
                    "node_reported_context_length": node_reported_context_window(mid),
                    "effective_max_input_tokens": model_context_window_info(
                        mid, runtime_params_map=params
                    )["tokens"],
                    "params": params.get(mid) or mrp.normalize_runtime_params({}),
                }
            )
        return params, rows

    params, rows = await asyncio.to_thread(_sync_load_model_runtime_params)
    return {
        "models": rows,
        "params": params,
        "limits": {
            "num_ctx_min": mrp.NUM_CTX_MIN,
            "num_ctx_max": mrp.NUM_CTX_MAX,
            "temperature_min": mrp.TEMPERATURE_MIN,
            "temperature_max": mrp.TEMPERATURE_MAX,
        },
        "note": (
            "num_ctx 只调服务端压缩/硬闸阈值，**不会**真的把本地模型窗口开大——真开窗靠资源节点的 "
            "OLLAMA_CONTEXT_LENGTH（frn config set ollama_context_length，改后需重启 ollama serve）。"
            "配得比节点实际窗口大只会让服务端放心地发到超限。"
        ),
    }


@router.post("/api/admin/model-runtime-params")
async def admin_set_model_runtime_params(
    body: Optional[Dict[str, Any]] = Body(None),
    user_id: str = Depends(get_current_user_id),
):
    """管理员：设置单个模型的运行时参数。

    JSON：``{"model_id": "flops/qwen3.5:27b", "num_ctx": 20480, "temperature": 0.7,
    "think_default": true}``。**整条覆盖**——没传的字段落成 null = 清除该项；三项全空则删除记录。
    """
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    b = body if isinstance(body, dict) else {}
    model_id = str(b.get("model_id") or b.get("market_id") or "").strip()
    if not model_id:
        raise HTTPException(status_code=400, detail="model_id is required")
    from agent.llm_system import model_runtime_params as mrp
    from agent.llm_system.model_identity import market_id_of

    saved = mrp.set_model_runtime_params(
        model_id,
        num_ctx=b.get("num_ctx"),
        temperature=b.get("temperature"),
        think_default=b.get("think_default"),
    )
    from agent.conversation_system.compress import model_max_input_tokens_for

    return {
        "ok": True,
        "market_id": market_id_of(model_id),
        "params": saved,
        "effective_max_input_tokens": model_max_input_tokens_for(model_id),
    }


@router.get("/api/admin/clawhub-hot-cache")
async def admin_clawhub_hot_cache_status(
    user_id: str = Depends(get_current_user_id),
    clawhub_site: Optional[str] = Query(None),
):
    """管理员：ClawHub 热榜 Playwright 缓存（各排序维度摘要 + 最近一次爬取北京时间日期）。"""
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    import agent.skill_system.clawhub.hot_cache

    site = (clawhub_site or "").strip() or None
    return agent.skill_system.clawhub.hot_cache.admin_status_payload(redis_client_user, site=site)


@router.get("/api/admin/clawhub-skill-detail-cache")
async def admin_clawhub_skill_detail_cache_status(
    user_id: str = Depends(get_current_user_id),
    clawhub_site: Optional[str] = Query(None),
):
    """管理员：技能详情 Redis 缓存摘要（条数、命中次数、缓存年龄采样）。"""
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    import agent.skill_system.clawhub.skill_detail_cache as sdc

    site = (clawhub_site or "").strip() or None
    return sdc.admin_summary_payload(redis_client_user, site=site)


@router.post("/api/admin/clawhub-skill-detail-cache/refresh")
async def admin_clawhub_skill_detail_cache_refresh(
    user_id: str = Depends(get_current_user_id),
    body: Optional[Dict[str, Any]] = Body(None),
):
    """管理员：强制从 ClawHub 拉取并写回技能详情缓存（可指定仅 meta 或含版本列表）。"""
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    if not redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    b = body if isinstance(body, dict) else {}
    slug_raw = str(b.get("skill_slug") or b.get("slug") or "").strip()
    if not slug_raw:
        raise HTTPException(status_code=400, detail="skill_slug is required")
    site = str(b.get("clawhub_site") or b.get("site") or "").strip() or None
    token, proxy = _skill_registry_http_token_proxy()
    iv_specified = "include_versions" in b
    include_versions = bool(b.get("include_versions"))
    versions_limit = _skill_registry_tool_limit(b.get("versions_limit"), 25, 200)

    import agent.skill_system.registry

    async def _one(iv: bool, vl: int) -> Dict[str, Any]:
        return await agent.skill_system.registry.registry_get_skill_detail(
            registry="clawhub",
            skill_slug=slug_raw,
            include_versions=iv,
            versions_limit=vl,
            clawhub_site=site,
            token=token,
            proxy=proxy,
            redis_client=redis_client_user,
            use_cache=False,
            count_hit=False,
        )

    if iv_specified:
        out = await _one(include_versions, versions_limit)
        return {"results": [{"include_versions": include_versions, "response": out}]}
    meta = await _one(False, 25)
    ver = await _one(True, versions_limit)
    return {
        "results": [
            {"include_versions": False, "response": meta},
            {"include_versions": True, "response": ver},
        ],
    }


@router.post("/api/admin/clawhub-hot-cache/refresh")
async def admin_clawhub_hot_cache_refresh(
    user_id: str = Depends(get_current_user_id),
    body: Optional[Dict[str, Any]] = Body(None),
):
    """管理员：立即后台触发全排序热榜爬取并写 Redis（与定时任务同源）。"""
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    import agent.skill_system.clawhub.hot_cache as chc

    site = ""
    if isinstance(body, dict):
        site = str(body.get("clawhub_site") or body.get("site") or "").strip()
    import agent.skill_system.clawhub.client
    r = await chc.try_start_background_crawl(
        redis_client_user,
        site=site or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE,
        trigger="manual",
    )
    if not r.get("started"):
        if r.get("busy"):
            raise HTTPException(status_code=409, detail="爬取任务进行中，请稍后再试")
        raise HTTPException(status_code=500, detail=str(r.get("error") or "无法启动爬取"))
    return {"started": True, "message": "后台爬取已启动（全部排序维度），完成后刷新本页查看摘要。"}


@router.post("/api/admin/resource-nodes/test-chat")
async def admin_resource_nodes_test_chat(
    body: Optional[Dict[str, Any]] = Body(None),
    user_id: str = Depends(get_current_user_id),
):
    """
    管理员：经 Resource Node 对本地 Ollama 发流式 chat（一条 system 身份说明 + user「你好」，stream=true），用于验证隧道与模型是否可用。
    可选 JSON：{ \"model\": \"标签名\", \"node_id\": \"REGISTER 的 node_id\" }；node_id 仅在多节点持有同名模型时需指定。
    不传 model 则使用第一个在线节点上报的第一个模型名。
    """
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    nodes = resource_node_hub.snapshot_connected_nodes()
    if not nodes:
        return {"ok": False, "error": "暂无已连接的 Resource Node"}

    req_model = ""
    req_node = ""
    if isinstance(body, dict):
        if body.get("model") is not None:
            req_model = str(body.get("model") or "").strip()
        if body.get("node_id") is not None:
            req_node = str(body.get("node_id") or "").strip()

    chosen_model = req_model
    if not chosen_model:
        for n in nodes:
            models_list: List[Any] = n.get("models") or []
            for m in models_list:
                s = str(m).strip()
                if s:
                    chosen_model = s
                    break
            if chosen_model:
                break

    if not chosen_model:
        return {
            "ok": False,
            "error": "未指定模型且节点未上报任何模型名；请在 JSON body 中传 model，或确认 REGISTER 含模型列表",
        }

    timeout_sec = float(os.getenv("FLOPS_RESOURCE_NODE_PROXY_TIMEOUT_SEC", "300"))
    inner: Dict[str, Any] = {
        "model": chosen_model,
        "messages": _admin_connectivity_smoke_messages(),
        "stream": True,
    }
    forward = _sanitize_body_for_ollama_proxy(_normalize_ollama_chat_body(inner))

    try:
        reply, thinking_trace = await _collect_openai_chat_sse_reply_and_thinking(
            iter_chat_completion_sse_via_resource_node(
                method="POST",
                url_path="/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                body=forward,
                timeout_sec=min(timeout_sec, 120.0),
                route_by_ollama_model=forward.get("model"),
                route_node_id=req_node or None,
            )
        )
    except HTTPException as e:
        det = e.detail
        msg = det if isinstance(det, str) else str(det)  # pyright: ignore[reportUnnecessaryIsInstance] —— starlette 基类把 self.detail 收窄成 str，但 FastAPI 子类构造签名标 Any；late-bound 的 iter_chat_completion_sse_via_resource_node 完全可能抛非 str detail
        return {
            "ok": False,
            "model": chosen_model,
            "node_id": req_node or None,
            "error": msg,
            "stream": True,
        }
    except Exception as e:
        return {
            "ok": False,
            "model": chosen_model,
            "node_id": req_node or None,
            "error": str(e),
            "stream": True,
        }

    return {
        "ok": True,
        "model": chosen_model,
        "node_id": req_node or None,
        "reply": reply if reply else "(模型返回空内容)",
        "thinking": thinking_trace or None,
        "stream": True,
    }


@router.post("/api/admin/llm-gateway/test-chat")
async def admin_llm_gateway_test_chat(
    body: Optional[Dict[str, Any]] = Body(None),
    user_id: str = Depends(get_current_user_id),
):
    """
    管理员：进程内调用 OpenAI 兼容网关 ``POST /api/llm/v1/chat/completions``（路径与鉴权与 LiteLLM 一致）。
    使用 httpx.ASGITransport 避免单 worker 下 HTTP 回环自锁。
    请求体为一条 system + user「你好」的连通性用例，stream=true（SSE）；可选 JSON：{\"model\": \"openai/标签 或 裸标签\", \"node_id\": \"...\"}；多节点同名模型时可传 node_id 强制路由。不传 model 时用第一个在线节点上报的首个模型名。
    """
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    nodes = resource_node_hub.snapshot_connected_nodes()

    req_model_raw = ""
    req_node = ""
    if isinstance(body, dict):
        if body.get("model") is not None:
            req_model_raw = str(body.get("model") or "").strip()
        if body.get("node_id") is not None:
            req_node = str(body.get("node_id") or "").strip()

    chosen_ollama = ""
    if req_model_raw:
        if req_model_raw.startswith("openai/"):
            chosen_ollama = req_model_raw[len("openai/") :].strip()
        else:
            chosen_ollama = req_model_raw
    else:
        for n in nodes:
            models_list: List[Any] = n.get("models") or []
            for m in models_list:
                s = str(m).strip()
                if s:
                    chosen_ollama = s
                    break
            if chosen_ollama:
                break

    if not chosen_ollama:
        return {
            "ok": False,
            "error": "需要 JSON body 中指定 model（可与 LiteLLM 一致，如 openai/llama3.2 或裸标签），或存在已上报模型的 Resource Node",
        }

    if req_model_raw.startswith("openai/"):
        api_model = req_model_raw
    else:
        api_model = f"openai/{chosen_ollama}"

    payload: Dict[str, Any] = {
        "model": api_model,
        "messages": _admin_connectivity_smoke_messages(),
        "stream": True,
    }

    gateway_key = (os.getenv("FLOPS_RESOURCE_LLM_API_KEY") or "").strip()
    headers = {"Content-Type": "application/json"}
    if gateway_key:
        headers["Authorization"] = f"Bearer {gateway_key}"
    if req_node:
        headers[ROUTE_RESOURCE_NODE_ID_HEADER] = req_node

    path = "/api/llm/v1/chat/completions"
    # 旧版 httpx 的 ASGITransport 不支持 lifespan= 参数（Python 3.10 / 常见服务器环境）
    try:
        transport = httpx.ASGITransport(app=app, lifespan="off")  # pyright: ignore[reportCallIssue] —— 当前锁定的 httpx 版本签名没有 lifespan 参数，新版才有；try/except TypeError 就是为了兼容两边
    except TypeError:
        transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://flops-internal", timeout=120.0) as client:
        async with client.stream("POST", path, json=payload, headers=headers) as r:
            http_status = r.status_code
            if http_status >= 400:
                err_raw = await r.aread()
                try:
                    err_body = json.loads(err_raw.decode("utf-8"))
                except Exception:
                    err_body = err_raw.decode("utf-8", errors="replace")
                return {
                    "ok": False,
                    "http_status": http_status,
                    "path": path,
                    "model_sent": api_model,
                    "node_id": req_node or None,
                    "error": err_body,
                    "via": "asgi_in_process",
                    "stream": True,
                }
            reply, thinking_trace = await _collect_openai_chat_sse_reply_and_thinking(r.aiter_bytes())

    return {
        "ok": True,
        "http_status": http_status,
        "path": path,
        "model_sent": api_model,
        "node_id": req_node or None,
        "reply": reply if reply else "(模型返回空内容)",
        "thinking": thinking_trace or None,
        "via": "asgi_in_process",
        "stream": True,
    }


@router.post("/api/admin/llm-gateway/test-litellm")
async def admin_llm_gateway_test_litellm(
    body: Optional[Dict[str, Any]] = Body(None),
    user_id: str = Depends(get_current_user_id),
):
    """
    管理员：与主对话相同入口调用共享 ``LLMStreamClient.acompletion``（流式 stream=True、无 tools），验证路由/Key/api_base 等。
    消息为一条 system（简单身份）+ 一条 user；user 正文可由可选 message 指定，默认「你好」。
    可选 JSON：logical_model_id 或 model_id（如 ``flops/qwen2:0.5b``）；不传则用第一个在线节点上报模型拼成 ``flops/<tag>``。
    """
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    logical = ""
    if isinstance(body, dict):
        logical = str(body.get("logical_model_id") or body.get("model_id") or "").strip()

    if not logical:
        for n in resource_node_hub.snapshot_connected_nodes():
            models_list: List[Any] = n.get("models") or []
            for m in models_list:
                s = str(m).strip()
                if s:
                    logical = f"flops/{s}" if not s.startswith("flops/") else s
                    break
            if logical:
                break

    if not logical:
        return {
            "ok": False,
            "error": "请传 logical_model_id（如 flops/qwen2:0.5b）或存在已上报模型的 Resource Node",
        }

    user_text = "你好"
    if isinstance(body, dict) and body.get("message") is not None:
        t = str(body.get("message") or "").strip()
        if t:
            user_text = t

    _admin_check_model_owner(logical, user_id)
    try:
        # bare id（无 owner）且后台无此供应商 key 时，用发起测试的 admin 自配 BYOK key 兜底
        # （纯 BYOK 供应商如 zhipu-coding：不进官方订阅、后台不配 key，仍可被 admin 用自己的 key 测）
        _admin_uid = str(user.get("id") or user_id or "").strip()
        _lm_model, _lm_kw = _get_litellm_model_and_kwargs(logical, byok_fallback_user_id=_admin_uid)
    except Exception as exc:
        return {"ok": False, "error": f"解析模型参数失败: {safe_error(exc)}", "logical_model_id": logical}

    safe_kw = safe_parameters(_lm_kw)

    try:
        reply, thinking_trace = await _admin_litellm_stream_collect_reply_and_thinking(
            _lm_model,
            _admin_connectivity_smoke_messages(user_text),
            _lm_kw,
        )
    except Exception as exc:
        return {
            "ok": False,
            "logical_model_id": logical,
            "litellm_model": _lm_model,
            "litellm_kwargs_preview": safe_kw,
            "error": safe_error(exc),
            "via": "Flops LLMStreamClient.acompletion(stream=True)",
            "stream": True,
        }

    return {
        "ok": True,
        "logical_model_id": logical,
        "litellm_model": _lm_model,
        "litellm_kwargs_preview": safe_kw,
        "reply": reply if reply else "(空内容)",
        "thinking": thinking_trace or None,
        "via": "Flops LLMStreamClient.acompletion(stream=True)",
        "stream": True,
    }


async def _admin_vision_test_subject_litellm_with_llm_logs(
    *,
    vt_run_id: str,
    vision_test_kind: str,
    admin_user_id: str,
    model_logical: str,
    lm_model: str,
    lm_kw: Dict[str, Any],
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    simulate_full_agent_context: bool,
    save_llm_logs: bool = True,
    force_thinking_mode: Optional[str] = None,
    thinking_strength: Optional[str] = None,
    completion_evidence: Optional[Dict[str, Any]] = None,
    click_batch_id: Optional[str] = None,
) -> Tuple[str, str, float]:
    """
    管理端「被测」模型单次流式调用；默认在仓库 logs/llm_logs_raw/ 落盘（与 FLOPS_DEBUG_LLM_LOGS 无关），
    格式对齐主对话：*_stream.json（请求）、*_stream_usage.json（用量 + 聚合后的正文/thinking/finish_reason）。
    save_llm_logs=False 时跳过上述文件写入。
    """
    _cm_after_dash = _maybe_apply_dashscope_context_cache(messages, model_logical)
    dashscope_explicit_attempted = _cm_after_dash is not messages
    call_messages = wire_assistant_messages_for_model(model_logical, _cm_after_dash)
    call_messages = materialize_image_urls_as_base64_for_model(call_messages, model_logical)
    _tools_req = tools if tools else []
    _omit_tools_for_vision = not bool(_tools_req)

    if save_llm_logs:
        _write_llm_request_log(
            tag=f"admin_vision_test_{vision_test_kind}_{vt_run_id}_stream",
            force=True,
            subdir=click_batch_id,
            payload={
                "kind": "admin_vision_test_stream",
                "vision_test_kind": vision_test_kind,
                "vision_test_run_id": vt_run_id,
                "admin_user_id": admin_user_id,
                "model": model_logical,
                "litellm_model": lm_model,
                "messages": call_messages,
                "tools": _tools_req,
                "vision_step_omits_tools": _omit_tools_for_vision,
                "simulate_full_agent_context": simulate_full_agent_context,
                "stream": True,
                "context_cache": {
                    "dashscope_explicit_attempted": dashscope_explicit_attempted,
                    "note": "若为 true，表示已在 messages 中注入百炼显式 cache_control；"
                    "是否命中见同一步的 *_stream_usage 日志中的 cached_tokens。",
                },
            },
        )

    _stream_kw = dict(lm_kw)
    _stream_kw.update(stream_extra_kwargs_for_usage(model_logical))
    if thinking_strength is not None:
        _thinking_kw = thinking_kwargs_smart(model_logical, user_strength=thinking_strength)
    elif force_thinking_mode:
        _thinking_kw = thinking_kwargs_force(model_logical, force_thinking_mode)
    else:
        _thinking_kw = thinking_kwargs_for_model(model_logical)
    _completion_kw: Dict[str, Any] = {
        "model": lm_model,
        "messages": call_messages,
        "stream": True,
        **_stream_kw,
        **_thinking_kw,
    }
    # Kimi Code API 只接受 temperature=1，传其他值会报错；其余经统一出口
    # （GLM 系 temperature 区间为开区间 (0,1)，0 不可取 → 抬到 0.01）
    if not model_logical.startswith("kimicode/"):
        _completion_kw.update(_temperature_kwargs(lm_model, 0))
    if _tools_req:
        _completion_kw["tools"] = _tools_req

    call_start_ts = time.monotonic()
    result = ProbeCompletion()
    stream_error: Optional[str] = None
    try:
        await collect_completion(_llm_stream_client, result, **_completion_kw)
    except Exception as exc:
        stream_error = safe_error(exc, _completion_kw)
    subject_reply = result.accumulator.text.strip()
    thinking_trace = result.accumulator.reasoning.strip()
    thinking_seconds = result.thinking_seconds
    last_stream_usage_raw = result.usage
    last_step_usage = parse_usage_from_chunk_or_response({"usage": result.usage})
    stream_finish_reason = result.finish_reason
    if completion_evidence is not None:
        completion_evidence.update(result.reasoning_evidence)
        completion_evidence["finish_reason"] = stream_finish_reason

    # 兜底：部分代理的 Claude 转发会把 Anthropic 原生 thinking 块拍平成
    # 内联 <thinking>...</thinking> 文本塞回 content 流，reasoning 通道收不到东西，思考内容
    # 直接污染 subject_reply。这里检测并把它捞回 thinking 通道。
    # 命名空间分隔符兼容 ":"（标准）和 " "（部分代理实测变体）。
    _think_open_re = re.compile(r"<(?:antml[: ])?thinking>", flags=re.DOTALL)
    _think_pair_re = re.compile(
        r"<(?:antml[: ])?thinking>(.*?)</(?:antml[: ])?thinking>", flags=re.DOTALL
    )
    if not market_id_of(model_logical).startswith(("siwc/", "codex/")) and subject_reply and _think_open_re.search(subject_reply):
        inline_thinks = _think_pair_re.findall(subject_reply)
        # 无闭合标签时（流被截断 / 模型还没收尾），把 <(antml:)?thinking> 之后全视作未结束思考
        if not inline_thinks:
            m_open = _think_open_re.search(subject_reply)
            if m_open:
                inline_thinks = [subject_reply[m_open.end():]]
                subject_reply = subject_reply[: m_open.start()].strip()
        else:
            subject_reply = _think_pair_re.sub("", subject_reply).strip()
        _extracted = "\n\n".join(t.strip() for t in inline_thinks if t.strip())
        if _extracted:
            thinking_trace = (
                _extracted if not thinking_trace else thinking_trace + "\n\n" + _extracted
            )
            # thinking_seconds 没有更精细的时间戳——把整体耗时近似算作思考耗时（如果之前是 0）
            if thinking_seconds <= 0:
                thinking_seconds = max(time.monotonic() - call_start_ts, 0.0)

    _cache_stats = extract_context_cache_stats_from_usage(last_stream_usage_raw)
    _cache_effect = context_cache_effect_label(_cache_stats, dashscope_explicit_attempted)

    if save_llm_logs:
        _write_llm_request_log(
            tag=f"admin_vision_test_{vision_test_kind}_{vt_run_id}_stream_usage",
            force=True,
            subdir=click_batch_id,
            payload={
                "kind": "admin_vision_test_stream_usage",
                "vision_test_kind": vision_test_kind,
                "vision_test_run_id": vt_run_id,
                "admin_user_id": admin_user_id,
                "model": model_logical,
                "litellm_model": lm_model,
                "usage_tokens": last_step_usage,
                "response": {
                    "subject_reply": subject_reply if subject_reply else "(空内容)",
                    "thinking": thinking_trace or None,
                    "finish_reason": stream_finish_reason,
                    "tool_calls": result.tool_calls,
                    "reasoning_kind": "summary" if market_id_of(model_logical).startswith(("siwc/", "codex/")) else "reasoning",
                    "stream_error": stream_error,
                    "reasoning_evidence": result.reasoning_evidence,
                },
                "context_cache": {
                    "dashscope_explicit_attempted": dashscope_explicit_attempted,
                    "cached_tokens": _cache_stats.get("cached_tokens", 0),
                    "cache_creation_input_tokens": _cache_stats.get("cache_creation_input_tokens", 0),
                    "prompt_tokens_details": _cache_stats.get("prompt_tokens_details"),
                    "usage_present_in_stream": _cache_stats.get("usage_present", False),
                    "effect": _cache_effect,
                },
            },
        )

    if stream_error is not None:
        raise RuntimeError(stream_error)
    return subject_reply, thinking_trace, thinking_seconds


def _vision_test_source_block(user_id: str) -> Dict[str, Any]:
    """「查看源码」按钮要的一切：
      file / line / model_lines —— 静态模型表在本机仓库里的位置（model_config.static_catalog_source_locations）
      device_id / device_name / device_visible / device_online —— 本机执行端（只从 config.py 的
        SERVER_EXECUTOR_DEVICE_ID 读，没配就是空串：前端调 showDocument 时不传 deviceId）。
        visible/online 按**当前管理员**名下的执行端表判：id 不在他名下时客户端会静默忽略这个 deviceId、
        退回按标签页所在设备解析——那会打开错误机器上的目录选择框，所以前端据此把按钮禁用并提示。
    读不到位置（打包等）只影响定位，不抛。"""
    from agent.llm_system.model_config import static_catalog_source_locations

    loc: Dict[str, Any]
    try:
        loc = static_catalog_source_locations()
    except Exception:
        loc = {"file": "", "line": None, "model_lines": {}}
    device_id = str(SERVER_EXECUTOR_DEVICE_ID or "").strip()
    device_name = ""
    device_visible = False
    device_online = False
    if device_id:
        # visible = 注册在当前管理员名下（离线也算）；online 另看在线表
        try:
            raw = redis_client_user.get(f"local_executor:{user_id}:{device_id}") if redis_client_user else None
            if raw:
                device_visible = True
                payload = json.loads(raw)
                if isinstance(payload, dict):
                    device_name = str(cast(Dict[str, Any], payload).get("device_name") or "").strip()
        except Exception:
            pass
        if device_visible:
            try:
                device_online = any(
                    str(ex.get("device_id") or "").strip() == device_id for ex in _list_online_local_executors(user_id)
                )
            except Exception:
                device_online = False
    return {
        "file": loc.get("file") or "",
        "line": loc.get("line"),
        "model_lines": loc.get("model_lines") or {},
        "device_id": device_id,
        "device_name": device_name,
        "device_visible": device_visible,
        "device_online": device_online,
    }


def _admin_subscription_catalog(user_id: str) -> Dict[str, str]:
    return {label: mid for label, mid in build_user_catalog_map(user_id).items()
            if split_owner(mid)[0] == user_id and market_id_of(mid).startswith(("siwc/", "codex/"))}


def _admin_check_model_owner(model_id: str, user_id: str) -> None:
    owner, market = split_owner(model_id)
    if owner is not None and owner not in (user_id, OFFICIAL_OWNER):
        raise HTTPException(status_code=403, detail="Cannot use another user's model credentials")
    if market.startswith(("siwc/", "codex/")) and (owner != user_id or model_id not in _admin_subscription_catalog(user_id).values()):
        raise HTTPException(status_code=403, detail="Subscription model is not connected for this administrator")


@router.post("/api/admin/vision-test/context-windows/refresh")
async def admin_refresh_context_windows(
    request: Dict[str, Any] = Body(...), user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """Query an existing provider directory, never call a completion or use another owner."""
    raw_user = redis_client_user.get(f"user:{user_id}")
    if not raw_user:
        raise HTTPException(status_code=404, detail="User not found")
    if json.loads(raw_user).get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    # Account selection is always the authenticated administrator. No delegated owner input.
    if set(request) != {"provider"} or request.get("provider") != "siwc":
        raise HTTPException(status_code=400, detail="请选择已接入的供应商目录渠道；不接受指定其他账号")
    try:
        return await asyncio.to_thread(refresh_platform_context_windows, user_id)
    except siwc_tokens.SiwcAuthExpired as exc:
        raise HTTPException(status_code=401, detail="ChatGPT 授权不可用，请在设置中重新连接；旧平台记录已保留") from exc
    except Exception as exc:
        # Upstream exception bodies can echo OAuth data. Never send them to the page/log.
        logger.warning("Platform context directory query failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="供应商目录查询失败；旧平台记录已保留，请稍后重试") from exc


@router.get("/api/admin/vision-test/catalog")
async def admin_vision_test_catalog(user_id: str = Depends(get_current_user_id)):
    """管理员：能力测试模型清单（静态 + 在线 flops + 当前管理员的 SIWC/Codex）及当前测试图、裁判模型。"""
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    catalog = dict(build_all_models_catalog_map())
    for label, mid in _admin_subscription_catalog(user_id).items():
        base_label = label
        n = 2
        while label in catalog:
            label = f"{base_label} ({n})"
            n += 1
        catalog[label] = mid
    catalog = filter_ui_hidden_models(catalog)
    # 按 model_id 排序，使同一供应商（id 前缀）在列表中相邻；次键 label 仅作稳定排序
    sorted_entries = sorted(
        catalog.items(),
        key=lambda x: (market_id_of(str(x[1])).lower(), str(x[0]).lower()),
    )

    def _sync_build_vision_catalog_models() -> List[Dict[str, Any]]:
        from agent.llm_system import model_runtime_params as mrp

        mids = [mid for _, mid in sorted_entries]
        use_batched_caps = _get_model_vision_capabilities is _default_get_model_vision_capabilities
        caps_by_market = get_model_vision_capabilities_batch(mids) if use_batched_caps else None
        use_batched_platform = get_platform_context_record is _default_get_platform_context_record
        platform_by_market = get_platform_context_records_batch(mids) if use_batched_platform else None
        runtime_params_by_market = mrp.get_model_runtime_params_batch(mids)

        out_models: List[Dict[str, Any]] = []
        for lab, mid in sorted_entries:
            market = market_id_of((mid or "").strip())
            if caps_by_market is not None:
                caps = caps_by_market[market]
            else:
                caps = _get_model_vision_capabilities(mid)
            if platform_by_market is not None:
                raw_pcw = platform_by_market.get(market_id_of(mid))
                pcw_rec = dict(raw_pcw) if raw_pcw is not None else None
            else:
                pcw_rec = get_platform_context_record(mid)
            iu = caps["image_understanding"]
            tr = caps["text_reading"]
            th = caps["thinking"]
            ta = caps["thinking_adaptive"]
            td = caps["thinking_disabled"]
            bt = caps["basic_text"]
            out_models.append(
                {
                    "label": lab,
                    "model_id": mid,
                    "platform_context_window": pcw_rec,
                    "context_window_info": model_context_window_info(
                        mid,
                        runtime_params_map=runtime_params_by_market,
                        platform_records_map=platform_by_market,
                    ),
                    "supports_image_understanding": bool(iu.get("supports")),
                    "image_understanding_updated_at": iu.get("updated_at"),
                    "image_understanding_last_run_id": iu.get("last_run_id"),
                    "supports_text_reading": bool(tr.get("supports")),
                    "text_reading_updated_at": tr.get("updated_at"),
                    "text_reading_last_run_id": tr.get("last_run_id"),
                    "supports_thinking": bool(th.get("supports")),
                    "thinking_updated_at": th.get("updated_at"),
                    "thinking_last_run_id": th.get("last_run_id"),
                    "thinking_evidence": th.get("evidence"),
                    "supports_thinking_adaptive": bool(ta.get("supports")),
                    "thinking_adaptive_updated_at": ta.get("updated_at"),
                    "thinking_adaptive_last_run_id": ta.get("last_run_id"),
                    "thinking_adaptive_unsupported": bool(ta.get("unsupported")),
                    "supports_thinking_disabled": bool(td.get("supports")),
                    "thinking_disabled_updated_at": td.get("updated_at"),
                    "thinking_disabled_last_run_id": td.get("last_run_id"),
                    "supports_basic_text": bool(bt.get("supports")),
                    "basic_text_updated_at": bt.get("updated_at"),
                    "basic_text_last_run_id": bt.get("last_run_id"),
                    # 本 (供应商, 模型) 在 thinking 维度可下发的强度档；前端 hover 思考图标时显示。
                    "supported_thinking_strengths": supported_strengths_for_model(mid),
                }
            )
        return out_models

    models = await asyncio.to_thread(_sync_build_vision_catalog_models)
    return {
        "models": models,
        "context_window_default_info": default_context_window_info(),
        "context_window_query_channels": [{
            "provider": "siwc", "label": "ChatGPT OAuth",
            "connected": bool(siwc_tokens.get_public_status(user_id).get("connected")),
        }],
        # 「查看源码」：静态模型表在本机仓库里的位置 + 本机执行端。前端在 Flops 内建浏览器里据此调
        # window.flops.showDocument 把文件在 Cocoder 打开（见 FlopsDesktop/docs/cobrowser-web-api.md）。
        "source": _vision_test_source_block(user_id),
        "image_url": FLOPS_ADMIN_VISION_TEST_IMAGE_URL,
        "text_reading_image_url": FLOPS_ADMIN_VISION_TEST_TEXT_READING_IMAGE_URL,
        "judge_model_logical": FLOPS_VISION_TEST_JUDGE_MODEL,
        "user_prompt": FLOPS_VISION_TEST_USER_PROMPT,
        "text_reading_user_prompt": FLOPS_VISION_TEST_TEXT_READING_USER_PROMPT,
        "thinking_user_prompt": FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT,
        "thinking_easy_user_prompt": FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT,
        "thinking_hard_user_prompt": FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT,
        "basic_text_user_prompt": FLOPS_VISION_TEST_BASIC_TEXT_USER_PROMPT,
        "image_understanding_note": "未在 Redis 中记录过的分项视为不支持。完成对应测试（且未 skip_judge）后写入 flops:model_image_understanding（JSON：image_understanding / text_reading / thinking / thinking_adaptive / thinking_disabled / basic_text）。",
        "run_body_options": {
            "test_kind": "image_understanding | text_reading | thinking | thinking_adaptive | thinking_disabled | basic_text（SIWC/Codex thinking 单跑既有难题，以非空官方摘要或上游 encrypted_content 为证据；不支持 adaptive 则跳过。其它渠道 thinking_adaptive 跑易题+难题双调用，难题 reasoning ≥ 300 字且正文非空 = 支持 thinking；在此前提下 易题 < 300 字 OR 难题 ≥ 易题 × 5 = 支持 adaptive；两项一起持久化）",
            "simulate_full_agent_context": "bool，true 时注入与主对话相同的长 system + 当前管理员记忆/SOUL，并附带全量「已打开」工具包对应的 tools（用于复现 vision+tools 问题）",
            "save_llm_logs": "bool，默认 true；false 时不写入 logs/llm_logs_raw/admin_vision_test_*（仍返回 vision_test_run_id）",
        },
        "llm_logs_note": "落盘文件名含 vision_test_kind 与 run_id，例如 admin_vision_test_image_understanding_<run>_stream*.json；与 FLOPS_DEBUG_LLM_LOGS 无关。",
    }


@router.get("/api/admin/vision-test/row-state")
async def admin_vision_test_row_state(user_id: str = Depends(get_current_user_id)):
    """管理员：拿所有模型的最新一次完整测试详情（subject_reply / thinking / subcalls / judge 等）。

    与 catalog 中的 supports 布尔不同——这里是给 UI 摊开"上次跑的样子"用的，跨浏览器共享。
    数据形态：{ models: { <model_id>: { status:"done", basic:{...}, image:{...}, text:{...},
    thinkingBoth:{...}, thinkingDisabled:{...} } } }
    """
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    own_subscriptions = set(_admin_subscription_catalog(user_id).values())
    models: Dict[str, Any] = {}
    for mid, state in _load_all_admin_vision_row_states().items():
        if split_owner(mid)[0] not in (None, user_id, OFFICIAL_OWNER):
            continue
        if market_id_of(mid).startswith(("siwc/", "codex/")):
            if mid not in own_subscriptions:
                continue
            if "adaptive" not in supported_strengths_for_model(mid):
                state = {**state, "thinkingBoth": {"status": "done", "data": {
                    "ok": True, "model_id": mid, "vision_test_kind": "thinking_adaptive",
                    "pass": None, "unsupported": True,
                    "reason": "目录未声明 adaptive 档位，不支持（跳过）；普通思考单独验证。",
                }}}
        models[mid] = state
    return {"models": models}


@router.post("/api/admin/vision-test/run")
async def admin_vision_test_run(
    body: Optional[Dict[str, Any]] = Body(None),
    user_id: str = Depends(get_current_user_id),
):
    """endpoint 薄包装：跑测试拿 out，再把 out 写到 row state hash（跨浏览器共享详情）。

    实际业务都在 _admin_vision_test_run_impl 里——拆出来纯粹是为了集中"成功后必写 row state"，
    避免每个 return 点手动加调用容易漏。
    """
    out = await _admin_vision_test_run_impl(body=body, user_id=user_id)
    mid = out.get("model_id")
    tk = out.get("vision_test_kind")
    # "前置错误"分支不含这俩字段（解析失败 / 上下文构造失败），不写 row state。
    if mid and tk:
        _persist_admin_vision_row_state_branch(mid, tk, out)
    return out


async def _admin_vision_test_run_impl(
    body: Optional[Dict[str, Any]],
    user_id: str,
) -> Dict[str, Any]:
    """
    管理员：对指定 logical model_id 跑一次看图任务（OpenAI 式 image_url），
    再用裁判模型（FLOPS_VISION_TEST_JUDGE_MODEL）对被测回复打分。
    body: { "model_id", "test_kind": image_understanding | text_reading, "skip_judge", ... }
    """
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")

    b = body if isinstance(body, dict) else {}
    model_logical = str(b.get("model_id") or "").strip()
    if not model_logical:
        raise HTTPException(status_code=400, detail="model_id is required")
    _admin_check_model_owner(model_logical, user_id)
    test_kind = str(b.get("test_kind") or "image_understanding").strip()
    if test_kind not in _VISION_TEST_KINDS:
        raise HTTPException(
            status_code=400,
            detail="test_kind must be image_understanding / text_reading / thinking / thinking_adaptive / thinking_disabled / basic_text",
        )
    is_summary_subscription = market_id_of(model_logical).startswith(("siwc/", "codex/"))
    if test_kind == "thinking" and not is_summary_subscription:
        # Ordinary channels retain their existing two-prompt thinking/adaptive test.
        test_kind = "thinking_adaptive"
    thinking_strength: Optional[str] = None
    skip_judge = bool(b.get("skip_judge"))
    simulate_full = bool(b.get("simulate_full_agent_context") or b.get("simulate_agent_context"))
    _save_raw = b.get("save_llm_logs")
    save_llm_logs = True if _save_raw is None else bool(_save_raw)
    vt_run_id = uuid.uuid4().hex[:16]
    # "一次点击"批次 id：前端按 <safe_model>_<YYYYMMDDHHMM> 生成，6 个分项共用，落到同名子目录。
    # 缺省时退化为按 model + 分钟时间戳服务端拼一个（也能合并这一分钟内同模型的请求）。
    _raw_batch = str(b.get("click_batch_id") or "").strip()
    if _raw_batch:
        click_batch_id = _raw_batch
    else:
        _safe_model = re.sub(r"[^a-zA-Z0-9._-]+", "_", model_logical).strip("_") or "model"
        click_batch_id = f"{_safe_model}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M')}"

    if is_summary_subscription and test_kind in ("thinking_adaptive", "thinking_disabled"):
        mode = "adaptive" if test_kind == "thinking_adaptive" else "disabled"
        if mode not in supported_strengths_for_model(model_logical):
            return {
                "ok": True, "model_id": model_logical, "vision_test_kind": test_kind,
                "vision_test_run_id": vt_run_id, "pass": None, "judge": None,
                "unsupported": True,
                "reason": f"目录未声明 {mode} 档位，不支持（跳过）；普通思考单独验证。",
                **_vision_capability_skip_response(test_kind, f"unsupported_thinking_mode: {mode}"),
            }

    if is_summary_subscription and test_kind == "thinking":
        declared = supported_strengths_for_model(model_logical)
        thinking_strength = next((e for e in ("high", "medium", "low", "minimal", "xhigh", "max") if e in declared), None)
        if thinking_strength is None:
            return {
                "ok": True, "model_id": model_logical, "vision_test_kind": test_kind,
                "vision_test_run_id": vt_run_id, "pass": None, "judge": None,
                "unsupported": True, "reason": "目录未声明可用的正 reasoning effort，跳过本次验证。",
                **_vision_capability_skip_response(test_kind, "unsupported_thinking_mode: positive effort"),
            }

    if test_kind == "thinking":
        image_url = ""
        user_prompt = FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT
        rubric = ""
        cap_branch = "thinking"
        judge_goal = ""
    elif test_kind == "text_reading":
        image_url = FLOPS_ADMIN_VISION_TEST_TEXT_READING_IMAGE_URL
        user_prompt = FLOPS_VISION_TEST_TEXT_READING_USER_PROMPT
        rubric = FLOPS_VISION_TEST_TEXT_READING_RUBRIC
        cap_branch = "text_reading"
        judge_goal = "请判断被测模型是否合格（被测回复是否覆盖基准中的全部 7 条记录且金额等数字正确）。"
    elif test_kind == "thinking_adaptive":
        # 其它渠道保留既有易题 + 难题双调用与 300 字 / 5 倍判据。
        # 两个能力同一个测试推断，分别持久化到 supports_thinking / supports_thinking_adaptive。
        image_url = ""
        user_prompt = FLOPS_VISION_TEST_THINKING_USER_PROMPT
        rubric = ""
        cap_branch = "thinking_adaptive"
        judge_goal = ""
    elif test_kind == "thinking_disabled":
        # 强制下发该供应商的「关思考」信号；判定反转 = reasoning_content 为空且 subject_reply 非空
        image_url = ""
        user_prompt = FLOPS_VISION_TEST_THINKING_USER_PROMPT
        rubric = ""
        cap_branch = "thinking_disabled"
        judge_goal = ""
    elif test_kind == "basic_text":
        # 基本文字输出：无图、无裁判；判定 = subject_reply 非空。仅证明「测过」。
        image_url = ""
        user_prompt = FLOPS_VISION_TEST_BASIC_TEXT_USER_PROMPT
        rubric = ""
        cap_branch = "basic_text"
        judge_goal = ""
    else:
        image_url = FLOPS_ADMIN_VISION_TEST_IMAGE_URL
        user_prompt = FLOPS_VISION_TEST_USER_PROMPT
        rubric = FLOPS_VISION_TEST_RUBRIC
        cap_branch = "image_understanding"
        judge_goal = "请判断被测模型是否合格（是否真的利用了图像信息）。"

    try:
        # bare id 且后台无此供应商 key 时，用发起测试的 admin 自配 BYOK key 兜底（同 test-litellm；
        # 纯 BYOK 供应商 zhipu-coding 等：不进官方订阅、后台不配 key，仍可被 admin 用自己的 key 测）
        lm_model, lm_kw = _get_litellm_model_and_kwargs(
            model_logical,
            byok_fallback_user_id=str(user.get("id") or user_id or "").strip(),
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": f"解析模型参数失败: {safe_error(exc)}",
            "model_id": model_logical,
            "vision_test_kind": test_kind,
            **_vision_capability_skip_response(test_kind, "model_resolve_failed"),
        }

    safe_kw = safe_parameters(lm_kw)
    tools_for_llm: Optional[List[Dict[str, Any]]] = None
    agent_meta: Optional[Dict[str, Any]] = None
    admin_uid = str(user.get("id") or user_id or "").strip()

    def _build_msgs_for_prompt(p: str) -> Optional[List[Dict[str, Any]]]:
        nonlocal tools_for_llm, agent_meta
        if simulate_full:
            try:
                _msgs, tools_for_llm, agent_meta = _build_admin_vision_test_full_agent_like_messages_and_tools(
                    admin_uid, image_url, p
                )
                return _msgs
            except Exception:  # noqa: BLE001
                return None
        return _admin_vision_test_multimodal_messages(image_url, p)

    msgs = _build_msgs_for_prompt(user_prompt)
    if msgs is None:
        return {
            "ok": False,
            "error": "组装主对话式上下文失败",
            "model_id": model_logical,
            "simulate_full_agent_context": True,
            "vision_test_run_id": vt_run_id,
            "vision_test_kind": test_kind,
            "image_url": image_url,
            **_vision_capability_skip_response(test_kind, "context_build_failed"),
        }

    # thinking 拆分：强制下发指定模式的 thinking 配置（覆盖默认 thinking_kwargs_for_model）
    force_thinking_mode: Optional[str] = None
    if test_kind == "thinking_adaptive":
        force_thinking_mode = "adaptive"
    elif test_kind == "thinking_disabled":
        force_thinking_mode = "disabled"

    # 给前端展示用的 thinking 参数预览（与实际下发到 litellm 的一致）。
    if thinking_strength is not None:
        thinking_kw_preview = thinking_kwargs_smart(model_logical, user_strength=thinking_strength)
    elif force_thinking_mode:
        thinking_kw_preview = thinking_kwargs_force(model_logical, force_thinking_mode)
    else:
        thinking_kw_preview = thinking_kwargs_for_model(model_logical)

    # 主对话与能力测试共用同一份 proxy 分配规则（详见 agent.llm_system.proxy_config）。
    # thinking_adaptive 走双题模式（易题 + 难题）——两次 API call 并行发起，各自有独立 run_id。
    # 此外，对于"显式支持 adaptive 参数"的模型，再附加一次 medium effort 难题调用作为参考——
    # 不参与 pass/fail 判定，仅供详情对比（看模型在显式中等强度下思考多少字、耗时多少）。
    adaptive_easy_reply = ""
    adaptive_easy_thinking = ""
    adaptive_easy_seconds = 0.0
    adaptive_hard_reply = ""
    adaptive_hard_thinking = ""
    adaptive_hard_seconds = 0.0
    medium_ref_reply = ""
    medium_ref_thinking = ""
    medium_ref_seconds = 0.0
    medium_ref_run_id = ""
    do_medium_ref = False
    thinking_seconds = 0.0
    adaptive_easy_run_id = ""
    adaptive_hard_run_id = ""
    completion_evidence: Dict[str, Any] = {}
    try:
        with llm_proxy_env_for_model(model_logical):
            if test_kind == "thinking_adaptive":
                easy_msgs = _build_msgs_for_prompt(FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT)
                hard_msgs = _build_msgs_for_prompt(FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT)
                if easy_msgs is None or hard_msgs is None:
                    raise RuntimeError("组装双题上下文失败")
                adaptive_easy_run_id = vt_run_id + "_easy"
                adaptive_hard_run_id = vt_run_id + "_hard"
                # 显式 adaptive 模型才跑参考调用——其它模型的 adaptive 是 fallback 到 medium，
                # 那就相当于和参考调用本身重复了。
                do_medium_ref = "adaptive" in supported_strengths_for_model(model_logical)
                if do_medium_ref:
                    medium_ref_run_id = vt_run_id + "_medium_ref"
                # 并行：所有调用同时发起，避免串行累加等待时间
                easy_task = _admin_vision_test_subject_litellm_with_llm_logs(
                    vt_run_id=adaptive_easy_run_id,
                    vision_test_kind="thinking_adaptive_easy",
                    admin_user_id=admin_uid,
                    model_logical=model_logical,
                    lm_model=lm_model,
                    lm_kw=lm_kw,
                    messages=easy_msgs,
                    tools=tools_for_llm,
                    simulate_full_agent_context=simulate_full,
                    save_llm_logs=save_llm_logs,
                    force_thinking_mode="adaptive",
                    click_batch_id=click_batch_id,
                )
                hard_task = _admin_vision_test_subject_litellm_with_llm_logs(
                    vt_run_id=adaptive_hard_run_id,
                    vision_test_kind="thinking_adaptive_hard",
                    admin_user_id=admin_uid,
                    model_logical=model_logical,
                    lm_model=lm_model,
                    lm_kw=lm_kw,
                    messages=hard_msgs,
                    tools=tools_for_llm,
                    simulate_full_agent_context=simulate_full,
                    save_llm_logs=save_llm_logs,
                    force_thinking_mode="adaptive",
                    click_batch_id=click_batch_id,
                )
                tasks = [easy_task, hard_task]
                if do_medium_ref:
                    tasks.append(
                        _admin_vision_test_subject_litellm_with_llm_logs(
                            vt_run_id=medium_ref_run_id,
                            vision_test_kind="thinking_adaptive_medium_ref",
                            admin_user_id=admin_uid,
                            model_logical=model_logical,
                            lm_model=lm_model,
                            lm_kw=lm_kw,
                            messages=hard_msgs,
                            tools=tools_for_llm,
                            simulate_full_agent_context=simulate_full,
                            save_llm_logs=save_llm_logs,
                            force_thinking_mode="effort_medium",
                            click_batch_id=click_batch_id,
                        )
                    )
                _results = await asyncio.gather(*tasks)
                (
                    adaptive_easy_reply,
                    adaptive_easy_thinking,
                    adaptive_easy_seconds,
                ) = _results[0]
                (
                    adaptive_hard_reply,
                    adaptive_hard_thinking,
                    adaptive_hard_seconds,
                ) = _results[1]
                if do_medium_ref and len(_results) >= 3:
                    (
                        medium_ref_reply,
                        medium_ref_thinking,
                        medium_ref_seconds,
                    ) = _results[2]
                # 仍拼一份 subject_reply / thinking 摘要（兼容旧字段），但前端会优先用 subcalls 结构展示
                subject_reply = (
                    f"【易题 · {FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT}】\n{adaptive_easy_reply or '(空)'}\n\n"
                    f"【难题 · 见任务说明】\n{adaptive_hard_reply or '(空)'}"
                )
                thinking_trace = (
                    f"【易题 thinking】{adaptive_easy_thinking or '(无)'}\n\n"
                    f"【难题 thinking】{adaptive_hard_thinking or '(无)'}"
                )
            else:
                subject_reply, thinking_trace, thinking_seconds = await _admin_vision_test_subject_litellm_with_llm_logs(
                    vt_run_id=vt_run_id,
                    vision_test_kind=test_kind,
                    admin_user_id=admin_uid,
                    model_logical=model_logical,
                    lm_model=lm_model,
                    lm_kw=lm_kw,
                    messages=msgs,
                    tools=tools_for_llm,
                    simulate_full_agent_context=simulate_full,
                    save_llm_logs=save_llm_logs,
                    force_thinking_mode=force_thinking_mode,
                    thinking_strength=thinking_strength,
                    completion_evidence=completion_evidence,
                    click_batch_id=click_batch_id,
                )
    except Exception as exc:
        # thinking_disabled 测试的特例：上游 4xx 显式声明 reasoning 强制开启（如 OpenRouter
        # "Reasoning is mandatory for this endpoint and cannot be disabled."、DeepSeek/部分
        # o-series 类似措辞）—— 这本身就是"关不掉思考"的有效结论，应持久化为
        # supports_thinking_disabled = False，而不是当基础设施失败放掉。
        _exc_lower = safe_error(exc).lower()
        _mandatory_thinking = any(p in _exc_lower for p in (
            "reasoning is mandatory",
            "reasoning cannot be disabled",
            "thinking cannot be disabled",
            "reasoning is required",
            "thinking is required",
            "cannot disable reasoning",
            "cannot disable thinking",
        ))
        # 图像类测试上游 4xx 显式声明"该模型不支持图像输入"（如 OpenRouter
        # "No endpoints found that support image input"）—— 这是 image_understanding /
        # text_reading 的有效结论：模型不支持图像，应持久化为 supports=False。
        _no_image_support = any(p in _exc_lower for p in (
            "no endpoints found that support image input",
            "image input not supported",
            "image input is not supported",
            "does not support image",
            "model does not support images",
            "image_url is not supported",
        ))
        if test_kind in ("image_understanding", "text_reading") and _no_image_support:
            _flat = _persist_vision_capability(
                model_logical, test_kind, False, vision_test_run_id=vt_run_id
            )
            return {
                "ok": True,
                "model_id": model_logical,
                "litellm_model": lm_model,
                "litellm_kwargs_preview": safe_kw,
                "thinking_kwargs": thinking_kw_preview,
                "via": "Flops LLMStreamClient.acompletion vision (stream=True)",
                "simulate_full_agent_context": simulate_full,
                "agent_context_meta": agent_meta,
                "tools_in_request": len(tools_for_llm) if tools_for_llm else 0,
                "vision_test_run_id": vt_run_id,
                "vision_test_kind": test_kind,
                "image_url": image_url,
                "llm_logs_saved": save_llm_logs,
                "subject_reply": "(空内容)",
                "thinking": None,
                "thinking_seconds": 0.0,
                "pass": False,
                "judge": {
                    "pass": False,
                    "reason": f"[{test_kind}] 上游声明不支持图像输入：{safe_error(exc)[:240]}",
                    "judge_litellm_model": "built-in (upstream-rejected image input)",
                },
                "upstream_no_image_support": True,
                "error": safe_error(exc),
                **_vision_capability_ok_response(test_kind, _flat),
            }
        if test_kind == "thinking_disabled" and _mandatory_thinking:
            _flat = _persist_vision_capability(
                model_logical, "thinking_disabled", False, vision_test_run_id=vt_run_id
            )
            return {
                "ok": True,
                "model_id": model_logical,
                "litellm_model": lm_model,
                "litellm_kwargs_preview": safe_kw,
                "thinking_kwargs": thinking_kw_preview,
                "via": "Flops LLMStreamClient.acompletion vision (stream=True)",
                "simulate_full_agent_context": simulate_full,
                "agent_context_meta": agent_meta,
                "tools_in_request": len(tools_for_llm) if tools_for_llm else 0,
                "vision_test_run_id": vt_run_id,
                "vision_test_kind": test_kind,
                "image_url": image_url,
                "llm_logs_saved": save_llm_logs,
                "subject_reply": "(空内容)",
                "thinking": None,
                "thinking_seconds": 0.0,
                "pass": False,
                "judge": {
                    "pass": False,
                    "reason": f"[disabled] 上游显式拒绝关闭思考：{safe_error(exc)[:240]}",
                    "judge_litellm_model": "built-in (upstream-mandated reasoning)",
                },
                "upstream_thinking_mandatory": True,
                "error": safe_error(exc),
                **_vision_capability_ok_response(test_kind, _flat),
            }
        # 基础设施级失败（403 region-locked / 5xx / 网络错误 / litellm.UnsupportedParamsError 等）：
        # 不更新 Redis 中的能力画像——「能不能调通」与「具不具备能力」是两回事。
        return {
            "ok": False,
            "model_id": model_logical,
            "litellm_model": lm_model,
            "litellm_kwargs_preview": safe_kw,
            "error": safe_error(exc),
            "via": "Flops LLMStreamClient.acompletion vision (stream=True)",
            "simulate_full_agent_context": simulate_full,
            "agent_context_meta": agent_meta,
            "tools_in_request": len(tools_for_llm) if tools_for_llm else 0,
            "vision_test_run_id": vt_run_id,
            "vision_test_kind": test_kind,
            "image_url": image_url,
            "llm_logs_saved": save_llm_logs,
            **_vision_capability_skip_response(test_kind, f"call_failed: {safe_error(exc)[:160]}"),
        }

    _n_tools = len(tools_for_llm) if tools_for_llm else 0
    out: Dict[str, Any] = {
        "ok": True,
        "vision_test_run_id": vt_run_id,
        "vision_test_kind": test_kind,
        "llm_logs_saved": save_llm_logs,
        "model_id": model_logical,
        "litellm_model": lm_model,
        "litellm_kwargs_preview": safe_kw,
        "thinking_kwargs": thinking_kw_preview,
        "user_prompt": user_prompt,
        "click_batch_id": click_batch_id,
        "image_url": image_url,
        "subject_reply": subject_reply if subject_reply else "(空内容)",
        "thinking": thinking_trace or None,
        "reasoning_kind": "summary" if market_id_of(model_logical).startswith(("siwc/", "codex/")) else "reasoning",
        "thinking_seconds": round(thinking_seconds, 2),
        "reasoning_evidence": {k: v for k, v in completion_evidence.items() if k != "finish_reason"},
        "finish_reason": completion_evidence.get("finish_reason"),
        "simulate_full_agent_context": simulate_full,
        "agent_context_meta": agent_meta,
        "tools_in_request": _n_tools,
        "via": (
            f"Flops LLMStreamClient.acompletion vision (stream=True, full_agent_context, tools={_n_tools})"
            if simulate_full
            else "Flops LLMStreamClient.acompletion vision (stream=True, no tools)"
        ),
    }
    if test_kind == "thinking_adaptive":
        out["adaptive_subcalls"] = [
            {
                "label": "易题",
                "prompt": FLOPS_VISION_TEST_THINKING_EASY_USER_PROMPT,
                "vision_test_run_id": adaptive_easy_run_id,
                "reply": adaptive_easy_reply or "",
                "thinking": adaptive_easy_thinking or "",
                "thinking_seconds": round(adaptive_easy_seconds, 2),
            },
            {
                "label": "难题",
                "prompt": FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT,
                "vision_test_run_id": adaptive_hard_run_id,
                "reply": adaptive_hard_reply or "",
                "thinking": adaptive_hard_thinking or "",
                "thinking_seconds": round(adaptive_hard_seconds, 2),
            },
        ]
        if do_medium_ref:
            # 中等强度参考：显式 adaptive 模型的额外一次 medium effort 难题调用。
            # 仅供详情查看（思考字数 / 耗时与 adaptive 模式对比），不参与 pass 判定。
            out["adaptive_subcalls"].append(
                {
                    "label": "中等强度参考（不参与判定）",
                    "prompt": FLOPS_VISION_TEST_THINKING_HARD_USER_PROMPT,
                    "vision_test_run_id": medium_ref_run_id,
                    "reply": medium_ref_reply or "",
                    "thinking": medium_ref_thinking or "",
                    "thinking_seconds": round(medium_ref_seconds, 2),
                    "reference_only": True,
                }
            )

    if skip_judge:
        out["pass"] = None
        out["judge"] = None
        out.update(_vision_capability_skip_response(test_kind, "skip_judge"))
        return out

    if test_kind == "thinking":
        evidence = out["reasoning_evidence"]
        summary_chars = int(evidence.get("reasoning_summary_chars", 0))
        encrypted_chars = int(evidence.get("encrypted_content_chars", 0))
        ok = bool(thinking_strength and (summary_chars > 0 or encrypted_chars > 0))
        out["pass"] = ok
        out["judge"] = {
            "pass": ok,
            "reason": (
                f"目录支持 {thinking_strength}；正常完成，返回思考摘要 {summary_chars} 字符 / 上游加密推理 {encrypted_chars} 字符。"
                "非空摘要或加密内容满足普通思考验证；摘要不等于隐藏推理全文。"
                if ok else
                "本次正常完成，但未观测到非空思考摘要或上游 encrypted_content，证据不足，未通过本次验证；不代表模型没有思考。"
            ),
            "judge_litellm_model": "built-in (subscription reasoning evidence)",
        }
        flat = _persist_vision_capability(
            model_logical, "thinking", ok, vision_test_run_id=vt_run_id, evidence=evidence,
        )
        out.update(_vision_capability_ok_response(test_kind, flat))
        return out

    # 上游可达但产出彻底为空（既无正文也无思考）：当作基础设施问题，不更新能力画像。
    # 例外：thinking_disabled 的"无正文"是一个真信号（关思考被拒），由该分支自己判定。
    if test_kind == "thinking_adaptive":
        _adaptive_all_empty = not any([
            (adaptive_easy_reply or "").strip(),
            (adaptive_easy_thinking or "").strip(),
            (adaptive_hard_reply or "").strip(),
            (adaptive_hard_thinking or "").strip(),
        ])
        if _adaptive_all_empty:
            out["pass"] = None
            out["judge"] = None
            out.update(_vision_capability_skip_response(test_kind, "empty_response"))
            return out
    elif (
        test_kind != "thinking_disabled"
        and not (subject_reply or "").strip()
        and not (thinking_trace or "").strip()
    ):
        out["pass"] = None
        out["judge"] = None
        out.update(_vision_capability_skip_response(test_kind, "empty_response"))
        return out

    # thinking_adaptive：双题判定 —— 同一组数据同时推断两个能力：
    #   - thinking         = 难题 reasoning ≥ 300 字 AND 难题正文非空（光想没出答案 = 此能力不可用）
    #   - thinking_adaptive = thinking AND（易题 < 300 字 OR 难题 ≥ 易题 × 5）
    #     两支或：要么"你好"时懂得节制，要么基线略高但难题按比例展开——都算真自适应。
    # 两项都持久化到 Redis；前端两个 tab 共用本次返回的 subcalls 数据，pass 各自显示。
    if test_kind == "thinking_adaptive":
        easy_len = len((adaptive_easy_thinking or "").strip())
        hard_len = len((adaptive_hard_thinking or "").strip())
        hard_reply_len = len((adaptive_hard_reply or "").strip())
        # 难题门槛与易题上限同为 300：实测发现 479 字已经能完整跑下来逻辑题，500 太严。
        # 同值不形成模糊地带——易题用 "<" 严格小于、难题用 ">=" 大于等于，覆盖完整数轴。
        _HARD_MIN_CHARS = 300
        _EASY_MAX_CHARS = 300
        # adaptive 第二支：基线略高但比例展开——易题 ≥ 300 也能算自适应，只要难题 / 易题 ≥ 该倍数。
        # 实测见过 easy≈500 / hard≈5000 的模型，确实是真自适应，只是 reasoning 基线偏高。
        _ADAPTIVE_RATIO = 5
        # 难题既要想得够、又要出得了正文——只思考不给答案的模型对调用方等于不可用。
        thinking_thought_ok = hard_len >= _HARD_MIN_CHARS
        thinking_replied = hard_reply_len > 0
        thinking_ok = thinking_thought_ok and thinking_replied
        # adaptive_ok 在 thinking_ok 前提下，再满足两支之一：
        #   1) 易题 < 300：对"你好"懂得节制
        #   2) 易题 ≥ 300 但难题 ≥ 易题 × 5：基线略高，难题仍按比例展开，也算真自适应
        easy_short_ok = easy_len < _EASY_MAX_CHARS
        ratio_ok = easy_len > 0 and hard_len >= easy_len * _ADAPTIVE_RATIO
        adaptive_ok = thinking_ok and (easy_short_ok or ratio_ok)
        if thinking_ok:
            thinking_reason = (
                f"难题想了 {hard_len} 字（≥ {_HARD_MIN_CHARS}）且产出正文 {hard_reply_len} 字 → "
                "支持 thinking"
            )
        elif not thinking_thought_ok:
            thinking_reason = (
                f"难题只想了 {hard_len} 字（< {_HARD_MIN_CHARS}）→ 模型未真的进入思考，"
                "本次视为不支持 thinking"
            )
        else:
            # 想够了但没出正文：对调用方不可用——视作此能力不支持。
            thinking_reason = (
                f"难题想了 {hard_len} 字但未产出正文 → 模型只思考不给答案，"
                "调用方拿不到结果，本次视为不支持 thinking"
            )
        if adaptive_ok:
            if easy_short_ok:
                adaptive_reason = (
                    f"易题仅 {easy_len} 字（< {_EASY_MAX_CHARS}）· 难题 {hard_len} 字 → "
                    "对简单问题懂得节制，是真自适应"
                )
            else:
                adaptive_reason = (
                    f"易题 {easy_len} 字 · 难题 {hard_len} 字（≥ 易题 × {_ADAPTIVE_RATIO}）→ "
                    "基线偏高但难题按比例展开，仍算真自适应"
                )
        elif not thinking_ok:
            adaptive_reason = thinking_reason + "，因此 adaptive 自然不成立"
        else:
            adaptive_reason = (
                f"易题想了 {easy_len} 字（≥ {_EASY_MAX_CHARS}）· 难题 {hard_len} 字"
                f"（< 易题 × {_ADAPTIVE_RATIO}）→ 对'你好'仍重思考且难题未按比例展开，"
                "疑似 always-on，不是真自适应"
            )
        # 主响应的 pass 沿用 thinking_adaptive 的 cap 判定（adaptive_ok）
        out["pass"] = adaptive_ok
        out["pass_thinking"] = thinking_ok
        out["judge"] = {
            "pass": adaptive_ok,
            "reason": adaptive_reason,
            "judge_litellm_model": "built-in (no judge, 2-prompt criteria)",
        }
        out["judge_thinking"] = {
            "pass": thinking_ok,
            "reason": thinking_reason,
            "judge_litellm_model": "built-in (no judge, hard ≥ 300)",
        }
        # 同一份测试数据双持久化
        _persist_vision_capability(
            model_logical, "thinking", thinking_ok, vision_test_run_id=vt_run_id
        )
        _flat = _persist_vision_capability(
            model_logical, "thinking_adaptive", adaptive_ok, vision_test_run_id=vt_run_id
        )
        out.update(_vision_capability_ok_response(test_kind, _flat))
        # 前端要把这一次结果同时回填到「思考」与「自适应思考」两 tab，
        # 所以也把 thinking 的 supports / updated_at / last_run_id 一并扁平化暴露。
        try:
            _flat_th = {
                "supports_thinking": thinking_ok,
                "thinking_updated_at": _flat.get("thinking_adaptive_updated_at"),
                "thinking_last_run_id": _flat.get("thinking_adaptive_last_run_id"),
            }
            out.update(_flat_th)
        except Exception:
            pass
        return out

    # thinking_disabled：判定反转—reasoning_content 为空 AND subject_reply 非空 = pass
    if test_kind == "thinking_disabled":
        encrypted_chars = int(completion_evidence.get("encrypted_content_chars", 0)) if is_summary_subscription else 0
        has_thinking = bool((thinking_trace or "").strip()) or encrypted_chars > 0
        has_reply = bool((subject_reply or "").strip())
        ok = (not has_thinking) and has_reply
        if not has_reply:
            reason = "[disabled] subject_reply 为空，关思考请求可能被供应商拒绝"
        elif has_thinking:
            reason = f"[disabled] 仍输出了 {len(thinking_trace or '')} 字符思考内容 / {encrypted_chars} 字符上游加密推理，未通过关闭验证"
        else:
            reason = (
                f"[disabled] 目录支持 none，正常完成且未观测到摘要或上游加密推理；输出 {len(subject_reply or '')} 字符正文"
                if is_summary_subscription else f"[disabled] 已成功关闭思考，仅输出 {len(subject_reply or '')} 字符正文"
            )
        out["pass"] = ok
        out["judge"] = {
            "pass": ok,
            "reason": reason,
            "judge_litellm_model": "built-in (no judge)",
        }
        _flat = _persist_vision_capability(
            model_logical, cap_branch, ok, vision_test_run_id=vt_run_id
        )
        out.update(_vision_capability_ok_response(test_kind, _flat))
        return out

    # basic_text 分支不走 LLM 裁判：纯检测 subject_reply 是否非空（证明「测过」）
    if test_kind == "basic_text":
        has_text = bool((subject_reply or "").strip())
        out["pass"] = has_text
        out["judge"] = {
            "pass": has_text,
            "reason": (
                f"模型产出了 {len(subject_reply or '')} 字符的文本"
                if has_text
                else "模型未产出任何文本"
            ),
            "judge_litellm_model": "built-in (no judge)",
        }
        _flat = _persist_vision_capability(
            model_logical, cap_branch, has_text, vision_test_run_id=vt_run_id
        )
        out.update(_vision_capability_ok_response(test_kind, _flat))
        return out

    # text_reading 走硬规则判定：基准 7 条记录固定，不再依赖 LLM 判官（实测 qwen-plus
    # 会把"顺序可乱 / 时间未完全显示 / 区块为 12 月"等 rubric 前置条件理解错，判 pass=false
    # 但 reason 自己又写"应为 true"，自相矛盾）。
    if test_kind == "text_reading":
        judge = _judge_text_reading_hardcoded(subject_reply or "")
        out["judge"] = judge
        out["pass"] = bool(judge.get("pass"))
        _flat = _persist_vision_capability(
            model_logical, cap_branch, out["pass"], vision_test_run_id=vt_run_id
        )
        out.update(_vision_capability_ok_response(test_kind, _flat))
        return out

    try:
        judge = await _admin_run_vision_test_judge(
            subject_reply or "",
            user_prompt,
            rubric,
            judge_goal=judge_goal,
            click_batch_id=click_batch_id if save_llm_logs else None,
            judge_run_id=vt_run_id,
            test_kind=test_kind,
            admin_user_id=admin_uid,
        )
    except Exception as exc:
        out["judge_error"] = safe_error(exc)
        out["judge"] = None
        out["ok"] = False
        out["pass"] = None
        out.update(_vision_capability_skip_response(test_kind, "judge_failed"))
        return out

    out["judge"] = judge
    out["pass"] = bool(judge.get("pass"))
    _flat = _persist_vision_capability(
        model_logical, cap_branch, out["pass"], vision_test_run_id=vt_run_id
    )
    out.update(_vision_capability_ok_response(test_kind, _flat))
    return out


@router.get("/api/admin/messages")
async def get_all_messages(
    filter_column: Optional[str] = None,
    filter_value: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1),
    user_id: str = Depends(get_current_user_id)
):
    """管理员接口：分页获取消息列表（仅限管理员），支持筛选。响应恒为分页对象，不会返回整表数组。"""
    def _sync_load_messages():
        # 检查用户是否是管理员（user entity 仍在 Redis）
        ukey = f"user:{user_id}"
        if not redis_client_user.exists(ukey):
            raise HTTPException(status_code=404, detail="User not found")
        user = json.loads(redis_client_user.get(ukey))
        if user.get("id") not in ADMIN_USER_IDS:
            raise HTTPException(status_code=403, detail="Access denied. Admin only.")

        # 走 SQLite via HybridStore：迭代 conv 列表 → 每条 conv 拉消息 → 拍扁
        all_messages: List[Dict[str, Any]] = []
        page_cursor = 1
        while True:
            batch = hybrid_store.list_all_conversations(page=page_cursor, page_size=500)
            if not batch:
                break
            for conv in batch:
                cid = conv["id"]
                uid_conv = conv["user_id"]
                messages = hybrid_store.get_conv_messages(cid)
                for index, msg in enumerate(messages):
                    all_messages.append({
                        "id": f"{cid}-{index}",
                        "conversation_id": cid,
                        "user_id": uid_conv,
                        "index": index,
                        "role": msg.get("role", ""),
                        "content": msg.get("content", ""),
                        "tool_calls": msg.get("tool_calls"),
                    })
            if len(batch) < 500:
                break
            page_cursor += 1

        # 应用筛选
        if filter_column and filter_value:
            all_messages = [
                msg for msg in all_messages
                if str(msg.get(filter_column, "")).lower().find(str(filter_value).lower()) != -1
            ]

        # 按对话ID和索引排序（与原 admin 视图口径一致）
        all_messages.sort(key=lambda x: (x["conversation_id"], x["index"]))
        return _admin_paginated_response(all_messages, page, page_size)

    # 最重的 admin 端点：~100k 条消息全量拉到内存再过滤排序，必须线程池跑
    return await asyncio.to_thread(_sync_load_messages)


def _format_message_metadata_for_llm_export(meta: Dict[str, Any]) -> str:
    """与在线模型/压缩估算共用投影，排除 Ref 密文和读取错误状态。"""
    from agent.conversation_system.message_metadata import format_message_metadata

    return format_message_metadata(meta)


@router.get("/api/admin/conversation-llm-history-export")
async def admin_conversation_llm_history_export(
    conversation_id: str = Query(..., min_length=1, description="对话 ID（与侧栏会话 id 相同）"),
    export_mode: str = Query(
        "expanded",
        description="`expanded`：全量展开为 wire，不含上下文摘要；`llm_projection`：与在线 chat 一致（含 build_llm_messages_with_context_projection）。",
    ),
    user_id: str = Depends(get_current_user_id),
):
    """
    管理员：导出经与 chat 相同「读页/搜索/终端」条处理后的 history 段。

    - `expanded`（默认）：expand_canonical_to_llm_messages 全量，不触发摘要压缩投影。
    - `llm_projection`：与主对话 build_llm_messages_with_context_projection 一致（含 active 摘要 + 尾部）。

    主 system（技能包、执行端、记忆、导航等）在每次请求中动态计算，不写入本 JSON，见 export_note。
    """
    # 纯输入校验先做：404 优先于线程切换，避免无谓 thread roundtrip
    if export_mode not in ("expanded", "llm_projection"):
        raise HTTPException(
            status_code=400,
            detail="export_mode must be 'expanded' or 'llm_projection'",
        )

    def _sync_export():
        ukey = f"user:{user_id}"
        if not redis_client_user.exists(ukey):
            raise HTTPException(status_code=404, detail="User not found")
        user = json.loads(redis_client_user.get(ukey))
        if user.get("id") not in ADMIN_USER_IDS:
            raise HTTPException(status_code=403, detail="Access denied. Admin only.")

        cid = str(conversation_id).strip()
        # SQLite is canonical for conv→user mapping; O(1) PK lookup replaces
        # the legacy KEYS conversation:* + N×load_merged_conversation scan.
        # (Conv must already exist in SQLite — admins can re-run migration
        # if exporting a very recently-created conv.)
        conv_meta = hybrid_store.get_conversation(cid)
        if conv_meta is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        owner_uid = str(conv_meta.get("user_id") or "").strip()
        if not owner_uid:
            raise HTTPException(status_code=500, detail="Conversation missing user_id")

        conversation = hybrid_store.load_merged_conversation(
            redis_client_user, owner_uid, cid
        )
        if not conversation:
            raise HTTPException(status_code=404, detail="Conversation not found")

        if export_mode == "expanded":
            messages = list(conversation.get("messages") or [])
            llm_messages = expand_canonical_to_llm_messages(
                messages,
                format_metadata=_format_message_metadata_for_llm_export,
                grade=False,
            )
            export_note = (
                "expand_canonical_to_llm_messages 全量展开 + 与 chat 相同的读页/搜索/终端工具条处理；"
                "无上下文压缩摘要。不含每步 acompletion 前由 build_chat_system_prompt_content 拼出的主 system。"
            )
        else:
            conv_work = copy.deepcopy(conversation)
            messages = list(conv_work.get("messages") or [])
            # system / tools schema 的尺寸读 run 落库的纯数字投影快照（system 唯一定义在 Runner，
            # 这里不再另拼一套估长）；从未跑过 run 的对话取 0。
            _snap = conv_work.get("context_projection_snapshot")
            _snap = cast(Dict[str, Any], _snap) if isinstance(_snap, dict) else {}
            _primary_cc = int(_snap.get("primary_system_l1_chars") or 0)
            _tools_cc = int(_snap.get("tools_schema_l1_chars") or 0)
            llm_messages = build_llm_messages_with_context_projection(
                messages,
                conv_work,
                format_metadata=_format_message_metadata_for_llm_export,
                primary_system_l1_chars=_primary_cc,
                tools_schema_l1_chars=_tools_cc,
                model_id=get_conversation_model(owner_uid, conv_work),
            )
            export_note = (
                "与主对话中 build_llm_messages_with_context_projection + 读页/搜索/终端工具条处理一致（含 active 摘要时含摘要 system）；"
                "不含每步 acompletion 前由 build_chat_system_prompt_content 拼出的主 system（随模型/工具/会话而变）。"
            )

        wire_messages = build_llm_messages_with_read_pages_stripped(llm_messages)
        wire_messages = tool_calls_name_first_in_messages(wire_messages)

        return {
            "conversation_id": conversation.get("id") or cid,
            "user_id": owner_uid,
            "export_mode": export_mode,
            "export_how": build_admin_llm_export_how(export_mode),
            "messages": wire_messages,
            "export_note": export_note,
        }

    return await asyncio.to_thread(_sync_export)


@router.get("/api/admin/context-compress")
async def admin_list_context_compress(
    filter_column: Optional[str] = None,
    filter_value: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1),
    user_id: str = Depends(get_current_user_id),
):
    """管理员：列出存在上下文压缩归档或 active 指针的对话（分页、可筛选）。"""
    def _sync_load_cc_list():
        ukey = f"user:{user_id}"
        if not redis_client_user.exists(ukey):
            raise HTTPException(status_code=404, detail="User not found")
        user = json.loads(redis_client_user.get(ukey))
        if user.get("id") not in ADMIN_USER_IDS:
            raise HTTPException(status_code=403, detail="Access denied. Admin only.")

        rows: List[Dict[str, Any]] = []
        page_cursor = 1
        while True:
            batch = hybrid_store.list_all_conversations(page=page_cursor, page_size=500)
            if not batch:
                break
            for conv in batch:
                cid = conv["id"]
                summaries = hybrid_store.list_conv_compactions(cid)
                active_id = conv.get("active_context_summary_id")
                if not summaries and not active_id:
                    continue
                active: Optional[Dict[str, Any]] = None
                if isinstance(active_id, str):
                    for s in summaries:
                        if s.get("id") == active_id:
                            active = s
                            break
                rows.append({
                    "id": cid,
                    "user_id": conv["user_id"],
                    "title": conv.get("title") or "",
                    "updated_at": _iso_str(conv.get("updated_at")),
                    "message_count": int(conv.get("message_count") or 0),
                    "active_context_summary_id": active_id,
                    "covers_exclusive_end": active.get("covers_exclusive_end") if active else None,
                    "active_created_at": _iso_str(active.get("created_at")) if active else None,
                    "archive_count": len(summaries),
                })
            if len(batch) < 500:
                break
            page_cursor += 1

        if filter_column and filter_value:
            fv = str(filter_value).lower()
            rows = [
                r
                for r in rows
                if str(r.get(filter_column, "")).lower().find(fv) != -1
            ]
        rows.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
        return _admin_paginated_response(rows, page, page_size)

    # SQLite scan + N×list_conv_compactions 仍丢线程池
    return await asyncio.to_thread(_sync_load_cc_list)


@router.get("/api/admin/context-compress/detail")
async def admin_context_compress_detail(
    conv_user_id: str = Query(..., description="对话所属用户 ID"),
    conversation_id: str = Query(..., description="对话 ID"),
    user_id: str = Depends(get_current_user_id),
):
    """管理员：返回指定对话的完整 context_summaries（含正文）与当前 active。"""
    def _sync_load_cc_detail():
        ukey = f"user:{user_id}"
        if not redis_client_user.exists(ukey):
            raise HTTPException(status_code=404, detail="User not found")
        user = json.loads(redis_client_user.get(ukey))
        if user.get("id") not in ADMIN_USER_IDS:
            raise HTTPException(status_code=403, detail="Access denied. Admin only.")

        try:
            conv_data = hybrid_store.load_merged_conversation(
                redis_client_user, conv_user_id, conversation_id
            )
        except Exception:
            conv_data = None
        if not conv_data:
            raise HTTPException(status_code=404, detail="Conversation not found")

        summaries: Any = conv_data.get("context_summaries") or []
        if not isinstance(summaries, list):
            summaries = []
        summaries = cast(List[Any], summaries)

        # compaction.created_at 仍是 float epoch；为兼容旧前端转成 ISO 字符串
        def _iso_compaction_created_at(s: Any) -> Any:
            if isinstance(s, dict):
                s = cast(Dict[str, Any], s)
                return {**s, "created_at": _iso_str(s.get("created_at"))}
            return s

        summaries = [_iso_compaction_created_at(s) for s in summaries]

        return {
            "conversation_id": conv_data.get("id"),
            "user_id": conv_data.get("user_id"),
            "title": conv_data.get("title") or "",
            "active_context_summary_id": conv_data.get("active_context_summary_id"),
            "context_summaries": summaries,
            "compress_enabled_runtime": context_compress_enabled(),
        }

    return await asyncio.to_thread(_sync_load_cc_detail)


@router.get("/api/admin/tts/voices")
async def admin_list_tts_voices(
    user_id: str = Depends(get_current_user_id),
) -> Dict[str, Any]:
    """管理员：返回当前服务端可用的豆包 TTS 音色目录与配置状态（只读，不修改用户偏好）。"""
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    payload = await asyncio.to_thread(build_voices_payload, user_id)
    return {
        **payload,
        "default_preview_text": DEFAULT_ADMIN_TTS_PREVIEW_TEXT,
        "max_preview_chars": MAX_ADMIN_TTS_PREVIEW_CHARS,
    }


@router.post("/api/admin/tts/preview")
async def admin_preview_tts_voice(
    body: Dict[str, Any] = Body(...),
    user_id: str = Depends(get_current_user_id),
) -> Response:
    """管理员：以指定音色执行一次真实豆包 TTS 试听合成（返回 WAV，绝不修改账号音色偏好）。"""
    if user_id not in ADMIN_USER_IDS:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    speaker = body.get("speaker")
    text = body.get("text", "")
    try:
        result = await synthesize_admin_tts_preview(
            speaker,
            text,
            uid=f"admin_preview_{user_id}",
        )
    except AdminTtsPreviewError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    return Response(
        content=result.wav_bytes,
        media_type="audio/wav",
        headers={
            "Cache-Control": "no-store",
            "X-TTS-Speaker": result.speaker,
            "X-TTS-Resource-Id": result.resource_id,
            "X-TTS-Sample-Rate": str(result.sample_rate),
            "X-TTS-Duration-Ms": str(result.duration_ms),
            "X-TTS-Elapsed-Ms": str(result.elapsed_ms),
            "X-TTS-Logid": result.logid,
        },
    )


@router.websocket("/api/ws/admin/tts/preview")
async def ws_admin_preview_tts_voice(websocket: WebSocket) -> None:
    """管理员真流式豆包 TTS 试听端点（边合成边推 s16le PCM 二进制帧，绝不修改账号音色偏好）。"""
    token = _ws_access_token(websocket) or ""
    user_id = None
    if token:
        try:
            user_id = _get_user_id_from_token(token, redis_client_user)  # pyright: ignore[reportArgumentType]
        except Exception:
            user_id = None
    if not user_id:
        await websocket.close(code=4401, reason="Missing or invalid access_token")
        return
    if user_id not in ADMIN_USER_IDS:
        await websocket.close(code=4403, reason="Access denied. Admin only.")
        return

    await websocket.accept()
    try:
        init_raw = await asyncio.wait_for(websocket.receive_text(), timeout=10.0)
        init_data = json.loads(init_raw)
    except (WebSocketDisconnect, asyncio.TimeoutError, Exception):
        try:
            await websocket.close(code=4400, reason="Missing preview request")
        except Exception:
            pass
        return

    if not isinstance(init_data, dict):
        try:
            await websocket.send_json({"type": "error", "status_code": 400, "detail": "Invalid preview payload"})
            await websocket.close()
        except Exception:
            pass
        return

    init_dict = cast(Dict[str, Any], init_data)
    speaker = init_dict.get("speaker")
    text = init_dict.get("text", "")

    cancelled = asyncio.Event()

    async def _watch_client() -> None:
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    cancelled.set()
                    return
                raw = msg.get("text")
                if not raw:
                    continue
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                if isinstance(data, dict) and cast(Dict[str, Any], data).get("type") == "cancel":
                    cancelled.set()
                    return
        except WebSocketDisconnect:
            cancelled.set()
        except Exception:
            cancelled.set()

    async def _stream_audio() -> None:
        try:
            async for ev in iter_admin_tts_preview_stream(
                speaker,
                text,
                uid=f"admin_preview_{user_id}",
            ):
                if cancelled.is_set():
                    return
                if ev.kind == "ready" and ev.meta:
                    await websocket.send_json({"type": "ready", **ev.meta})
                elif ev.kind == "audio" and ev.audio:
                    await websocket.send_bytes(ev.audio)
                elif ev.kind == "done" and ev.meta:
                    await websocket.send_json({"type": "done", **ev.meta})
        except AdminTtsPreviewError as exc:
            if not cancelled.is_set():
                try:
                    await websocket.send_json(
                        {"type": "error", "status_code": exc.status_code, **exc.to_payload()}
                    )
                except Exception:
                    pass
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            pass

    watcher = asyncio.create_task(_watch_client())
    streamer = asyncio.create_task(_stream_audio())
    try:
        _done, pending = await asyncio.wait(
            [watcher, streamer], return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
