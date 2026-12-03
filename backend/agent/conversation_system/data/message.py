"""Message DAO — SQLite-backed.

Owns the ``messages`` table. Foreign key on ``conversation_id`` references
``conversations(id)`` with ON DELETE CASCADE — deleting a conversation row
removes all its messages atomically (PRAGMA foreign_keys=ON is set in
``_sqlite._connect``).

PK is composite (conversation_id, msg_id) because msg_id is only unique
within its conversation. (conv_id, msg_id) lookups hit the PK index;
``WHERE conversation_id = ? ORDER BY msg_index`` hits ``idx_msg_conv_idx``.

Init-order dependency: ``conversations`` table must exist before any
INSERT here, or the FK check fails at insert time. The migration script /
app bootstrap is responsible for calling ``conversation_data.init_schema()``
before this module's ``init_schema()``. CREATE TABLE itself does not
require the parent table.

In-memory dict shape preserves the Redis-era leading-underscore identifiers
(``_msg_id``, ``_msg_index``, ``_parent_msg_id``) so callers don't have to
rename keys when migrating reads off Redis.
"""
from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import dataclass
import sqlite3
import threading
from typing import Any, Dict, Iterator, Sequence, cast

from infra.sqlite import _ensure_columns, _now_ts, get_conn, transaction  # pyright: ignore[reportPrivateUsage] —— 同包内部共用
from infra.time_policy import naive_clock_matches_utc, normalize_instant, parse_instant

