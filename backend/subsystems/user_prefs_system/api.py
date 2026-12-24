"""用户级 UI 偏好：布局偏好、「我的小应用」列表，跨设备同步。

GET/POST /api/user/layout-preferences
GET/PUT  /api/user/me/my-applets
"""
import asyncio
import json
from typing import Any, Callable, Dict, List, cast

from fastapi import APIRouter, Depends, HTTPException
from redis.exceptions import WatchError

from infra import redis_clients
from infra.time_policy import get_user_time_zone, set_user_time_zone
from subsystems.auth_system.current_user import get_current_user_id

router = APIRouter()


def _default_my_applets() -> Dict[str, Any]:
    return {"my_applets": []}


def _read_json_pref(
    r: Any, key: str, default_factory: Callable[[], Dict[str, Any]]
) -> Dict[str, Any]:
    """单次 GET 读取 JSON 偏好，消除 EXISTS+GET 双次 RTT 与竞态，保留缺键/坏 JSON/WRONGTYPE 默认值及连接错误语义。"""
    try:
        raw = r.get(key)
    except Exception as exc:
        if "WRONGTYPE" in str(exc):
            return default_factory()
        raise
    if raw is None:
        return default_factory()
    try:
        loaded: object = json.loads(raw)
    except Exception:
        return default_factory()
    return cast(Dict[str, Any], loaded) if isinstance(loaded, dict) else default_factory()


@router.get("/api/user/timezone")
async def get_current_user_time_zone(user_id: str = Depends(get_current_user_id)) -> Dict[str, str]:
    """Return the caller's persisted IANA timezone (Shanghai for legacy users)."""
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    time_zone = await asyncio.to_thread(get_user_time_zone, r, user_id)
    # Keep both spellings for existing JS clients and the FlowTask standalone API.
    return {"time_zone": time_zone, "timeZone": time_zone}


@router.put("/api/user/timezone")
@router.post("/api/user/timezone")
async def save_current_user_time_zone(
    body: Dict[str, Any], user_id: str = Depends(get_current_user_id)
) -> Dict[str, str]:
    """Set only the authenticated user's IANA timezone preference."""
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    supplied = body.get("time_zone", body.get("timeZone", body.get("timezone")))
    try:
        time_zone = set_user_time_zone(r, user_id, supplied)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"time_zone": time_zone, "timeZone": time_zone}


