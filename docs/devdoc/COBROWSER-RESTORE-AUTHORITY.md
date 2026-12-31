# CoBrowser Restore-Authority Contract & Redis Deployment Requirements

`GET /api/cobrowser/restore-authority?conversation_id=<cid>` provides an authenticated,
strict, zero-write read of a conversation's v2 `shared_tabs` and v1 `windows` so desktop
clients restarting auxiliary browser windows can distinguish **confirmed remote close**
from **temporarily unreadable storage**.

## 1. HTTP Contract

- **Method & Path**: `GET /api/cobrowser/restore-authority?conversation_id=<cid>`
- **Response Header**: `Cache-Control: no-store` on all responses (`200`, `400`, `401`, `403`, `404`, `503`).
- **Status Codes**:
  - `200 OK`: `{"ok": true, "storage_verified": true, "shared_tabs": [...], "windows": [...]}`
  - `400 Bad Request`: missing or blank `conversation_id`
  - `401 Unauthorized` / `403 Forbidden`: missing, malformed, or invalid Bearer token / SSO cookie
  - `404 Not Found`: conversation does not exist or is not owned by the authenticated user (never returns a verified empty `200`); also returned naturally by older servers that predate this route
  - `503 Service Unavailable`: auth storage error, SQLite/Redis ownership check error, Redis unavailable / ACL denied / timeout, corrupt JSON or schema mismatch, missing index entry without tombstone/migration alias, `eval` unsupported on client, or index size exceeding `MAX_RESTORE_AUTHORITY_ENTRIES`
- **Zero-write guarantee**: the endpoint never executes `SREM`, legacy newtab migration, `EXPIRE`, or `hybrid_store` cache backfill.
- **Client downgrade rule**: any non-`200` status (including `404` from an older server or an unowned/deleted conversation, and `503` during storage trouble) must be treated as **indeterminate** — preserve local pending restore entries and never fall back to legacy list endpoints to infer remote deletion.

## 2. Redis ACL & Topology Requirements

### Required Redis ACL Permissions

`read_restore_authority` executes a single atomic read-only Lua script (`EVAL`) over
`cobrowser:*` keys. Any restricted named Redis ACL principal (such as the template in
`scripts/full_authority_acl_harness.py`) **must** include:

- Command permissions:
  - **`+eval`** (executes the atomic read-only Lua snapshot script)
  - **`+scard`**, **`+smembers`**, **`+get`**, **`+exists`** (all covered by `+@read`; explicitly required if granting per-command ACLs instead of `+@read`)
  - **`+select`** (Redis logical DB selection)
- Keyspace patterns:
  - **`~cobrowser:*`** (covers `sharedconv`, `sharedtab`, `sharedtomb`, `sharedorder`, `conv`, `win`, `newtab-migrated`, `sharedlegacy`)
  - **`~conversation:*`** (read-only legacy root-key fallback when checking conversation ownership)
  - **`~access_token*`** (authentication token lookup)
- Recommended destructive-command denials (consistent with `full_authority_acl_harness.py`): `-flushall -flushdb -config -acl`.

If `+eval`, `+scard`, `+smembers`, `+get`, or `~cobrowser:*` is missing, Redis returns `NOPERM`, which fails closed as HTTP `503` (never false empty `200`).

### Single-Node Primary Requirement & Cluster Incompatibility

- **Supported**: **single-node primary Redis** (the current Flops deployment; verified on Redis 6.0.16).
- **Incompatible with Redis Cluster**: the Lua script passes 3 `KEYS` (`sharedconv`, `sharedorder`, `conv`) and constructs per-entry key names dynamically from `ARGV` prefixes. On Redis Cluster these keys hash to different slots and fail with `CROSSSLOT` (existing multi-key `WATCH`/`MULTI` transactions in `cobrowser_store.py` are also single-node).
- **Incompatible with Redis 6 read-only replicas**: `EVAL_RO` was introduced in Redis 7.0; on Redis 6, `EVAL` must target the primary.

## 3. Operational Risks & Explicit Boundaries

1. **Large-list Lua blocking**:
   - `MAX_RESTORE_AUTHORITY_ENTRIES = 2000` is enforced in true **O(1)** via `SCARD` inside Lua **before** `SMEMBERS` (and before any per-item `GET` loop). Conversations exceeding 2,000 entries in either `sharedconv` or `conv` abort immediately after 2 `SCARD` calls (0 `SMEMBERS`, 0 item `GET`s) and fail closed with `503` without allocating a Lua member table or blocking Redis's single thread; legacy `GET /api/cobrowser/shared_tabs` remains unaffected.
2. **v1 30-day TTL natural expiration**:
   - v1 `cobrowser:win:*` records have a 30-day TTL and no tombstone. If an untouched v1 window expires while a newer v1 window refreshes `cobrowser:conv:*`, `restore-authority` fails closed with `503` (`v1_index_missing_entry`) rather than risking silent pruning of an evicted key.
   - Normal active-tab browsing invokes legacy `GET /api/cobrowser/windows`, which safely removes only confirmed-`nil` expired v1 keys (never removing on `GET` errors or corrupt JSON), after which `restore-authority` returns `200` again.
3. **Full Redis DB loss / eviction (`FLUSHDB` / `FLUSHALL` / `maxmemory` eviction)**:
   - If the entire Redis DB is wiped or both `sharedconv` and `conv` keys are evicted while SQLite still holds the conversation, Redis legitimately returns empty sets and the endpoint returns `200` with `shared_tabs: []`, `windows: []`.
   - `storage_verified: true` guarantees the atomic read encountered no Redis errors, corrupt payloads, or unexplained index-to-key gaps; it **cannot** detect an external full-DB wipe. Production user Redis must keep persistence enabled, `maxmemory-policy noeviction`, and `-flushdb`/`-flushall` ACLs.
4. **Cross-store SQLite ↔ Redis race**:
   - Conversation ownership checks SQLite (`conversations`) + legacy Redis root key (`conversation:{uid}:{cid}`), followed by the atomic Redis Lua snapshot. These span two stores and are not a single cross-database transaction.
5. **No unintended production fallback**:
   - `SyncRedisLike` declares `eval(...)`, and `read_restore_authority` defaults to `allow_non_atomic_fallback=False`. If a client wrapper fails to expose callable `eval`, production fails closed with `503` rather than silently downgrading to multi-command reads.
