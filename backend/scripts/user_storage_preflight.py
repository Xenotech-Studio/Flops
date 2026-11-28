"""Compare legacy auth stores without writing or reporting account identifiers.

Use a consistent SQLite snapshot and a quiesced Redis snapshot for a cutover
decision. SCAN against a live Redis is only a preliminary diagnostic.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any, cast

from infra.redis_types import SyncRedisLike

from subsystems.auth_system.code_store import normalize_phone

# SQL owns these timestamps and substitutes the import time when absent in Redis.
_SQL_TIMESTAMPS = {"created_at", "updated_at"}
_CREDENTIAL_FIELDS = {
    "password", "srp_salt", "srp_verifier", "password_envelope",
    "k_user_blob", "k_user_envelope", "k_user_recovery_blob",
}


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _object(raw: bytes | str) -> dict[str, Any]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return cast(dict[str, Any], value)


def _read_users(sql: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    sql.row_factory = sqlite3.Row
    users: dict[str, dict[str, Any]] = {}
    for row in sql.execute("SELECT * FROM users"):
        profile = _object(row["meta_json"]) if row["meta_json"] is not None else {}
        for name in row.keys():
            if name not in _SQL_TIMESTAMPS and name != "meta_json" and row[name] is not None:
                profile["avatarUrl" if name == "avatar_url" else name] = row[name]
        users[row["id"]] = profile
    return users


def _compare_users(
    redis: SyncRedisLike,
    sql_users: dict[str, dict[str, Any]],
    counts: Counter[str],
) -> None:
    seen: set[str] = set()
    expected_indexes: dict[str, dict[str, set[str]]] = {
        "email": {}, "phone": {},
    }
    for key in set(redis.scan_iter(match="user:*")):
        try:
            user_id = _text(key).removeprefix("user:")
            raw = redis.get(key)
            if raw is None:
                counts["redis_users_disappeared"] += 1
                continue
            user = _object(raw)
            if not user_id or user.get("id") != user_id:
                raise ValueError("Account key and record ID differ")
        except (ValueError, TypeError):
            counts["invalid_redis_users"] += 1
            continue
        seen.add(user_id)
        email = user.get("email")
        phone = user.get("phone")
        normalized = {
            "email": email.strip().lower() if isinstance(email, str) else "",
            "phone": normalize_phone(phone),
        }
        for channel, value in normalized.items():
            if value:
                expected_indexes[channel].setdefault(value, set()).add(user_id)
            elif user.get(channel):
                counts[f"invalid_profile_{channel}"] += 1
        if redis.exists("user_deleted:" + user_id):
            counts["live_with_deletion_archive"] += 1
        if user_id not in sql_users:
            counts["redis_only_users"] += 1
            continue
        sql_user = sql_users[user_id]
        differences = {
            name for name in (user.keys() | sql_user.keys()) - _SQL_TIMESTAMPS
            if user.get(name) != sql_user.get(name)
        }
        if not differences:
            counts["matching_users"] += 1
        if differences & _CREDENTIAL_FIELDS:
            counts["credential_conflicts"] += 1
        if differences - _CREDENTIAL_FIELDS:
            counts["profile_conflicts"] += 1
    sqlite_only = sql_users.keys() - seen
    counts["sqlite_only_users"] = len(sqlite_only)
    counts["sqlite_only_with_deletion_archive"] = sum(
        bool(redis.exists("user_deleted:" + user_id)) for user_id in sqlite_only
    )
    indexed = {_text(member) for member in redis.smembers("users:index")}
    counts["users_missing_from_list_index"] = len(seen - indexed)
    counts["list_index_users_without_profile"] = len(indexed - seen)
    counts["redis_users"] = len(seen)
    counts["sqlite_users"] = len(sql_users)
    for channel, expected in expected_indexes.items():
        _compare_index(redis, channel, expected, counts)


def _compare_index(
    redis: SyncRedisLike,
    channel: str,
    expected: dict[str, set[str]],
    counts: Counter[str],
) -> None:
    prefix = f"{channel}_index:"
    observed: set[str] = set()
    for key in set(redis.scan_iter(match=prefix + "*")):
        raw = redis.get(key)
        if raw is None:
            counts[f"{channel}_index_disappeared"] += 1
            continue
        try:
            identifier = _text(key).removeprefix(prefix)
            owner = _text(raw)
        except UnicodeDecodeError:
            counts[f"invalid_{channel}_index"] += 1
            continue
        observed.add(identifier)
        if owner not in expected.get(identifier, ()):
            counts[f"{channel}_index_without_matching_profile"] += 1
    counts[f"missing_{channel}_indexes"] = len(expected.keys() - observed)
    counts[f"duplicate_profile_{channel}s"] = sum(len(owners) > 1 for owners in expected.values())


def _compare_tokens(redis: SyncRedisLike, sql: sqlite3.Connection, counts: Counter[str]) -> None:
    sql_tokens = {(row["user_id"], row["token"]) for row in sql.execute(
        "SELECT user_id, token FROM access_tokens"
    )}
    redis_tokens: set[tuple[str, str]] = set()
    for key in set(redis.scan_iter(match="access_token:*")):
        try:
            owner, separator, token = _text(key).removeprefix("access_token:").rpartition(":")
            if not separator or not owner or not token:
                raise ValueError("Invalid token key")
        except ValueError:
            counts["invalid_redis_token_keys"] += 1
            continue
        if not redis.exists(key):
            counts["redis_tokens_disappeared"] += 1
            continue
        redis_tokens.add((owner, token))
    counts["redis_only_tokens"] = len(redis_tokens - sql_tokens)
    counts["sqlite_only_tokens"] = len(sql_tokens - redis_tokens)
    counts["matching_token_keys"] = len(sql_tokens & redis_tokens)


def inspect_user_storage(sqlite_snapshot: Path, redis_snapshot: SyncRedisLike) -> dict[str, int]:
    """Return aggregate counts. SQLite is opened with query-only permissions.

    Token counts compare primary keys only. They never imply validity or
    approval to restore a SQLite token to Redis.
    """
    counts: Counter[str] = Counter()
    with closing(sqlite3.connect(sqlite_snapshot.resolve().as_uri() + "?mode=ro", uri=True)) as sql:
        sql.execute("BEGIN")
        _compare_users(redis_snapshot, _read_users(sql), counts)
        _compare_tokens(redis_snapshot, sql, counts)
    return dict(sorted(counts.items()))
