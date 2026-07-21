"""flops_agent.auth —— SRP 登录凭据的存储 seam。

（原名 flops_agent.session；"session" 一词已让给「对话」这个实体 ——
 见 flops_agent.Session。此处管的是登录态：用户记录、SRP challenge、access token。）

This package defines the *interface* between the SRP auth routes (which live in
the FlowUserSystem submodule) and whatever backing store the host product uses
for user records, one-shot SRP challenges, and access tokens.

Design
------
The auth routes should not know whether persistence is Redis, SQLite, a
dual-write of both, or an in-memory fake. They depend only on ``SessionStore``.
The host product supplies a concrete implementation (e.g. the main repo's
``RedisSessionStore`` over Redis + the SQLite dual-write path) and injects it
into ``register_srp_apis(app, store=...)``.

This module is intentionally dependency-free (``typing`` only) so it stays part
of the extractable kernel — no Redis, no FastAPI, no product imports.

Storage surface (mirrors exactly what the SRP routes do today)
--------------------------------------------------------------
- user record:  ``get_user`` / ``save_user``  (the ``user:{id}`` JSON blob)
- SRP challenge: ``put_challenge`` (TTL'd) / ``take_challenge`` (atomic one-shot)
- tokens:        ``issue_access_token`` / ``resolve_user_id``
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Protocol, runtime_checkable


@runtime_checkable
class SessionStore(Protocol):
    """Storage boundary for the SRP auth layer. All methods are synchronous
    (the routes are async but the store ops are quick Redis round-trips today).
    """

    # ---- user record ----------------------------------------------------
    def get_user(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Return the ``user:{user_id}`` record as a dict, or None if absent."""
        ...

    def save_user(self, user: Dict[str, Any]) -> None:
        """Persist the (already-mutated) user record. Implementations preserve
        the host's write path — e.g. Redis-primary write-through with a
        best-effort SQLite dual-write — so ordering/semantics are unchanged."""
        ...

    # ---- SRP challenge (one-shot, TTL'd) --------------------------------
    def put_challenge(self, session_id: str, data: Dict[str, Any], ttl_sec: int) -> None:
        """Store a login/change-password challenge under ``session_id`` with a
        TTL. Overwrites any existing entry for that id."""
        ...

    def take_challenge(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Atomically read-and-delete the challenge for ``session_id`` (replay
        protection). Returns the stored dict, or None if missing/expired."""
        ...

    # ---- access tokens --------------------------------------------------
    def issue_access_token(self, user_id: str, device_name: str) -> str:
        """Issue (or reuse, per host policy) an access token for the user."""
        ...

    def resolve_user_id(self, token: str) -> Optional[str]:
        """Resolve a bearer token to a user_id, or None if invalid/expired."""
        ...


__all__ = ["SessionStore"]
