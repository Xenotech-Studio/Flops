"""RedisSessionStore —— product-side ``flops_agent.session.SessionStore`` impl.

Lives in the main repo (not the kernel) because it binds product specifics:
the Redis client, the SQLite dual-write hook, and the token issue/resolve
policy that live in ``user_system`` (FlowUserSystem submodule).

It reproduces EXACTLY the storage operations the SRP routes performed inline
before the seam was introduced:

- user record:  ``r.get/set("user:{id}")`` (JSON) + best-effort ``dual_save``
                (the existing ``_hs_dual_save_user`` → SQLite path). Redis-primary
                ordering is preserved: Redis write first, SQLite dual-write after.
- challenge:    ``r.set("srp_challenge:{sid}", ex=ttl)`` / get-then-delete
- tokens:       delegate to the injected ``issue_token`` / ``resolve_token``
                callables (device-name reuse + TTL policy stays in user_apis).

Nothing here changes behavior; it only relocates the calls behind the interface.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("flops.session.redis_store")


def _default_user_key(user_id: str) -> str:
    return f"user:{user_id}"


def _default_challenge_key(session_id: str) -> str:
    return f"srp_challenge:{session_id}"


class RedisSessionStore:
    """Implements ``flops_agent.session.SessionStore`` over Redis + dual-write.

    Parameters
    ----------
    redis_provider:
        Zero-arg callable returning the user Redis client. A provider (rather
        than a bare client) matches the existing ``get_user_redis(app)`` lazy
        access and survives client re-init.
    issue_token(redis, user_id, device_name) -> str:
        The host's token issue/reuse function (``issue_or_reuse_access_token``).
    resolve_token(token, redis) -> Optional[str]:
        The host's ``get_user_id_from_token``.
    dual_save(user) -> None:
        Optional best-effort SQLite dual-write (``_hs_dual_save_user``). Called
        AFTER the Redis write; its own exceptions are swallowed by the host hook,
        but we also guard here so a dual-write failure never breaks auth.
    """

    def __init__(
        self,
        *,
        redis_provider: Callable[[], Any],
        issue_token: Callable[[Any, str, str], str],
        resolve_token: Callable[[str, Any], Optional[str]],
        dual_save: Optional[Callable[[Dict[str, Any]], None]] = None,
        user_key: Callable[[str], str] = _default_user_key,
        challenge_key: Callable[[str], str] = _default_challenge_key,
    ) -> None:
        self._redis_provider = redis_provider
        self._issue_token = issue_token
        self._resolve_token = resolve_token
        self._dual_save = dual_save
        self._user_key = user_key
        self._challenge_key = challenge_key

    # ---- user record ----------------------------------------------------
    def get_user(self, user_id: str) -> Optional[Dict[str, Any]]:
        r = self._redis_provider()
        raw = r.get(self._user_key(user_id))
        if not raw:
            return None
        return json.loads(raw)

    def save_user(self, user: Dict[str, Any]) -> None:
        r = self._redis_provider()
        user_id = user["id"]
        # Redis-primary write-through (unchanged ordering) …
        r.set(self._user_key(user_id), json.dumps(user).encode("utf-8"))
        # … then best-effort SQLite dual-write (副), never fatal.
        if self._dual_save is not None:
            try:
                self._dual_save(user)
            except Exception as e:  # noqa: BLE001
                logger.warning("dual-write save_user failed uid=%s: %s", user_id, e)

    # ---- SRP challenge --------------------------------------------------
    def put_challenge(self, session_id: str, data: Dict[str, Any], ttl_sec: int) -> None:
        r = self._redis_provider()
        r.set(self._challenge_key(session_id), json.dumps(data).encode("utf-8"), ex=ttl_sec)

    def take_challenge(self, session_id: str) -> Optional[Dict[str, Any]]:
        r = self._redis_provider()
        ck = self._challenge_key(session_id)
        raw = r.get(ck)
        if not raw:
            return None
        # one-shot: delete on read, matching the inline get→delete today
        r.delete(ck)
        return json.loads(raw)

    # ---- access tokens --------------------------------------------------
    def issue_access_token(self, user_id: str, device_name: str) -> str:
        return self._issue_token(self._redis_provider(), user_id, device_name)

    def resolve_user_id(self, token: str) -> Optional[str]:
        return self._resolve_token(token, self._redis_provider())


__all__ = ["RedisSessionStore"]
