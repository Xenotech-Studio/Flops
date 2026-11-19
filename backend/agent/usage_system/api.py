"""Usage endpoint grouped by the current user's persisted IANA timezone."""
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query

from infra import redis_clients
from subsystems.auth_system.current_user import get_current_user_id

from .aggregation import fetch_user_usage_summary

router = APIRouter()


@router.get("/api/user/usage-summary")
async def get_user_usage_summary(
    user_id: str = Depends(get_current_user_id),
    days: int = Query(90, ge=1, le=366),
) -> Dict[str, Any]:
    """当前用户按其 IANA 时区日历日聚合的用量与预估费用（本地价目表）。"""
    if not redis_clients.redis_client_user:
        raise HTTPException(status_code=503, detail="Redis not ready")
    return fetch_user_usage_summary(redis_clients.redis_client_user, user_id, days)
