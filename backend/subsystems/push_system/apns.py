"""
APNs（Apple Push Notification service）直连推送：

- 使用 .p8 token-based 认证，ES256 JWT；不依赖 firebase / apns2 等三方库。
- 通过 HTTP/2 直接 POST 到 api(.sandbox).push.apple.com/3/device/{token}。
- device token **不再独立存表**：注册时 merge 进该设备的独立 presence key `flops:presence:{user_id}:{device_id}`
  （JSON，含 apns_token/apns_env/apns_topic/apns_token_ts；见 routers/beacon.py），
  与该设备的 beacon 在线态同居一条记录。本模块的 token 存取（_save/_list/_delete）全部转调 beacon
  的 presence helper，push_event / remote_mic 的调用形态（[(token, meta)]）保持不变。

设备 token 跨环境不通用：Xcode debug 真机拿到的 token 只能发 sandbox；
TestFlight / App Store 装的只能发 production。所以登记时必须随附 env，
本模块按每条 token 自己的 env 路由 endpoint。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Coroutine, Dict, List, Optional, Tuple, cast

import httpx
import jwt as pyjwt  # PyJWT
from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse

from subsystems.presence_system import api as beacon

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike


logger = logging.getLogger(__name__)

# device token 现存于每设备独立 presence key（flops:presence:{user}:{device}，见 routers/beacon.py），本模块不再自持表。
# APNs 推送抑制门也读同一张设备级 presence 表（有在线 iOS 设备即视作前台可达，见 _has_online_ios_device）；
# 旧的用户级 flops:apns:presence（foreground/background 字符串）已废弃。
# 用户偏好 hash：field=kind (need_confirm|turn_done|turn_failed|remote_mic_invite)，value="0"/"1"
_REDIS_PREFS_HASH_PREFIX = "flops:apns:prefs:"
# 同一对话同一 kind 的去重
_REDIS_DEDUP_KEY_PREFIX = "flops:apns:dedup:"
# 全局每用户限速
_REDIS_RATE_KEY_PREFIX = "flops:apns:rate:"

# 偏好默认值（任意未显式写入 Redis 的 kind 都按下表回退）；本表同时是 push_event 的 kind 白名单
_PREFS_DEFAULTS: Dict[str, bool] = {
    "need_confirm": True,
    "turn_done": True,
    "turn_failed": True,
    "remote_mic_invite": True,  # 跨设备语音输入：电脑长按 mic 邀请手机收音（routers/remote_mic.py）
}

# 限速：每 60s 窗口内单用户最多多少条推送
_RATE_LIMIT_PER_MIN = 6

_APNS_HOSTS = {
    "sandbox": "api.sandbox.push.apple.com",
    "production": "api.push.apple.com",
}

# JWT 苹果建议有效期 < 1 小时；这里缓存 50 分钟自动续。
_JWT_TTL_SECONDS = 50 * 60


def _prefs_key(user_id: str) -> str:
    return f"{_REDIS_PREFS_HASH_PREFIX}{user_id}"


def _dedup_key(user_id: str, conversation_id: str, kind: str) -> str:
    cid = (conversation_id or "_").strip() or "_"
    return f"{_REDIS_DEDUP_KEY_PREFIX}{user_id}:{cid}:{kind}"


def _rate_key(user_id: str) -> str:
    return f"{_REDIS_RATE_KEY_PREFIX}{user_id}"


# ----------------------------- 配置读取 -----------------------------

class _ApnsConfig:
    auth_key_path: str
    key_id: str
    team_id: str
    bundle_id: str
    default_use_sandbox: bool

    def __init__(self) -> None:
        try:
            from config import (
                APNS_AUTH_KEY_PATH,
                APNS_KEY_ID,
                APNS_TEAM_ID,
                APNS_BUNDLE_ID,
            )
            self.auth_key_path = APNS_AUTH_KEY_PATH
            self.key_id = APNS_KEY_ID
            self.team_id = APNS_TEAM_ID
            self.bundle_id = APNS_BUNDLE_ID
        except Exception as e:
            raise RuntimeError(
                "config.py 缺少 APNS_AUTH_KEY_PATH / APNS_KEY_ID / APNS_TEAM_ID / APNS_BUNDLE_ID；"
                "请参考 config_sample.py 的 APNs 段补齐"
            ) from e
        try:
            from config import APNS_USE_SANDBOX
            self.default_use_sandbox = bool(APNS_USE_SANDBOX)
        except Exception:
            self.default_use_sandbox = True

        if not os.path.isfile(self.auth_key_path):
            raise RuntimeError(f"APNS_AUTH_KEY_PATH 不存在: {self.auth_key_path}")


_config_singleton: Optional[_ApnsConfig] = None


def _get_config() -> _ApnsConfig:
    global _config_singleton
    if _config_singleton is None:
        _config_singleton = _ApnsConfig()
    return _config_singleton


# ----------------------------- JWT 缓存 -----------------------------

_jwt_lock = threading.Lock()
_jwt_cache: Dict[str, Tuple[str, float]] = {}  # key_id -> (jwt, exp_epoch)


def _load_signing_key_pem(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _build_apns_jwt(cfg: _ApnsConfig, now_epoch: float) -> str:
    pem = _load_signing_key_pem(cfg.auth_key_path)
    headers: Dict[str, Any] = {"alg": "ES256", "kid": cfg.key_id}
    payload: Dict[str, Any] = {"iss": cfg.team_id, "iat": int(now_epoch)}
    token = pyjwt.encode(payload, pem, algorithm="ES256", headers=headers)
    if isinstance(token, bytes):
        token = token.decode("ascii")
    return token


def _get_apns_jwt(cfg: _ApnsConfig) -> str:
    now = time.time()
    with _jwt_lock:
        cached = _jwt_cache.get(cfg.key_id)
        if cached and cached[1] - now > 60:
            return cached[0]
        token = _build_apns_jwt(cfg, now)
        _jwt_cache[cfg.key_id] = (token, now + _JWT_TTL_SECONDS)
        return token


# ----------------------------- 发送 -----------------------------

# 全局 httpx HTTP/2 client（懒初始化）：避免每次推送都重新 TLS 握手
_client_lock = threading.Lock()
_async_client: Optional[httpx.AsyncClient] = None


def _get_async_client() -> httpx.AsyncClient:
    global _async_client
    if _async_client is None:
        with _client_lock:
            if _async_client is None:
                _async_client = httpx.AsyncClient(
                    http2=True,
                    timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
                    trust_env=False,  # APNs 直连可达；不读进程 proxy env，免被 Clash 泄漏污染
                )
    return _async_client


async def send_apns(
    *,
    device_token: str,
    env: str,
    title: str,
    body: str,
    payload_extra: Optional[Dict[str, Any]] = None,
    sound: Optional[str] = "default",
    badge: Optional[int] = None,
    push_type: str = "alert",  # alert | background | voip ...
    priority: int = 10,        # 10 立即送达；5 节能
    apns_topic: Optional[str] = None,  # 非空时覆盖 cfg.bundle_id 作 apns-topic
) -> Dict[str, Any]:
    """单条 APNs 推送。返回 {ok, status, apns_id, reason}。

    apple 返回 410 表示设备 token 失效（Unregistered），调用方建议清理。
    """
    if env not in _APNS_HOSTS:
        return {"ok": False, "status": 0, "apns_id": None, "reason": f"InvalidEnv:{env}"}

    cfg = _get_config()
    host = _APNS_HOSTS[env]
    url = f"https://{host}/3/device/{device_token}"

    aps: Dict[str, Any] = {"alert": {"title": title, "body": body}}
    if sound:
        aps["sound"] = sound
    if badge is not None:
        aps["badge"] = badge
    payload: Dict[str, Any] = {"aps": aps}
    if payload_extra:
        payload.update(payload_extra)

    headers: Dict[str, str] = {
        "authorization": f"bearer {_get_apns_jwt(cfg)}",
        "apns-topic": (apns_topic or "").strip() or cfg.bundle_id,
        "apns-push-type": push_type,
        "apns-priority": str(priority),
    }
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    try:
        client = _get_async_client()
        resp = await client.post(url, content=body_bytes, headers=headers)
    except Exception as e:
        return {"ok": False, "status": 0, "apns_id": None, "reason": f"NetworkError:{e}"}

    apns_id = resp.headers.get("apns-id")
    if resp.status_code == 200:
        return {"ok": True, "status": 200, "apns_id": apns_id, "reason": None}

    reason: Any = None
    try:
        reason = cast(Dict[str, Any], resp.json() or {}).get("reason")
    except Exception:
        reason = (resp.text or "").strip()[:200] or None
    return {
        "ok": False,
        "status": resp.status_code,
        "apns_id": apns_id,
        "reason": reason,
    }


# ----------------------------- Redis token 存取 -----------------------------

def _redis(app: FastAPI) -> "SyncRedisLike":
    """从 FastAPI app.state 取 redis_user；尚未初始化时抛 503。"""
    r: Any = getattr(app.state, "redis_user", None)
    if r is None:
        raise HTTPException(status_code=503, detail="redis_user not ready")
    return cast("SyncRedisLike", r)


def _list_user_tokens(r: "Optional[SyncRedisLike]", user_id: str) -> List[Tuple[str, Dict[str, Any]]]:
    """返回 [(token, meta), ...]，按 apns_token_ts 降序。**数据源为统一 presence 表**：每条带
    apns_token 的记录产出一条，meta 形态兼容旧字段（env/ts/topic/device_name/identifier_for_vendor/
    device_id），供 push_event / remote_mic 原样复用。list_known_devices 已顺手惰性剔除 30 天前的
    僵尸记录（连带其 token）。"""
    items: List[Tuple[str, Dict[str, Any]]] = []
    for rec in beacon.list_known_devices(r, user_id, None):
        token_hex = (rec.get("apns_token") or "").strip()
        if not token_hex:
            continue
        meta: Dict[str, Any] = {
            "env": rec.get("apns_env") or "",
            "ts": int(rec.get("apns_token_ts") or 0),
        }
        if rec.get("apns_topic"):
            meta["topic"] = rec["apns_topic"]
        if rec.get("device_name"):
            meta["device_name"] = rec["device_name"]
        if rec.get("identifier_for_vendor"):
            meta["identifier_for_vendor"] = rec["identifier_for_vendor"]
        if rec.get("device_id"):
            meta["device_id"] = rec["device_id"]
        items.append((token_hex, meta))
    items.sort(key=lambda kv: kv[1].get("ts", 0), reverse=True)
    return items


def _save_user_token(
    r: "Optional[SyncRedisLike]",
    user_id: str,
    *,
    device_token: str,
    env: str,
    device_name: Optional[str],
    ua: Optional[str],
    topic: Optional[str] = None,
    identifier_for_vendor: Optional[str] = None,
    device_id: Optional[str] = None,
) -> Dict[str, Any]:
    """把 APNs token merge 进该设备的 presence 记录（keyed by device_id）。只碰 apns_* 字段，不覆盖
    beacon 写的 presence 本体（见 beacon.merge_apns_fields）。

    device_id 由客户端随注册上报（beacon 设备身份 {platform}_{uuid}）；理论上现客户端都带，缺失时
    用 token 派生一个合成 ios_apns_<hash> 兜底，保证仍能落进统一表（去重/唤醒仍可用）。"""
    did = (device_id or "").strip()
    if not did:
        did = f"ios_apns_{hashlib.sha256(device_token.encode('utf-8')).hexdigest()[:16]}"
    beacon.merge_apns_fields(
        r, user_id, did,
        apns_token=device_token,
        apns_env=env,
        apns_topic=(topic or ""),
        device_name=(device_name or ""),
        identifier_for_vendor=(identifier_for_vendor or ""),
    )
    # 兼容旧返回形态（register 端点回给客户端）；ua 不再入库（presence 记录无此字段），仅原样回显。
    meta: Dict[str, Any] = {"env": env, "ts": int(time.time() * 1000), "device_id": did}
    if device_name:
        meta["device_name"] = device_name
    if ua:
        meta["ua"] = ua
    if topic:
        meta["topic"] = topic
    if identifier_for_vendor:
        meta["identifier_for_vendor"] = identifier_for_vendor
    return meta


def _delete_user_token(r: "Optional[SyncRedisLike]", user_id: str, device_token: str) -> int:
    """清掉某 token（410/Unregistered 时）—— 抹掉对应记录的 apns_* 字段，保留 presence 本体。"""
    return beacon.clear_apns_token(r, user_id, device_token)


# ----------------------------- presence gate / prefs -----------------------------

def _has_online_ios_device(r: "Optional[SyncRedisLike]", user_id: str) -> bool:
    """是否存在任意在线 iOS 设备（platform=ios 且 state=online）—— APNs 推送抑制门的判据。

    在线 iOS 设备 = app 正在前台可达（移动端只在可达时才 beacon 心跳，见 routers/beacon.py），
    此时走应用内通道即可，不必再拿 APNs 打扰。数据源是设备级 presence 表
    （flops:presence:{user}:*），取代旧的用户级 flops:apns:presence 前台/后台字符串。
    SCAN 出错时返回 False（宁可漏抑制多推一条，也不因 Redis 抖动漏推）。"""
    try:
        return bool(beacon.list_live_devices(r, user_id, {"ios"}))
    except Exception:
        return False


def _read_prefs(r: "SyncRedisLike", user_id: str) -> Dict[str, bool]:
    raw: Dict[Any, Any]
    try:
        raw = cast(Dict[Any, Any], r.hgetall(_prefs_key(user_id)) or {})
    except Exception:
        raw = {}
    out: Dict[str, bool] = dict(_PREFS_DEFAULTS)
    for k, v in raw.items():
        kk = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        vv = v.decode("utf-8") if isinstance(v, bytes) else str(v)
        if kk in _PREFS_DEFAULTS:
            out[kk] = (vv.strip() == "1")
    return out


def _write_prefs(r: "SyncRedisLike", user_id: str, prefs: Dict[str, Any]) -> Dict[str, bool]:
    """只接受白名单 kind；返回写入后的最终偏好快照。"""
    if not isinstance(prefs, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：prefs 来自客户端请求体
        return _read_prefs(r, user_id)
    mapping: Dict[str, str] = {}
    for k, v in prefs.items():
        if k not in _PREFS_DEFAULTS:
            continue
        mapping[k] = "1" if bool(v) else "0"
    if mapping:
        r.hset(_prefs_key(user_id), mapping=mapping)
    return _read_prefs(r, user_id)


# ----------------------------- 高层推送：push_event -----------------------------

def _increment_push_rate(r: "SyncRedisLike", key: str) -> int:
    count = int(r.incr(key) or 0)
    if count == 1:
        r.expire(key, 60)
    return count


async def push_event(
    redis_client: "Optional[SyncRedisLike]",
    user_id: str,
    *,
    kind: str,
    title: str,
    body: str,
    conversation_id: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
    dedup_ttl: int = 60,
    dedup_scope: Optional[str] = None,
    only_device_token: Optional[str] = None,
    bypass_presence_gate: bool = False,
) -> Dict[str, Any]:
    """统一推送入口；server.py 主流程用 asyncio.create_task 调它，绝不 await。
    （remote_mic 邀请例外：POST /invite 需要拿送达结果直接回给电脑端，同步 await。）

    依次判断：
    1. kind 在白名单内
    2. 用户偏好该 kind 未关闭
    3. 该用户没有在线 iOS 设备（有在线 iOS 设备=前台可达，不打扰；数据源为设备级 presence 表
       flops:presence:{user}:*，见 _has_online_ios_device）
       —— bypass_presence_gate=True 时跳过本条：beacon 定向唤醒已按**目标设备**在线态选好通道
       （见 routers/remote_mic.py），不该再被「本账户某台 iOS 在线」（可能是另一台设备）压掉。
    4. 同一去重域同一 kind 在 dedup_ttl 秒内未推过（去重域默认 conversation_id，
       dedup_scope 非空时用它 —— 邀请类按目标手机去重，不同手机互不影响）
    5. 全局每用户每分钟未超 _RATE_LIMIT_PER_MIN
    然后取该用户全部 device token 逐条 send_apns；only_device_token 非空时只发那一台。
    410/Unregistered 自动清理。
    返回 {"sent": N, "skipped": "<reason>"|None, "results": [...], "foreground": bool}；
    skipped ∈ unknown_kind|no_redis|pref_off|foreground|deduped|rate_limited|no_token。
    foreground=True 表示该用户有在线 iOS 设备（前台可达，APNs 被本函数压掉）：调用方据此改走
    应用内通道（remote_mic 邀请 tee 到 inbox SSE 弹确认卡片，见 routers/remote_mic.py）。
    """
    if kind not in _PREFS_DEFAULTS:
        return {"sent": 0, "skipped": "unknown_kind", "results": [], "foreground": False}
    if redis_client is None:
        return {"sent": 0, "skipped": "no_redis", "results": [], "foreground": False}

    # presence 先于 pref 读：pref 管的是「APNs 打扰」，而 foreground 信号还要供调用方
    # 决定应用内通道，不该被通知偏好一起关掉。foreground 语义 = 该用户有在线 iOS 设备。
    foreground = await asyncio.to_thread(_has_online_ios_device, redis_client, user_id)

    prefs = await asyncio.to_thread(_read_prefs, redis_client, user_id)
    if not prefs.get(kind, False):
        return {"sent": 0, "skipped": "pref_off", "results": [], "foreground": foreground}

    if foreground and not bypass_presence_gate:
        return {"sent": 0, "skipped": "foreground", "results": [], "foreground": True}

    dkey = _dedup_key(user_id, dedup_scope or conversation_id or "", kind)
    try:
        if not await asyncio.to_thread(redis_client.set, dkey, "1", nx=True, ex=max(5, int(dedup_ttl))):
            return {"sent": 0, "skipped": "deduped", "results": [], "foreground": foreground}
    except Exception as e:
        logger.warning("[apns] dedup setnx failed user=%s kind=%s: %s", user_id, kind, e)

    rkey = _rate_key(user_id)
    try:
        cnt = await asyncio.to_thread(_increment_push_rate, redis_client, rkey)
        if cnt > _RATE_LIMIT_PER_MIN:
            return {"sent": 0, "skipped": "rate_limited", "results": [], "foreground": foreground}
    except Exception as e:
        logger.warning("[apns] rate limit incr failed user=%s: %s", user_id, e)

    items = await asyncio.to_thread(_list_user_tokens, redis_client, user_id)
    if only_device_token is not None:
        items = [(t, m) for t, m in items if t == only_device_token]
    if not items:
        return {"sent": 0, "skipped": "no_token", "results": [], "foreground": foreground}

    payload_extra: Dict[str, Any] = {"kind": kind, "ts": int(time.time() * 1000)}
    if conversation_id:
        payload_extra["conversation_id"] = conversation_id
    if extra:
        for k, v in extra.items():
            if k in ("kind", "ts"):
                continue
            payload_extra[k] = v

    results: List[Dict[str, Any]] = []
    sent = 0
    for token_hex, meta in items:
        env = (meta.get("env") or "").strip().lower()
        if env not in ("sandbox", "production"):
            results.append({"token_short": token_hex[:8] + "…", "env": env or None, "ok": False, "reason": "InvalidStoredEnv"})
            continue
        r_send = await send_apns(
            device_token=token_hex,
            env=env,
            title=title,
            body=body,
            payload_extra=payload_extra,
            apns_topic=meta.get("topic"),
        )
        if r_send.get("status") == 410 or (r_send.get("reason") or "").lower() == "unregistered":
            await asyncio.to_thread(_delete_user_token, redis_client, user_id, token_hex)
            r_send["auto_removed"] = True
        if r_send.get("ok"):
            sent += 1
        results.append({
            "token_short": (token_hex[:8] + "…" + token_hex[-6:]) if len(token_hex) > 16 else token_hex,
            "env": env,
            **r_send,
        })

    logger.info(
        "[apns] push_event user=%s kind=%s conv=%s sent=%d/%d foreground=%s",
        user_id, kind, conversation_id or "-", sent, len(items), foreground,
    )
    return {"sent": sent, "skipped": None, "results": results, "foreground": foreground}


# ----------------------------- 路由注册 -----------------------------

def register_push_apns_routes(
    app: FastAPI,
    get_current_user_id: Callable[..., Awaitable[str]],
) -> None:
    """注册 /api/push/apns/* 路由；在 server.py 中调用一次。"""

    @app.post("/api/push/apns/register")
    async def api_apns_register(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        body: Dict[str, Any] = Body(...),
        user_id: str = Depends(get_current_user_id),
    ) -> Dict[str, Any]:
        device_token: str = (body.get("device_token") or "").strip()
        env: str = (body.get("env") or "").strip().lower()
        device_name: Optional[str] = body.get("device_name") or None
        ua: Optional[str] = body.get("ua") or None
        topic: Optional[str] = (body.get("topic") or "").strip() or None
        identifier_for_vendor: Optional[str] = (body.get("identifier_for_vendor") or "").strip() or None
        device_id: Optional[str] = (body.get("device_id") or "").strip() or None

        if not device_token or len(device_token) < 32:
            raise HTTPException(status_code=400, detail="invalid device_token")
        if env not in ("sandbox", "production"):
            raise HTTPException(status_code=400, detail="env must be 'sandbox' or 'production'")

        r = _redis(app)
        meta = await asyncio.to_thread(
            _save_user_token, r, user_id,
            device_token=device_token, env=env,
            device_name=device_name, ua=ua, topic=topic,
            identifier_for_vendor=identifier_for_vendor,
            device_id=device_id,
        )
        logger.info("[apns] registered user=%s env=%s token=%s...", user_id, env, device_token[:8])
        return {"ok": True, "meta": meta}

    @app.get("/api/push/apns/tokens")
    async def api_apns_tokens(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        user_id: str = Depends(get_current_user_id),
    ) -> Dict[str, Any]:
        r = _redis(app)
        items = await asyncio.to_thread(_list_user_tokens, r, user_id)
        return {
            "tokens": [
                {
                    "token": t,
                    "token_short": (t[:8] + "…" + t[-6:]) if len(t) > 16 else t,
                    **m,
                }
                for t, m in items
            ]
        }

    @app.get("/api/push/apns/prefs")
    async def api_apns_prefs_get(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        user_id: str = Depends(get_current_user_id),
    ) -> Dict[str, Any]:
        r = _redis(app)
        return {"prefs": await asyncio.to_thread(_read_prefs, r, user_id)}

    @app.put("/api/push/apns/prefs")
    async def api_apns_prefs_put(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        body: Dict[str, Any] = Body(...),
        user_id: str = Depends(get_current_user_id),
    ) -> Dict[str, Any]:
        r = _redis(app)
        prefs_in: Any = body.get("prefs") if isinstance(body, dict) else None  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御：请求体形状由客户端决定
        if not isinstance(prefs_in, dict):
            raise HTTPException(status_code=400, detail="body.prefs must be an object")
        return {"prefs": await asyncio.to_thread(_write_prefs, r, user_id, cast(Dict[str, Any], prefs_in))}

    @app.delete("/api/push/apns/tokens/{token}")
    async def api_apns_delete_token(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        token: str,
        user_id: str = Depends(get_current_user_id),
    ) -> Dict[str, Any]:
        r = _redis(app)
        n = await asyncio.to_thread(_delete_user_token, r, user_id, token)
        return {"ok": True, "removed": n}

    @app.post("/api/push/apns/debug")
    async def api_apns_debug(  # pyright: ignore[reportUnusedFunction] —— FastAPI 靠装饰器副作用注册，非直接调用
        body: Optional[Dict[str, Any]] = Body(default=None),
        user_id: str = Depends(get_current_user_id),
    ) -> Any:
        body = body or {}
        title: str = (body.get("title") or "Flops").strip() or "Flops"
        text: str = (body.get("body") or "调试推送 · 后台/锁屏应可见").strip()

        r = _redis(app)
        items = await asyncio.to_thread(_list_user_tokens, r, user_id)
        if not items:
            return JSONResponse(
                status_code=200,
                content={
                    "ok": False,
                    "reason": "NoTokenRegistered",
                    "results": [],
                },
            )

        results: List[Dict[str, Any]] = []
        for token_hex, meta in items:
            env = (meta.get("env") or "").strip().lower()
            if env not in ("sandbox", "production"):
                results.append({
                    "token_short": (token_hex[:8] + "…" + token_hex[-6:]),
                    "env": env or None,
                    "ok": False, "status": 0, "apns_id": None,
                    "reason": "InvalidStoredEnv",
                })
                continue
            r_send = await send_apns(
                device_token=token_hex,
                env=env,
                title=title,
                body=text,
                apns_topic=meta.get("topic"),
            )
            # 410 Unregistered → 自动清理失效 token，调用方下次登记可以发新 token
            if r_send.get("status") == 410 or (r_send.get("reason") or "").lower() == "unregistered":
                await asyncio.to_thread(_delete_user_token, r, user_id, token_hex)
                r_send["auto_removed"] = True
            results.append({
                "token_short": (token_hex[:8] + "…" + token_hex[-6:]),
                "env": env,
                **r_send,
            })

        any_ok = any(x.get("ok") for x in results)
        return {"ok": any_ok, "count": len(results), "results": results}


def spawn_push(coro: "Coroutine[Any, Any, Any]") -> None:
    """把 push_event 放到事件循环里跑，吞掉所有异常 — 推送失败绝不影响主对话流。
    不在事件循环时直接 close coro 防泄漏（理论不会发生）。原 server._spawn_apns_push。"""
    import asyncio as _asyncio
    import logging as _logging

    async def _wrap() -> None:
        try:
            await coro
        except Exception as _e:
            _logging.getLogger(__name__).warning("[apns] push_event task failed: %s", _e)
    try:
        _asyncio.create_task(_wrap())
    except RuntimeError:
        try:
            coro.close()
        except Exception:
            pass
