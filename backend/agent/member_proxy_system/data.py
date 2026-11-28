"""账号资格及 UTC 日计量。"""
from __future__ import annotations

from typing import Any

from agent.llm_system.user_entitlements import MEMBER_PROXY, has_entitlement
from subsystems.user_system import get_user_id_from_token


class ProxyError(Exception):
    """客户端可见的固定错误码。"""


DAILY_BYTES = 1024**3
_CHARGE = """
local now = tonumber(redis.call('TIME')[1])
local day = math.floor(now / 86400)
local value = redis.call('HMGET', KEYS[1], 'day', 'bytes')
local used = 0
if tonumber(value[1]) == day then used = tonumber(value[2]) end
local count = tonumber(ARGV[1])
local cap = tonumber(ARGV[2])
if used >= cap or used + count > cap then return 0 end
if count > 0 then
    redis.call('HSET', KEYS[1], 'day', day, 'bytes', used + count)
    redis.call('EXPIREAT', KEYS[1], (day + 1) * 86400)
end
return 1
"""


def identity(redis_user: Any, token: str) -> str:
    user = get_user_id_from_token(token, redis_user)
    if not user:
        raise ProxyError("invalid_token")
    return user


def account(redis_user: Any, token: str) -> str:
    user = identity(redis_user, token)
    if not has_entitlement(user, MEMBER_PROXY):
        raise ProxyError("membership_required")
    return user


def charge(redis_user: Any, user: str, count: int) -> None:
    if not redis_user.eval(_CHARGE, 1, f"member_proxy_usage:{user}", count, DAILY_BYTES):
        raise ProxyError("quota_exceeded")
