"""Build explicitly configured loopback-only peer transports."""
from __future__ import annotations

import json
from collections.abc import Callable
from urllib.parse import urlsplit
from typing import Any, cast

import httpx

from .peer_accounts import AccountPeer


def configured_account_peers(raw: str) -> dict[str, AccountPeer]:
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("Expected peer configuration object")
    config = cast(dict[str, Any], payload)
    peers: dict[str, AccountPeer] = {}
    for service, entries in config.items():
        if service not in {"flowdoc", "flowdrive", "flowtask", "gitdoc"}:
            raise ValueError("Unknown account peer")
        if service == "gitdoc":
            cleanup = _cleanup_callback(entries["cleanup_url"], entries["cleanup_secret"])
            if entries["cleanup_secret"] == entries["secret"]:
                raise ValueError("Peer and cleanup credentials must differ")
            peers[service] = AccountPeer(entries["secret"], committed_cleanup=cleanup)
        else:
            peers[service] = AccountPeer(entries["secret"])
    return peers


def _cleanup_callback(url: str, secret: str) -> Callable[[str, int], None]:
    parts = urlsplit(url)
    if (parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "::1"}
            or parts.username or parts.password or parts.query or parts.fragment
            or parts.path != "/internal/account-resource-cleanup" or not parts.port
            or len(secret) < 32 or not secret.isascii()):
        raise ValueError("Invalid account cleanup endpoint configuration")

    def cleanup(user_id: str, revision: int) -> None:
        with httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as client:
            response = client.post(url, json={"user_id": user_id, "revision": revision}, headers={"Authorization": "Bearer " + secret})
            response.raise_for_status()

    return cleanup
