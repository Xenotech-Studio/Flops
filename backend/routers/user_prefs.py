"""
User layout preferences and usage summary routes.

GET  /api/user/layout-preferences
POST /api/user/layout-preferences
GET  /api/user/usage-summary
"""
import json
from typing import Any, Dict, List, cast

from fastapi import APIRouter, Depends, HTTPException, Query

import app_state
from usage_system.aggregation import fetch_user_usage_summary

router = APIRouter()
get_current_user_id = app_state.get_current_user_id


@router.get("/api/user/layout-preferences")
async def get_layout_preferences(user_id: str = Depends(get_current_user_id)) -> Dict[str, Any]:
    """获取当前用户的布局偏好（如工具测试页侧栏宽度），任意登录用户可用。"""
    r = app_state.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    key = f"user_layout_preferences:{user_id}"
    if r.exists(key):
        try:
            return cast(Dict[str, Any], json.loads(r.get(key)))
        except Exception:
            pass
    return {}


@router.get("/api/user/usage-summary")
async def get_user_usage_summary(
    user_id: str = Depends(get_current_user_id),
    days: int = Query(90, ge=1, le=366),
) -> Dict[str, Any]:
    """当前用户按 UTC 日历日聚合的用量与预估费用（本地价目表），用于 Web 端统计。"""
    if not app_state.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    return fetch_user_usage_summary(app_state.redis_client_user, user_id, days)


@router.post("/api/user/layout-preferences")
async def save_layout_preferences(
    prefs: Dict[str, Any], user_id: str = Depends(get_current_user_id)
) -> Dict[str, Any]:
    """保存当前用户的布局偏好（合并到已有偏好）。"""
    r = app_state.redis_client_user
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
    r = app_state.redis_client_user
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
    r = app_state.redis_client_user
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
