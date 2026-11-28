"""RedisSessionStore —— user_system 的 SessionStore 协议在 Flops 里的实现。

server.py 经 ``register_user_apis(..., session_store_cls=RedisSessionStore)`` 注入。绑定的是产品事实：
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
from contextvars import ContextVar
from typing import Any, Callable, Dict, Optional
from typing_extensions import override

from fastapi import HTTPException

from infra.sqlite import transaction
from .data import user as projections
from .data import user_mutation
from .user_mirror import publish_user_revision

logger = logging.getLogger("flops.session.redis_store")


def _default_user_key(user_id: str) -> str:
    return f"user:{user_id}"


def _default_challenge_key(session_id: str) -> str:
    return f"srp_challenge:{session_id}"


class RedisSessionStore:
    """Implements the SessionStore protocol over Redis + dual-write.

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


class _VersionedProfile(dict[str, Any]):
    def __init__(self, profile: dict[str, Any], revision: int) -> None:
        super().__init__(profile)
        self.revision = revision


class SQLiteSessionStore(RedisSessionStore):
    """SRP account reads and updates over SQLite, with Redis sessions and challenges."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._proof_revision: ContextVar[tuple[str, int] | None] = ContextVar(
            "srp_proof_revision", default=None,
        )

    @override
    def get_user(self, user_id: str) -> dict[str, Any] | None:
        current = user_mutation.read_user_revision(user_id)
        self._check_proof_revision(user_id, current.revision)
        if current.profile is None:
            return None
        return _VersionedProfile(current.profile, current.revision)

    @override
    def save_user(self, user: dict[str, Any]) -> None:
        if not isinstance(user, _VersionedProfile):
            raise RuntimeError("SRP update requires a versioned profile")
        try:
            revision = user_mutation.mutate_user(
                user["id"], "update", lambda _: user, expected_revision=user.revision,
            )
        except user_mutation.UserWriteConflict as exc:
            raise HTTPException(status_code=409, detail="User changed during SRP update") from exc
        self._publish_revision(revision)

    @override
    def put_challenge(self, session_id: str, data: dict[str, Any], ttl_sec: int) -> None:
        revision = user_mutation.read_user_revision(data["user_id"])
        current = revision.profile
        if current is None or (current.get("srp_salt"), current.get("srp_verifier")) != (
            data["salt"], data["verifier"],
        ):
            raise HTTPException(status_code=409, detail="User changed during SRP challenge")
        super().put_challenge(session_id, {**data, "revision": revision.revision}, ttl_sec)

    @override
    def take_challenge(self, session_id: str) -> dict[str, Any] | None:
        self._proof_revision.set(None)
        key = self._challenge_key(session_id)
        with self._redis_provider().pipeline() as pipe:
            pipe.get(key)
            pipe.delete(key)
            raw, _ = pipe.execute()
        if raw is None:
            return None
        challenge = json.loads(raw)
        if "revision" not in challenge:
            return None
        self._proof_revision.set((challenge["user_id"], challenge["revision"]))
        return challenge

    @override
    def issue_access_token(self, user_id: str, device_name: str) -> str:
        with transaction(immediate=True):
            current = user_mutation.read_user_revision(user_id)
            self._check_proof_revision(user_id, current.revision)
            return super().issue_access_token(user_id, device_name)

    def _check_proof_revision(self, user_id: str, revision: int) -> None:
        proof = self._proof_revision.get()
        if proof is not None and proof != (user_id, revision):
            raise HTTPException(status_code=403, detail="SRP challenge is no longer current")

    def list_users(self) -> list[dict[str, Any]]:
        with transaction():
            profiles: list[dict[str, Any]] = []
            page = 1
            while batch := projections.list_users(page=page, page_size=500):
                for projection in batch:
                    profile = user_mutation.read_user_revision(projection["id"]).profile
                    if profile is not None:
                        profiles.append(profile)
                page += 1
            return profiles

    def upsert_user(
        self, fields: dict[str, Any], *, clear_password: bool, expected_revision: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        with transaction(immediate=True):
            uid = fields["id"]
            created = user_mutation.read_user_revision(uid).profile is None

            def merge(profile: dict[str, Any] | None) -> dict[str, Any]:
                updated = {**(profile or {}), **fields}
                if clear_password:
                    updated.pop("password", None)
                return updated

            revision = user_mutation.mutate_user(
                uid, "create" if created else "update", merge, expected_revision=expected_revision,
            )
        self._publish_revision(revision)
        assert revision.profile is not None
        return revision.profile, created

    def delete_user(
        self, user_id: str, before_delete: Callable[[dict[str, Any]], None],
        *, expected_revision: int | None = None,
    ) -> None:
        with transaction(immediate=True):
            previous = user_mutation.read_user_revision(user_id)
            if previous.profile is None:
                raise HTTPException(status_code=404, detail="User not found")
            if expected_revision is not None and previous.revision != expected_revision:
                raise user_mutation.UserWriteConflict("Account revision changed")
            before_delete(previous.profile)
            revision = user_mutation.mutate_user(user_id, "delete", lambda _: None)
        self._publish_revision(revision)

    def issue_profile_token(self, profile: dict[str, Any], device_name: str) -> str:
        if not isinstance(profile, _VersionedProfile):
            raise RuntimeError("Login requires a versioned profile")
        with transaction(immediate=True):
            current = user_mutation.read_user_revision(profile["id"])
            if current.revision != profile.revision:
                raise HTTPException(status_code=409, detail="User changed during login")
            return super().issue_access_token(profile["id"], device_name)

    def replace_profile(self, user_id: str, profile: dict[str, Any], expected_revision: int) -> None:
        revision = user_mutation.mutate_user(
            user_id, "update", lambda _: profile, expected_revision=expected_revision,
        )
        self._publish_revision(revision)

    def publish_current_account(self, user_id: str) -> None:
        self._publish_revision(user_mutation.read_user_revision(user_id))

    def _publish_revision(self, revision: user_mutation.UserRevision) -> None:
        try:
            publish_user_revision(self._redis_provider(), revision)
        except Exception:
            logger.warning("Committed profile awaits Redis publication")
