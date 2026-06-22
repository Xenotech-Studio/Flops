#!/usr/bin/env python3
"""One-shot Flops migration: Redis DB=7 (legacy) → SQLite (new source of
truth) + rebuild Redis cache layer with clean key schema.

Sources read from Redis DB=7:
    conversation:{uid}:{cid}                root meta JSON
    conversation:{uid}:{cid}:message_order  LIST<msg_id>
    conversation:{uid}:{cid}:compaction_order  LIST<comp_id>
    message:{uid}:{cid}:{msg_id}            per-message JSON
    compaction:{uid}:{cid}:{comp_id}        per-compaction JSON
    user:{uid}                              user profile JSON
    access_token:{uid}:{token}              device_name STRING
    access_token_meta:{uid}:{token}         {is_manual, created_at, ...}

Targets written to SQLite (/home/ubuntu/database/flops.sqlite):
    conversations, messages, compactions   (managed by DAO modules)
    users, access_tokens                    (created inline below)

Redis cache layer (clean schema, rebuilt from SQLite at end):
    all_convs            ZSET (cid → updated_at)
    all_msgs             ZSET ("{cid}:{msg_id}" → created_at)
    user_convs:{uid}     ZSET (cid → updated_at)
    conv_msgs:{cid}      ZSET (msg_id → msg_index)

Legacy Redis blobs (conversation:* / message:* / ...) are NOT deleted so
this script remains re-runnable.

Usage (run from backend/ root):
    python3 scripts/migrate_redis_to_sqlite.py [--yes] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Iterable

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import redis  # noqa: E402

from conversation_system.store import (  # noqa: E402
    compaction_data_key,
    compaction_order_key,
    list_conversation_root_keys,
    message_data_key,
    message_order_key,
    parse_conversation_key,
)
from database import (  # noqa: E402
    compaction_data,
    conversation_data,
    message_data,
)
from database._sqlite import get_conn, transaction  # noqa: E402

# Standalone Redis client — app_state.redis_client_user is only assigned by
# the FastAPI startup hook (user_apis.init_user_redis), so this script can't
# share it. Same connection params as user_apis: host / port / db=7, override
# via env vars matching the FastAPI app's convention.
try:
    from user_system.user_apis import REDIS_HOST, REDIS_PORT, REDIS_USER_DB  # type: ignore
except Exception:  # broad — module pulls in FastAPI etc. that may not be loadable here
    REDIS_HOST, REDIS_PORT, REDIS_USER_DB = "127.0.0.1", 6379, 7

redis_client_user = redis.Redis(
    host=os.getenv("FLOWSYS_REDIS_HOST", REDIS_HOST),
    port=int(os.getenv("FLOWSYS_REDIS_PORT", REDIS_PORT)),
    db=int(os.getenv("FLOWSYS_REDIS_DB", REDIS_USER_DB)),
    decode_responses=False,
)


# ---------------------------------------------------------------------------
# Schemas not yet promoted to DAO modules — inline here so the migration
# is self-contained. If we later need runtime CRUD on these tables, lift
# into database/user_data.py + database/access_token_data.py.
# ---------------------------------------------------------------------------

_USERS_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id                   TEXT PRIMARY KEY,
        nickname             TEXT,
        avatar_url           TEXT,
        srp_salt             TEXT,
        srp_verifier         TEXT,
        password_envelope    TEXT,
        k_user_blob          TEXT,
        k_user_envelope      TEXT,
        k_user_recovery_blob TEXT,
        meta_json            TEXT,
        created_at           REAL NOT NULL,
        updated_at           REAL NOT NULL
    )
    """,
)

_TOKENS_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS access_tokens (
        token       TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL,
        device_name TEXT,
        is_manual   INTEGER NOT NULL DEFAULT 0,
        created_at  REAL NOT NULL,
        expires_at  REAL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_token_user ON access_tokens(user_id)",
)

# Conversation columns promoted into the row; anything outside this set
# (and not in _DROP_CONV_FIELDS) goes to meta_json.
_PROMOTED_CONV_FIELDS = frozenset({
    "id", "user_id", "title", "title_ciphertext", "encrypted", "k_conv_blob",
    "model", "message_count", "active_context_summary_id",
    "forked_from_conv_id", "forked_from_msg_id", "lineage_root_id",
    "created_at", "updated_at",
})
_DROP_CONV_FIELDS = frozenset({"messages", "context_summaries", "storage_layout"})