TABLE_NAME = "messages"

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS messages (
        msg_id                          TEXT NOT NULL,
        conversation_id                 TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        user_id                         TEXT NOT NULL,
        role                            TEXT NOT NULL,
        content                         TEXT,
        content_ciphertext              TEXT,
        tool_calls_json                 TEXT,
        tool_calls_ciphertext           TEXT,
        tool_call_id                    TEXT,
        reasoning_content               TEXT,
        reasoning_content_ciphertext    TEXT,
        reasoning_seconds               REAL,
        reasoning_seconds_ciphertext    TEXT,
        run_id                          TEXT,
        arrival                         TEXT,
        metadata_json                   TEXT,
        msg_index                       INTEGER NOT NULL,
        parent_msg_id                   TEXT,
        created_at                      REAL NOT NULL,
        is_meta                         INTEGER DEFAULT 0,
        kind                            TEXT,
        task_event_json                 TEXT,
        PRIMARY KEY (conversation_id, msg_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_msg_conv_idx ON messages(conversation_id, msg_index)",
    # canonical 位置唯一改为 **部分唯一索引**（WHERE is_canonical=1），见 init_schema 的
    # _migrate_canonical_pos_index：只有当前 canonical 行受 (conv_id, msg_index) 唯一约束，
    # orphan 行（is_canonical=0，regenerate/截断留下的旧版本）豁免、与 canonical 共享 msg_index
    # 不冲突。老库里的全量 uniq_msg_canonical_pos 会在启动迁移时被替换为部分索引。
    # （该索引引用 is_canonical 列，须在 _ensure_columns 之后建，故不在此 _SCHEMA 里。）
    "CREATE INDEX IF NOT EXISTS idx_msg_created  ON messages(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_msg_run      ON messages(run_id)",
)

# Higher ceiling than conversations — a single conv routinely holds hundreds
# of messages, and admin tools may want longer pages.
_LIST_MAX = 1000

_schema_ready = False
_schema_lock = threading.Lock()


def init_schema() -> None:
    """Idempotent table + index bootstrap; safe under concurrent callers."""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = get_conn()
        for stmt in _SCHEMA:
            conn.execute(stmt)
        # Forward-compat: encrypted-conv ciphertext columns added after v1.
        # ALTER ADD COLUMN here so old DB files (post-migration before this
        # release) pick them up without manual reset.
        _ensure_columns(conn, TABLE_NAME, {
            "tool_calls_ciphertext":        "TEXT",
            "reasoning_content_ciphertext": "TEXT",
            "reasoning_seconds_ciphertext": "TEXT",
            # 2026-06-23：补 isMeta / kind / task_event 三个字段。
            # Redis blob 顶层带这三个 key，但旧 schema 没列，dual-write 一直
            # 静默丢——导致 task_event 卡渲染不出来、compaction 把元消息当
            # 真消息算进去。
            "is_meta":                      "INTEGER DEFAULT 0",
            "kind":                         "TEXT",
            "task_event_json":              "TEXT",
            # Phase 0 树迁移：单调创建序。当前镜像 msg_index（见 save_message），
            # 后续阶段切真·每对话单调计数器，用于尾读 + 兄弟分支按时序定序。
            "seq":                          "INTEGER",
            # is_canonical：1=当前有效对话的消息；0=orphan（regenerate/截断丢弃的旧版本，
            # 保留供分支历史/审计/硬找回）。默认 1，存量行迁移后全部视为 canonical。
            "is_canonical":                 "INTEGER NOT NULL DEFAULT 1",
            # 身份重发（模型可见内容变了换新 msg_id）时，旧行记下接替它的新 id。
            # 只供客户端锚点/重答定位"同一条消息的新版本"；引用协议不跟随（返回 replaced）。
            "superseded_by":                "TEXT",
        })
        # Phase 0 树迁移索引：parent_msg_id 回溯（读时从 leaf 沿 parent 重建活跃路径）+
        # seq 尾读。须在 seq 列 ADD 之后建，故放 _ensure_columns 之后而非 _SCHEMA 里。
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_conv_parent ON messages(conversation_id, parent_msg_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_conv_seq ON messages(conversation_id, seq)"
        )
        # canonical 位置部分唯一索引（替换老的全量 uniq_msg_canonical_pos）+ canonical 读索引。
        # 须在 is_canonical 列 ADD 之后建。
        _migrate_canonical_pos_index(conn)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_conv_canon_idx "
            "ON messages(conversation_id, is_canonical, msg_index)"
        )
        # Lightweight per-epoch minimum mutated storage slot watermark.
        # Pure appends never write here; only non-append mutations (branch_changed=True)
        # record 1 row so O(1) prefix verification distinguishes post-boundary tail edits
        # from mid-prefix rewrites without scanning history.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_prefix_cuts (
                conversation_id     TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                prefix_epoch        INTEGER NOT NULL,
                min_storage_index   INTEGER NOT NULL,
                PRIMARY KEY (conversation_id, prefix_epoch)
            )
            """
        )
        _schema_ready = True


def _migrate_canonical_pos_index(conn: sqlite3.Connection) -> None:
    """把 (conversation_id, msg_index) 的唯一约束从「全量唯一」迁到「仅 canonical 唯一」。

    老库里的全量 UNIQUE ``uniq_msg_canonical_pos`` 一旦 orphan 行进表就会撞约束。
    改为部分唯一索引 ``uniq_msg_canon_pos``（``WHERE is_canonical=1``）：只约束当前有效
    消息的位置唯一，orphan（is_canonical=0）豁免。

    **crash-safe 顺序**：先建新部分索引、成功后再删旧全量索引——任何中途失败都不会留下
    「无任何唯一约束」的窗口（建失败→旧的仍在；建成功删失败→两个都在，部分索引已生效）。
    幂等：新部分索引已存在就只负责清掉旧全量索引。迁移前提——存量行都是 canonical
    （旧全量唯一约束保证无 (conv,idx) 碰撞），故新部分唯一索引必能建成。
    """
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='messages'"
    )}
    if "uniq_msg_canon_pos" not in names:
        # 旧全量索引（若在）在此期间继续保护唯一性。
        conn.execute(
            "CREATE UNIQUE INDEX uniq_msg_canon_pos "
            "ON messages(conversation_id, msg_index) WHERE is_canonical=1"
        )
    # 新部分索引已就位 → 旧全量索引退役。
    conn.execute("DROP INDEX IF EXISTS uniq_msg_canonical_pos")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _is_real_number(v: Any) -> bool:
    """Numeric but not bool — bool is an int subclass in Python."""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _dumps_or_none(v: Any) -> str | None:
    if v is None:
        return None
    return json.dumps(v, ensure_ascii=False)


def _loads_or_none(raw: Any) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _row_get(row: sqlite3.Row, col: str) -> Any:
    """SQLite Row 不支持 .get() — 缺列会 IndexError。封装一下让缺列返回 None
    （兼容尚未跑过 ALTER ADD COLUMN 的旧 DB 文件）。"""
    try:
        return row[col]
    except (IndexError, KeyError):
        return None


def _metadata_for_write(metadata: dict[str, Any], epoch: Any) -> dict[str, Any]:
    stamp = metadata.get("timestamp")
    if stamp is None or stamp == "":
        return metadata
    try:
        normalized = (
            normalize_instant(stamp, naive_time_zone="UTC")
            if naive_clock_matches_utc(stamp, epoch) else normalize_instant(stamp)
        )
        return {**metadata, "timestamp": normalized}
    except (TypeError, ValueError, OverflowError, OSError):
        return metadata  # Preserve malformed historical values for audit.


def _check_metadata_clock(metadata: Any) -> None:
    if isinstance(metadata, dict):
        stamp = cast(dict[str, Any], metadata).get("timestamp")
        if stamp not in (None, ""):
            parse_instant(stamp, naive_time_zone=None)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """sqlite3.Row → message dict matching the Redis-era in-memory shape.

    - Leading-underscore keys (`_msg_id`, `_msg_index`, `_parent_msg_id`)
      restored.
    - `tool_calls`: list / None (preserves the "never set" vs "explicitly
      empty" distinction).
    - `metadata`: always a dict (`{}` when missing or unparseable), to
      match the conversation `meta` convention.
    - 加密字段 (content/tool_calls/reasoning_content/reasoning_seconds 的
      `_ciphertext` 对应列) 原样透传给 API 出口，让客户端用 K_conv 解。
      列缺失（旧 DB）时返回 None。
    """
    tool_calls = _loads_or_none(row["tool_calls_json"])
    metadata = _loads_or_none(row["metadata_json"])
    _check_metadata_clock(metadata)
    out: dict[str, Any] = {
        "_msg_id": row["msg_id"],
        "_msg_index": int(row["msg_index"]),
        "_parent_msg_id": row["parent_msg_id"],
        "conversation_id": row["conversation_id"],
        "user_id": row["user_id"],
        "role": row["role"],
        "content": row["content"],
        "content_ciphertext": row["content_ciphertext"],
        "tool_calls": tool_calls if (tool_calls is None or isinstance(tool_calls, list)) else None,
        "tool_call_id": row["tool_call_id"],
        "reasoning_content": row["reasoning_content"],
        "reasoning_seconds": row["reasoning_seconds"],
        "run_id": row["run_id"],
        "arrival": row["arrival"],
        "metadata": metadata if isinstance(metadata, dict) else {},
        "created_at": float(row["created_at"]),
    }
    if isinstance(metadata, dict) and cast(dict[str, Any], metadata).get("_inbound_content_json") and isinstance(out.get("content"), str):
        try:
            out["content"] = json.loads(out["content"])
        except (ValueError, TypeError):
            pass  # A legacy editor may have replaced the body without its format marker.
    # 加密字段：列缺失时跳过，存在时只在非空时出现在输出（跟 legacy Redis blob 一致）
    for ct_col in ("tool_calls_ciphertext", "reasoning_content_ciphertext", "reasoning_seconds_ciphertext"):
        val = _row_get(row, ct_col)
        if val:
            out[ct_col] = val
    # task_event 系字段：is_meta / kind / task_event_json 列出现时提到 top-level，
    # 保持跟 legacy Redis blob 同名（isMeta / kind / task_event）。
    # 空/默认值不输出，跟其他字段一样按需出现。
    is_meta_val = _row_get(row, "is_meta")
    if is_meta_val:
        out["isMeta"] = True
    kind_val = _row_get(row, "kind")
    if kind_val:
        out["kind"] = kind_val
    te_raw = _row_get(row, "task_event_json")
    if te_raw:
        te = _loads_or_none(te_raw)
        if isinstance(te, dict):
            out["task_event"] = te
    return out


def _clamp_page(page: int, page_size: int) -> tuple[int, int]:
    if not isinstance(page, int) or page < 1:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        page = 1
    if not isinstance(page_size, int) or page_size <= 0:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return 0, 0
    limit = min(page_size, _LIST_MAX)
    return limit, (page - 1) * limit


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

class MessageIdentityViolation(ValueError):
    """An overwrite would change what the model sees under an existing ``msg_id``."""


@dataclass(frozen=True)
class HistoryHead:
    """Authoritative O(1) head state of a conversation's canonical message sequence.

    Maintained atomically inside SQLite write transactions by ``data/message.py``:
    - ``history_rev`` increments on every canonical history mutation.
    - ``prefix_epoch`` increments only on non-append mutations (truncation,
      demotion, deletion, mid-history edit, identity reissue); pure appends
      keep ``prefix_epoch`` unchanged so stale runs can merge unseen tail
      events without scanning the prefix.
    """

    history_rev: int
    prefix_epoch: int
    canonical_count: int
    leaf_msg_id: str | None
    leaf_storage_index: int


def _compute_head_from_messages(
    conn: sqlite3.Connection, conversation_id: str,
) -> tuple[int, str | None, int]:
    """Covering-index COUNT(*) + O(log N) leaf lookup for one-time legacy head init or recompute.

    Callers must verify conversation ownership via ``conversations.user_id`` first; omitting
    ``messages.user_id`` allows SQLite to satisfy COUNT(*) purely from ``idx_msg_conv_canon_idx``
    without touching table pages or message bodies.
    """
    cnt_row = conn.execute(
        "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND is_canonical=1",
        (conversation_id,),
    ).fetchone()
    count = int(cnt_row[0]) if cnt_row is not None else 0
    if count == 0:
        return 0, None, -1
    leaf_row = conn.execute(
        "SELECT msg_id, msg_index FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 "
        "ORDER BY msg_index DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    if leaf_row is None:
        return 0, None, -1
    return count, str(leaf_row[0]), int(leaf_row[1])


def _compute_leaf_from_messages(
    conn: sqlite3.Connection, conversation_id: str,
) -> tuple[str | None, int]:
    """Indexed O(log N) single-row lookup for the current canonical leaf."""
    leaf_row = conn.execute(
        "SELECT msg_id, msg_index FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 "
        "ORDER BY msg_index DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    if leaf_row is None:
        return None, -1
    return str(leaf_row[0]), int(leaf_row[1])


def _head_from_conv_row(row: sqlite3.Row) -> HistoryHead:
    return HistoryHead(
        history_rev=int(row["history_rev"]),
        prefix_epoch=int(row["prefix_epoch"] or 0),
        canonical_count=int(row["history_count"] or 0),
        leaf_msg_id=str(row["leaf_msg_id"]) if row["leaf_msg_id"] is not None else None,
        leaf_storage_index=int(row["leaf_storage_index"]) if row["leaf_storage_index"] is not None else -1,
    )


def _initialize_legacy_head_in_tx(
    conn: sqlite3.Connection,
    conversation_id: str,
    *,
    owner_id: str = "",
) -> HistoryHead | None:
    """Atomically initialize ``history_rev=0`` once inside an active write transaction."""
    row = conn.execute(
        "SELECT user_id, history_rev, prefix_epoch, history_count, leaf_msg_id, leaf_storage_index "
        "FROM conversations WHERE id = ?",
        (conversation_id,),
    ).fetchone()
    if row is None:
        return None
    if owner_id and str(row["user_id"]) != owner_id:
        return None
    if row["history_rev"] is not None:
        return _head_from_conv_row(row)
    count, leaf_id, leaf_pos = _compute_head_from_messages(conn, conversation_id)
    cur = conn.execute(
        "UPDATE conversations SET history_rev=0, history_count=?, leaf_msg_id=?, leaf_storage_index=? "
        "WHERE id=? AND history_rev IS NULL",
        (count, leaf_id, leaf_pos, conversation_id),
    )
    if cur.rowcount == 0:
        fresh = conn.execute(
            "SELECT user_id, history_rev, prefix_epoch, history_count, leaf_msg_id, leaf_storage_index "
            "FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
        if fresh is not None and fresh["history_rev"] is not None:
            return _head_from_conv_row(fresh)
    return HistoryHead(
        history_rev=0,
        prefix_epoch=int(row["prefix_epoch"] or 0),
        canonical_count=count,
        leaf_msg_id=leaf_id,
        leaf_storage_index=leaf_pos,
    )


def load_head_state(
    conversation_id: str,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> HistoryHead | None:
    """Read authoritative canonical history head in O(1) via PK on ``conversations``.

    Pre-upgrade rows with ``history_rev IS NULL`` are lazily initialized once via a
    serialized CAS update (using covering-index COUNT(*), zero message bodies) so
    subsequent reads and writes across all processes hit O(1).
    """
    _require_nonempty_str(conversation_id, "conversation_id")
    conn = connection or get_conn()
    row = conn.execute(
        "SELECT user_id, history_rev, prefix_epoch, history_count, leaf_msg_id, leaf_storage_index "
        "FROM conversations WHERE id = ?",
        (conversation_id,),
    ).fetchone()
    if row is None:
        return None
    if owner_id and str(row["user_id"]) != owner_id:
        return None
    if row["history_rev"] is None:
        try:
            if conn.in_transaction:
                return _initialize_legacy_head_in_tx(conn, conversation_id, owner_id=owner_id)
            if connection is None:
                with transaction(immediate=True) as tx:
                    return _initialize_legacy_head_in_tx(tx, conversation_id, owner_id=owner_id)
            conn.execute("BEGIN IMMEDIATE")
            try:
                head = _initialize_legacy_head_in_tx(conn, conversation_id, owner_id=owner_id)
                conn.execute("COMMIT")
                return head
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except sqlite3.OperationalError as exc:
            if "readonly" not in str(exc).lower():
                raise
            count, leaf_id, leaf_pos = _compute_head_from_messages(conn, conversation_id)
            return HistoryHead(
                history_rev=0,
                prefix_epoch=int(row["prefix_epoch"] or 0),
                canonical_count=count,
                leaf_msg_id=leaf_id,
                leaf_storage_index=leaf_pos,
            )
    return _head_from_conv_row(row)


def is_prefix_intact_since(
    conversation_id: str,
    *,
    from_prefix_epoch: int,
    to_prefix_epoch: int,
    last_storage_index: int,
    connection: sqlite3.Connection | None = None,
) -> bool:
    """O(1) proof that canonical prefix ``[0 .. last_storage_index]`` was untouched across epochs.

    - ``to_prefix_epoch == from_prefix_epoch``: zero non-append writes -> immediately ``True``.
    - ``to_prefix_epoch > from_prefix_epoch``: requires every intermediate epoch bump in
      ``(from_prefix_epoch, to_prefix_epoch]`` to have a recorded cut watermark in
      ``conversation_prefix_cuts`` strictly greater than ``last_storage_index`` (fail-closed
      if any bump is missing, e.g. from an unupgraded worker).
    """
    if to_prefix_epoch < from_prefix_epoch:
        return False
    if last_storage_index < 0:
        return True
    if to_prefix_epoch == from_prefix_epoch:
        return True
    conn = connection or get_conn()
    expected = to_prefix_epoch - from_prefix_epoch
    row = conn.execute(
        "SELECT COUNT(*), MIN(min_storage_index) FROM conversation_prefix_cuts "
        "WHERE conversation_id=? AND prefix_epoch > ? AND prefix_epoch <= ?",
        (conversation_id, from_prefix_epoch, to_prefix_epoch),
    ).fetchone()
    if row is None or int(row[0] or 0) != expected or row[1] is None:
        return False
    return int(row[1]) > last_storage_index


def sync_head_state(
    conn: sqlite3.Connection,
    conversation_id: str,
    *,
    branch_changed: bool = False,
    count_delta: int | None = None,
    new_leaf: tuple[str | None, int] | None = None,
    recompute_leaf: bool = False,
    recompute_count: bool = False,
    pre_head: HistoryHead | None = None,
    mutated_from_storage_index: int | None = None,
) -> HistoryHead | None:
    """Atomically advance ``conversations`` head columns inside an open write transaction."""
    cur = pre_head if pre_head is not None else load_head_state(conversation_id, connection=conn)
    if cur is None:
        return None
    if recompute_count:
        new_count, computed_leaf_id, computed_leaf_pos = _compute_head_from_messages(conn, conversation_id)
        leaf_id, leaf_pos = (computed_leaf_id, computed_leaf_pos) if (recompute_leaf or new_leaf is None) else new_leaf
    else:
        new_count = max(0, cur.canonical_count + (count_delta or 0))
        if new_count == 0:
            leaf_id, leaf_pos = None, -1
        elif new_leaf is not None:
            leaf_id, leaf_pos = new_leaf
        elif recompute_leaf:
            leaf_id, leaf_pos = _compute_leaf_from_messages(conn, conversation_id)
        else:
            leaf_id, leaf_pos = cur.leaf_msg_id, cur.leaf_storage_index
    next_head = HistoryHead(
        history_rev=cur.history_rev + 1,
        prefix_epoch=cur.prefix_epoch + (1 if branch_changed else 0),
        canonical_count=new_count,
        leaf_msg_id=leaf_id,
        leaf_storage_index=leaf_pos,
    )
    conn.execute(
        "UPDATE conversations SET history_rev=?, prefix_epoch=?, history_count=?, "
        "leaf_msg_id=?, leaf_storage_index=? WHERE id=?",
        (
            next_head.history_rev,
            next_head.prefix_epoch,
            next_head.canonical_count,
            next_head.leaf_msg_id,
            next_head.leaf_storage_index,
            conversation_id,
        ),
    )
    if branch_changed:
        # Conservative default 0 (entire prefix) if a caller omits mutated_from_storage_index.
        cut_pos = max(0, int(mutated_from_storage_index)) if mutated_from_storage_index is not None else 0
        conn.execute(
            "INSERT OR REPLACE INTO conversation_prefix_cuts "
            "(conversation_id, prefix_epoch, min_storage_index) VALUES (?, ?, ?)",
            (conversation_id, next_head.prefix_epoch, cut_pos),
        )
    return next_head


def _as_read(msg: dict[str, Any]) -> dict[str, Any]:
    """The incoming record in the shape ``_row_to_dict`` reads it back."""
    out = dict(msg)
    meta = out.get("metadata")
    if isinstance(meta, dict) and cast(dict[str, Any], meta).get("_inbound_content_json") and isinstance(out.get("content"), str):
        try:
            out["content"] = json.loads(out["content"])
        except (ValueError, TypeError):
            pass
    if out.get("isMeta") is None and out.get("is_meta"):
        out["isMeta"] = True
    return out


def prepare_bulk_insert_row(msg: dict[str, Any]) -> tuple[Any, ...]:
    """Validate and serialize one message dict into a SQLite INSERT tuple (run outside write lock)."""
    cid = _require_nonempty_str(msg.get("conversation_id"), "msg['conversation_id']")
    uid = _require_nonempty_str(msg.get("user_id"), "msg['user_id']")
    mid = _require_nonempty_str(msg.get("_msg_id"), "msg['_msg_id']")
    role = _require_nonempty_str(msg.get("role"), "msg['role']")
    msg_index_raw = msg.get("_msg_index")
    if not isinstance(msg_index_raw, int) or isinstance(msg_index_raw, bool):
        raise TypeError(f"msg['_msg_index'] must be int, got {type(msg_index_raw).__name__}")
    tool_calls = msg.get("tool_calls")
    if tool_calls is not None and not isinstance(tool_calls, list):
        raise TypeError(f"msg['tool_calls'] must be list or None, got {type(tool_calls).__name__}")
    metadata = msg.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise TypeError(f"msg['metadata'] must be dict or None, got {type(metadata).__name__}")
    rs_raw = msg.get("reasoning_seconds")
    if rs_raw is None:
        reasoning_seconds: float | None = None
    elif _is_real_number(rs_raw):
        reasoning_seconds = float(rs_raw)
    else:
        raise TypeError(f"msg['reasoning_seconds'] must be numeric or None, got {type(rs_raw).__name__}")
    created_at_raw = msg.get("created_at")
    created_at = float(cast(Any, created_at_raw)) if _is_real_number(created_at_raw) else _now_ts()
    parent_id = msg.get("_parent_msg_id")
    if parent_id is not None and not isinstance(parent_id, str):
        raise TypeError(f"msg['_parent_msg_id'] must be str or None, got {type(parent_id).__name__}")

    def _coerce_ct(v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            return v if v else None
        if isinstance(v, (bytes, bytearray)):
            return v.decode("utf-8", errors="replace")
        return None

    is_meta_val = msg.get("isMeta")
    is_meta_int = 1 if (is_meta_val is True or is_meta_val == 1 or is_meta_val == "true") else 0
    kind_raw = msg.get("kind")
    kind_val = kind_raw if (isinstance(kind_raw, str) and kind_raw) else None
    te_raw = msg.get("task_event")
    task_event_json_val = _dumps_or_none(te_raw) if isinstance(te_raw, dict) else None
    is_canonical_int = 0 if msg.get("is_canonical") == 0 else 1
    return (
        mid, cid, uid, role,
        msg.get("content"), msg.get("content_ciphertext"),
        _dumps_or_none(tool_calls), _coerce_ct(msg.get("tool_calls_ciphertext")),
        msg.get("tool_call_id"),
        msg.get("reasoning_content"), _coerce_ct(msg.get("reasoning_content_ciphertext")),
        reasoning_seconds, _coerce_ct(msg.get("reasoning_seconds_ciphertext")),
        msg.get("run_id"), msg.get("arrival"), _dumps_or_none(metadata),
        msg_index_raw, parent_id, created_at,
        is_meta_int, kind_val, task_event_json_val,
        msg_index_raw, is_canonical_int,
    )


def bulk_insert_new_conversation_messages(
    conversation_id: str,
    rows: Sequence[tuple[Any, ...]],
    *,
    connection: sqlite3.Connection | None = None,
) -> HistoryHead | None:
    """Bulk-insert canonical messages into a brand-new conversation in one ``executemany`` + one head sync."""
    if not rows:
        return None
    with (nullcontext(connection) if connection is not None else transaction(immediate=True)) as conn:
        pre_head = load_head_state(conversation_id, connection=conn)
        conn.executemany(
            """
            INSERT OR REPLACE INTO messages (
                msg_id, conversation_id, user_id, role,
                content, content_ciphertext,
                tool_calls_json, tool_calls_ciphertext, tool_call_id,
                reasoning_content, reasoning_content_ciphertext,
                reasoning_seconds, reasoning_seconds_ciphertext,
                run_id, arrival, metadata_json,
                msg_index, parent_msg_id, created_at,
                is_meta, kind, task_event_json, seq, is_canonical
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        canonical_rows = [r for r in rows if int(r[23]) == 1]
        if not canonical_rows or pre_head is None:
            return pre_head
        last_row = canonical_rows[-1]
        return sync_head_state(
            conn,
            conversation_id,
            branch_changed=False,
            count_delta=len(canonical_rows),
            new_leaf=(str(last_row[0]), int(last_row[16])),
            pre_head=pre_head,
        )


def save_message(msg: dict[str, Any], *, connection: sqlite3.Connection | None = None,
                 reencode_key: bytes | None = None,
                 defer_head_sync: bool = False) -> None:
    """Full-row upsert. ``msg`` must include:

      - ``_msg_id`` (non-empty str)
      - ``conversation_id`` (non-empty str) — not present in the Redis blob;
        caller injects from the parsed conversation key.
      - ``user_id`` (non-empty str) — same.
      - ``role`` (non-empty str) — NOT NULL column.
      - ``_msg_index`` (int)

    Optional:
      - ``_parent_msg_id``, ``content``, ``content_ciphertext``,
        ``tool_call_id``, ``reasoning_content``, ``run_id``, ``arrival``
      - ``tool_calls`` (list or None) — serialized to ``tool_calls_json``
      - ``metadata`` (dict or None) — serialized to ``metadata_json``
      - ``reasoning_seconds`` (numeric or None)
      - ``created_at`` (numeric) — defaults to now if absent/non-numeric

    Raises TypeError / ValueError on bad input — never silently swallows.

    Identity invariant (last line of defence below ``store._persist_one_message``):
    overwriting an existing ``msg_id`` must not change its model-visible content.
    Compare ciphertext bytes first. A supplied key allows verifying a newly
    encrypted field against the previous plaintext under the SQLite write lock.
    Violations raise :class:`MessageIdentityViolation`.
    """
    if not isinstance(msg, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise TypeError(f"msg must be dict, got {type(msg).__name__}")
    cid = _require_nonempty_str(msg.get("conversation_id"), "msg['conversation_id']")
    uid = _require_nonempty_str(msg.get("user_id"), "msg['user_id']")
    mid = _require_nonempty_str(msg.get("_msg_id"), "msg['_msg_id']")
    role = _require_nonempty_str(msg.get("role"), "msg['role']")

    msg_index_raw = msg.get("_msg_index")
    if not isinstance(msg_index_raw, int) or isinstance(msg_index_raw, bool):
        raise TypeError(
            f"msg['_msg_index'] must be int, got {type(msg_index_raw).__name__}"
        )

    tool_calls = msg.get("tool_calls")
    if tool_calls is not None and not isinstance(tool_calls, list):
        raise TypeError(
            f"msg['tool_calls'] must be list or None, got {type(tool_calls).__name__}"
        )

    metadata = msg.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise TypeError(
            f"msg['metadata'] must be dict or None, got {type(metadata).__name__}"
        )

    rs_raw = msg.get("reasoning_seconds")
    if rs_raw is None:
        reasoning_seconds: float | None = None
    elif _is_real_number(rs_raw):
        reasoning_seconds = float(rs_raw)
    else:
        raise TypeError(
            f"msg['reasoning_seconds'] must be numeric or None, "
            f"got {type(rs_raw).__name__}"
        )

    created_at_raw = msg.get("created_at")
    created_at = float(cast(Any, created_at_raw)) if _is_real_number(created_at_raw) else _now_ts()

    parent_id = msg.get("_parent_msg_id")
    if parent_id is not None and not isinstance(parent_id, str):
        raise TypeError(
            f"msg['_parent_msg_id'] must be str or None, "
            f"got {type(parent_id).__name__}"
        )

    # Encrypted-conv ciphertext fields (None-safe; only assistant msgs of
    # encrypted convs have these). Pass-through — no decode/validate, since
    # the server may not have K_conv to verify.
    def _coerce_ct(v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            return v if v else None
        # 容错：偶尔 caller 可能把 bytes 传进来
        if isinstance(v, (bytes, bytearray)):
            return v.decode("utf-8", errors="replace")
        return None

    tool_calls_ct = _coerce_ct(msg.get("tool_calls_ciphertext"))
    reasoning_content_ct = _coerce_ct(msg.get("reasoning_content_ciphertext"))
    reasoning_seconds_ct = _coerce_ct(msg.get("reasoning_seconds_ciphertext"))

    # task_event 系字段：legacy Redis blob 是顶层 `isMeta` / `kind` / `task_event`。
    # is_meta 用 INTEGER 落（True/1/"true" → 1，否则 0）；task_event 是 dict，序列化到
    # task_event_json。三者由 server.py:11260 写入 task_event 消息时产生。
    is_meta_val = msg.get("isMeta")
    is_meta_int = 1 if (is_meta_val is True or is_meta_val == 1 or is_meta_val == "true") else 0
    kind_raw = msg.get("kind")
    kind_val = kind_raw if (isinstance(kind_raw, str) and kind_raw) else None
    te_raw = msg.get("task_event")
    task_event_json_val = _dumps_or_none(te_raw) if isinstance(te_raw, dict) else None

    # is_canonical：默认 1（当前有效消息）；仅显式传 0 才算 orphan（回填旧版本时用）。
    is_canonical_int = 0 if msg.get("is_canonical") == 0 else 1

    with (nullcontext(connection) if connection is not None else transaction(immediate=True)) as conn:
        pre_head = None if defer_head_sync else load_head_state(cid, connection=conn)
        existing_row = conn.execute(
            "SELECT * FROM messages WHERE conversation_id=? AND msg_id=?", (cid, mid),
        ).fetchone()
        if existing_row is not None:
            from ..message_semantics import compare_stored
            comparison = compare_stored(_as_read(msg), _row_to_dict(existing_row), reencode_key)
            if not comparison.same or comparison.reencoded or comparison.empty_encrypted:
                field = comparison.differs or "ciphertext encoding"
                raise MessageIdentityViolation(
                    f"model-visible {field} changed under an existing msg_id; issue a new id")
            # Preserve original created_at when updating an existing message without an explicit timestamp.
            if not _is_real_number(created_at_raw) and _is_real_number(existing_row["created_at"]):
                created_at = float(existing_row["created_at"])
        was_same_canonical = existing_row is not None and bool(existing_row["is_canonical"])
        old_pos = int(existing_row["msg_index"]) if was_same_canonical and existing_row is not None else None
        if metadata is not None:
            typed_metadata = cast(dict[str, Any], metadata)
            previous_created = (
                existing_row["created_at"]
                if (existing_row is not None and str(existing_row["user_id"]) == uid)
                else created_at_raw
            )
            if isinstance(typed_metadata.get("timestamp"), str):
                metadata = _metadata_for_write(typed_metadata, previous_created)
        # canonical 写：先把同位（conv, msg_index）的另一条 canonical 旧行降级为 orphan，
        # 而不是让 INSERT OR REPLACE 撞部分唯一索引把它删掉——这是「保留旧版本」的关键。
        # msg_id 相同的本行不降级（下面 OR REPLACE 原地更新它，is_canonical 保持 1）。
        # orphan 写（is_canonical=0，回填）不触发降级、也不受部分唯一索引约束。
        demoted_count = 0
        if is_canonical_int == 1:
            demoted_cur = conn.execute(
                "UPDATE messages SET is_canonical=0 "
                "WHERE conversation_id=? AND msg_index=? AND is_canonical=1 AND msg_id<>?",
                (cid, msg_index_raw, mid),
            )
            demoted_count = int(demoted_cur.rowcount or 0)
        conn.execute(
            """
            INSERT OR REPLACE INTO messages (
                msg_id, conversation_id, user_id, role,
                content, content_ciphertext,
                tool_calls_json, tool_calls_ciphertext, tool_call_id,
                reasoning_content, reasoning_content_ciphertext,
                reasoning_seconds, reasoning_seconds_ciphertext,
                run_id, arrival, metadata_json,
                msg_index, parent_msg_id, created_at,
                is_meta, kind, task_event_json, seq, is_canonical
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                mid,
                cid,
                uid,
                role,
                msg.get("content"),
                msg.get("content_ciphertext"),
                _dumps_or_none(tool_calls),
                tool_calls_ct,
                msg.get("tool_call_id"),
                msg.get("reasoning_content"),
                reasoning_content_ct,
                reasoning_seconds,
                reasoning_seconds_ct,
                msg.get("run_id"),
                msg.get("arrival"),
                _dumps_or_none(metadata),
                msg_index_raw,
                parent_id,
                created_at,
                is_meta_int,
                kind_val,
                task_event_json_val,
                # Phase 0：seq 暂镜像 msg_index（追加场景与位置同序、可比较）。
                # 后续阶段引入每对话单调计数器后改为真正的创建序。
                msg_index_raw,
                is_canonical_int,
            ),
        )
        if not defer_head_sync and pre_head is not None:
            if is_canonical_int == 1:
                delta_count = 1 - (1 if was_same_canonical else 0) - demoted_count
                pure_append = (
                    (not was_same_canonical)
                    and demoted_count == 0
                    and msg_index_raw > pre_head.leaf_storage_index
                )
                if msg_index_raw >= pre_head.leaf_storage_index:
                    new_leaf: tuple[str | None, int] | None = (mid, msg_index_raw)
                    recompute_leaf = False
                elif was_same_canonical and old_pos == pre_head.leaf_storage_index:
                    new_leaf = None
                    recompute_leaf = True
                else:
                    new_leaf = (pre_head.leaf_msg_id, pre_head.leaf_storage_index)
                    recompute_leaf = False
                mutated_from = (
                    (min(msg_index_raw, old_pos) if old_pos is not None else msg_index_raw)
                    if not pure_append
                    else None
                )
                sync_head_state(
                    conn,
                    cid,
                    branch_changed=not pure_append,
                    count_delta=delta_count,
                    new_leaf=new_leaf,
                    recompute_leaf=recompute_leaf,
                    pre_head=pre_head,
                    mutated_from_storage_index=mutated_from,
                )
            elif was_same_canonical:
                sync_head_state(
                    conn,
                    cid,
                    branch_changed=True,
                    count_delta=-1,
                    recompute_leaf=(old_pos == pre_head.leaf_storage_index),
                    pre_head=pre_head,
                    mutated_from_storage_index=old_pos if old_pos is not None else 0,
                )


def get_message(conv_id: str, msg_id: str) -> dict[str, Any] | None:
    _require_nonempty_str(conv_id, "conv_id")
    _require_nonempty_str(msg_id, "msg_id")
    row = get_conn().execute(
        "SELECT * FROM messages WHERE conversation_id = ? AND msg_id = ?",
        (conv_id, msg_id),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def get_reference_anchor(
    conv_id: str, user_id: str, *, msg_id: str = "", run_id: str = "",
) -> tuple[list[dict[str, Any]], bool]:
    """精确身份查询：只返回 canonical；第二项表示原身份有被替换（丢弃）的产物。

    身份重发（同一条消息的模型可见内容被改写，换了新 msg_id）不算替换：msg_id 锚
    跟随 ``superseded_by`` 链读当前版本，run 锚不把被重发的旧版本算作替换产物。
    regenerate/截断丢弃的版本没有接替者，仍算替换。"""
    if bool(msg_id) == bool(run_id):
        raise ValueError("Exactly one reference anchor is required")
    clause = "msg_id = ?" if msg_id else "run_id = ? AND role = 'assistant'"
    rows = get_conn().execute(
        f"SELECT * FROM messages WHERE conversation_id = ? AND user_id = ? AND {clause} ORDER BY msg_index",
        (conv_id, user_id, msg_id or run_id),
    ).fetchall()
    canonical = [_row_to_dict(row) for row in rows if row["is_canonical"]]
    discarded = [row for row in rows if not row["is_canonical"]
                 and current_successor(conv_id, str(row["msg_id"]), owner_id=user_id) is None]
    if msg_id and not canonical and rows and not discarded:
        successor = current_successor(conv_id, msg_id, owner_id=user_id)
        if successor is not None:
            return get_reference_anchor(conv_id, user_id, msg_id=successor)
    return canonical, bool(discarded)


def get_reference_tool_results(
    conv_id: str, user_id: str, run_id: str, calls: dict[str, list[int]],
) -> list[dict[str, Any]]:
    """老工具消息没有 run_id，按本 run 解出的 tool_call_id 精确关联，绝不按相邻位置猜。"""
    result: list[dict[str, Any]] = []
    call_ids = list(calls)
    for offset in range(0, len(call_ids), 500):
        chunk = call_ids[offset:offset + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = get_conn().execute(
            "SELECT * FROM messages WHERE conversation_id = ? AND user_id = ? "
            "AND is_canonical = 1 AND role = 'tool' AND (run_id = ? OR run_id IS NULL OR run_id = '') "
            f"AND tool_call_id IN ({placeholders}) ORDER BY msg_index",
            (conv_id, user_id, run_id, *chunk),
        ).fetchall()
        for row in rows:
            if not row["run_id"]:
                # call id 可能跨 run 重用。老 tool 还须处于发起该调用的 assistant
                # 与下一条 assistant 之间；这只是验证调用配对，run 锚仍来自明确 run_id。
                origin = max((i for i in calls[row["tool_call_id"]] if i < row["msg_index"]), default=-1)
                if origin < 0:
                    continue
                intervening = get_conn().execute(
                    "SELECT 1 FROM messages WHERE conversation_id = ? AND user_id = ? "
                    "AND is_canonical = 1 AND role = 'assistant' AND msg_index > ? AND msg_index < ? LIMIT 1",
                    (conv_id, user_id, origin, row["msg_index"]),
                ).fetchone()
                if intervening is not None:
                    continue
            result.append(_row_to_dict(row))
    return result


def get_assistant_msg_by_run(conv_id: str, run_id: str) -> tuple[str, dict[str, Any]] | None:
    """本 run 最新的 assistant 消息 ``(msg_id, metadata_dict)``；找不到返回 None。

    服务端 TTS 用它把生成音频的 COS URL 挂到对应回复上（messages 有 run_id 列 + idx_msg_run）。
    """
    _require_nonempty_str(conv_id, "conv_id")
    _require_nonempty_str(run_id, "run_id")
    row = get_conn().execute(
        """
        SELECT msg_id, metadata_json FROM messages
        WHERE conversation_id = ? AND run_id = ? AND role = 'assistant' AND is_canonical = 1
        ORDER BY msg_index DESC LIMIT 1
        """,
        (conv_id, run_id),
    ).fetchone()
    if row is None:
        return None
    meta = _loads_or_none(row["metadata_json"])
    _check_metadata_clock(meta)
    return row["msg_id"], cast(Dict[str, Any], meta) if isinstance(meta, dict) else {}


def update_message_metadata(conv_id: str, msg_id: str, metadata: dict[str, Any]) -> bool:
    """只覆盖某条消息的 ``metadata_json``（不碰其它列，避免全字段回写的加密/序列化风险）。
    命中该行返回 True。PK 是 (conversation_id, msg_id)，故需 conv_id 定位。"""
    _require_nonempty_str(conv_id, "conv_id")
    _require_nonempty_str(msg_id, "msg_id")
    if not isinstance(metadata, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise TypeError(f"metadata must be dict, got {type(metadata).__name__}")
    with transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT created_at, role, metadata_json FROM messages WHERE conversation_id=? AND msg_id=?", (conv_id, msg_id),
        ).fetchone()
        if row is None:
            return False
        # Identity invariant: in-place metadata writes may not change what the model
        # sees under this id (user metadata line / attachments, assistant replay data).
        from ..message_semantics import metadata_view
        before = _loads_or_none(row[2])
        before_meta = cast(dict[str, Any], before) if isinstance(before, dict) else {}
        if metadata_view({"role": row[1], "metadata": before_meta}) != metadata_view({"role": row[1], "metadata": metadata}):
            raise ValueError("model-visible metadata change requires a new message identity")
        cur = conn.execute(
            "UPDATE messages SET metadata_json = ? WHERE conversation_id = ? AND msg_id = ?",
            (json.dumps(_metadata_for_write(metadata, row[0]), ensure_ascii=False), conv_id, msg_id),
        )
        return cur.rowcount > 0


def get_messages_batch(conv_id: str, msg_ids: list[str]) -> list[dict[str, Any]]:
    """Fetch many messages by id within one conversation.

    Returns rows in natural ``msg_index ASC`` order (not caller-supplied
    order — re-sort client-side if you need that). Empty / all-invalid
    input → ``[]``.
    """
    _require_nonempty_str(conv_id, "conv_id")
    if not isinstance(msg_ids, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise TypeError(f"msg_ids must be list, got {type(msg_ids).__name__}")
    ids = [m for m in msg_ids if isinstance(m, str) and m]  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    rows = get_conn().execute(
        f"""
        SELECT * FROM messages
        WHERE conversation_id = ? AND msg_id IN ({placeholders})
        ORDER BY msg_index ASC
        """,
        (conv_id, *ids),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_conv_messages(
    conv_id: str, page: int = 1, page_size: int = 50
) -> list[dict[str, Any]]:
    """Oldest-first page within a conversation (``msg_index ASC``). Canonical only."""
    _require_nonempty_str(conv_id, "conv_id")
    limit, offset = _clamp_page(page, page_size)
    if limit == 0:
        return []
    rows = get_conn().execute(
        """
        SELECT * FROM messages
        WHERE conversation_id = ? AND is_canonical = 1
        ORDER BY msg_index ASC
        LIMIT ? OFFSET ?
        """,
        (conv_id, limit, offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_all_messages(page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
    """Newest-first page across all conversations — admin / debug surface. Canonical only."""
    limit, offset = _clamp_page(page, page_size)
    if limit == 0:
        return []
    rows = get_conn().execute(
        """
        SELECT * FROM messages
        WHERE is_canonical = 1
        ORDER BY created_at DESC
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def delete_conversation_messages(
    conv_id: str, *, connection: sqlite3.Connection | None = None,
) -> int:
    """Bulk-delete every message in a conversation. Returns row count.

    Largely redundant with the FK CASCADE that fires when the parent
    conversation row is deleted; useful when clearing messages while
    keeping the conversation row.
    """
    _require_nonempty_str(conv_id, "conv_id")
    with (nullcontext(connection) if connection is not None else transaction(immediate=True)) as conn:
        pre_head = load_head_state(conv_id, connection=conn)
        cur = conn.execute(
            "DELETE FROM messages WHERE conversation_id = ?", (conv_id,)
        )
        if pre_head is not None and (cur.rowcount > 0 or pre_head.canonical_count > 0):
            sync_head_state(
                conn,
                conv_id,
                branch_changed=True,
                count_delta=-pre_head.canonical_count,
                new_leaf=(None, -1),
                pre_head=pre_head,
                mutated_from_storage_index=0,
            )
            conn.execute(
                "UPDATE conversations SET message_count = 0 WHERE id = ?",
                (conv_id,),
            )
        return cur.rowcount


def count_conv_messages(conv_id: str) -> int:
    _require_nonempty_str(conv_id, "conv_id")
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ? AND is_canonical = 1",
        (conv_id,),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def count_all_messages() -> int:
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM messages WHERE is_canonical = 1"
    ).fetchone()
    return int(row["n"]) if row is not None else 0


init_schema()


def count_canonical_messages(conversation_id: str, *, owner_id: str = "") -> int:
    row = get_conn().execute(
        "SELECT count(*) FROM messages WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?)",
        (conversation_id, owner_id, owner_id),
    ).fetchone()
    return int(row[0])


def message_canonical_state(conversation_id: str, msg_id: str, *, owner_id: str) -> bool | None:
    row = get_conn().execute(
        'SELECT is_canonical FROM messages WHERE conversation_id=? AND user_id=? AND msg_id=?',
        (conversation_id, owner_id, msg_id),
    ).fetchone()
    return bool(row[0]) if row is not None else None


def canonical_message_ids(conversation_id: str, *, owner_id: str) -> list[str]:
    return [str(row[0]) for row in get_conn().execute(
        'SELECT msg_id FROM messages WHERE conversation_id=? AND user_id=? AND is_canonical=1 ORDER BY msg_index',
        (conversation_id, owner_id),
    )]


def canonical_message_positions(conversation_id: str, *, owner_id: str) -> list[tuple[str, int]]:
    """Logical order and stored positions are distinct; historical positions may have gaps."""
    return [(str(row[0]), int(row[1])) for row in get_conn().execute(
        'SELECT msg_id,msg_index FROM messages WHERE conversation_id=? AND user_id=? AND is_canonical=1 ORDER BY msg_index',
        (conversation_id, owner_id),
    )]


def relink_parent(conversation_id: str, old_id: str, new_id: str) -> int:
    """Identity reissue: canonical successors point at the new id; the old row
    records its successor. Parent/successor links are not model-visible."""
    _require_nonempty_str(conversation_id, "conversation_id")
    _require_nonempty_str(old_id, "old_id")
    _require_nonempty_str(new_id, "new_id")
    with transaction() as conn:
        conn.execute(
            "UPDATE messages SET superseded_by=? WHERE conversation_id=? AND msg_id=? AND is_canonical=0",
            (new_id, conversation_id, old_id),
        )
        cur = conn.execute(
            "UPDATE messages SET parent_msg_id=? WHERE conversation_id=? AND parent_msg_id=? AND is_canonical=1",
            (new_id, conversation_id, old_id),
        )
        return cur.rowcount


def current_successor(conversation_id: str, msg_id: str, *, owner_id: str, max_hops: int = 64) -> str | None:
    """The canonical id that replaced ``msg_id`` through identity reissues, or
    ``None`` if it was discarded (regenerate/truncation) rather than reissued."""
    current = msg_id
    for _ in range(max_hops):
        row = get_conn().execute(
            "SELECT is_canonical, superseded_by FROM messages WHERE conversation_id=? AND user_id=? AND msg_id=?",
            (conversation_id, owner_id, current),
        ).fetchone()
        if row is None:
            return None
        if row[0]:
            return current if current != msg_id else None
        if not row[1]:
            return None
        current = str(row[1])
    return None


def canonical_identity_prefix(conversation_id: str, *, owner_id: str, count: int,
                              connection: sqlite3.Connection | None = None) -> list[str]:
    """Ordered canonical ids of the first ``count`` messages (index scan, no bodies)."""
    conn = connection or get_conn()
    return [str(row[0]) for row in conn.execute(
        'SELECT msg_id FROM messages WHERE conversation_id=? AND user_id=? AND is_canonical=1 '
        'ORDER BY msg_index LIMIT ?',
        (conversation_id, owner_id, max(0, int(count))),
    )]


def canonical_message_slot(
    conversation_id: str,
    msg_id: str,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> int | None:
    """O(1) PK lookup returning ``msg_index`` if ``msg_id`` is currently canonical."""
    if not conversation_id or not msg_id:
        return None
    conn = connection or get_conn()
    row = conn.execute(
        "SELECT msg_index FROM messages "
        "WHERE conversation_id=? AND msg_id=? AND is_canonical=1 AND (?='' OR user_id=?)",
        (conversation_id, msg_id, owner_id, owner_id),
    ).fetchone()
    return int(row[0]) if row is not None else None


def canonical_message_slots(
    conversation_id: str,
    msg_ids: Sequence[str],
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> dict[str, int]:
    """Bounded PK batch lookup mapping each canonical ``msg_id`` in ``msg_ids`` to ``msg_index``.

    Hits ``PRIMARY KEY (conversation_id, msg_id)`` directly without reading or
    decrypting message bodies.
    """
    if not conversation_id or not msg_ids:
        return {}
    unique_ids: list[str] = list(dict.fromkeys(mid for mid in msg_ids if mid))
    if not unique_ids:
        return {}
    conn = connection or get_conn()
    found: dict[str, int] = {}
    for start in range(0, len(unique_ids), 500):
        chunk = unique_ids[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT msg_id, msg_index FROM messages "
            f"WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            f"AND msg_id IN ({placeholders})",
            (conversation_id, owner_id, owner_id, *chunk),
        ).fetchall()
        for row in rows:
            found[str(row[0])] = int(row[1])
    return found


def canonical_prefix_membership(
    conversation_id: str,
    msg_ids: Sequence[str],
    *,
    owner_id: str = "",
    leaf_storage_index: int | None = None,
    anchor_msg_id: str | None = None,
    anchor_logical_index: int | None = None,
    fallback_canonical_count: int | None = None,
    connection: sqlite3.Connection | None = None,
) -> set[str]:
    """Read-only canonical prefix ID membership check inside a single SQLite read snapshot."""
    if not conversation_id or not msg_ids:
        return set()
    unique_ids: list[str] = list(dict.fromkeys(mid for mid in msg_ids if mid))
    if not unique_ids:
        return set()
    ctx = nullcontext(connection) if connection is not None else transaction(immediate=False)
    with ctx as conn:
        slots = canonical_message_slots(
            conversation_id, unique_ids, owner_id=owner_id, connection=conn,
        )
        if not slots:
            return set()
        if anchor_msg_id is not None:
            max_slot = canonical_message_slot(
                conversation_id, anchor_msg_id, owner_id=owner_id, connection=conn,
            )
        elif anchor_logical_index is not None:
            snap_head = load_head_state(conversation_id, owner_id=owner_id, connection=conn)
            snap_count = (
                snap_head.canonical_count
                if snap_head is not None
                else fallback_canonical_count
            )
            resolved = canonical_slot_at_logical_index(
                conversation_id,
                anchor_logical_index,
                owner_id=owner_id,
                canonical_count=snap_count,
                connection=conn,
            )
            max_slot = resolved[1] if resolved is not None else None
        else:
            max_slot = leaf_storage_index
        if max_slot is None:
            return set()
        return {mid for mid, slot in slots.items() if slot <= max_slot}


def canonical_slot_at_logical_index(
    conversation_id: str,
    logical_index: int,
    *,
    owner_id: str = "",
    canonical_count: int | None = None,
    connection: sqlite3.Connection | None = None,
) -> tuple[str, int] | None:
    """Resolve logical offset ``logical_index`` to ``(msg_id, msg_index)``.

    Uses reverse index scan when ``logical_index`` is closer to the tail so
    tail edits/splices stay O(1) even on 100k-message conversations.
    """
    if logical_index < 0:
        return None
    conn = connection or get_conn()
    if canonical_count is not None:
        if logical_index >= canonical_count:
            return None
        from_tail = canonical_count - 1 - logical_index
        if from_tail < logical_index:
            row = conn.execute(
                "SELECT msg_id, msg_index FROM messages "
                "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
                "ORDER BY msg_index DESC LIMIT 1 OFFSET ?",
                (conversation_id, owner_id, owner_id, from_tail),
            ).fetchone()
            return (str(row[0]), int(row[1])) if row is not None else None
    row = conn.execute(
        "SELECT msg_id, msg_index FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
        "ORDER BY msg_index ASC LIMIT 1 OFFSET ?",
        (conversation_id, owner_id, owner_id, logical_index),
    ).fetchone()
    return (str(row[0]), int(row[1])) if row is not None else None


def canonical_predecessor_slot(
    conversation_id: str,
    storage_index: int,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> tuple[str, int] | None:
    """Nearest canonical predecessor before ``storage_index`` via ``idx_msg_conv_canon_idx``."""
    conn = connection or get_conn()
    row = conn.execute(
        "SELECT msg_id, msg_index FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index < ? "
        "ORDER BY msg_index DESC LIMIT 1",
        (conversation_id, owner_id, owner_id, storage_index),
    ).fetchone()
    return (str(row[0]), int(row[1])) if row is not None else None


def canonical_successor_slot(
    conversation_id: str,
    storage_index: int,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> tuple[str, int] | None:
    """Nearest canonical successor after ``storage_index`` via ``idx_msg_conv_canon_idx``."""
    conn = connection or get_conn()
    row = conn.execute(
        "SELECT msg_id, msg_index FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index > ? "
        "ORDER BY msg_index ASC LIMIT 1",
        (conversation_id, owner_id, owner_id, storage_index),
    ).fetchone()
    return (str(row[0]), int(row[1])) if row is not None else None


def canonical_tail_after(
    conversation_id: str,
    *,
    after_storage_index: int,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Fetch only canonical rows strictly after ``after_storage_index`` in storage order."""
    conn = connection or get_conn()
    rows = conn.execute(
        "SELECT * FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index > ? "
        "ORDER BY msg_index ASC",
        (conversation_id, owner_id, owner_id, after_storage_index),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def canonical_recent_messages(
    conversation_id: str,
    *,
    limit: int = 20,
    max_storage_index: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Fetch up to ``limit`` newest canonical messages (newest-first) for bounded preview lookup."""
    if limit <= 0:
        return []
    conn = connection or get_conn()
    if max_storage_index is not None:
        rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index <= ? "
            "ORDER BY msg_index DESC LIMIT ?",
            (conversation_id, owner_id, owner_id, max_storage_index, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "ORDER BY msg_index DESC LIMIT ?",
            (conversation_id, owner_id, owner_id, limit),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def demote_canonical_after(
    conversation_id: str,
    *,
    after_storage_index: int | None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
    defer_head_sync: bool = False,
) -> int:
    """Demote canonical rows after ``after_storage_index`` (or all if ``None``) to orphan.

    Uses ``idx_msg_conv_canon_idx`` so tail truncation/splice is O(dropped), never O(N).
    Returns the number of demoted rows.
    """
    _require_nonempty_str(conversation_id, "conversation_id")
    with (nullcontext(connection) if connection is not None else transaction(immediate=True)) as conn:
        pre_head = None if defer_head_sync else load_head_state(conversation_id, owner_id=owner_id, connection=conn)
        if after_storage_index is None:
            cur = conn.execute(
                "UPDATE messages SET is_canonical = 0 "
                "WHERE conversation_id = ? AND is_canonical = 1 AND (?='' OR user_id=?)",
                (conversation_id, owner_id, owner_id),
            )
        else:
            cur = conn.execute(
                "UPDATE messages SET is_canonical = 0 "
                "WHERE conversation_id = ? AND is_canonical = 1 AND (?='' OR user_id=?) AND msg_index > ?",
                (conversation_id, owner_id, owner_id, after_storage_index),
            )
        demoted = int(cur.rowcount or 0)
        if not defer_head_sync and pre_head is not None and demoted > 0:
            sync_head_state(
                conn,
                conversation_id,
                branch_changed=True,
                count_delta=-demoted,
                new_leaf=(None, -1) if after_storage_index is None else None,
                recompute_leaf=(after_storage_index is not None),
                pre_head=pre_head,
                mutated_from_storage_index=0 if after_storage_index is None else (after_storage_index + 1),
            )
        return demoted


def demote_non_canonical_except(
    conversation_id: str,
    canonical_msg_ids: Sequence[str],
    *,
    connection: sqlite3.Connection | None = None,
    defer_head_sync: bool = False,
) -> int:
    """Cold-path orphan demotion for full-rewrite compatibility; keeps SQL inside DAO."""
    _require_nonempty_str(conversation_id, "conversation_id")
    with (nullcontext(connection) if connection is not None else transaction(immediate=True)) as conn:
        pre_head = None if defer_head_sync else load_head_state(conversation_id, connection=conn)
        if not canonical_msg_ids:
            cur = conn.execute(
                "UPDATE messages SET is_canonical = 0 "
                "WHERE conversation_id = ? AND is_canonical = 1",
                (conversation_id,),
            )
            demoted = int(cur.rowcount or 0)
            if not defer_head_sync and pre_head is not None and (demoted > 0 or pre_head.canonical_count > 0):
                sync_head_state(
                    conn,
                    conversation_id,
                    branch_changed=True,
                    count_delta=-pre_head.canonical_count,
                    new_leaf=(None, -1),
                    pre_head=pre_head,
                    mutated_from_storage_index=0,
                )
            return demoted
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _trim_canonical (msg_id TEXT PRIMARY KEY)")
        conn.execute("DELETE FROM _trim_canonical")
        conn.executemany(
            "INSERT OR IGNORE INTO _trim_canonical (msg_id) VALUES (?)",
            [(m,) for m in canonical_msg_ids],
        )
        min_demoted_row = conn.execute(
            "SELECT MIN(msg_index) FROM messages WHERE conversation_id = ? "
            "AND is_canonical = 1 "
            "AND msg_id NOT IN (SELECT msg_id FROM _trim_canonical)",
            (conversation_id,),
        ).fetchone()
        min_demoted_pos = (
            int(min_demoted_row[0])
            if (min_demoted_row is not None and min_demoted_row[0] is not None)
            else 0
        )
        cur = conn.execute(
            "UPDATE messages SET is_canonical = 0 WHERE conversation_id = ? "
            "AND is_canonical = 1 "
            "AND msg_id NOT IN (SELECT msg_id FROM _trim_canonical)",
            (conversation_id,),
        )
        demoted = int(cur.rowcount or 0)
        if not defer_head_sync and pre_head is not None and demoted > 0:
            sync_head_state(
                conn,
                conversation_id,
                branch_changed=True,
                recompute_count=True,
                recompute_leaf=True,
                pre_head=pre_head,
                mutated_from_storage_index=min_demoted_pos,
            )
        return demoted


# ---------------------------------------------------------------------------
# Bounded / windowed read & intent queries (all indexed via PK or idx_msg_conv_canon_idx)
# ---------------------------------------------------------------------------


def load_canonical_tail(
    conversation_id: str,
    limit: int,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Fetch the newest ``limit`` canonical messages in ascending logical order."""
    _require_nonempty_str(conversation_id, "conversation_id")
    n = max(0, int(limit))
    if n == 0:
        return []
    conn = connection or get_conn()
    rows = conn.execute(
        "SELECT * FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
        "ORDER BY msg_index DESC LIMIT ?",
        (conversation_id, owner_id, owner_id, n),
    ).fetchall()
    rows.reverse()
    return [_row_to_dict(r) for r in rows]


def load_canonical_range(
    conversation_id: str,
    *,
    logical_start: int = 0,
    limit: int | None = None,
    canonical_count: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Fetch canonical messages ``[logical_start, logical_start + limit)`` bounded in SQL.

    When the requested slice sits at or near the tail, scans ``idx_msg_conv_canon_idx``
    in reverse (``ORDER BY msg_index DESC``) so loading the active tail of a 100k-message
    conversation reads only ``O(log N + k)`` index entries instead of skipping 100k rows.
    """
    _require_nonempty_str(conversation_id, "conversation_id")
    start = max(0, int(logical_start))
    if limit is not None and limit <= 0:
        return []
    conn = connection or get_conn()
    total = canonical_count
    if total is None:
        head = load_head_state(conversation_id, owner_id=owner_id, connection=conn)
        if head is not None:
            total = head.canonical_count
    if total is not None:
        if start >= total:
            return []
        actual_limit = (total - start) if limit is None else min(int(limit), total - start)
        if actual_limit <= 0:
            return []
        from_tail = total - (start + actual_limit)
        if from_tail < start:
            if from_tail == 0:
                rows = conn.execute(
                    "SELECT * FROM messages "
                    "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
                    "ORDER BY msg_index DESC LIMIT ?",
                    (conversation_id, owner_id, owner_id, actual_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM messages "
                    "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
                    "ORDER BY msg_index DESC LIMIT ? OFFSET ?",
                    (conversation_id, owner_id, owner_id, actual_limit, from_tail),
                ).fetchall()
            rows.reverse()
            return [_row_to_dict(r) for r in rows]
        rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "ORDER BY msg_index ASC LIMIT ? OFFSET ?",
            (conversation_id, owner_id, owner_id, actual_limit, start),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    if limit is None:
        rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "ORDER BY msg_index ASC LIMIT -1 OFFSET ?",
            (conversation_id, owner_id, owner_id, start),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "ORDER BY msg_index ASC LIMIT ? OFFSET ?",
            (conversation_id, owner_id, owner_id, int(limit), start),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def load_canonical_at_logical_indices(
    conversation_id: str,
    indices: Sequence[int],
    *,
    canonical_count: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> dict[int, dict[str, Any]]:
    """Point-fetch specific logical indices (e.g. ``tail_start - 1``, ``reinject_indices``)."""
    _require_nonempty_str(conversation_id, "conversation_id")
    unique = sorted({int(i) for i in indices if int(i) >= 0})
    if not unique:
        return {}
    conn = connection or get_conn()
    total = canonical_count
    if total is None:
        head = load_head_state(conversation_id, owner_id=owner_id, connection=conn)
        if head is not None:
            total = head.canonical_count
    out: dict[int, dict[str, Any]] = {}
    for idx in unique:
        if total is not None and idx >= total:
            continue
        rows = load_canonical_range(
            conversation_id,
            logical_start=idx,
            limit=1,
            canonical_count=total,
            owner_id=owner_id,
            connection=conn,
        )
        if rows:
            out[idx] = rows[0]
    return out


def iter_canonical_id_batches(
    conversation_id: str,
    *,
    end_count: int | None = None,
    batch_size: int = 2000,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> Iterator[list[str]]:
    """Explicit keyset-paginated cold reader of canonical ``msg_id`` values (zero bodies)."""
    _require_nonempty_str(conversation_id, "conversation_id")
    size = max(1, int(batch_size))
    limit_total = None if end_count is None else max(0, int(end_count))
    if limit_total == 0:
        return
    conn = connection or get_conn()
    last_pos: int | None = None
    yielded = 0
    while True:
        want = size if limit_total is None else min(size, limit_total - yielded)
        if want <= 0:
            break
        if last_pos is None:
            rows = conn.execute(
                "SELECT msg_id, msg_index FROM messages "
                "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
                "ORDER BY msg_index ASC LIMIT ?",
                (conversation_id, owner_id, owner_id, want),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT msg_id, msg_index FROM messages "
                "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index > ? "
                "ORDER BY msg_index ASC LIMIT ?",
                (conversation_id, owner_id, owner_id, last_pos, want),
            ).fetchall()
        if not rows:
            break
        yield [str(r[0]) for r in rows]
        yielded += len(rows)
        last_pos = int(rows[-1][1])
        if len(rows) < want:
            break


def iter_canonical_boundary_identities(
    conversation_id: str,
    *,
    end_count: int,
    batch_size: int = 2000,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Keyset-paginated identity metadata ``(_msg_id, _msg_index, role, run_id)`` (zero bodies)."""
    _require_nonempty_str(conversation_id, "conversation_id")
    limit_total = max(0, int(end_count))
    if limit_total == 0:
        return
    size = max(1, int(batch_size))
    conn = connection or get_conn()
    last_pos: int | None = None
    yielded = 0
    while yielded < limit_total:
        want = min(size, limit_total - yielded)
        if last_pos is None:
            rows = conn.execute(
                "SELECT msg_id, msg_index, role, run_id FROM messages "
                "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
                "ORDER BY msg_index ASC LIMIT ?",
                (conversation_id, owner_id, owner_id, want),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT msg_id, msg_index, role, run_id FROM messages "
                "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index > ? "
                "ORDER BY msg_index ASC LIMIT ?",
                (conversation_id, owner_id, owner_id, last_pos, want),
            ).fetchall()
        if not rows:
            break
        yield [
            {
                "_msg_id": r[0],
                "_msg_index": int(r[1]),
                "role": r[2],
                "run_id": r[3],
            }
            for r in rows
        ]
        yielded += len(rows)
        last_pos = int(rows[-1][1])
        if len(rows) < want:
            break


def iter_canonical_message_batches(
    conversation_id: str,
    *,
    start: int = 0,
    end: int | None = None,
    batch_size: int = 500,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Explicit keyset-paginated cold reader of canonical message dicts in ``[start, end)``."""
    _require_nonempty_str(conversation_id, "conversation_id")
    lo = max(0, int(start))
    hi = None if end is None else max(lo, int(end))
    if hi is not None and hi <= lo:
        return
    size = max(1, int(batch_size))
    conn = connection or get_conn()
    head = load_head_state(conversation_id, owner_id=owner_id, connection=conn)
    total = head.canonical_count if head is not None else None
    if total is not None and lo >= total:
        return
    first_pos: int | None = None
    if lo > 0:
        slot = canonical_slot_at_logical_index(
            conversation_id, lo, owner_id=owner_id, canonical_count=total, connection=conn,
        )
        if slot is None:
            return
        first_pos = slot[1]
    yielded = 0
    max_items = None if hi is None else (hi - lo)
    last_pos: int | None = None
    while True:
        want = size if max_items is None else min(size, max_items - yielded)
        if want <= 0:
            break
        if last_pos is None:
            if first_pos is None:
                rows = conn.execute(
                    "SELECT * FROM messages "
                    "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
                    "ORDER BY msg_index ASC LIMIT ?",
                    (conversation_id, owner_id, owner_id, want),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM messages "
                    "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index >= ? "
                    "ORDER BY msg_index ASC LIMIT ?",
                    (conversation_id, owner_id, owner_id, first_pos, want),
                ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages "
                "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index > ? "
                "ORDER BY msg_index ASC LIMIT ?",
                (conversation_id, owner_id, owner_id, last_pos, want),
            ).fetchall()
        if not rows:
            break
        yield [_row_to_dict(r) for r in rows]
        yielded += len(rows)
        last_pos = int(rows[-1]["msg_index"])
        if len(rows) < want:
            break


def _canonical_logical_index_for_slot(
    conn: sqlite3.Connection,
    conversation_id: str,
    slot: int,
    *,
    owner_id: str = "",
) -> int:
    """Resolve storage ``slot`` to logical index using nearest-end count."""
    head = load_head_state(conversation_id, owner_id=owner_id, connection=conn)
    if head is not None and head.canonical_count > 0:
        if slot == head.leaf_storage_index:
            return head.canonical_count - 1
        # When the target is in the upper half of storage indices, count from the tail
        # (msg_index > slot) instead of from 0 so tail lookups stay O(tail) on 100k convs.
        if head.leaf_storage_index > 0 and slot > (head.leaf_storage_index // 2):
            after_row = conn.execute(
                "SELECT COUNT(*) FROM messages "
                "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index > ?",
                (conversation_id, owner_id, owner_id, slot),
            ).fetchone()
            return max(0, head.canonical_count - 1 - int(after_row[0]))
    row = conn.execute(
        "SELECT COUNT(*) FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND msg_index < ?",
        (conversation_id, owner_id, owner_id, slot),
    ).fetchone()
    return int(row[0])


def canonical_logical_index_of_msg_id(
    conversation_id: str,
    msg_id: str,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> tuple[int, int] | None:
    """Resolve ``msg_id`` to ``(logical_index, storage_index)`` via PK + nearest-end index count."""
    if not conversation_id or not msg_id:
        return None
    conn = connection or get_conn()
    slot = canonical_message_slot(conversation_id, msg_id, owner_id=owner_id, connection=conn)
    if slot is None:
        return None
    return (_canonical_logical_index_for_slot(conn, conversation_id, slot, owner_id=owner_id), slot)


def list_user_turn_logical_indices_in_db(
    conversation_id: str,
    *,
    max_count: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> list[int]:
    """Return logical indices of standalone user turns using plaintext columns only (zero decrypt)."""
    _require_nonempty_str(conversation_id, "conversation_id")
    if max_count is not None and int(max_count) <= 0:
        return []
    conn = connection or get_conn()
    if max_count is not None:
        rows = conn.execute(
            "WITH ranked AS ("
            "  SELECT ROW_NUMBER() OVER (ORDER BY msg_index ASC) - 1 AS logical_idx,"
            "         role, is_meta, arrival "
            "  FROM messages "
            "  WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "  ORDER BY msg_index ASC LIMIT ?"
            ") "
            "SELECT logical_idx FROM ranked "
            "WHERE role='user' AND COALESCE(is_meta, 0)=0 AND (arrival IS NULL OR arrival <> 'injection')",
            (conversation_id, owner_id, owner_id, int(max_count)),
        ).fetchall()
    else:
        rows = conn.execute(
            "WITH ranked AS ("
            "  SELECT ROW_NUMBER() OVER (ORDER BY msg_index ASC) - 1 AS logical_idx,"
            "         role, is_meta, arrival "
            "  FROM messages "
            "  WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "  ORDER BY msg_index ASC"
            ") "
            "SELECT logical_idx FROM ranked "
            "WHERE role='user' AND COALESCE(is_meta, 0)=0 AND (arrival IS NULL OR arrival <> 'injection')",
            (conversation_id, owner_id, owner_id),
        ).fetchall()
    return [int(r[0]) for r in rows]


def find_rewind_anchor_before_in_db(
    conversation_id: str,
    *,
    before_storage_index: int,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> tuple[str, str] | None:
    """Find nearest preceding rewind anchor (standalone user or non-injected task_event) before storage index."""
    _require_nonempty_str(conversation_id, "conversation_id")
    conn = connection or get_conn()
    rows = conn.execute(
        "SELECT msg_id, is_meta, kind, task_event_json FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
        "AND msg_index < ? AND role='user' AND (arrival IS NULL OR arrival <> 'injection') "
        "AND (COALESCE(is_meta, 0)=0 OR (is_meta=1 AND kind='task_event' AND task_event_json IS NOT NULL AND task_event_json <> '')) "
        "ORDER BY msg_index DESC LIMIT 8",
        (conversation_id, owner_id, owner_id, int(before_storage_index)),
    ).fetchall()
    for row in rows:
        mid = str(row["msg_id"] or "")
        if not mid:
            continue
        if not row["is_meta"]:
            return (mid, "user")
        te = _loads_or_none(row["task_event_json"])
        if isinstance(te, dict):
            return (mid, "task_event")
    return None


def has_assistant_tool_calls_in_range(
    conversation_id: str,
    *,
    min_storage_index: int | None = None,
    max_storage_index: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> bool:
    """Bounded existence check for assistant messages carrying tool_calls (plain or encrypted) in range."""
    if not conversation_id:
        return False
    conn = connection or get_conn()
    clauses = [
        "conversation_id=?",
        "is_canonical=1",
        "(?='' OR user_id=?)",
        "role='assistant'",
        "((tool_calls_json IS NOT NULL AND tool_calls_json <> '' AND tool_calls_json <> '[]') "
        " OR (tool_calls_ciphertext IS NOT NULL AND tool_calls_ciphertext <> ''))",
    ]
    params: list[Any] = [conversation_id, owner_id, owner_id]
    if min_storage_index is not None:
        clauses.append("msg_index >= ?")
        params.append(int(min_storage_index))
    if max_storage_index is not None:
        clauses.append("msg_index <= ?")
        params.append(int(max_storage_index))
    row = conn.execute(
        f"SELECT 1 FROM messages WHERE {' AND '.join(clauses)} LIMIT 1",
        tuple(params),
    ).fetchone()
    return row is not None


def get_first_ciphertext_in_db(
    conversation_id: str,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> str | None:
    """Return one stored ciphertext string from canonical messages via LIMIT 1 (key validation)."""
    if not conversation_id:
        return None
    conn = connection or get_conn()
    row = conn.execute(
        "SELECT content_ciphertext, tool_calls_ciphertext, "
        "       reasoning_content_ciphertext, reasoning_seconds_ciphertext "
        "FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
        "AND ((content_ciphertext IS NOT NULL AND content_ciphertext <> '') "
        "  OR (tool_calls_ciphertext IS NOT NULL AND tool_calls_ciphertext <> '') "
        "  OR (reasoning_content_ciphertext IS NOT NULL AND reasoning_content_ciphertext <> '') "
        "  OR (reasoning_seconds_ciphertext IS NOT NULL AND reasoning_seconds_ciphertext <> '')) "
        "ORDER BY msg_index ASC LIMIT 1",
        (conversation_id, owner_id, owner_id),
    ).fetchone()
    if row is None:
        return None
    for idx in range(4):
        val = row[idx]
        if isinstance(val, str) and val:
            return val
    return None


def load_rounds_window_raw(
    conversation_id: str,
    *,
    limit_rounds: int = 1,
    before_round_index: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], int]:
    """Load only the requested round slice for ``_read_conversation_with_kconv(rounds_mode=True)``.

    Identifies round boundaries using plaintext ``role``/``is_meta``/``msg_index`` columns
    only, then loads full message rows ONLY for the selected ``[start_round, end_round)`` range.
    Returns ``(rows, round_meta, total_canonical_count)``.
    """
    _require_nonempty_str(conversation_id, "conversation_id")
    conn = connection or get_conn()
    head = load_head_state(conversation_id, owner_id=owner_id, connection=conn)
    if head is not None:
        total_msg_count = head.canonical_count
    else:
        cnt_row = conn.execute(
            "SELECT COUNT(*) FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?)",
            (conversation_id, owner_id, owner_id),
        ).fetchone()
        total_msg_count = int(cnt_row[0]) if cnt_row is not None else 0

    # Round start boundaries = first non-meta row (if not role='user') + every non-meta role='user' row.
    first_non_meta = conn.execute(
        "SELECT msg_index, role FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) AND COALESCE(is_meta, 0)=0 "
        "ORDER BY msg_index ASC LIMIT 1",
        (conversation_id, owner_id, owner_id),
    ).fetchone()
    user_rows = conn.execute(
        "SELECT msg_index FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
        "AND COALESCE(is_meta, 0)=0 AND role='user' "
        "ORDER BY msg_index ASC",
        (conversation_id, owner_id, owner_id),
    ).fetchall()
    start_positions: list[int] = [int(r[0]) for r in user_rows]
    if first_non_meta is not None:
        first_pos = int(first_non_meta["msg_index"])
        if not start_positions or start_positions[0] != first_pos:
            start_positions.insert(0, first_pos)
    elif not start_positions:
        # Empty conversation: preserve legacy round_meta shape (total_rounds=1, empty slice).
        return (
            [],
            {
                "total_rounds": 1,
                "round_start_index": 0,
                "round_end_index": 0,
                "has_more": False,
            },
            total_msg_count,
        )

    total_rounds = len(start_positions)
    lr = max(1, min(int(limit_rounds or 1), 50))
    if before_round_index is not None:
        end_round = max(0, min(int(before_round_index), total_rounds))
    else:
        end_round = total_rounds
    start_round = max(0, end_round - lr)

    round_meta: dict[str, Any] = {
        "total_rounds": total_rounds,
        "round_start_index": start_round,
        "round_end_index": max(start_round, end_round - 1),
        "has_more": start_round > 0,
    }
    if start_round >= end_round or start_round >= total_rounds:
        return ([], round_meta, total_msg_count)

    min_pos = start_positions[start_round]
    if end_round < total_rounds:
        max_excl_pos = start_positions[end_round]
        raw_rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "AND COALESCE(is_meta, 0)=0 AND msg_index >= ? AND msg_index < ? "
            "ORDER BY msg_index ASC",
            (conversation_id, owner_id, owner_id, min_pos, max_excl_pos),
        ).fetchall()
    else:
        raw_rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "AND COALESCE(is_meta, 0)=0 AND msg_index >= ? "
            "ORDER BY msg_index ASC",
            (conversation_id, owner_id, owner_id, min_pos),
        ).fetchall()
    return ([_row_to_dict(r) for r in raw_rows], round_meta, total_msg_count)


def count_user_turns_in_db(
    conversation_id: str,
    *,
    min_storage_index: int | None = None,
    max_storage_index: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> int:
    """Count standalone user turns matching ``_is_standalone_user_turn`` in SQLite."""
    _require_nonempty_str(conversation_id, "conversation_id")
    conn = connection or get_conn()
    clauses = [
        "conversation_id=?",
        "is_canonical=1",
        "(?='' OR user_id=?)",
        "role='user'",
        "COALESCE(is_meta, 0)=0",
        "(arrival IS NULL OR arrival <> 'injection')",
    ]
    params: list[Any] = [conversation_id, owner_id, owner_id]
    if min_storage_index is not None:
        clauses.append("msg_index >= ?")
        params.append(int(min_storage_index))
    if max_storage_index is not None:
        clauses.append("msg_index <= ?")
        params.append(int(max_storage_index))
    row = conn.execute(
        f"SELECT COUNT(*) FROM messages WHERE {' AND '.join(clauses)}",
        tuple(params),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def find_last_user_turn_in_db(
    conversation_id: str,
    *,
    before_storage_index: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> tuple[int, dict[str, Any]] | None:
    """Return ``(logical_index, message_dict)`` for the newest standalone user turn in SQLite."""
    _require_nonempty_str(conversation_id, "conversation_id")
    conn = connection or get_conn()
    if before_storage_index is not None:
        row = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "AND role='user' AND COALESCE(is_meta, 0)=0 AND (arrival IS NULL OR arrival <> 'injection') "
            "AND msg_index < ? ORDER BY msg_index DESC LIMIT 1",
            (conversation_id, owner_id, owner_id, int(before_storage_index)),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "AND role='user' AND COALESCE(is_meta, 0)=0 AND (arrival IS NULL OR arrival <> 'injection') "
            "ORDER BY msg_index DESC LIMIT 1",
            (conversation_id, owner_id, owner_id),
        ).fetchone()
    if row is None:
        return None
    msg = _row_to_dict(row)
    pos = int(row["msg_index"])
    return (_canonical_logical_index_for_slot(conn, conversation_id, pos, owner_id=owner_id), msg)


def has_any_tool_activity_in_db(
    conversation_id: str,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> bool:
    """Bounded existence check for any tool call or tool result in canonical history."""
    if not conversation_id:
        return False
    conn = connection or get_conn()
    row = conn.execute(
        "SELECT 1 FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
        "AND (role='tool' "
        "  OR (tool_calls_json IS NOT NULL AND tool_calls_json <> '' AND tool_calls_json <> '[]') "
        "  OR (tool_calls_ciphertext IS NOT NULL AND tool_calls_ciphertext <> '')) "
        "LIMIT 1",
        (conversation_id, owner_id, owner_id),
    ).fetchone()
    return row is not None


def has_tool_result_in_db(
    conversation_id: str,
    tool_call_id: str,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> bool:
    """Bounded existence check for a canonical tool result matching ``tool_call_id``."""
    if not conversation_id or not tool_call_id:
        return False
    conn = connection or get_conn()
    row = conn.execute(
        "SELECT 1 FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
        "AND role='tool' AND tool_call_id=? LIMIT 1",
        (conversation_id, owner_id, owner_id, tool_call_id),
    ).fetchone()
    return row is not None


def has_protected_history_in_db(
    conversation_id: str,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> bool:
    """Bounded existence check for any canonical message carrying ``protected_agent_run``."""
    if not conversation_id:
        return False
    conn = connection or get_conn()
    row = conn.execute(
        "SELECT 1 FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
        "AND metadata_json LIKE '%protected_agent_run%' LIMIT 1",
        (conversation_id, owner_id, owner_id),
    ).fetchone()
    return row is not None


def find_tool_call_message_in_db(
    conversation_id: str,
    tool_call_id: str,
    *,
    before_storage_index: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> tuple[int, dict[str, Any]] | None:
    """Locate the newest canonical assistant row containing ``tool_call_id``.

    Checks plaintext ``tool_calls_json`` and ``metadata_json`` (``protected_tool_call_ids``)
    first; callers with an active K_conv may additionally decrypt encrypted assistant rows
    when plaintext lookup misses.
    """
    if not conversation_id or not tool_call_id:
        return None
    conn = connection or get_conn()
    pattern = f"%{tool_call_id}%"
    if before_storage_index is not None:
        rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "AND role='assistant' AND msg_index < ? "
            "AND (tool_calls_json LIKE ? OR metadata_json LIKE ?) "
            "ORDER BY msg_index DESC LIMIT 32",
            (conversation_id, owner_id, owner_id, int(before_storage_index), pattern, pattern),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "AND role='assistant' "
            "AND (tool_calls_json LIKE ? OR metadata_json LIKE ?) "
            "ORDER BY msg_index DESC LIMIT 32",
            (conversation_id, owner_id, owner_id, pattern, pattern),
        ).fetchall()
    for row in rows:
        msg = _row_to_dict(row)
        tcs = msg.get("tool_calls")
        matched = False
        if isinstance(tcs, list):
            for tc in cast(list[Any], tcs):
                if isinstance(tc, dict) and cast(dict[str, Any], tc).get("id") == tool_call_id:
                    matched = True
                    break
        if not matched:
            meta = msg.get("metadata")
            ids = cast(dict[str, Any], meta).get("protected_tool_call_ids") if isinstance(meta, dict) else None
            if msg.get("tool_calls_ciphertext") and isinstance(ids, list) and tool_call_id in ids:
                matched = True
        if matched:
            pos = int(row["msg_index"])
            return (_canonical_logical_index_for_slot(conn, conversation_id, pos, owner_id=owner_id), msg)
    return None


def iter_encrypted_tool_call_assistants_reverse(
    conversation_id: str,
    *,
    before_storage_index: int | None = None,
    batch_size: int = 128,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Reverse keyset-paginated scan of encrypted assistant rows carrying ``tool_calls_ciphertext``."""
    if not conversation_id:
        return
    conn = connection or get_conn()
    size = max(1, int(batch_size))
    upper: int | None = int(before_storage_index) if before_storage_index is not None else None
    while True:
        if upper is None:
            rows = conn.execute(
                "SELECT * FROM messages "
                "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
                "AND role='assistant' AND tool_calls_ciphertext IS NOT NULL AND tool_calls_ciphertext <> '' "
                "ORDER BY msg_index DESC LIMIT ?",
                (conversation_id, owner_id, owner_id, size),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages "
                "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
                "AND role='assistant' AND tool_calls_ciphertext IS NOT NULL AND tool_calls_ciphertext <> '' "
                "AND msg_index < ? ORDER BY msg_index DESC LIMIT ?",
                (conversation_id, owner_id, owner_id, upper, size),
            ).fetchall()
        if not rows:
            break
        yield [_row_to_dict(r) for r in rows]
        upper = int(rows[-1]["msg_index"])
        if len(rows) < size:
            break


def find_task_event_ids_by_task_id(
    conversation_id: str,
    task_id: str,
    *,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> list[str]:
    """Find canonical ``task_event`` message IDs matching ``task_id`` without loading full history."""
    if not conversation_id or not task_id:
        return []
    conn = connection or get_conn()
    rows = conn.execute(
        "SELECT msg_id, task_event_json FROM messages "
        "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
        "AND role='user' AND is_meta=1 AND kind='task_event' "
        "ORDER BY msg_index ASC",
        (conversation_id, owner_id, owner_id),
    ).fetchall()
    matches: list[str] = []
    for row in rows:
        te = _loads_or_none(row["task_event_json"])
        if isinstance(te, dict) and str(cast(dict[str, Any], te).get("task_id") or "") == task_id:
            matches.append(str(row["msg_id"]))
    return matches


def load_package_action_messages(
    conversation_id: str,
    *,
    max_storage_index: int | None = None,
    owner_id: str = "",
    connection: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Load canonical assistant messages that may carry open/close tool-package calls."""
    if not conversation_id:
        return []
    conn = connection or get_conn()
    if max_storage_index is not None:
        rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "AND role='assistant' AND msg_index <= ? "
            "AND (tool_calls_json LIKE '%open_tool_packages%' "
            "  OR tool_calls_json LIKE '%close_tool_packages%' "
            "  OR (tool_calls_ciphertext IS NOT NULL AND tool_calls_ciphertext <> '')) "
            "ORDER BY msg_index ASC",
            (conversation_id, owner_id, owner_id, int(max_storage_index)),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM messages "
            "WHERE conversation_id=? AND is_canonical=1 AND (?='' OR user_id=?) "
            "AND role='assistant' "
            "AND (tool_calls_json LIKE '%open_tool_packages%' "
            "  OR tool_calls_json LIKE '%close_tool_packages%' "
            "  OR (tool_calls_ciphertext IS NOT NULL AND tool_calls_ciphertext <> '')) "
            "ORDER BY msg_index ASC",
            (conversation_id, owner_id, owner_id),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]
