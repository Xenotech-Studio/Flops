"""中继的账号 / 执行端目录认证。

身份来源
--------
- **账号**：``access_token`` → user_id，走 user_system 的 ``get_user_id_from_token``（与执行端
  WebSocket、所有 Bearer 端点同一条路径）。登出 / 全部登出 / token 过期即撤权。
- **设备**：与现有执行端 WebSocket 相同，``device_id`` 由客户端自报；中继额外要求它已在
  该账号的执行端目录中。它不是独立设备身份证明，不能抵御持有账号 token 的客户端冒用。

中继不写专属身份记录。导出、导入、授权等转发状态只活在进程内存里。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, cast

from infra.redis_types import SyncRedisLike

MAX_TOKEN_CHARS = 256
MAX_DEVICE_ID_CHARS = 128

UserLookup = Callable[[str, SyncRedisLike], Optional[str]]


class AuthError(Exception):
    """认证失败；``code`` 原样回给 Core（不带任何账号 / 设备是否存在之外的细节）。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DeviceIdentity:
    user_id: str
    device_id: str
    # 只留在中继内存里，供周期复核 token 是否仍有效；不写日志、不落库。
    token: str


def clean_device_id(raw: Any) -> str:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_DEVICE_ID_CHARS:
        return ""
    if any(not ch.isprintable() or ch.isspace() or ch == ":" for ch in raw):
        return ""
    return raw


def default_user_lookup(token: str, redis_user: SyncRedisLike) -> Optional[str]:
    from subsystems.user_system import get_user_id_from_token

    # user_system 把参数标成 redis.Redis；运行时就是同一个同步客户端。
    return get_user_id_from_token(token, cast(Any, redis_user))


class RedisDeviceAuthority:
    """同步实现；边界与现有执行端连接一致，中继在 ``to_thread`` 里调用。"""

    def __init__(
        self,
        redis_user: SyncRedisLike,
        *,
        user_lookup: Optional[UserLookup] = None,
    ) -> None:
        self._r = redis_user
        self._user_lookup: UserLookup = user_lookup or default_user_lookup

    def authenticate(self, token: Any, claimed_device_id: Any) -> DeviceIdentity:
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_CHARS:
            raise AuthError("invalid_token")
        device_id = clean_device_id(claimed_device_id)
        if not device_id:
            raise AuthError("invalid_device")
        user_id = self._user_lookup(token, self._r)
        if not user_id:
            raise AuthError("invalid_token")
        if not self._r.sismember(f"local_executors:{user_id}", device_id):
            raise AuthError("device_not_registered")
        return DeviceIdentity(user_id=user_id, device_id=device_id, token=token)

    def still_valid(self, ident: DeviceIdentity) -> bool:
        """会话存续期间周期复核 token 与账号下执行端目录。"""
        try:
            with self._r.pipeline(transaction=True) as pipe:
                pipe.exists(f"access_token:{ident.user_id}:{ident.token}")
                pipe.sismember(f"local_executors:{ident.user_id}", ident.device_id)
                live, registered = cast(tuple[Any, Any], pipe.execute())
            return bool(live and registered)
        except Exception:
            # 复核失败按撤权处理：宁可断连，不放过。
            return False

__all__ = [
    "AuthError", "DeviceIdentity", "RedisDeviceAuthority", "clean_device_id", "default_user_lookup",
]