# User columns promoted into the row; everything else goes to meta_json.
_PROMOTED_USER_FIELDS = frozenset({
    "id", "nickname", "avatarUrl",
    "srp_salt", "srp_verifier", "password_envelope",
    "k_user_blob", "k_user_envelope", "k_user_recovery_blob",
})

_BATCH = 500  # executemany chunk size + Redis pipeline flush threshold


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def _decode(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _real_number(v: Any) -> float | None:
    """numeric-but-not-bool → float; otherwise None."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    return None


def _parse_timestamp(v: Any) -> float | None:
    """Parse Redis timestamps to float epoch seconds.

    Legacy Flops stores conv/comp timestamps as ISO 8601 strings (naive,
    e.g. ``"2026-06-22T09:48:30.092069"``); messages mostly have None.
    Numerics are passed through, ISO strings get parsed, anything else
    returns None so the caller can pick a sensible default.
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            from datetime import datetime
            s = v.replace("Z", "+00:00") if v.endswith("Z") else v
            return datetime.fromisoformat(s).timestamp()
        except (ValueError, TypeError):
            return None
    return None


def _to_int(v: Any, default: int) -> int:
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    if isinstance(v, float):
        return int(v)
    return default


def _coerce_text(v: Any) -> str | None:
    """Coerce to a SQLite-bindable text-or-null value. Strings and None
    pass through; structured types (list/dict — e.g. Claude multimodal
    content arrays) get JSON-encoded so the bulk INSERT can bind them
    without crashing."""
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(v, ensure_ascii=False)


def _is_complex(v: Any) -> bool:
    """True iff v is not None / not str — i.e. _coerce_text would coerce."""
    return v is not None and not isinstance(v, str)


def _chunks(seq: list[Any], n: int) -> Iterable[list[Any]]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# ---------------------------------------------------------------------------
# Schema bootstrap
# ---------------------------------------------------------------------------

def ensure_schemas() -> None:
    """Create all destination tables. Idempotent."""
    conversation_data.init_schema()
    message_data.init_schema()
    compaction_data.init_schema()
    conn = get_conn()
    for stmt in _USERS_SCHEMA:
        conn.execute(stmt)
    for stmt in _TOKENS_SCHEMA:
        conn.execute(stmt)


def clear_tables(conn) -> None:
    """Wipe every destination table. Order: child → parent (FK-friendly even
    if foreign_keys gets turned back on mid-script)."""
    for tbl in ("compactions", "messages", "conversations",
                "access_tokens", "users"):
        conn.execute(f"DELETE FROM {tbl}")


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def migrate_users(conn, *, dry_run: bool) -> dict[str, int]:
    r = redis_client_user
    rows: list[tuple] = []
    stats = {"users_total": 0, "users_skipped_bad_json": 0,
             "users_skipped_no_id": 0, "users_inserted": 0}
    now = time.time()

    for k in r.scan_iter(match="user:*", count=500):
        ks = _decode(k) or ""
        # Exact `user:{id}` — exclude any user_settings:* etc. (different prefix)
        if not ks.startswith("user:") or ks.count(":") != 1:
            continue
        stats["users_total"] += 1

        raw = _decode(r.get(k))
        if not raw:
            stats["users_skipped_bad_json"] += 1
            continue
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            stats["users_skipped_bad_json"] += 1
            continue
        if not isinstance(d, dict):
            stats["users_skipped_bad_json"] += 1
            continue

        uid = d.get("id") if isinstance(d.get("id"), str) else ks.split(":", 1)[1]
        if not isinstance(uid, str) or not uid:
            stats["users_skipped_no_id"] += 1
            continue

        extras = {k2: v for k2, v in d.items() if k2 not in _PROMOTED_USER_FIELDS}
        meta_json = json.dumps(extras, ensure_ascii=False) if extras else None

        rows.append((
            uid,
            d.get("nickname"),
            d.get("avatarUrl"),
            d.get("srp_salt"),
            d.get("srp_verifier"),
            d.get("password_envelope"),
            d.get("k_user_blob"),
            d.get("k_user_envelope"),
            d.get("k_user_recovery_blob"),
            meta_json,
            now,
            now,
        ))

    if not dry_run and rows:
        for batch in _chunks(rows, _BATCH):
            conn.executemany(
                """
                INSERT OR REPLACE INTO users (
                    id, nickname, avatar_url, srp_salt, srp_verifier,
                    password_envelope, k_user_blob, k_user_envelope,
                    k_user_recovery_blob, meta_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
    stats["users_inserted"] = 0 if dry_run else len(rows)
    return stats


# ---------------------------------------------------------------------------
# Conversations + messages + compactions (walked via conversation roots so
# we never insert an orphan child)
# ---------------------------------------------------------------------------

def _flush_conv(conn, rows: list[tuple]) -> None:
    conn.executemany(
        """
        INSERT OR REPLACE INTO conversations (
            id, user_id, title, title_ciphertext, encrypted, k_conv_blob,
            model, message_count, active_context_summary_id,
            forked_from_conv_id, forked_from_msg_id, lineage_root_id,
            meta_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def _flush_msg(conn, rows: list[tuple]) -> None:
    conn.executemany(
        """
        INSERT OR REPLACE INTO messages (
            msg_id, conversation_id, user_id, role,
            content, content_ciphertext,
            tool_calls_json, tool_calls_ciphertext, tool_call_id,
            reasoning_content, reasoning_content_ciphertext,
            reasoning_seconds, reasoning_seconds_ciphertext,
            run_id, arrival, metadata_json,
            msg_index, parent_msg_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def _flush_comp(conn, rows: list[tuple]) -> None:
    conn.executemany(
        """
        INSERT OR REPLACE INTO compactions (
            id, conversation_id, summary_text, covers_exclusive_end,
            supersedes, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def migrate_conversations(conn, *, dry_run: bool) -> dict[str, int]:
    """Walks `conversation:*` root keys; for each, migrates the meta row,
    every message in `message_order`, and every compaction in
    `compaction_order`. Messages outside `message_order` (orphan branches
    retained for fork recovery in store.py) are counted but not migrated."""
    r = redis_client_user
    now = time.time()

    conv_rows: list[tuple] = []
    msg_rows: list[tuple] = []
    comp_rows: list[tuple] = []
    stats = {
        "conv_total": 0, "conv_inserted": 0, "conv_skipped_bad_json": 0,
        "msg_inserted": 0, "msg_skipped_bad_body": 0,
        "msg_content_coerced_to_json": 0,
        "msg_reasoning_coerced_to_json": 0,
        "comp_inserted": 0, "comp_skipped_bad_body": 0,
        "msg_orphan_not_migrated": 0,
    }

    migrated_msg_keys: set[str] = set()
    last_log = time.time()

    for conv_key in list_conversation_root_keys(r):
        stats["conv_total"] += 1
        parsed = parse_conversation_key(conv_key)
        if parsed is None:
            stats["conv_skipped_bad_json"] += 1
            continue
        uid, cid = parsed

        raw = _decode(r.get(conv_key))
        if not raw:
            stats["conv_skipped_bad_json"] += 1
            continue
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError:
            stats["conv_skipped_bad_json"] += 1
            continue
        if not isinstance(meta, dict):
            stats["conv_skipped_bad_json"] += 1
            continue

        # Build conv row
        created_at = _parse_timestamp(meta.get("created_at")) or now
        updated_at = _parse_timestamp(meta.get("updated_at")) or now
        extras = {
            k2: v for k2, v in meta.items()
            if k2 not in _PROMOTED_CONV_FIELDS and k2 not in _DROP_CONV_FIELDS
        }
        conv_rows.append((
            cid,
            uid,
            meta.get("title"),
            meta.get("title_ciphertext"),
            1 if meta.get("encrypted") else 0,
            meta.get("k_conv_blob"),
            meta.get("model"),
            _to_int(meta.get("message_count"), 0),
            meta.get("active_context_summary_id"),
            meta.get("forked_from_conv_id"),
            meta.get("forked_from_msg_id"),
            meta.get("lineage_root_id"),
            json.dumps(extras, ensure_ascii=False) if extras else None,
            created_at,
            updated_at,
        ))
        stats["conv_inserted"] += 1

        if not dry_run and len(conv_rows) >= _BATCH:
            _flush_conv(conn, conv_rows)
            conv_rows.clear()

        # Messages, in message_order
        msg_ids_raw = r.lrange(message_order_key(uid, cid), 0, -1) or []
        for idx, mid_raw in enumerate(msg_ids_raw):
            mid = _decode(mid_raw) or ""
            if not mid:
                continue
            mk = message_data_key(uid, cid, mid)
            migrated_msg_keys.add(mk)
            blob = _decode(r.get(mk))
            if not blob:
                stats["msg_skipped_bad_body"] += 1
                continue
            try:
                m = json.loads(blob)
            except json.JSONDecodeError:
                stats["msg_skipped_bad_body"] += 1
                continue
            if not isinstance(m, dict):
                stats["msg_skipped_bad_body"] += 1
                continue
            role = m.get("role")
            if not isinstance(role, str) or not role:
                stats["msg_skipped_bad_body"] += 1
                continue

            tool_calls = m.get("tool_calls")
            tc_json = (
                json.dumps(tool_calls, ensure_ascii=False)
                if isinstance(tool_calls, list) else None
            )
            metadata = m.get("metadata")
            md_json = (
                json.dumps(metadata, ensure_ascii=False)
                if isinstance(metadata, dict) else None
            )
            # Multimodal content arrives as a list of content blocks
            # ([{"type":"text",...}, {"type":"image",...}]); SQLite can't
            # bind that. JSON-encode and count occurrences so we know how
            # much downstream code has to handle the "content is JSON" case.
            content_raw = m.get("content")
            if _is_complex(content_raw):
                stats["msg_content_coerced_to_json"] += 1
            reasoning_raw = m.get("reasoning_content")
            if _is_complex(reasoning_raw):
                stats["msg_reasoning_coerced_to_json"] += 1

            msg_rows.append((
                mid,
                cid,
                uid,
                role,
                _coerce_text(content_raw),
                _coerce_text(m.get("content_ciphertext")),
                tc_json,
                _coerce_text(m.get("tool_calls_ciphertext")),
                _coerce_text(m.get("tool_call_id")),
                _coerce_text(reasoning_raw),
                _coerce_text(m.get("reasoning_content_ciphertext")),
                _real_number(m.get("reasoning_seconds")),
                _coerce_text(m.get("reasoning_seconds_ciphertext")),
                _coerce_text(m.get("run_id")),
                _coerce_text(m.get("arrival")),
                md_json,
                idx,  # msg_index = position in message_order (truth, per store._write_messages)
                m.get("_parent_msg_id") if isinstance(m.get("_parent_msg_id"), str) else None,
                # Most legacy messages have created_at=None; fall back to the
                # parent conv's updated_at so messages of the same conv group
                # together temporally instead of all collapsing onto `now`.
                _parse_timestamp(m.get("created_at")) or updated_at,
            ))
            stats["msg_inserted"] += 1
            if not dry_run and len(msg_rows) >= _BATCH:
                _flush_msg(conn, msg_rows)
                msg_rows.clear()

        # Compactions, in compaction_order
        comp_ids_raw = r.lrange(compaction_order_key(uid, cid), 0, -1) or []
        for comp_id_raw in comp_ids_raw:
            comp_id = _decode(comp_id_raw) or ""
            if not comp_id:
                continue
            blob = _decode(r.get(compaction_data_key(uid, cid, comp_id)))
            if not blob:
                stats["comp_skipped_bad_body"] += 1
                continue
            try:
                c = json.loads(blob)
            except json.JSONDecodeError:
                stats["comp_skipped_bad_body"] += 1
                continue
            if not isinstance(c, dict):
                stats["comp_skipped_bad_body"] += 1
                continue
            summary = c.get("summary_text")
            cee = c.get("covers_exclusive_end")
            if not isinstance(summary, str) or not summary:
                stats["comp_skipped_bad_body"] += 1
                continue
            if (not isinstance(cee, int)) or isinstance(cee, bool) or cee < 0:
                stats["comp_skipped_bad_body"] += 1
                continue
            comp_rows.append((
                comp_id,
                cid,
                summary,
                cee,
                c.get("supersedes") if isinstance(c.get("supersedes"), str) else None,
                _parse_timestamp(c.get("created_at")) or updated_at,
            ))
            stats["comp_inserted"] += 1
            if not dry_run and len(comp_rows) >= _BATCH:
                _flush_comp(conn, comp_rows)
                comp_rows.clear()

        if time.time() - last_log > 5.0:
            print(
                f"  ...{stats['conv_inserted']} convs / "
                f"{stats['msg_inserted']} msgs / "
                f"{stats['comp_inserted']} comps so far",
                flush=True,
            )
            last_log = time.time()

    # Final flushes
    if not dry_run:
        if conv_rows:
            _flush_conv(conn, conv_rows)
        if msg_rows:
            _flush_msg(conn, msg_rows)
        if comp_rows:
            _flush_comp(conn, comp_rows)

    # Count orphan messages (live in Redis but not in any message_order)
    for k in r.scan_iter(match="message:*", count=500):
        ks = _decode(k) or ""
        if ks and ks not in migrated_msg_keys:
            stats["msg_orphan_not_migrated"] += 1

    return stats


# ---------------------------------------------------------------------------
# Access tokens
# ---------------------------------------------------------------------------

def migrate_access_tokens(conn, *, dry_run: bool) -> dict[str, int]:
    r = redis_client_user
    rows: list[tuple] = []
    stats = {"tokens_total": 0, "tokens_skipped": 0, "tokens_inserted": 0}
    now = time.time()

    for k in r.scan_iter(match="access_token:*", count=500):
        ks = _decode(k) or ""
        # access_token:{uid}:{token} — exactly 2 colons. Sibling keys
        # access_token_meta:* / access_token_lookup:* have different
        # prefixes (no colon directly after "access_token") so they don't
        # match this glob anyway.
        if not ks.startswith("access_token:") or ks.count(":") != 2:
            continue
        stats["tokens_total"] += 1
        _, uid, token = ks.split(":", 2)
        if not uid or not token:
            stats["tokens_skipped"] += 1
            continue

        device_name = _decode(r.get(k))
        meta_raw = _decode(r.get(f"access_token_meta:{uid}:{token}"))
        is_manual = 0
        created_at = now
        expires_at: float | None = None
        if meta_raw:
            try:
                meta = json.loads(meta_raw)
            except json.JSONDecodeError:
                meta = None
            if isinstance(meta, dict):
                is_manual = 1 if meta.get("is_manual") else 0
                ca = _real_number(meta.get("created_at"))
                if ca is not None:
                    created_at = ca
                expires_at = _real_number(meta.get("expires_at"))

        rows.append((token, uid, device_name, is_manual, created_at, expires_at))

    if not dry_run and rows:
        for batch in _chunks(rows, _BATCH):
            conn.executemany(
                """
                INSERT OR REPLACE INTO access_tokens (
                    token, user_id, device_name, is_manual, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
    stats["tokens_inserted"] = 0 if dry_run else len(rows)
    return stats


# ---------------------------------------------------------------------------
# Redis cache rebuild (clean key schema, sourced from SQLite)
# ---------------------------------------------------------------------------

# Stable list so the script can both clear (before rebuild) and document
# what it owns. Anything else under matching prefixes (e.g. legacy keys)
# is left alone.
_CACHE_GLOBAL_KEYS = ("all_convs", "all_msgs")
_CACHE_PER_USER_PREFIX = "user_convs:"
_CACHE_PER_CONV_PREFIX = "conv_msgs:"


def rebuild_redis_cache() -> dict[str, int]:
    r = redis_client_user
    stats = {"cache_writes": 0, "cache_deletes": 0}

    # Wipe everything we own first so removed rows don't leave stale entries.
    pipe = r.pipeline(transaction=False)
    pipe.delete(*_CACHE_GLOBAL_KEYS)
    for prefix in (_CACHE_PER_USER_PREFIX, _CACHE_PER_CONV_PREFIX):
        for k in r.scan_iter(match=f"{prefix}*", count=500):
            pipe.delete(k)
            stats["cache_deletes"] += 1
            if stats["cache_deletes"] % _BATCH == 0:
                pipe.execute()
                pipe = r.pipeline(transaction=False)
    pipe.execute()

    # Rebuild from SQLite
    conn = get_conn()
    pipe = r.pipeline(transaction=False)
    pending = 0

    for row in conn.execute(
        "SELECT id, user_id, updated_at FROM conversations"
    ):
        cid_v = row["id"]
        uid_v = row["user_id"]
        ts = float(row["updated_at"])
        pipe.zadd("all_convs", {cid_v: ts})
        pipe.zadd(f"{_CACHE_PER_USER_PREFIX}{uid_v}", {cid_v: ts})
        pending += 2
        if pending >= _BATCH:
            pipe.execute()
            stats["cache_writes"] += pending
            pipe = r.pipeline(transaction=False)
            pending = 0

    for row in conn.execute(
        "SELECT msg_id, conversation_id, msg_index, created_at FROM messages"
    ):
        mid_v = row["msg_id"]
        cid_v = row["conversation_id"]
        idx_v = int(row["msg_index"])
        ts_v = float(row["created_at"])
        pipe.zadd(f"{_CACHE_PER_CONV_PREFIX}{cid_v}", {mid_v: idx_v})
        pipe.zadd("all_msgs", {f"{cid_v}:{mid_v}": ts_v})
        pending += 2
        if pending >= _BATCH:
            pipe.execute()
            stats["cache_writes"] += pending
            pipe = r.pipeline(transaction=False)
            pending = 0

    if pending:
        pipe.execute()
        stats["cache_writes"] += pending

    return stats


# ---------------------------------------------------------------------------
# Confirmation gate + main
# ---------------------------------------------------------------------------

def confirm_or_abort() -> None:
    print()
    print("=" * 72)
    print("Flops Redis → SQLite migration")
    print("=" * 72)
    print()
    print("This will:")
    print("  * CLEAR SQLite tables: conversations, messages, compactions,")
    print("    users, access_tokens (DROPs all rows; schema unchanged).")
    print("  * Rewrite from Redis DB=7 (legacy storage).")
    print("  * Delete + rebuild Redis cache keys:")
    print("      all_convs, all_msgs")
    print("      user_convs:*, conv_msgs:*, msg_conv:*")
    print()
    print("Legacy Redis blobs (conversation:*, message:*, compaction:*,")
    print("user:*, access_token:*) are NOT deleted — they're the source.")
    print()
    try:
        resp = input("Type 'YES' (exact, uppercase) to continue: ").strip()
    except EOFError:
        print("aborted: no input")
        sys.exit(1)
    if resp != "YES":
        print(f"aborted: input was {resp!r}, not 'YES'")
        sys.exit(1)
    print()
    try:
        for i in (3, 2, 1):
            print(f"  starting in {i}...  (Ctrl+C to abort)", flush=True)
            time.sleep(1)
    except KeyboardInterrupt:
        print("\naborted by Ctrl+C during countdown")
        sys.exit(1)
    print()


def _print_summary(stats: dict[str, Any], *, dry_run: bool) -> None:
    print()
    print("=" * 72)
    print(f"{'DRY RUN — no writes performed. ' if dry_run else ''}Migration summary")
    print("=" * 72)
    for k in sorted(stats.keys()):
        print(f"  {k:.<55} {stats[k]}")
    print()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate Flops Redis DB=7 → SQLite and rebuild Redis cache.",
    )
    parser.add_argument(
        "--yes", action="store_true",
        help="skip confirmation prompt and countdown (use only for automation)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="scan + report counts; no SQLite or Redis writes",
    )
    args = parser.parse_args()

    if not args.dry_run and not args.yes:
        confirm_or_abort()

    ensure_schemas()
    conn = get_conn()

    all_stats: dict[str, Any] = {}

    if args.dry_run:
        all_stats.update(migrate_users(conn, dry_run=True))
        all_stats.update(migrate_conversations(conn, dry_run=True))
        all_stats.update(migrate_access_tokens(conn, dry_run=True))
        _print_summary(all_stats, dry_run=True)
        return 0

    # PRAGMA foreign_keys can only be toggled outside a transaction.
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with transaction() as tx:
            clear_tables(tx)
            all_stats.update(migrate_users(tx, dry_run=False))
            all_stats.update(migrate_conversations(tx, dry_run=False))
            all_stats.update(migrate_access_tokens(tx, dry_run=False))
    finally:
        conn.execute("PRAGMA foreign_keys = ON")

    # Verify referential integrity post-migration.
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    all_stats["fk_violations"] = len(violations)
    if violations:
        print(f"FK violations detected ({len(violations)}); first 10:")
        for v in violations[:10]:
            print(f"  {dict(v)}")

    all_stats.update(rebuild_redis_cache())
    _print_summary(all_stats, dry_run=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