@router.get("/api/user/layout-preferences")
async def get_layout_preferences(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """获取当前用户的布局偏好（如工具测试页侧栏宽度），任意登录用户可用。"""
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    key = f"user_layout_preferences:{user_id}"
    return await asyncio.to_thread(_read_json_pref, r, key, dict)


_SLASH_RECENT_USAGE_KEY = "slash_menu_recent_usage"
_SLASH_RECENT_USAGE_MAX_ENTRIES = 120
_SLASH_RECENT_USAGE_MAX_KEY_LEN = 256


def _normalize_slash_recent_usage(raw: Any) -> Dict[str, int]:
    """Validate and bound account-level slash menu MRU map ({canonical_key: epoch_ms})."""
    if not isinstance(raw, dict):
        raise HTTPException(
            status_code=422,
            detail="slash_menu_recent_usage 必须是对象（key → 毫秒时间戳）",
        )
    raw_map = cast(Dict[Any, Any], raw)
    cleaned: Dict[str, int] = {}
    for k, v in raw_map.items():
        if not isinstance(k, str):
            continue
        key_str = k.strip()
        if not key_str or len(key_str) > _SLASH_RECENT_USAGE_MAX_KEY_LEN:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        ts = int(v)
        if ts <= 0:
            continue
        prev = cleaned.get(key_str, 0)
        if ts > prev:
            cleaned[key_str] = ts
    if len(cleaned) > _SLASH_RECENT_USAGE_MAX_ENTRIES:
        top_items = sorted(cleaned.items(), key=lambda kv: (-kv[1], kv[0]))[:_SLASH_RECENT_USAGE_MAX_ENTRIES]
        cleaned = dict(top_items)
    return cleaned


@router.post("/api/user/layout-preferences")
async def save_layout_preferences(
    prefs: Dict[str, Any], user_id: str = Depends(get_current_user_id)
) -> Dict[str, Any]:
    """保存当前用户的布局偏好（合并到已有偏好）。"""
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    key = f"user_layout_preferences:{user_id}"
    if "tts_speech_rate" in prefs:
        rate = prefs["tts_speech_rate"]
        if type(rate) is not int or not -50 <= rate <= 100:
            raise HTTPException(status_code=422, detail="朗读语速必须是 -50 到 100 的整数")
    if "mid_generation_send_mode" in prefs:
        mode = prefs["mid_generation_send_mode"]
        if not isinstance(mode, str) or mode not in ("enter_queue", "enter_interject", "both_interject"):
            raise HTTPException(
                status_code=422,
                detail="mid_generation_send_mode 必须是 'enter_queue'、'enter_interject' 或 'both_interject'",
            )
    normalized_prefs = dict(prefs)
    if _SLASH_RECENT_USAGE_KEY in normalized_prefs:
        normalized_prefs[_SLASH_RECENT_USAGE_KEY] = _normalize_slash_recent_usage(
            normalized_prefs[_SLASH_RECENT_USAGE_KEY]
        )
    current = await asyncio.to_thread(_merge_layout_preferences, r, key, normalized_prefs)
    return {"message": "ok", "preferences": current}


def _merge_layout_preferences(r: Any, key: str, prefs: Dict[str, Any]) -> Dict[str, Any]:
    for _ in range(8):
        try:
            with r.pipeline() as pipe:
                pipe.watch(key)
                current = _read_json_pref(pipe, key, dict)
                incoming = dict(prefs)
                if _SLASH_RECENT_USAGE_KEY in incoming:
                    existing_usage_raw = current.get(_SLASH_RECENT_USAGE_KEY)
                    merged_usage: Dict[str, int] = (
                        _normalize_slash_recent_usage(existing_usage_raw)
                        if isinstance(existing_usage_raw, dict)
                        else {}
                    )
                    for uk, uts in cast(Dict[str, int], incoming[_SLASH_RECENT_USAGE_KEY]).items():
                        if uts > merged_usage.get(uk, 0):
                            merged_usage[uk] = uts
                    if len(merged_usage) > _SLASH_RECENT_USAGE_MAX_ENTRIES:
                        merged_usage = dict(
                            sorted(merged_usage.items(), key=lambda kv: (-kv[1], kv[0]))[
                                :_SLASH_RECENT_USAGE_MAX_ENTRIES
                            ]
                        )
                    incoming[_SLASH_RECENT_USAGE_KEY] = merged_usage
                current.update(incoming)
                pipe.multi()
                pipe.set(key, json.dumps(current))
                pipe.execute()
                return current
        except WatchError:
            continue
    raise HTTPException(status_code=409, detail="Preferences changed concurrently. Please retry.")


# ── 跨设备 Applet 偏好（my_applets）──────────────────────────────────────────

_MY_APPLETS_KEY = "user_my_applets:{user_id}"


@router.get("/api/user/me/my-applets")
async def get_my_applets(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """获取当前用户的「我的小应用」列表，跨设备同步。"""
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    key = _MY_APPLETS_KEY.format(user_id=user_id)
    return await asyncio.to_thread(_read_json_pref, r, key, _default_my_applets)


@router.put("/api/user/me/my-applets")
async def save_my_applets(
    body: Dict[str, Any], user_id: str = Depends(get_current_user_id)
) -> Dict[str, Any]:
    """保存当前用户的「我的小应用」列表（全量替换）。"""
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    key = _MY_APPLETS_KEY.format(user_id=user_id)
    applets = body.get("my_applets")
    if not isinstance(applets, list):
        raise HTTPException(status_code=422, detail="my_applets must be a list")
    applets = cast(List[Any], applets)
    # 基本校验每个元素
    for item in applets:
        if not isinstance(item, dict) or "appId" not in item or "baseId" not in item:
            raise HTTPException(status_code=422, detail="each my_applets item must have appId and baseId")
    r.set(key, json.dumps({"my_applets": applets}))
    return {"message": "ok"}
