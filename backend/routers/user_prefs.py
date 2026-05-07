"""
User layout preferences and usage summary routes.

GET  /api/user/layout-preferences
POST /api/user/layout-preferences
GET  /api/user/usage-summary
"""
import json

from fastapi import APIRouter, Depends, HTTPException, Query

import app_state
from usage_system.aggregation import fetch_user_usage_summary

router = APIRouter()
get_current_user_id = app_state.get_current_user_id


@router.get("/api/user/layout-preferences")
async def get_layout_preferences(user_id: str = Depends(get_current_user_id)):
    """获取当前用户的布局偏好（如工具测试页侧栏宽度），任意登录用户可用。"""
    key = f"user_layout_preferences:{user_id}"
    if app_state.redis_client_user.exists(key):
        try:
            return json.loads(app_state.redis_client_user.get(key))
        except Exception:
            pass
    return {}


@router.get("/api/user/usage-summary")
async def get_user_usage_summary(
    user_id: str = Depends(get_current_user_id),
    days: int = Query(90, ge=1, le=366),
):
    """当前用户按 UTC 日历日聚合的用量与预估费用（本地价目表），用于 Web 端统计。"""
    if not app_state.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    return fetch_user_usage_summary(app_state.redis_client_user, user_id, days)


@router.post("/api/user/layout-preferences")
async def save_layout_preferences(prefs: dict, user_id: str = Depends(get_current_user_id)):
    """保存当前用户的布局偏好（合并到已有偏好）。"""
    key = f"user_layout_preferences:{user_id}"
    current = {}
    if app_state.redis_client_user.exists(key):
        try:
            current = json.loads(app_state.redis_client_user.get(key))
        except Exception:
            pass
    if not isinstance(current, dict):
        current = {}
    current.update(prefs)
    app_state.redis_client_user.set(key, json.dumps(current))
    return {"message": "ok", "preferences": current}
