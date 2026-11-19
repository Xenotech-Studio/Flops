"""用户级 UI 偏好：布局偏好、「我的小应用」列表，跨设备同步。

GET/POST /api/user/layout-preferences
GET/PUT  /api/user/me/my-applets
"""
import json
from typing import Any, Dict, List, cast

from fastapi import APIRouter, Depends, HTTPException

from infra import redis_clients
from infra.time_policy import get_user_time_zone, set_user_time_zone
from subsystems.auth_system.current_user import get_current_user_id

router = APIRouter()


@router.get("/api/user/timezone")
async def get_current_user_time_zone(user_id: str = Depends(get_current_user_id)) -> Dict[str, str]:
    """Return the caller's persisted IANA timezone (Shanghai for legacy users)."""
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    time_zone = get_user_time_zone(r, user_id)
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
    if r.exists(key):
        try:
            return cast(Dict[str, Any], json.loads(r.get(key)))
        except Exception:
            pass
    return {}


@router.post("/api/user/layout-preferences")
async def save_layout_preferences(
    prefs: Dict[str, Any], user_id: str = Depends(get_current_user_id)
) -> Dict[str, Any]:
    """保存当前用户的布局偏好（合并到已有偏好）。"""
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    key = f"user_layout_preferences:{user_id}"
    current: Dict[str, Any] = {}
    if r.exists(key):
        try:
            loaded = json.loads(r.get(key))
            if isinstance(loaded, dict):
                current = cast(Dict[str, Any], loaded)
        except Exception:
            pass
    current.update(prefs)
    r.set(key, json.dumps(current))
    return {"message": "ok", "preferences": current}


# ── 跨设备 Applet 偏好（my_applets）──────────────────────────────────────────

_MY_APPLETS_KEY = "user_my_applets:{user_id}"


@router.get("/api/user/me/my-applets")
async def get_my_applets(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """获取当前用户的「我的小应用」列表，跨设备同步。"""
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    key = _MY_APPLETS_KEY.format(user_id=user_id)
    if r.exists(key):
        try:
            return cast(Dict[str, Any], json.loads(r.get(key)))
        except Exception:
            pass
    return {"my_applets": []}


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
