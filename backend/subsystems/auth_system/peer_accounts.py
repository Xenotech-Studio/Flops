"""Authenticated account mutations on behalf of a sibling service.

The caller remains responsible for the public route's authentication and
credential handling. A service credential is scoped to this internal API.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from .data import user_mutation
from .session_store import SQLiteSessionStore
from .peer_cleanup import finish_peer_deletion, pending_peer_deletions, stage_peer_deletion


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AccountPeer:
    secret: str = field(repr=False)
    before_delete: Callable[[str], None] | None = None
    after_save: Callable[[str], None] | None = None
    committed_cleanup: Callable[[str, int], None] | None = None


class AccountTarget(BaseModel):
    user_id: str


class UpsertProfile(AccountTarget):
    fields: dict[str, Any]
    clear_password: bool = False
    expected_revision: int | None = None


class PeerDeletion(AccountTarget):
    expected_revision: int | None = None


class GuardedDeletion(AccountTarget):
    expected_revision: int
    actor_token: str


class ReplaceProfile(AccountTarget):
    profile: dict[str, Any]
    expected_revision: int


def account_peer_router(
    store: SQLiteSessionStore,
    peers: Mapping[str, AccountPeer],
) -> APIRouter:
    """Mount on the central service after the peer credentials are provisioned."""
    if any(len(peer.secret) < 32 or not peer.secret.isascii() for peer in peers.values()):
        raise ValueError("Each account peer requires a separate strong credential")
    if len({peer.secret for peer in peers.values()}) != len(peers):
        raise ValueError("Account peer credentials must be distinct")
    router = APIRouter(prefix="/internal/account-writes", include_in_schema=False)

    def authorize(request: Request, service: str, authorization: str) -> AccountPeer:
        peer = peers.get(service)
        if (
            request.client is None
            or request.client.host not in {"127.0.0.1", "::1"}
            or peer is None
            or not authorization.isascii()
            or not secrets.compare_digest(authorization, "Bearer " + peer.secret)
        ):
            raise HTTPException(status_code=403, detail="Account peer access denied")
        return peer

    def check_id(user_id: str, record: dict[str, Any]) -> None:
        if not user_id or record.get("id") != user_id:
            raise HTTPException(status_code=400, detail="Profile ID does not match route")

    def upsert(
        request: Request, service: str, body: UpsertProfile,
        authorization: str = Header(default=""),
    ) -> dict[str, Any]:
        peer = authorize(request, service, authorization)
        check_id(body.user_id, body.fields)
        try:
            profile, created = store.upsert_user(
                body.fields, clear_password=body.clear_password, expected_revision=body.expected_revision,
            )
        except user_mutation.UserWriteConflict as exc:
            raise HTTPException(status_code=409, detail="Account profile changed") from exc
        if peer.after_save is not None:
            peer.after_save(body.user_id)
        return {"profile": profile, "created": created}

    def replace(
        request: Request, service: str, body: ReplaceProfile,
        authorization: str = Header(default=""),
    ) -> dict[str, str]:
        authorize(request, service, authorization)
        check_id(body.user_id, body.profile)
        try:
            store.replace_profile(body.user_id, body.profile, body.expected_revision)
        except user_mutation.UserWriteConflict as exc:
            raise HTTPException(status_code=409, detail="Account profile changed") from exc
        return {"status": "updated"}

    def delete(
        request: Request, service: str, body: PeerDeletion,
        authorization: str = Header(default=""),
    ) -> dict[str, str]:
        peer = authorize(request, service, authorization)
        if peer.committed_cleanup is not None:
            raise HTTPException(status_code=403, detail="Account deletion requires actor authorization")

        def before_delete(_: dict[str, Any]) -> None:
            if peer.before_delete is not None:
                peer.before_delete(body.user_id)

        if not body.user_id:
            raise HTTPException(status_code=400, detail="User ID is required")
        try:
            store.delete_user(body.user_id, before_delete, expected_revision=body.expected_revision)
        except user_mutation.UserWriteConflict as exc:
            raise HTTPException(status_code=409, detail="Account profile changed") from exc
        return {"status": "deleted"}

    def read(
        request: Request, service: str, body: AccountTarget,
        authorization: str = Header(default=""),
    ) -> dict[str, Any]:
        authorize(request, service, authorization)
        current = user_mutation.read_user_revision(body.user_id)
        return {"profile": current.profile, "revision": current.revision}

    def guarded_delete(
        request: Request, service: str, body: GuardedDeletion,
        authorization: str = Header(default=""),
    ) -> dict[str, str]:
        peer = authorize(request, service, authorization)
        cleanup = peer.committed_cleanup
        if cleanup is None or not body.actor_token or store.resolve_user_id(body.actor_token) != body.user_id:
            raise HTTPException(status_code=403, detail="Account deletion requires actor authorization")
        try:
            stage_peer_deletion(service, body.user_id, body.expected_revision)
        except user_mutation.UserWriteConflict as exc:
            raise HTTPException(status_code=409, detail="Account profile changed") from exc
        store.publish_current_account(body.user_id)
        try:
            finish_peer_deletion(service, body.user_id, cleanup)
        except Exception:
            raise HTTPException(status_code=503, detail="Account deleted; resource cleanup is pending") from None
        return {"status": "deleted"}

    router.add_api_route("/{service}/read", read, methods=["POST"])
    router.add_api_route("/{service}/guarded-delete", guarded_delete, methods=["POST"])
    router.add_api_route("/{service}/upsert", upsert, methods=["POST"])
    router.add_api_route("/{service}/replace", replace, methods=["POST"])
    router.add_api_route("/{service}/delete", delete, methods=["POST"])
    return router


def replay_peer_cleanup(peers: Mapping[str, AccountPeer]) -> None:
    for service, user_id in pending_peer_deletions():
        peer = peers.get(service)
        if peer is None or peer.committed_cleanup is None:
            continue
        try:
            finish_peer_deletion(service, user_id, peer.committed_cleanup)
        except Exception:
            log.warning("Account resource cleanup will retry")


async def run_peer_cleanup_worker(peers: Mapping[str, AccountPeer]) -> None:
    while True:
        try:
            await asyncio.to_thread(replay_peer_cleanup, peers)
        except Exception:
            log.warning("Account resource cleanup queue unavailable")
        await asyncio.sleep(2)
