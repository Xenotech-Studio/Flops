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
    current = await asyncio.to_thread(_merge_layout_preferences, r, key, prefs)
    return {"message": "ok", "preferences": current}


def _merge_layout_preferences(r: Any, key: str, prefs: Dict[str, Any]) -> Dict[str, Any]:
    for _ in range(8):
        try:
            with r.pipeline() as pipe:
                pipe.watch(key)
                current = _read_json_pref(pipe, key, dict)
                current.update(prefs)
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
