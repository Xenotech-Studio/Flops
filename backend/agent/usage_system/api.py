"""Usage endpoint grouped by the current user's persisted IANA timezone."""
import asyncio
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
    r = redis_clients.redis_client_user
    if not r:
        raise HTTPException(status_code=503, detail="Redis not ready")
    # fetch_user_usage_summary 是纯只读同步 Redis + 聚合计算；放线程池避免阻塞事件循环。
    return await asyncio.to_thread(fetch_user_usage_summary, r, user_id, days)
