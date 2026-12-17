"""Conversation DAO — SQLite-backed.

SQLite owns the canonical conversation row. The hot in-memory dict carries
an open-ended ``meta`` sub-dict (opened_tool_packages, usage_runs, …) which
round-trips through the ``meta_json`` TEXT column so new keys don't require
a schema change.

Promoted columns are the ones we filter or sort on (user_id, updated_at,
fork lineage). Foreign keys from messages / compactions tables (added in
sibling modules) will reference ``conversations(id)`` with ON DELETE CASCADE.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Callable, Dict, Iterable, cast

from infra.sqlite import _ensure_columns, _now_ts, get_conn, transaction  # pyright: ignore[reportPrivateUsage] —— 同包内部共用
from agent.conversation_system.data import archives

# 这些字段由授权事务独占更新；普通会话的旧内存快照不得撤销或扩大授权。
CONVERSATION_GRANT_FIELDS = (
    "authorized_conversations", "authorized_conversations_ciphertext",
    "authorized_conversation_scopes",
)


def update_conversation_grants(
    conv_id: str, user_id: str,
    update: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """在 SQLite 写事务内读改写整批授权，失败回滚，不吞掉持久化错误。"""
    with transaction() as conn:
        # BEGIN 是 deferred；先取写锁，再读 map，避免并发读到同一旧版本。
        conn.execute("UPDATE conversations SET id = id WHERE id = ? AND user_id = ?", (conv_id, user_id))
        row = conn.execute(
            "SELECT meta_json FROM conversations WHERE id = ? AND user_id = ?",
            (conv_id, user_id),
        ).fetchone()
        if row is None:
            raise ValueError("Conversation not found")
        meta: dict[str, Any] = json.loads(row["meta_json"] or "{}")
        patch = update(meta)
        if set(patch) - set(CONVERSATION_GRANT_FIELDS):
            raise ValueError("Unexpected grant field")
        meta.update(patch)
        conn.execute(
            "UPDATE conversations SET meta_json = ? WHERE id = ? AND user_id = ?",
            (json.dumps(meta, ensure_ascii=False), conv_id, user_id),
        )
    return patch

# meta_json 解析是会话列表的热点：GET /api/conversations 全量一次要解 900+ 条 / 11.6MB，
# stdlib json 实测 139ms、orjson 70ms（2.0×）。orjson 不在硬依赖里，缺了就退回 stdlib。
# 现网全表 3482 条 meta_json 两个解析器逐条同解、orjson 零失败，但 orjson 比 stdlib 严格
# （拒收 stdlib json.dumps 会写出的裸 NaN/Infinity），所以解析失败时再退回 stdlib 兜一次：
# 只快、不改变任何一条能被 stdlib 解开的数据的行为。
try:  # pragma: no cover - 取决于部署环境是否装了 orjson
    import orjson as _orjson

    def _loads(raw: Any) -> Any:
        try:
            return _orjson.loads(raw)
        except ValueError:
            return json.loads(raw)

except ImportError:  # pragma: no cover

    def _loads(raw: Any) -> Any:
        return json.loads(raw)

TABLE_NAME = "conversations"

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id                         TEXT PRIMARY KEY,
        user_id                    TEXT NOT NULL,
        title                      TEXT,
        title_rev                  INTEGER NOT NULL DEFAULT 0,
        title_ciphertext           TEXT,
        encrypted                  INTEGER NOT NULL DEFAULT 0,
        k_conv_blob                TEXT,
        model                      TEXT,
        message_count              INTEGER NOT NULL DEFAULT 0,
        history_rev                INTEGER DEFAULT 0,
        prefix_epoch               INTEGER NOT NULL DEFAULT 0,
        history_count              INTEGER NOT NULL DEFAULT 0,
        leaf_msg_id                TEXT,
        leaf_storage_index         INTEGER NOT NULL DEFAULT -1,
        active_context_summary_id  TEXT,
        forked_from_conv_id        TEXT,
        forked_from_msg_id         TEXT,
        lineage_root_id            TEXT,
        meta_json                  TEXT,
        created_at                 REAL NOT NULL,
        updated_at                 REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_conv_user_updated ON conversations(user_id, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_conv_updated      ON conversations(updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_conv_forked_from  ON conversations(forked_from_conv_id)",
)

# Hard ceiling on page_size to reject pathological requests.
_LIST_MAX = 500

_schema_ready = False
_schema_lock = threading.Lock()


def init_schema() -> None:
    """Idempotent table + index bootstrap.

    Called automatically at module import; also exposed so tests / scripts
    can re-bootstrap after pointing ``_sqlite.DB_PATH`` at a fresh file.
    Safe to call concurrently — double-checked locking guards the CREATE.
    """
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = get_conn()
        for stmt in (*_SCHEMA, *archives.SCHEMA):
            conn.execute(stmt)
        # Existing databases gain revision/head columns without changing activity timestamps.
        # Note: existing rows receive NULL history_rev so load_head_state lazily
        # computes exact canonical count/leaf once on first read or write.
        _ensure_columns(conn, TABLE_NAME, {
            "title_rev": "INTEGER NOT NULL DEFAULT 0",
            "history_rev": "INTEGER",
            "prefix_epoch": "INTEGER NOT NULL DEFAULT 0",
            "history_count": "INTEGER NOT NULL DEFAULT 0",
            "leaf_msg_id": "TEXT",
            "leaf_storage_index": "INTEGER NOT NULL DEFAULT -1",
        })
        _schema_ready = True


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    raw = row["meta_json"]
    if raw:
        try:
            loaded = _loads(raw)
        except ValueError:  # json / orjson 的 JSONDecodeError 都是 ValueError 子类
            loaded = None
        if isinstance(loaded, dict):
            meta = cast(Dict[str, Any], loaded)
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "title": row["title"],
        "title_ciphertext": row["title_ciphertext"],
        "encrypted": bool(row["encrypted"]),
        "k_conv_blob": row["k_conv_blob"],
        "model": row["model"],
        "message_count": int(row["message_count"]),
        "active_context_summary_id": row["active_context_summary_id"],
        "forked_from_conv_id": row["forked_from_conv_id"],
        "forked_from_msg_id": row["forked_from_msg_id"],
        "lineage_root_id": row["lineage_root_id"],
        "meta": meta,
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def save_conversation(conv: dict[str, Any]) -> None:
    """Full-row upsert. Matches Redis SET semantics: caller passes the
    complete merged dict; partial updates must be merged client-side first.

    ``meta`` (dict, optional) is serialized into ``meta_json``.
    ``created_at`` / ``updated_at`` default to now if absent or non-numeric.
    Raises ``TypeError`` / ``ValueError`` on bad input — never silently
    swallows.
    """
    if not isinstance(conv, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise TypeError(f"conv must be dict, got {type(conv).__name__}")
    cid = _require_nonempty_str(conv.get("id"), "conv['id']")
    uid = _require_nonempty_str(conv.get("user_id"), "conv['user_id']")

    now = _now_ts()
    created_at = conv.get("created_at")
    updated_at = conv.get("updated_at")
    created_at_f = float(created_at) if isinstance(created_at, (int, float)) else now
    updated_at_f = float(updated_at) if isinstance(updated_at, (int, float)) else now

    meta = conv.get("meta")
    if meta is not None and not isinstance(meta, dict):
        raise TypeError(f"conv['meta'] must be dict or None, got {type(meta).__name__}")
    meta_json = json.dumps(meta, ensure_ascii=False) if meta else None

    mc_raw = conv.get("message_count", 0)
    try:
        message_count = int(mc_raw) if mc_raw is not None else 0
    except (TypeError, ValueError) as e:
        raise ValueError(f"conv['message_count'] must be int-coercible: {mc_raw!r}") from e

    with transaction() as conn:
        # Acquire write lock before SELECT without touching PK `id` (which would
        # trigger SQLite FK child-table verification over all messages rows).
        conn.execute("UPDATE conversations SET updated_at = updated_at WHERE id = ?", (cid,))
        previous = conn.execute("SELECT meta_json FROM conversations WHERE id = ?", (cid,)).fetchone()
        if previous is not None:
            previous_meta: dict[str, Any] = json.loads(previous["meta_json"] or "{}")
            merged_meta = dict(cast(dict[str, Any], meta or {}))
            for field in (*CONVERSATION_GRANT_FIELDS, "context_projection_state_v1", "context_projection_prefix_proof_v1"):
                if field in previous_meta:
                    merged_meta[field] = previous_meta[field]
                else:
                    merged_meta.pop(field, None)
            meta_json = json.dumps(merged_meta, ensure_ascii=False)
            conv["meta"] = merged_meta
            state = merged_meta.get("context_projection_state_v1")
            if isinstance(state, dict):
                # Only the atomic generation transaction may advance this mirror.
                conv["active_context_summary_id"] = cast(dict[str, Any], state).get("active_summary_id")
        elif meta:
            # New/forked conversations adopt their own boundary through CAS. Do
            # not accept another conversation's frozen identity map as authority.
            initial_meta = dict(cast(dict[str, Any], meta))
            initial_meta.pop("context_projection_state_v1", None)
            initial_meta.pop("context_projection_prefix_proof_v1", None)
            meta_json = json.dumps(initial_meta, ensure_ascii=False)
            conv["meta"] = initial_meta
        # UPSERT (not INSERT OR REPLACE). SQLite REPLACE deletes the existing
        # row before inserting, which fires ON DELETE CASCADE on the messages
        # and compactions FKs — wiping out all child rows. The UPSERT form
        # below updates columns in-place without ever deleting the parent row.
        # `created_at` is preserved from the existing row to keep the original
        # creation timestamp stable across re-saves.
        conn.execute(
            """
            INSERT INTO conversations (
                id, user_id, title, title_ciphertext, encrypted, k_conv_blob,
                model, message_count, active_context_summary_id,
                forked_from_conv_id, forked_from_msg_id, lineage_root_id,
                meta_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                user_id = excluded.user_id,
                -- All title writers (manual, agent, encryption upgrade) converge here.
                -- Compare atomically; never trust a revision from Redis or a stale caller.
                title_rev = conversations.title_rev + CASE WHEN
                    conversations.title IS NOT excluded.title
                    OR conversations.title_ciphertext IS NOT excluded.title_ciphertext
                    OR conversations.encrypted IS NOT excluded.encrypted
                    OR conversations.k_conv_blob IS NOT excluded.k_conv_blob
                    THEN 1 ELSE 0 END,
                title = excluded.title,
                title_ciphertext = excluded.title_ciphertext,
                encrypted = excluded.encrypted,
                k_conv_blob = excluded.k_conv_blob,
                model = excluded.model,
                message_count = excluded.message_count,
                active_context_summary_id = excluded.active_context_summary_id,
                forked_from_conv_id = excluded.forked_from_conv_id,
                forked_from_msg_id = excluded.forked_from_msg_id,
                lineage_root_id = excluded.lineage_root_id,
                meta_json = excluded.meta_json,
                created_at = conversations.created_at,
                updated_at = excluded.updated_at
            """,
            (
                cid,
                uid,
                conv.get("title"),
                conv.get("title_ciphertext"),
                1 if conv.get("encrypted") else 0,
                conv.get("k_conv_blob"),
                conv.get("model"),
                message_count,
                conv.get("active_context_summary_id"),
                conv.get("forked_from_conv_id"),
                conv.get("forked_from_msg_id"),
                conv.get("lineage_root_id"),
                meta_json,
                created_at_f,
                updated_at_f,
            ),
        )


def get_conversation(conv_id: str) -> dict[str, Any] | None:
    _require_nonempty_str(conv_id, "conv_id")
    row = get_conn().execute(
        "SELECT * FROM conversations WHERE id = ?", (conv_id,)
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def allows_protected_reply_snapshot(user_id: str, conv_id: str) -> bool:
    row = get_conn().execute(
        """SELECT encrypted, json_extract(meta_json, '$.locked_reason') AS locked_reason
           FROM conversations WHERE id = ? AND user_id = ?""",
        (conv_id, user_id),
    ).fetchone()
    return row is not None and row["encrypted"] == 0 and not row["locked_reason"]


def recommendation_root_state(user_id: str, conv_id: str) -> dict[str, Any] | None:
    """Narrow SQLite root metadata used to verify recommendation authorization state."""
    row = get_conn().execute(
        """SELECT encrypted,
                  json_extract(meta_json, '$.locked_reason') AS locked_reason,
                  json_extract(meta_json, '$.bound_agent_id') AS bound_agent_id,
                  json_extract(meta_json, '$.agent_binding_revision') AS agent_binding_revision,
                  json_extract(meta_json, '$.active_chat_v2_run_id') AS active_chat_v2_run_id,
                  json_extract(meta_json, '$.pending_user_interaction') AS pending_user_interaction
             FROM conversations WHERE id = ? AND user_id = ?""",
        (conv_id, user_id),
    ).fetchone()
    return dict(row) if row is not None else None


def delete_conversation(conv_id: str, *, user_id: str | None = None) -> bool:
    """Delete by id. Returns True iff a row was removed.

    Sibling messages / compactions rows go away via their FK ON DELETE
    CASCADE (declared in the respective modules).
    """
    _require_nonempty_str(conv_id, "conv_id")
    with transaction() as conn:
        if user_id is None:
            cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        else:
            cur = conn.execute("DELETE FROM conversations WHERE id = ? AND user_id = ?", (conv_id, user_id))
        return cur.rowcount > 0


def _clamp_page(page: int, page_size: int) -> tuple[int, int]:
    """Return (limit, offset). page is 1-indexed; page_size clamped to _LIST_MAX."""
    if not isinstance(page, int) or page < 1:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        page = 1
    if not isinstance(page_size, int) or page_size <= 0:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return 0, 0
    limit = min(page_size, _LIST_MAX)
    return limit, (page - 1) * limit


def list_user_conversations(
    user_id: str, page: int = 1, page_size: int = 50
) -> list[dict[str, Any]]:
    """Newest-first page of one user's conversations."""
    _require_nonempty_str(user_id, "user_id")
    limit, offset = _clamp_page(page, page_size)
    if limit == 0:
        return []
    rows = get_conn().execute(
        """
        SELECT * FROM conversations
        WHERE user_id = ?
        ORDER BY updated_at DESC
        LIMIT ? OFFSET ?
        """,
        (user_id, limit, offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


#: 会话列表卡片真正会读的 meta_json 字段（标量）。列表接口只用得到这几个，
#: meta_json 里其余的（memory_impressions / usage_runs / attachments /
#: context_projection_snapshot …）没有任何列表消费方，却占了它 99% 的体积。
_CARD_META_SCALAR_FIELDS: tuple[str, ...] = (
    "bound_agent_id",
    "bound_device_id",
    "active_device_id",
    "active_chat_v2_run_id",
    "chat_v2_unread",
    "chat_v2_unread_manual",
    # 固定 80 字符左右的最后消息概括；和 title 一样由 K_conv 加密，列表只投影这两个小标量。
    "preview",
    "preview_ciphertext",
    # 异步生成的两段会话概括；同 preview 走 K_conv 加密，避免列表读取完整 meta_json。
    "summary_overall",
    "summary_overall_ciphertext",
    "summary_latest",
    "summary_latest_ciphertext",
    "flowtask_project_id",
    "flowtask_folder_id",
)

#: 同上，但值是 JSON 对象 —— json_extract 取出来是 JSON **文本**，还得在 Python 里解一次。
#: 只有这两个字段值得付这笔钱（实测 920 条里合计 ~150KB，且 cowriter_layout 只有 ~190 条有）。
_CARD_META_OBJECT_FIELDS: tuple[str, ...] = ("cowriter_layout", "client_context")

#: 卡片查询里 json_extract 之前的固定列个数（下面按位取值时的偏移量）。
_CARD_BASE_COLUMNS = 14


def list_user_conversation_cards(
    user_id: str,
    *,
    title_query: str | None = None,
) -> list[dict[str, Any]]:
    """:func:`list_user_conversations` 的窄投影版：newest-first 全量，但 ``meta``
    只带会话列表卡片会读的那几个字段。

    为什么值得单开一个查询：``SELECT *`` 会把整条 ``meta_json`` 搬进 Python 再全量
    parse，而列表只用得到 ``_CARD_META_*_FIELDS`` 那 9 个。实测某用户 920 条的
    meta_json 合计 12.1MB（memory_impressions / usage_runs / attachments 占绝大
    部分），即使用 orjson 也要 ~170ms；交给 SQLite 的 ``json_extract`` 在 C 层挑完
    只剩 ~60ms，且不再产生 12MB 的 Python 对象 churn（列表接口与流式 run 共享
    事件循环，这笔 churn 是实打实的 GIL 压力）。

    返回结构与 :func:`_row_to_dict` 一致（``meta`` 子 dict + float 时间戳），
    下游 ``hybrid_store._flatten_conv_meta`` 可以原样吃。

    注意：``json_extract`` 撞上非法 JSON 会让**整条查询**报错（``_row_to_dict``
    则是静默降级成空 meta）。调用方应捕获 :class:`sqlite3.Error` 退回全量路径。
    """
    return _list_conversation_cards(user_id, title_query=title_query)


def list_user_conversation_cards_slice(
    user_id: str,
    limit: int,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Paginated narrow card projection for ``GET /api/conversations?limit=&offset=``."""
    _require_nonempty_str(user_id, "user_id")
    if not isinstance(limit, int) or limit <= 0:  # pyright: ignore[reportUnnecessaryIsInstance]
        return []
    if not isinstance(offset, int) or offset < 0:  # pyright: ignore[reportUnnecessaryIsInstance]
        return []
    return _list_conversation_cards(user_id, limit=min(limit, _LIST_MAX), offset=offset)


def list_conversation_id_updated_pairs(user_id: str) -> list[tuple[str, float, int]]:
    """Return (id, updated_at, title_rev), without metadata or encryption material."""
    _require_nonempty_str(user_id, "user_id")
    rows = get_conn().execute(
        "SELECT id, updated_at, title_rev FROM conversations WHERE user_id = ?",
        (user_id,),
    ).fetchall()
    return [(str(row[0]), float(row[1]), int(row[2])) for row in rows]


def list_conversation_cards_by_ids(user_id: str, ids: list[str]) -> list[dict[str, Any]]:
    """Return owned cards; missing and other users' IDs are omitted."""
    if not ids:
        return []
    return _list_conversation_cards(user_id, ids)


def _list_conversation_cards(
    user_id: str,
    ids: list[str] | None = None,
    *,
    limit: int | None = None,
    offset: int = 0,
    title_query: str | None = None,
) -> list[dict[str, Any]]:
    _require_nonempty_str(user_id, "user_id")
    where_parts: list[str] = ["user_id = ?"]
    params_list: list[Any] = [user_id]
    if ids is not None:
        where_parts.append(f"id IN ({','.join('?' for _ in ids)})")
        params_list.extend(ids)
    if title_query:
        where_parts.append("encrypted = 0")
        # Push substring filter into SQL before json_extract runs on meta_json.
        # SQLite LOWER() is ASCII-only; for non-ASCII queries filter encrypted=0
        # in SQL and let Python's .casefold() handle exact Unicode matching.
        if title_query.isascii():
            escaped = title_query.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where_parts.append("LOWER(COALESCE(NULLIF(title, ''), '新对话')) LIKE ? ESCAPE '\\'")
            params_list.append(f"%{escaped}%")
    limit_sql = ""
    if limit is not None:
        limit_sql = " LIMIT ? OFFSET ?"
        params_list.extend([int(limit), int(offset)])
    meta_fields = _CARD_META_SCALAR_FIELDS + _CARD_META_OBJECT_FIELDS
    # 字段名全是本模块里写死的常量，不含外部输入 —— 可以安全拼进 SQL。
    extracts = ", ".join(f"json_extract(meta_json, '$.{f}')" for f in meta_fields)
    rows = get_conn().execute(
        f"""
        SELECT id, user_id, title, title_ciphertext, encrypted, k_conv_blob,
               model, message_count, active_context_summary_id,
               forked_from_conv_id, forked_from_msg_id, lineage_root_id,
               created_at, updated_at, {extracts}
        FROM conversations
        WHERE {' AND '.join(where_parts)}
        ORDER BY updated_at DESC{limit_sql}
        """,
        tuple(params_list),
    ).fetchall()

    n_scalar = len(_CARD_META_SCALAR_FIELDS)
    out: list[dict[str, Any]] = []
    for r in rows:
        meta: dict[str, Any] = {}
        for i, f in enumerate(_CARD_META_SCALAR_FIELDS):
            v = r[_CARD_BASE_COLUMNS + i]
            # NULL == 字段缺席（json_extract 对不存在的路径也回 NULL），与 legacy blob
            # "没设过就没有这个 key" 同义。布尔在这里是 0/1，下游一律 bool() 兜。
            if v is not None:
                meta[f] = v
        for j, f in enumerate(_CARD_META_OBJECT_FIELDS):
            v = r[_CARD_BASE_COLUMNS + n_scalar + j]
            if v is None:
                continue
            try:
                meta[f] = _loads(v)
            except ValueError:
                # 该字段存的不是 JSON 对象（不该发生）→ 当缺席。下游对这两个字段
                # 都有 isinstance(dict) 守卫，给不出脏值。
                pass
        out.append(
            {
                "id": r[0],
                "user_id": r[1],
                "title": r[2],
                "title_ciphertext": r[3],
                "encrypted": bool(r[4]),
                "k_conv_blob": r[5],
                "model": r[6],
                "message_count": int(r[7]),
                "active_context_summary_id": r[8],
                "forked_from_conv_id": r[9],
                "forked_from_msg_id": r[10],
                "lineage_root_id": r[11],
                "meta": meta,
                "created_at": float(r[12]),
                "updated_at": float(r[13]),
            }
        )
    return out


def list_user_conversations_slice(
    user_id: str, limit: int, offset: int = 0
) -> list[dict[str, Any]]:
    """Newest-first window of one user's conversations, by explicit limit/offset.

    Same rows and same ordering as ``list_user_conversations``; exists because
    ``GET /api/conversations`` pages by (limit, offset) rather than page number,
    and an offset that isn't a multiple of the page size can't be expressed as
    a page. ``limit`` is clamped to ``_LIST_MAX``.
    """
    _require_nonempty_str(user_id, "user_id")
    if not isinstance(limit, int) or limit <= 0:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return []
    if not isinstance(offset, int) or offset < 0:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        offset = 0
    rows = get_conn().execute(
        """
        SELECT * FROM conversations
        WHERE user_id = ?
        ORDER BY updated_at DESC
        LIMIT ? OFFSET ?
        """,
        (user_id, min(limit, _LIST_MAX), offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def list_all_conversations(page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
    """Newest-first page across all users — admin / debug surface."""
    limit, offset = _clamp_page(page, page_size)
    if limit == 0:
        return []
    rows = get_conn().execute(
        """
        SELECT * FROM conversations
        ORDER BY updated_at DESC
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def count_user_conversations(user_id: str) -> int:
    _require_nonempty_str(user_id, "user_id")
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM conversations WHERE user_id = ?", (user_id,)
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def patch_conversation_meta_fields(
    conv_id: str,
    user_id: str,
    patch: dict[str, Any] | None = None,
    *,
    remove_fields: list[str] | tuple[str, ...] | None = None,
) -> bool | None:
    """在 SQLite 写事务内对 meta_json 做字段级增量 patch/删除，不覆盖其他并发写者字段，也不改 updated_at。

    返回 True（已写）、False（行存在且无变更）、None（SQLite 行不存在）。
    """
    _require_nonempty_str(conv_id, "conv_id")
    _require_nonempty_str(user_id, "user_id")
    if not patch and not remove_fields:
        return False
    with transaction() as conn:
        # BEGIN 是 deferred；先取写锁，再读 meta_json，避免并发事务读到同一旧快照互相覆盖。
        cur = conn.execute(
            "UPDATE conversations SET updated_at = updated_at WHERE id = ? AND user_id = ?",
            (conv_id, user_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute(
            "SELECT meta_json FROM conversations WHERE id = ? AND user_id = ?",
            (conv_id, user_id),
        ).fetchone()
        if row is None:
            return None
        try:
            raw_meta: Any = json.loads(row["meta_json"] or "{}")
            meta: dict[str, Any] = cast(dict[str, Any], raw_meta) if isinstance(raw_meta, dict) else {}
        except (TypeError, ValueError):
            meta = {}
        changed = False
        if patch:
            for k, v in patch.items():
                if meta.get(k) != v:
                    meta[k] = v
                    changed = True
        if remove_fields:
            for k in remove_fields:
                if k in meta:
                    meta.pop(k, None)
                    changed = True
        if not changed:
            return False
        meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
        conn.execute(
            "UPDATE conversations SET meta_json = ? WHERE id = ? AND user_id = ?",
            (meta_json, conv_id, user_id),
        )
        return True


def _norm_placement_value(val: Any) -> str | None:
    if isinstance(val, str):
        s = val.strip()
        return s or None
    return None


def _parse_meta_json_strict(raw_meta_json: Any) -> dict[str, Any]:
    """严格解析 SQLite conversations.meta_json（fail-closed，绝不回退 {} 覆盖原元数据）。

    - 仅当列值为 ``None``（SQL NULL）时视为空元数据 ``{}``；
    - 非字符串或解码结果非 JSON 对象（如 list / int / bool / str / null）
      抛出 ``ValueError("conversation_meta_invalid")``；
    - 空字符串或 JSON 语法损坏抛出 ``ValueError("conversation_meta_unreadable")``。
    """
    if raw_meta_json is None:
        return {}
    if not isinstance(raw_meta_json, str):
        raise ValueError("conversation_meta_invalid")
    try:
        parsed: Any = json.loads(raw_meta_json)
    except (TypeError, ValueError) as exc:
        raise ValueError("conversation_meta_unreadable") from exc
    if not isinstance(parsed, dict):
        raise ValueError("conversation_meta_invalid")
    return cast(dict[str, Any], parsed)


def get_conversation_placement_strict(
    conv_id: str,
    user_id: str,
) -> tuple[str, str | None, str | None]:
    """严格读取 SQLite 会话归属（fail-closed）。

    返回 ``(status, project_id, folder_id)``：
    - ``("ok", pid, fid)``：属于 ``user_id`` 且 ``meta_json`` 合法；
    - ``("other_user", None, None)``：SQLite 存在该会话但属于其他用户；
    - ``("not_found", None, None)``：SQLite 不存在该会话；
    - 属于 ``user_id`` 但 ``meta_json`` 损坏或非对象时抛出 ``ValueError``。
    """
    _require_nonempty_str(conv_id, "conv_id")
    norm_uid = _require_nonempty_str(user_id, "user_id")
    row = get_conn().execute(
        "SELECT user_id, meta_json FROM conversations WHERE id = ?",
        (conv_id,),
    ).fetchone()
    if row is None:
        return ("not_found", None, None)
    if str(row["user_id"] or "") != norm_uid:
        return ("other_user", None, None)
    meta = _parse_meta_json_strict(row["meta_json"])
    pid = _norm_placement_value(meta.get("flowtask_project_id"))
    fid = _norm_placement_value(meta.get("flowtask_folder_id")) if pid is not None else None
    return ("ok", pid, fid)


def update_conversation_placement(
    conv_id: str,
    user_id: str,
    *,
    has_project: bool = False,
    project_id: str | None = None,
    has_folder: bool = False,
    folder_id: str | None = None,
    expected_folder_id: str | None = None,
    required_folder_project_id: str | None = None,
) -> tuple[str | None, str | None, str | None, str | None, bool] | None:
    """在单条 SQLite 写事务内串行更新会话的 flowtask_project_id / flowtask_folder_id，不改 updated_at。

    不变量（全部在持写锁后基于最新行状态校验与写入）：
    - ``meta_json`` 严格按 fail-closed 解析：损坏或非 JSON 对象立即抛 ``ValueError`` 并回滚事务，绝不覆盖原值；
    - 若 ``expected_folder_id`` 非空且当前 ``flowtask_folder_id != expected_folder_id``，视为无变更直接返回；
    - 若 ``new_pid != prev_pid`` 且未显式传 ``has_folder``，自动清空 ``flowtask_folder_id``；
    - 若 ``new_pid is None``，强制清空 ``flowtask_folder_id``；
    - 若 ``new_fid`` 非空且 ``required_folder_project_id`` 非空且 ``new_pid != required_folder_project_id``，
      抛出 ``ValueError("folder_project_mismatch")`` 拒绝违背不变量的并发写。

    返回 ``(prev_pid, prev_fid, new_pid, new_fid, changed)``；SQLite 行不存在或不属于该用户返回 ``None``。
    """
    _require_nonempty_str(conv_id, "conv_id")
    _require_nonempty_str(user_id, "user_id")
    norm_expected_fid = _norm_placement_value(expected_folder_id)
    norm_req_folder_pid = _norm_placement_value(required_folder_project_id)
    norm_pid = _norm_placement_value(project_id)
    norm_fid = _norm_placement_value(folder_id)

    with transaction(immediate=True) as conn:
        row = conn.execute(
            "SELECT meta_json FROM conversations WHERE id = ? AND user_id = ?",
            (conv_id, user_id),
        ).fetchone()
        if row is None:
            return None
        meta = _parse_meta_json_strict(row["meta_json"])

        prev_pid = _norm_placement_value(meta.get("flowtask_project_id"))
        prev_fid = _norm_placement_value(meta.get("flowtask_folder_id"))

        if norm_expected_fid is not None and prev_fid != norm_expected_fid:
            return (prev_pid, prev_fid, prev_pid, prev_fid, False)

        new_pid = norm_pid if has_project else prev_pid
        new_fid = norm_fid if has_folder else prev_fid
        if new_pid != prev_pid and not has_folder:
            new_fid = None
        if new_pid is None:
            if has_folder and new_fid is not None:
                raise ValueError("folder_requires_project")
            new_fid = None
        if new_fid is not None and norm_req_folder_pid is not None and new_pid != norm_req_folder_pid:
            raise ValueError("folder_project_mismatch")

        changed = False
        if new_pid is None:
            if "flowtask_project_id" in meta:
                meta.pop("flowtask_project_id", None)
                changed = True
        elif meta.get("flowtask_project_id") != new_pid:
            meta["flowtask_project_id"] = new_pid
            changed = True

        if new_fid is None:
            if "flowtask_folder_id" in meta:
                meta.pop("flowtask_folder_id", None)
                changed = True
        elif meta.get("flowtask_folder_id") != new_fid:
            meta["flowtask_folder_id"] = new_fid
            changed = True

        if changed:
            meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
            conn.execute(
                "UPDATE conversations SET meta_json = ? WHERE id = ? AND user_id = ?",
                (meta_json, conv_id, user_id),
            )
        return (prev_pid, prev_fid, new_pid, new_fid, changed)


def _scan_sql_folder_member_ids(conn: sqlite3.Connection, user_id: str, norm_fid: str) -> list[str]:
    """在当前连接/事务内找出 SQLite 中归属 norm_fid 的会话 id（容忍同用户其他无关损坏行）。"""
    try:
        rows = conn.execute(
            """
            SELECT id
            FROM conversations
            WHERE user_id = ?
              AND TRIM(COALESCE(json_extract(meta_json, '$.flowtask_folder_id'), '')) = ?
            """,
            (user_id, norm_fid),
        ).fetchall()
        return [str(r["id"]) for r in rows]
    except sqlite3.Error:
        rows = conn.execute(
            "SELECT id, meta_json FROM conversations WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        out_fb: list[str] = []
        for r in rows:
            try:
                m_raw: Any = json.loads(r["meta_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(m_raw, dict):
                m_d = cast(dict[str, Any], m_raw)
                if _norm_placement_value(m_d.get("flowtask_folder_id")) == norm_fid:
                    out_fb.append(str(r["id"]))
        return out_fb


def delete_folder_conversations_atomic(
    user_id: str,
    folder_id: str,
    candidate_ids: Iterable[str] = (),
) -> tuple[list[tuple[str, str | None, list[str], list[str]]], list[str]]:
    """在单条 SQLite IMMEDIATE 事务内对整个文件夹成员执行 All-or-Nothing 条件硬删除。

    - Phase 1（校验阶段，零删除）：在持写锁下扫描全部候选成员（SQLite 成员 ∪ Redis 反向索引候选）；
      若任一属于本用户的候选成员 ``meta_json`` 损坏或非对象，立即抛 ``ValueError`` 并回滚，
      **绝不出现先删前几条合法会话、后遇损坏行报错的半截破坏**；
      若某成员已被并发移出 ``folder_id``，归入 ``moved_or_missing`` 且绝不删除；
    - Phase 2（执行阶段）：在同一写事务内级联删除全部核验仍属 ``folder_id`` 的会话并一次性提交。

    返回 ``(deleted_records, moved_or_missing_ids)``，其中每条 deleted_record 为
    ``(conv_id, prev_pid, msg_ids, comp_ids)``。
    """
    norm_uid = _require_nonempty_str(user_id, "user_id")
    norm_fid = _norm_placement_value(folder_id)
    if norm_fid is None:
        raise ValueError("folder_id must be a non-empty string")

    norm_candidates = {s for raw in candidate_ids if (s := raw.strip())}

    with transaction(immediate=True) as conn:
        sql_ids = _scan_sql_folder_member_ids(conn, norm_uid, norm_fid)
        all_ids = sorted(norm_candidates | set(sql_ids))

        to_delete: list[tuple[str, str | None, list[str], list[str]]] = []
        moved_or_missing: list[str] = []

        # Phase 1: 严格全量校验，任何损坏行在执行任何 DELETE 前即中止并回滚
        for cid in all_ids:
            row = conn.execute(
                "SELECT user_id, meta_json FROM conversations WHERE id = ?",
                (cid,),
            ).fetchone()
            if row is None or str(row["user_id"] or "") != norm_uid:
                moved_or_missing.append(cid)
                continue
            meta = _parse_meta_json_strict(row["meta_json"])
            curr_pid = _norm_placement_value(meta.get("flowtask_project_id"))
            curr_fid = _norm_placement_value(meta.get("flowtask_folder_id"))
            if curr_fid != norm_fid:
                moved_or_missing.append(cid)
                continue
            msg_ids = [
                str(r["msg_id"])
                for r in conn.execute(
                    "SELECT msg_id FROM messages WHERE conversation_id = ?", (cid,)
                )
            ]
            comp_ids = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT id FROM compactions WHERE conversation_id = ?", (cid,)
                )
            ]
            to_delete.append((cid, curr_pid, msg_ids, comp_ids))

        # Phase 2: 同事务内整批级联删除（中途任何 SQLite 故障整批回滚）
        deleted_records: list[tuple[str, str | None, list[str], list[str]]] = []
        for cid, curr_pid, msg_ids, comp_ids in to_delete:
            cur = conn.execute(
                "DELETE FROM conversations WHERE id = ? AND user_id = ?",
                (cid, norm_uid),
            )
            if cur.rowcount > 0:
                deleted_records.append((cid, curr_pid, msg_ids, comp_ids))
            else:
                moved_or_missing.append(cid)

        return (deleted_records, moved_or_missing)


def clear_folder_conversations_atomic(
    user_id: str,
    folder_id: str,
    candidate_ids: Iterable[str] = (),
) -> tuple[list[tuple[str, str | None]], list[str]]:
    """在单条 SQLite IMMEDIATE 事务内对整个文件夹成员执行 All-or-Nothing 软解绑（清空 flowtask_folder_id）。

    任何属于本用户的候选成员若 ``meta_json`` 损坏或非对象，立即抛 ``ValueError`` 并整批回滚，
    不修改任何合法会话、不改 ``updated_at``、不触碰加密字段。
    返回 ``(cleared_records, unchanged_ids)``，其中每条 cleared_record 为 ``(conv_id, curr_pid)``。
    """
    norm_uid = _require_nonempty_str(user_id, "user_id")
    norm_fid = _norm_placement_value(folder_id)
    if norm_fid is None:
        raise ValueError("folder_id must be a non-empty string")

    norm_candidates = {s for raw in candidate_ids if (s := raw.strip())}

    with transaction(immediate=True) as conn:
        sql_ids = _scan_sql_folder_member_ids(conn, norm_uid, norm_fid)
        all_ids = sorted(norm_candidates | set(sql_ids))

        to_update: list[tuple[str, str | None, str | None]] = []
        unchanged: list[str] = []

        # Phase 1: 严格全量校验，任何损坏行在执行任何 UPDATE 前即中止并回滚
        for cid in all_ids:
            row = conn.execute(
                "SELECT user_id, meta_json FROM conversations WHERE id = ?",
                (cid,),
            ).fetchone()
            if row is None or str(row["user_id"] or "") != norm_uid:
                unchanged.append(cid)
                continue
            meta = _parse_meta_json_strict(row["meta_json"])
            curr_pid = _norm_placement_value(meta.get("flowtask_project_id"))
            curr_fid = _norm_placement_value(meta.get("flowtask_folder_id"))
            if curr_fid != norm_fid:
                unchanged.append(cid)
                continue
            meta.pop("flowtask_folder_id", None)
            new_meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
            to_update.append((cid, curr_pid, new_meta_json))

        # Phase 2: 同事务内整批更新
        cleared_records: list[tuple[str, str | None]] = []
        for cid, curr_pid, new_meta_json in to_update:
            cur = conn.execute(
                "UPDATE conversations SET meta_json = ? WHERE id = ? AND user_id = ?",
                (new_meta_json, cid, norm_uid),
            )
            if cur.rowcount > 0:
                cleared_records.append((cid, curr_pid))
            else:
                unchanged.append(cid)

        return (cleared_records, unchanged)


def list_conversation_ids_in_folder(user_id: str, folder_id: str) -> list[str]:
    """返回该用户在 SQLite meta_json 中归属于指定文件夹的会话 id 列表。"""
    _require_nonempty_str(user_id, "user_id")
    norm_fid = _norm_placement_value(folder_id)
    if norm_fid is None:
        return []
    return _scan_sql_folder_member_ids(get_conn(), user_id, norm_fid)


def list_user_unread_flags(user_id: str) -> dict[str, bool]:
    """返回该用户在 SQLite meta_json 中标记为未读的会话：{conv_id: is_manual}。

    仅用于 Redis 根 key 缺失（冷恢复/被驱逐）时的兜底补齐；存在 Redis 根 key 的会话仍以 Redis 为准。
    """
    _require_nonempty_str(user_id, "user_id")
    try:
        rows = get_conn().execute(
            """
            SELECT id, json_extract(meta_json, '$.chat_v2_unread_manual') AS manual
            FROM conversations
            WHERE user_id = ?
              AND json_extract(meta_json, '$.chat_v2_unread') = 1
            """,
            (user_id,),
        ).fetchall()
    except sqlite3.Error:
        rows = get_conn().execute(
            "SELECT id, meta_json FROM conversations WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        out_fb: dict[str, bool] = {}
        for r in rows:
            try:
                m_raw: Any = json.loads(r["meta_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(m_raw, dict):
                m_d = cast(dict[str, Any], m_raw)
                if m_d.get("chat_v2_unread"):
                    out_fb[str(r["id"])] = bool(m_d.get("chat_v2_unread_manual"))
        return out_fb
    return {str(r["id"]): bool(r["manual"]) for r in rows}


def list_user_pending_interactions(user_id: str) -> dict[str, tuple[dict[str, Any], int | None]]:
    """返回该用户在 SQLite meta_json 中仍带有 pending_user_interaction 的会话：{conv_id: (marker, message_count)}。

    仅用于 Redis 根 key 缺失（冷恢复/被驱逐）时的兜底补齐；存在 Redis 根 key 的会话仍以 Redis 为准。
    """
    _require_nonempty_str(user_id, "user_id")
    out: dict[str, tuple[dict[str, Any], int | None]] = {}
    try:
        rows = get_conn().execute(
            """
            SELECT id, message_count, json_extract(meta_json, '$.pending_user_interaction') AS pui_json
            FROM conversations
            WHERE user_id = ?
              AND json_extract(meta_json, '$.pending_user_interaction') IS NOT NULL
            """,
            (user_id,),
        ).fetchall()
        for r in rows:
            raw_pui = r["pui_json"]
            if not raw_pui:
                continue
            try:
                parsed: Any = json.loads(raw_pui) if isinstance(raw_pui, str) else raw_pui
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, dict) and parsed:
                mc_raw = r["message_count"]
                mc = int(mc_raw) if isinstance(mc_raw, int) and not isinstance(mc_raw, bool) else None
                out[str(r["id"])] = (cast(dict[str, Any], parsed), mc)
        return out
    except sqlite3.Error:
        rows = get_conn().execute(
            "SELECT id, message_count, meta_json FROM conversations WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        for r in rows:
            try:
                m_raw: Any = json.loads(r["meta_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(m_raw, dict):
                m_d = cast(dict[str, Any], m_raw)
                pui = m_d.get("pending_user_interaction")
                if isinstance(pui, dict) and pui:
                    mc_raw = r["message_count"]
                    mc = int(mc_raw) if isinstance(mc_raw, int) and not isinstance(mc_raw, bool) else None
                    out[str(r["id"])] = (cast(dict[str, Any], pui), mc)
        return out


def count_all_conversations() -> int:
    row = get_conn().execute(
        "SELECT COUNT(*) AS n FROM conversations"
    ).fetchone()
    return int(row["n"]) if row is not None else 0


init_schema()
