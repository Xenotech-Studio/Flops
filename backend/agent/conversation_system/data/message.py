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
import sqlite3
import threading
from typing import Any, Dict, cast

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


def save_message(msg: dict[str, Any], *, connection: sqlite3.Connection | None = None,
                 reencode_key: bytes | None = None) -> None:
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
        if metadata is not None:
            typed_metadata = cast(dict[str, Any], metadata)
            previous = conn.execute(
                "SELECT created_at FROM messages WHERE conversation_id=? AND msg_id=? AND user_id=?",
                (cid, mid, uid),
            ).fetchone() if isinstance(typed_metadata.get("timestamp"), str) else None
            metadata = _metadata_for_write(typed_metadata, previous[0] if previous is not None else created_at_raw)
        # canonical 写：先把同位（conv, msg_index）的另一条 canonical 旧行降级为 orphan，
        # 而不是让 INSERT OR REPLACE 撞部分唯一索引把它删掉——这是「保留旧版本」的关键。
        # msg_id 相同的本行不降级（下面 OR REPLACE 原地更新它，is_canonical 保持 1）。
        # orphan 写（is_canonical=0，回填）不触发降级、也不受部分唯一索引约束。
        if is_canonical_int == 1:
            conn.execute(
                "UPDATE messages SET is_canonical=0 "
                "WHERE conversation_id=? AND msg_index=? AND is_canonical=1 AND msg_id<>?",
                (cid, msg_index_raw, mid),
            )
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


def delete_conversation_messages(conv_id: str) -> int:
    """Bulk-delete every message in a conversation. Returns row count.

    Largely redundant with the FK CASCADE that fires when the parent
    conversation row is deleted; useful when clearing messages while
    keeping the conversation row.
    """
    _require_nonempty_str(conv_id, "conv_id")
    with transaction() as conn:
        cur = conn.execute(
            "DELETE FROM messages WHERE conversation_id = ?", (conv_id,)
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
