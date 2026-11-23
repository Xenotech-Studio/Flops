"""中继的设备认证与双向绑定。

身份来源
--------
- **账号**：``access_token`` → user_id，走 user_system 的 ``get_user_id_from_token``（与执行端
  WebSocket、所有 Bearer 端点同一条路径）。登出 / 全部登出 / token 过期即撤权。
- **设备**：可信凭据校验器必须从账号与凭据独立确定设备，再与 hello 的 device_id 比对。
  已注册执行端目录仅用来复核设备是否仍在目录中。当前产品层没有可复用的设备凭据校验器，
  默认拒绝建立会话。

存储键（db=7 / redis_user，与 token 同库）
----------------------------------------
  portfwd:devbind:{user_id}:{device_id}   → sha256(token) hex
  portfwd:tokbind:{sha256(token)}          → device_id
两条都带 BIND_TTL_S（与登录 token 的 30 天同量级），每次认证刷新。导出、导入、授权等转发
状态**不落库**：只活在中继进程内存里，中继或 Core 重启即全部失效。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Callable, Optional, cast

from redis.exceptions import WatchError

from infra.redis_types import SyncRedisLike

BIND_TTL_S = 30 * 24 * 60 * 60
MAX_TOKEN_CHARS = 256
MAX_DEVICE_ID_CHARS = 128
MAX_BIND_ATTEMPTS = 5

UserLookup = Callable[[str, SyncRedisLike], Optional[str]]
DeviceCredentialLookup = Callable[[str, str], Optional[str]]


class AuthError(Exception):
    """认证失败；``code`` 原样回给 Core（不带任何账号 / 设备是否存在之外的细节）。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DeviceIdentity:
    user_id: str
    device_id: str
    token_hash: str
    # 只留在中继内存里，供周期复核 token 是否仍有效；不写日志、不落库。
    token: str
    # Trusted device-key fingerprint.  Empty only for injected legacy test
    # authorities; production port-forward sessions always carry one.
    credential_id: str = ""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _devbind_key(user_id: str, device_id: str) -> str:
    return f"portfwd:devbind:{user_id}:{device_id}"


def _tokbind_key(digest: str) -> str:
    return f"portfwd:tokbind:{digest}"


def _text(raw: Any) -> str:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("utf-8", "replace")
    return "" if raw is None else str(raw)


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
    """同步实现；中继在 ``asyncio.to_thread`` 里调用。

    ``device_credential_lookup`` 只能返回经可信登记建立的账号凭据归属，且必须反映撤销。
    设备目录、设备名和 hello 字段都不能作为这个校验器的凭据来源。
    """

    def __init__(
        self,
        redis_user: SyncRedisLike,
        *,
        user_lookup: Optional[UserLookup] = None,
        device_credential_lookup: Optional[DeviceCredentialLookup] = None,
    ) -> None:
        self._r = redis_user
        self._user_lookup: UserLookup = user_lookup or default_user_lookup
        self._device_credential_lookup = device_credential_lookup

    def authenticate(self, token: Any, claimed_device_id: Any) -> DeviceIdentity:
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_CHARS:
            raise AuthError("invalid_token")
        device_id = clean_device_id(claimed_device_id)
        if not device_id:
            raise AuthError("invalid_device")
        lookup = self._device_credential_lookup
        if lookup is None:
            raise AuthError("device_credential_unavailable")
        user_id = self._user_lookup(token, self._r)
        if not user_id:
            raise AuthError("invalid_token")
        if lookup(user_id, token) != device_id:
            raise AuthError("device_credential_mismatch")
        ident = DeviceIdentity(user_id=user_id, device_id=device_id, token_hash=token_hash(token), token=token)
        self._bind(ident)
        return ident

    def _bind(self, ident: DeviceIdentity) -> None:
        directory = f"local_executors:{ident.user_id}"
        login_key = f"access_token:{ident.user_id}:{ident.token}"
        device_key = _devbind_key(ident.user_id, ident.device_id)
        token_key = _tokbind_key(ident.token_hash)
        for _ in range(MAX_BIND_ATTEMPTS):
            try:
                with self._r.pipeline(transaction=True) as pipe:
                    pipe.watch(directory, login_key, device_key, token_key)
                    if not pipe.exists(login_key):
                        raise AuthError("invalid_token")
                    if not pipe.sismember(directory, ident.device_id):
                        raise AuthError("device_not_registered")
                    bound_device = _text(pipe.get(token_key))
                    if bound_device and bound_device != ident.device_id:
                        raise AuthError("token_bound_to_other_device")
                    bound_hash = _text(pipe.get(device_key))
                    stale_reverse = None
                    if bound_hash and bound_hash != ident.token_hash:
                        if self._hash_is_live(ident.user_id, bound_hash):
                            raise AuthError("device_bound_to_other_credential")
                        old_token_key = _tokbind_key(bound_hash)
                        pipe.watch(old_token_key)
                        if _text(pipe.get(old_token_key)) == ident.device_id:
                            stale_reverse = old_token_key
                    pipe.multi()
                    if stale_reverse is not None:
                        pipe.delete(stale_reverse)
                    pipe.set(device_key, ident.token_hash, ex=BIND_TTL_S)
                    pipe.set(token_key, ident.device_id, ex=BIND_TTL_S)
                    pipe.execute()
                    return
            except WatchError:
                continue
        raise AuthError("device_binding_busy")

    def still_valid(self, ident: DeviceIdentity) -> bool:
        """会话存续期间周期复核：token 仍有效、设备仍在目录、绑定没被换掉。"""
        try:
            lookup = self._device_credential_lookup
            if lookup is None or lookup(ident.user_id, ident.token) != ident.device_id:
                return False
            with self._r.pipeline(transaction=True) as pipe:
                pipe.exists(f"access_token:{ident.user_id}:{ident.token}")
                pipe.sismember(f"local_executors:{ident.user_id}", ident.device_id)
                pipe.get(_devbind_key(ident.user_id, ident.device_id))
                pipe.get(_tokbind_key(ident.token_hash))
                live, registered, bound_hash, bound_device = cast(tuple[Any, Any, Any, Any], pipe.execute())
            return bool(live and registered
                        and _text(bound_hash) == ident.token_hash
                        and _text(bound_device) == ident.device_id)
        except Exception:
            # 复核失败按撤权处理：宁可断连，不放过。
            return False

    def _hash_is_live(self, user_id: str, digest: str) -> bool:
        prefix = f"access_token:{user_id}:"
        for raw_key in self._r.scan_iter(match=f"{prefix}*", count=200):
            key = _text(raw_key)
            if key.startswith(prefix) and token_hash(key[len(prefix):]) == digest:
                return True
        return False


__all__ = [
    "AuthError", "DeviceIdentity", "RedisDeviceAuthority", "token_hash", "BIND_TTL_S",
    "clean_device_id", "default_user_lookup",
]
