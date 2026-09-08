"""
User-level helper utilities (non-auth, non-routing).
"""
from infra import redis_clients
from typing import Optional



def get_user_access_token(user_id: str) -> Optional[str]:
    """从 Redis 获取用户的一个有效 access_token（用于调用 FlowTaskServer）。"""
    r_user = redis_clients.redis_client_user
    if not r_user:
        return None
    all_token_keys = r_user.keys(f"access_token:{user_id}:*")
    if not all_token_keys:
        return None
    for token_key in all_token_keys:
        if r_user.exists(token_key):
            token = token_key.decode("utf-8").split(":")[-1]
            return token
    return None
