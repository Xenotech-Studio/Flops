"""HybridStore — Redis cache + SQLite source-of-truth for conversation data.

Read path (cache-aside):
    Redis GET → hit → return
                 ↓ miss
              SQLite query → backfill Redis cache → return

Write path (write-through):
    SQLite commit → success → update Redis cache + ZSET indexes
                              (best-effort; failures log a warning, the
                               next read miss will refill the cache from
                               the now-correct SQLite row)

Delete path (cache-invalidation):
    Gather child ids → SQLite DELETE (FK CASCADE wipes children) →
    best-effort Redis cleanup (remove cache + ZSET members)

Redis key layout owned by this module:
    conv:{cid}              STRING(JSON)   conv meta, TTL 1h
    msg:{cid}:{msg_id}      STRING(JSON)   single message, TTL 1h
    comp:{cid}:{comp_id}    STRING(JSON)   single compaction, TTL 1h
    all_convs               ZSET(cid → updated_at)        no TTL
    all_msgs                ZSET("cid:msg_id" → ts)       no TTL
    user_convs:{uid}        ZSET(cid → updated_at)        no TTL
    conv_msgs:{cid}         ZSET(msg_id → msg_index)      no TTL

ZSETs are maintained on every write so future code can switch list reads
to be ZSET-paginated. v1 list operations go directly to SQLite for
simplicity; ZSET drift wouldn't break correctness, just lose a speedup.

All functions are synchronous (redis-py + sqlite3). Async callers wrap in
``asyncio.to_thread``.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from typing import Any, Callable, Dict, List, Optional, cast

from infra import redis_clients
from agent.conversation_system.data import compaction as compaction_data
from agent.conversation_system.data import conversation as conversation_data
from agent.conversation_system.data import message as message_data
from subsystems.auth_system.data import token as token_data
from subsystems.auth_system.data import user as user_data
from infra.sqlite import get_conn

logger = logging.getLogger("flops.hybrid_store")

# --- Cache key layout ------------------------------------------------------

ALL_CONVS_KEY = "all_convs"
ALL_MSGS_KEY = "all_msgs"


def _conv_cache_key(cid: str) -> str:
    return f"conv:{cid}"


def _msg_cache_key(cid: str, msg_id: str) -> str:
    return f"msg:{cid}:{msg_id}"


def _comp_cache_key(cid: str, comp_id: str) -> str:
    return f"comp:{cid}:{comp_id}"


def _user_convs_key(uid: str) -> str:
    return f"user_convs:{uid}"


def _conv_msgs_key(cid: str) -> str:
    return f"conv_msgs:{cid}"


def _all_msgs_member(cid: str, msg_id: str) -> str:
    return f"{cid}:{msg_id}"


CACHE_TTL_SECONDS = 3600

# Fields that exist on the SQLite row but should not appear in the API-
# facing message dict (matches conversation_system.store.INTERNAL_MSG_KEYS
# plus the SQLite columns that were never part of the legacy Redis blob).
_INTERNAL_MSG_FIELDS_FOR_API = frozenset({
    "_msg_index", "conversation_id", "user_id",
})


# --- Redis client access ---------------------------------------------------

def _redis():
    """Live-lookup the Redis client. ``redis_clients.redis_client_user`` is
    None until the FastAPI startup hook runs; this layer of indirection
    lets the module be importable in standalone scripts (which just see
    None and skip the cache)."""
    return redis_clients.redis_client_user


# --- JSON helpers ----------------------------------------------------------

def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _loads(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


# ===========================================================================
# Conversation
# ===========================================================================

def invalidate_conversation_meta_cache(conv_id: str) -> None:
    """Invalidate after an independent SQLite metadata transaction has committed."""
    r = _redis()
    if r is not None:
        r.delete(_conv_cache_key(conv_id))


def get_conversation(conv_id: str) -> dict[str, Any] | None:
    """Cache-aside read of a single conversation row. Returns the canonical
    dict shape produced by ``conversation_data._row_to_dict`` (includes
    ``meta`` sub-dict)."""
    if not isinstance(conv_id, str) or not conv_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None
    r = _redis()

    if r is not None:
        try:
            raw = r.get(_conv_cache_key(conv_id))
        except Exception as e:
            logger.warning("conv cache read failed for %s: %s", conv_id, e)
            raw = None
        cached = _loads(raw)
        if isinstance(cached, dict):
            return cast(Dict[str, Any], cached)

    conv = conversation_data.get_conversation(conv_id)
    if conv is None:
        return None

    if r is not None:
        try:
            r.setex(_conv_cache_key(conv_id), CACHE_TTL_SECONDS, _dumps(conv))
        except Exception as e:
            logger.warning("conv cache backfill failed for %s: %s", conv_id, e)

    return conv


def save_conversation(conv: dict[str, Any]) -> None:
    """Write-through save: SQLite commits first (raises on bad input);
    Redis cache + ZSETs are updated best-effort after."""
    conversation_data.save_conversation(conv)

    from infra.sqlite import after_commit

    def publish() -> None:
        r = _redis()
        if r is None:
            return
        cid = conv["id"]
        try:
            r.setex(_conv_cache_key(cid), CACHE_TTL_SECONDS, _dumps(conv))
        except Exception as e:
            logger.warning("save_conversation cache write-back failed for %s: %s", cid, e)

    after_commit(publish)



def conversation_exists(conv_id: str, user_id: str) -> bool:
    """Check canonical ownership even when the legacy Redis root is missing."""
    return get_conn().execute(
        "SELECT 1 FROM conversations WHERE id = ? AND user_id = ?", (conv_id, user_id),
    ).fetchone() is not None


def delete_conversation(conv_id: str, *, user_id: str | None = None) -> bool:
    """Delete a conversation. SQLite FK CASCADE removes its messages and
    compactions atomically; Redis cache + ZSET cleanup is best-effort.

    Returns True iff the SQLite row existed and was removed.
    """
    if not isinstance(conv_id, str) or not conv_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return False

    conv = conversation_data.get_conversation(conv_id)
    if conv is None:
        return False
    uid = conv["user_id"]
    if user_id is not None and uid != user_id:
        return False

    # Collect child ids BEFORE the cascade wipes them — needed for the
    # Redis cleanup below.
    conn = get_conn()
    msg_ids = [row["msg_id"] for row in conn.execute(
        "SELECT msg_id FROM messages WHERE conversation_id = ?", (conv_id,)
    )]
    comp_ids = [row["id"] for row in conn.execute(
        "SELECT id FROM compactions WHERE conversation_id = ?", (conv_id,)
    )]

    removed = conversation_data.delete_conversation(conv_id, user_id=user_id)
    if not removed:
        return False

    r = _redis()
    if r is None:
        return True
    try:
        pipe = r.pipeline(transaction=False)
        pipe.delete(_conv_cache_key(conv_id))
        pipe.zrem(ALL_CONVS_KEY, conv_id)
        pipe.zrem(_user_convs_key(uid), conv_id)
        pipe.delete(_conv_msgs_key(conv_id))
        if msg_ids:
            for i in range(0, len(msg_ids), 500):
                chunk = msg_ids[i : i + 500]
                pipe.delete(*[_msg_cache_key(conv_id, m) for m in chunk])
                pipe.zrem(ALL_MSGS_KEY, *[_all_msgs_member(conv_id, m) for m in chunk])
        if comp_ids:
            pipe.delete(*[_comp_cache_key(conv_id, c) for c in comp_ids])
        pipe.execute()
    except Exception as e:
        logger.warning("delete_conversation cache cleanup failed for %s: %s", conv_id, e)
    return True


def list_user_conversations(
    user_id: str, page: int = 1, page_size: int = 50
) -> list[dict[str, Any]]:
    """SQLite-direct (ZSET drift wouldn't be detectable from a Redis-only
    read; the SQLite index is just as fast for paginated queries)."""
    return conversation_data.list_user_conversations(user_id, page, page_size)


def list_user_conversation_cards(
    user_id: str,
    *,
    title_query: str | None = None,
) -> list[dict[str, Any]]:
    """Same rows as :func:`list_user_conversations` (newest-first, all pages)
    but with ``meta`` narrowed to the conversation-list card fields — see
    ``conversation_data.list_user_conversation_cards``. Raises
    :class:`sqlite3.Error` on malformed ``meta_json``; callers fall back."""
    return conversation_data.list_user_conversation_cards(user_id, title_query=title_query)


def list_user_conversation_cards_slice(
    user_id: str, limit: int, offset: int = 0
) -> list[dict[str, Any]]:
    """Paginated narrow card projection (avoids loading full ``meta_json``)."""
    return conversation_data.list_user_conversation_cards_slice(user_id, limit, offset)


def list_conversation_id_updated_pairs(user_id: str) -> list[tuple[str, float, int]]:
    """SQLite freshness index without encrypted card payloads."""
    return conversation_data.list_conversation_id_updated_pairs(user_id)


def list_conversation_cards_by_ids(user_id: str, ids: list[str]) -> list[dict[str, Any]]:
    """Owned cards using the shared narrow projection."""
    return conversation_data.list_conversation_cards_by_ids(user_id, ids)


def list_user_conversations_slice(
    user_id: str, limit: int, offset: int = 0
) -> list[dict[str, Any]]:
    """Same as :func:`list_user_conversations` but windowed by explicit
    limit/offset (the HTTP list endpoint's pagination shape)."""
    return conversation_data.list_user_conversations_slice(user_id, limit, offset)


def count_user_conversations(user_id: str) -> int:
    """一次索引 COUNT —— 分页响应的 total 用，别为了算总数把行都拉回来。"""
    return conversation_data.count_user_conversations(user_id)


def list_user_unread_flags(user_id: str) -> dict[str, bool]:
    """返回该用户在 SQLite 中记录为未读的会话 `{conv_id: is_manual}`（仅用于 Redis 缺键冷恢复兜底）。"""
    return conversation_data.list_user_unread_flags(user_id)


def list_user_pending_interactions(user_id: str) -> dict[str, tuple[dict[str, Any], int | None]]:
    """返回该用户在 SQLite 中仍带有 pending_user_interaction 的会话（仅用于 Redis 缺键冷恢复兜底）。"""
    return conversation_data.list_user_pending_interactions(user_id)


def patch_conversation_meta_fields(
    conv_id: str,
    user_id: str,
    patch: dict[str, Any] | None = None,
    *,
    remove_fields: list[str] | tuple[str, ...] | None = None,
) -> bool | None:
    """SQLite 事务级 meta_json 增量 patch，提交后失效 conv:{cid} 缓存。"""
    patched = conversation_data.patch_conversation_meta_fields(
        conv_id, user_id, patch=patch, remove_fields=remove_fields
    )
    if patched is True:
        invalidate_conversation_meta_cache(conv_id)
    return patched


def list_all_conversations(page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
    return conversation_data.list_all_conversations(page, page_size)


# ===========================================================================
# Message
# ===========================================================================

def get_message(conv_id: str, msg_id: str) -> dict[str, Any] | None:
    if not isinstance(conv_id, str) or not conv_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None
    if not isinstance(msg_id, str) or not msg_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None
    r = _redis()

    if r is not None:
        try:
            raw = r.get(_msg_cache_key(conv_id, msg_id))
        except Exception as e:
            logger.warning("msg cache read failed for %s/%s: %s", conv_id, msg_id, e)
            raw = None
        cached = _loads(raw)
        if isinstance(cached, dict):
            return cast(Dict[str, Any], cached)

    msg = message_data.get_message(conv_id, msg_id)
    if msg is None:
        return None
    if r is not None:
        try:
            r.setex(_msg_cache_key(conv_id, msg_id), CACHE_TTL_SECONDS, _dumps(msg))
        except Exception as e:
            logger.warning("msg cache backfill failed for %s/%s: %s", conv_id, msg_id, e)
    return msg


def forget_message_index(conv_id: str, msg_id: str) -> None:
    """Drop a superseded id from the per-conversation id index. Its ``msg:`` cache
    entry may stay until TTL: an id's model-visible content never changes."""
    r = _redis()
    if r is None:
        return
    r.zrem(_conv_msgs_key(conv_id), msg_id)


def attach_message_audio_by_msg_id(conv_id: str, msg_id: str, audio_meta: dict[str, Any]) -> bool:
    """把服务端 TTS 生成的音频信息按 msg_id 直接写入 assistant 消息的 ``metadata['audio']``。"""
    msg = message_data.get_message(conv_id, msg_id)
    if msg is None or msg.get("role") != "assistant":
        return False
    raw_meta = msg.get("metadata")
    meta: dict[str, Any] = dict(cast(dict[str, Any], raw_meta)) if isinstance(raw_meta, dict) else {}
    meta["audio"] = audio_meta
    ok = message_data.update_message_metadata(conv_id, msg_id, meta)
    if ok:
        r = _redis()
        if r is not None:
            try:
                r.delete(_msg_cache_key(conv_id, msg_id))
            except Exception as e:
                logger.warning("attach_message_audio_by_msg_id cache invalidate failed %s/%s: %s", conv_id, msg_id, e)
    return ok


def _is_in_turn_transparent_msg(msg: Dict[str, Any]) -> bool:
    """Return True if `msg` stays inside an assistant turn bubble without splitting it
    (matches frontend `rawMessagesToLocal` / `coalesceAssistantTurn` semantics)."""
    role = msg.get("role")
    if role in ("assistant", "tool", "system"):
        return True
    if role == "user":
        arrival = msg.get("arrival")
        kind = msg.get("kind")
        raw_meta = msg.get("metadata")
        is_meta = msg.get("isMeta") is True or (
            isinstance(raw_meta, dict) and cast(Dict[str, Any], raw_meta).get("isMeta") is True
        )
        if kind == "task_event":
            return arrival == "injection"
        if arrival == "injection" or is_meta:
            return True
    return False


def get_assistant_turn_messages(
    conv_id: str,
    *,
    msg_id: Optional[str] = None,
    run_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """按 canonical 顺序返回该条 assistant 气泡（同 run 或连续 assistant/tool 回合）内的全部 assistant 消息。"""
    all_msgs = get_conv_messages(conv_id)
    if not all_msgs:
        return []
    target_idx: Optional[int] = None
    if msg_id:
        for i, m in enumerate(all_msgs):
            if str(m.get("_msg_id") or "") == str(msg_id) and m.get("role") == "assistant":
                target_idx = i
                break
    if target_idx is None and run_id:
        for i in range(len(all_msgs) - 1, -1, -1):
            m = all_msgs[i]
            if str(m.get("run_id") or "") == str(run_id) and m.get("role") == "assistant":
                target_idx = i
                break
    if target_idx is None:
        return []

    target_msg = all_msgs[target_idx]
    target_run = str(target_msg.get("run_id") or run_id or "").strip()

    # 若有 run_id，优先按同 run_id 收集连续回合内全部 assistant 消息（与前端 coalesceAssistantTurn 对齐）
    start = target_idx
    while start > 0:
        prev = all_msgs[start - 1]
        if not _is_in_turn_transparent_msg(prev):
            break
        if prev.get("role") == "assistant" and target_run and prev.get("run_id") and str(prev.get("run_id")) != target_run:
            break
        start -= 1
    end = target_idx
    while end + 1 < len(all_msgs):
        nxt = all_msgs[end + 1]
        if not _is_in_turn_transparent_msg(nxt):
            break
        if nxt.get("role") == "assistant" and target_run and nxt.get("run_id") and str(nxt.get("run_id")) != target_run:
            break
        end += 1

    return [m for m in all_msgs[start : end + 1] if m.get("role") == "assistant"]


def attach_message_audio(conv_id: str, run_id: str, audio_meta: dict[str, Any]) -> bool:
    """把服务端 TTS 生成的音频信息写进本 run 对应 assistant 消息的 ``metadata['audio']``。

    Write-through：SQLite 更新 ``metadata_json`` + 失效该消息的 Redis 缓存（会话列表读走
    SQLite-direct，故只需失效单条 msg 缓存供 get_message 走对）。找不到该 assistant 消息返回
    False —— 调用方（audio_persist）据此重试，覆盖「上传比消息落库快」的时序竞态。"""
    found = message_data.get_assistant_msg_by_run(conv_id, run_id)
    if found is None:
        return False
    msg_id, meta = found
    if not isinstance(meta, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        meta = {}
    meta["audio"] = audio_meta
    ok = message_data.update_message_metadata(conv_id, msg_id, meta)
    if ok:
        r = _redis()
        if r is not None:
            try:
                r.delete(_msg_cache_key(conv_id, msg_id))
            except Exception as e:
                logger.warning("attach_message_audio cache invalidate failed %s/%s: %s", conv_id, msg_id, e)
    return ok


def save_message(
    msg: dict[str, Any],
    *,
    reencode_key: bytes | None = None,
    defer_head_sync: bool = False,
) -> None:
    """Write-through save to authoritative SQLite.

    Per-message Redis caches (``msg:*``) and legacy ZSETs (``conv_msgs:*``,
    ``all_msgs``) have no production readers; skipping eager post-commit writes
    avoids K sequential Redis pipelines per batch while keeping SQLite
    authoritative. Caller keeps ``conversation.message_count`` in sync via
    ``save_conversation``.
    """
    message_data.save_message(msg, reencode_key=reencode_key, defer_head_sync=defer_head_sync)


# ── Phase 1 树迁移：影子读校验 ──────────────────────────────────────────────
# 在每次 chat 读后，用同一批已 fetch 的行，额外按「从 max-seq 叶子沿 parent_msg_id 回溯」
# 重建活跃路径，断言它 == 现行 ORDER BY msg_index 序。不一致只**记日志**，绝不改返回值/抛错。
# 目的：在 Phase 3 把读切到树之前，用线上真实流量证明 tree≡linear。默认开，可 env 关。
_tree_shadow_mismatch_logged: int = 0
_TREE_SHADOW_MISMATCH_CAP = 1000


def _tree_shadow_enabled() -> bool:
    return os.environ.get("FLOPS_TREE_SHADOW_READ", "1").strip().lower() not in (
        "0", "false", "no", "off", "",
    )


def _tree_order_ids(rows: List[sqlite3.Row]) -> list[str] | None:
    """从 max-seq 叶子沿 parent_msg_id 回溯重建活跃路径 id 序。断链/损坏 → None。"""
    if not rows:
        return []
    by_id: dict[str, Any] = {}
    children: set[str] = set()
    for r in rows:
        by_id[r["msg_id"]] = r
        p = r["parent_msg_id"]
        if p:
            children.add(p)
    tips = [r for r in rows if r["msg_id"] not in children]
    pool = tips or list(rows)

    def _key(r: Any):
        s = r["seq"]
        return s if s is not None else r["msg_index"]

    leaf = max(pool, key=_key)
    chain: list[str] = []
    seen: set[str] = set()
    cur: str | None = leaf["msg_id"]
    while cur is not None and cur not in seen:
        seen.add(cur)
        r = by_id.get(cur)
        if r is None:
            return None  # dangling parent
        chain.append(cur)
        cur = r["parent_msg_id"]
    chain.reverse()
    return chain


def _tree_shadow_validate(conv_id: str, rows: List[sqlite3.Row], linear_ids: list[str]) -> None:
    global _tree_shadow_mismatch_logged
    try:
        tree_ids = _tree_order_ids(rows)
        if tree_ids == linear_ids:
            return
        if _tree_shadow_mismatch_logged >= _TREE_SHADOW_MISMATCH_CAP:
            return
        _tree_shadow_mismatch_logged += 1
        first_diff = next(
            (i for i, (a, b) in enumerate(zip(tree_ids or [], linear_ids)) if a != b),
            min(len(tree_ids) if tree_ids is not None else 0, len(linear_ids)),
        )
        logger.warning(
            "TREE_SHADOW_MISMATCH conv=%s linear_len=%d tree_len=%s first_diff=%d",
            conv_id, len(linear_ids),
            "dangling" if tree_ids is None else len(tree_ids), first_diff,
        )
    except Exception:
        pass  # 影子永不影响真实读


def get_conv_messages(
    conv_id: str,
    *,
    start: Optional[int] = None,
    end: Optional[int] = None,
    tail_limit: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Ordered message list for a conversation.

    SQLite-direct; the per-message Redis caches are intentionally not
    consulted here because reconstructing 100+ messages via N round-trips
    is slower than a single indexed SQLite scan.

    分页下推——三种取法（不传任何范围参数 = 全量，原行为不变）：
    - ``tail_limit=K``：最后 K 条。``ORDER BY msg_index DESC LIMIT K`` 直接命中
      ``idx_msg_conv_idx`` 索引，不需要先知道总数，取完在内存里翻回升序。
    - ``start``/``end``（半开区间 ``[start, end)``）：``WHERE msg_index >= ? AND
      msg_index < ?``，同一个索引直接定界，天然升序，不用 LIMIT/OFFSET 跳行。
    - 三者都不传：不裁剪，SELECT * 全表扫（旧行为，供 chat 路径 —— 上层
      ``load_merged_conversation`` 的摘要边界有界解密仍需要拿到完整原始行来算
      工具调用边界回退）。

    树影子校验（``_tree_shadow_validate``）只在全量读时跑：它要从活跃叶子沿
    parent 回溯重建整条路径再跟线性序比对，喂它一段裁过的子集不成立（不是"结论
    不准"，是这个算法的输入前提就不满足，做了也没有诊断意义）——分页读跳过，
    全量读（chat 路径）不受影响。
    """
    if not isinstance(conv_id, str) or not conv_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return []
    # is_canonical=1：只取当前有效对话的消息；orphan（regenerate/截断丢弃的旧版本，
    # is_canonical=0）不进任何常规读。
    _bounded = tail_limit is not None or start is not None or end is not None
    _reverse = False
    if tail_limit is not None:
        _sql = (
            "SELECT * FROM messages WHERE conversation_id = ? AND is_canonical = 1 "
            "ORDER BY msg_index DESC LIMIT ?"
        )
        _params: list[Any] = [conv_id, tail_limit]
        _reverse = True
    elif start is not None or end is not None:
        _s = start if start is not None else 0
        _clauses = ["conversation_id = ?", "is_canonical = 1", "msg_index >= ?"]
        _params = [conv_id, _s]
        if end is not None:
            _clauses.append("msg_index < ?")
            _params.append(end)
        _sql = f"SELECT * FROM messages WHERE {' AND '.join(_clauses)} ORDER BY msg_index ASC"
    else:
        _sql = "SELECT * FROM messages WHERE conversation_id = ? AND is_canonical = 1 ORDER BY msg_index ASC"
        _params = [conv_id]

    rows = get_conn().execute(_sql, _params).fetchall()
    if _reverse:
        rows = list(reversed(rows))
    if rows and not _bounded and _tree_shadow_enabled():
        _tree_shadow_validate(conv_id, rows, [r["msg_id"] for r in rows])
    return [message_data._row_to_dict(r) for r in rows]  # pyright: ignore[reportPrivateUsage] —— 同包内部共用


def count_user_turns_before(conv_id: str, msg_index_end: int) -> int:
    """``msg_index < msg_index_end`` 范围内"独立用户回合"的条数——纯明文列
    （role / is_meta / arrival），不碰任何密文字段，不需要 K_conv。

    口径必须跟 ``message_normalize._is_standalone_user_turn`` 逐字一致：
    ``role == 'user' and not isMeta and arrival != 'injection'``——这个数字喂给
    分页响应的 ``user_count_before``，客户端拿它把"窗口内第几个 user"换算成
    "全局第几个 user"去定位 regenerate 的 after_user_index；算错会让 regenerate
    安全闸误判"是不是最新一轮"。"""
    if not isinstance(conv_id, str) or not conv_id or msg_index_end <= 0:  # pyright: ignore[reportUnnecessaryIsInstance]
        return 0
    row = get_conn().execute(
        """
        SELECT COUNT(*) AS n FROM messages
        WHERE conversation_id = ? AND msg_index < ?
          AND is_canonical = 1
          AND role = 'user'
          AND (is_meta IS NULL OR is_meta = 0)
          AND (arrival IS NULL OR arrival != 'injection')
        """,
        (conv_id, msg_index_end),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def list_all_messages(page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
    return message_data.list_all_messages(page, page_size)


# ===========================================================================
# Compaction
# ===========================================================================

def get_compaction(conv_id: str, comp_id: str) -> dict[str, Any] | None:
    if not isinstance(conv_id, str) or not conv_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None
    if not isinstance(comp_id, str) or not comp_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None
    r = _redis()

    if r is not None:
        try:
            raw = r.get(_comp_cache_key(conv_id, comp_id))
        except Exception as e:
            logger.warning("comp cache read failed for %s/%s: %s", conv_id, comp_id, e)
            raw = None
        cached = _loads(raw)
        if isinstance(cached, dict):
            return cast(Dict[str, Any], cached)

    comp = compaction_data.get_compaction(conv_id, comp_id)
    if comp is None:
        return None
    if r is not None:
        try:
            r.setex(_comp_cache_key(conv_id, comp_id), CACHE_TTL_SECONDS, _dumps(comp))
        except Exception as e:
            logger.warning("comp cache backfill failed for %s/%s: %s", conv_id, comp_id, e)
    return comp


def save_compaction(comp: dict[str, Any]) -> None:
    compaction_data.save_compaction(comp)

    r = _redis()
    if r is None:
        return
    cid = comp["conversation_id"]
    comp_id = comp["id"]
    try:
        r.setex(_comp_cache_key(cid, comp_id), CACHE_TTL_SECONDS, _dumps(comp))
    except Exception as e:
        logger.warning("save_compaction cache write-back failed for %s/%s: %s", cid, comp_id, e)


def list_conv_compactions(conv_id: str) -> list[dict[str, Any]]:
    """Oldest-first by ``covers_exclusive_end`` — SQLite-direct."""
    return compaction_data.list_conv_compactions(conv_id)


# ===========================================================================
# Merged view (backward-compat with conversation_system.store)
# ===========================================================================

def _strip_for_api(msg: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in msg.items() if k not in _INTERNAL_MSG_FIELDS_FOR_API}


def prepare_loaded_message(
    msg: dict[str, Any], *, encrypted: bool, kconv: Optional[bytes]
) -> dict[str, Any]:
    """Apply read-side encryption view + API field stripping to one SQLite message row."""
    return _strip_for_api(_apply_encryption_view(msg, encrypted=encrypted, kconv=kconv))


def _float_to_iso(v: Any) -> Any:
    """Float epoch seconds → naive ISO 8601 string (legacy Redis shape).
    Pass through non-floats so this is safe to apply blindly."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return v
    from datetime import datetime, timezone
    return datetime.fromtimestamp(float(v), timezone.utc).isoformat()


def _flatten_conv_meta(conv: dict[str, Any]) -> dict[str, Any]:
    """SQLite shape stashes non-promoted conv fields under ``meta``; the
    legacy Redis blob had them flat at the top level. Merge meta back up
    for ``load_merged_conversation`` so legacy callers see the same dict
    shape. Promoted columns always win on key collision.

    None-valued promoted columns are dropped to match the legacy blob,
    which only persisted fields that were explicitly set (a conv with no
    `forked_from_conv_id` had the key absent; SQLite has it as NULL).

    Timestamps (``created_at`` / ``updated_at``) are converted from float
    epoch back to naive ISO 8601 strings — legacy code wrote them as
    strings; existing API clients parse them as strings.
    """
    out = dict(conv)
    extras = out.pop("meta", None)
    if isinstance(extras, dict):
        for k, v in cast(Dict[str, Any], extras).items():
            out.setdefault(k, v)
    if "created_at" in out:
        out["created_at"] = _float_to_iso(out["created_at"])
    if "updated_at" in out:
        out["updated_at"] = _float_to_iso(out["updated_at"])
    return {k: v for k, v in out.items() if v is not None}


def fill_empty_assistant_placeholder(message: dict[str, Any]) -> dict[str, Any]:
    """解密视图里既无 content 又无 tool_calls 的 assistant 注入中性 sentinel（就地改并返回）。

    已知成因：2026-06-22 SQLite schema 缺 ciphertext 列 bug 的历史残留；曾有 send-queue
    工具步末补空 assistant 的活 bug（2026-07-23 已修）；以及只有思考没有正文的回复。
    文案中性不预设成因。直喂 LLM 会触发 "Invalid assistant message: content or
    tool_calls must be set" 400。与 conversation_system/store.py 保持同款修复。
    上下文代际（context_policy）对加密对话的所有视图也套用同一规则，保证运行中内存里
    的同一条消息与重载后的它摘要一致。
    """
    if message.get("role") != "assistant":
        return message
    _c = message.get("content")
    _tc = message.get("tool_calls")
    _has_content = isinstance(_c, str) and _c.strip() != ""
    _has_tc = isinstance(_tc, list) and len(cast(List[Any], _tc)) > 0
    if not _has_content and not _has_tc:
        # 有思考没正文 ≠ 数据损坏（同 conversation_system/store.py 的分流）
        _r = message.get("reasoning_content")
        if isinstance(_r, str) and _r.strip():
            message["content"] = (
                "[此条助手消息只有内部思考、没有输出正文"
                "（用户未看到任何回复）。请基于前后文继续。]"
            )
        else:
            message["content"] = (
                "[此条助手消息内容缺失（历史数据损坏或运行中断），"
                "原内容不可恢复。该消息留作上下文锚点。]"
            )
    return message


def _apply_encryption_view(
    msg: dict[str, Any], *, encrypted: bool, kconv: Optional[bytes]
) -> dict[str, Any]:
    """Replicate the read-side encryption handling from
    ``conversation_system.store._assemble_from_child_keys`` so the merged
    output is bit-for-bit compatible.

    - encrypted + kconv available → decrypt content/tool_calls in-place
    - encrypted + no kconv + only ciphertext → inject sentinel plaintext
    - else → leave untouched
    """
    if not encrypted:
        return msg
    if kconv is not None:
        try:
            from agent.conversation_system.message_crypto import decrypt_message_for_use
            decrypted = decrypt_message_for_use(msg, kconv)
        except Exception as e:  # noqa: BLE001 — fail-safe: return ciphertext form
            logger.warning("decrypt_message_for_use failed: %s", e)
            return msg
        # zombie assistant 修复：见 fill_empty_assistant_placeholder。
        fill_empty_assistant_placeholder(decrypted)
        return decrypted
    # No kconv: legacy clients expect a plaintext sentinel for ciphertext-only messages.
    if "content_ciphertext" in msg and "content" not in msg:
        msg = {**msg}
        msg["content"] = "[encrypted content — needs decryption client-side]"
    return msg


def _find_active_summary(
    conv: dict[str, Any], summaries: list[dict[str, Any]]
) -> Optional[dict[str, Any]]:
    """``conv['active_context_summary_id']`` 指向 ``summaries`` 里的哪条摘要；找不到/未设 → None。"""
    aid = conv.get("active_context_summary_id")
    if not aid:
        return None
    for s in summaries:
        if s.get("id") == aid:
            return s
    return None


def _adjust_tail_start_for_undecrypted_tool_protocol(
    raw_messages: list[dict[str, Any]], start_idx: int
) -> int:
    """``flops_agent.engine.compaction.adjust_tail_start_for_tool_protocol`` 的加密感知版：
    那个框架函数靠 ``messages[j].get("tool_calls")`` 的真值判断"这条 assistant 是否带了
    工具调用"，但本函数在**解密之前**对原始行工作——加密对话里未解密的 assistant 消息只有
    ``tool_calls_ciphertext``，没有明文 ``tool_calls``，直接套用框架函数会把这个真值判成
    False，边界会多算漏（错误地把该保留的 assistant 锚点划出尾部之外）。这里额外认
    ``tool_calls_ciphertext`` 存在也算"带工具调用"，语义与解密后完全等价（该字段非空
    ⟺ 加密前 tool_calls 非空，写路径 encrypt_fields_for_storage 保证）。"""
    n = len(raw_messages)
    if start_idx <= 0 or start_idx >= n:
        return start_idx
    if raw_messages[start_idx].get("role") != "tool":
        return start_idx
    j = start_idx - 1
    while j >= 0 and raw_messages[j].get("role") == "tool":
        j -= 1
    if j >= 0 and raw_messages[j].get("role") == "assistant" and (
        raw_messages[j].get("tool_calls") or raw_messages[j].get("tool_calls_ciphertext")
    ):
        return j
    k = start_idx
    while k < n and raw_messages[k].get("role") == "tool":
        k += 1
    return k


def _decrypt_tail_start(
    conv: dict[str, Any], summaries: list[dict[str, Any]], raw_messages: list[dict[str, Any]]
) -> int:
    """有界解密的窗口起点：稳态（有效活跃摘要存在）下，摘要边界之前的历史只有摘要
    本身会被送进 LLM，原始正文从不会被展开——摘要边界之前的消息因此不需要解密，
    留着密文形态（跟"没有 K_conv"时的读路径同一种形状，早已被写路径/兼容逻辑支持，
    不是新引入的状态）。找不到有效活跃摘要（未压缩过 / 摘要失效待 rehome）时返回 0，
    退回原有的"全部解密"行为——rehome 时 compress.py 的 suffix_l1_totals 需要对
    候选摘要边界之后的正文做字符量估算，边界不确定时没法安全地少解密，宁可保守。"""
    active = _find_active_summary(conv, summaries)
    if active is None:
        return 0
    cee = active.get("covers_exclusive_end")
    if not isinstance(cee, int) or isinstance(cee, bool) or cee < 0 or cee > len(raw_messages):
        return 0
    return _adjust_tail_start_for_undecrypted_tool_protocol(raw_messages, cee)


def load_merged_conversation(
    redis_client: Any,
    user_id: str,
    conv_id: str,
    *,
    msg_start: Optional[int] = None,
    msg_end: Optional[int] = None,
    msg_tail_limit: Optional[int] = None,
) -> dict[str, Any] | None:
    """Return ``{...conv meta..., messages: [...], context_summaries: [...]}``,
    matching ``conversation_system.store.load_merged_conversation`` so
    existing API handlers can swap to this path without reshaping output.

    ``redis_client`` is accepted for signature symmetry with the legacy
    function; this implementation always uses ``redis_clients.redis_client_user``
    internally.

    If ``user_id`` is provided and doesn't match the conv's owner, returns
    None — matches the legacy keyspace's implicit per-user partitioning.

    分页下推——``msg_start``/``msg_end``/``msg_tail_limit`` 三者都不传时是原有的
    全量行为（chat 路径靠它拿到完整原始行去算摘要边界的工具调用回退，一个字节都
    不变）。任一给了值：只从 SQL 拿那一段（见 ``get_conv_messages``），拿到的这一小段
    **全部解密**——分页请求本来就是"客户端明确要看这段原文"，摘要边界那套"跳过不
    展开的历史"逻辑是给 chat 投影用的，对分页请求不适用也不需要（返回多少就得解密
    多少，没有可以省的部分）。
    """
    if not isinstance(conv_id, str) or not conv_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None

    conv = get_conversation(conv_id)
    if conv is None:
        return None
    if user_id and conv.get("user_id") != user_id:
        return None

    encrypted = bool(conv.get("encrypted"))
    kconv = None
    if encrypted:
        try:
            from agent.crypto_system.crypto_context import get_active_kconv
            kconv = get_active_kconv()
        except Exception as e:  # noqa: BLE001
            logger.warning("get_active_kconv() failed: %s", e)
            kconv = None

    _paged = msg_start is not None or msg_end is not None or msg_tail_limit is not None
    raw_messages = get_conv_messages(
        conv_id, start=msg_start, end=msg_end, tail_limit=msg_tail_limit
    )
    # summaries 挪到解密循环之前：有界解密要用活跃摘要的 covers_exclusive_end 算窗口起点。
    summaries = list_conv_compactions(conv_id)

    # 有界解密：只有真在解密（kconv 在手）时才收窄范围。kconv=None 的老路径（GET 未带钥，
    # 客户端本地解）保持逐条过 _apply_encryption_view 不变——那条路径本来就便宜（~30ms 量级，
    # 实测），且它还兼管"content 缺失时补哨兵文案"的兼容逻辑，窗口外的老消息也得走到。
    # 分页请求（_paged）：raw_messages 已经只是 SQL 层截出来的那一小段，不存在"窗口外"，
    # tail_start 留 0 == 全解密这一小段——摘要边界那套判断是给未分页的 chat 路径用的，
    # 分页时跳过（fetched 已经很小，没有可省的空间，套用反而可能算错边界）。
    tail_start = 0
    if not _paged and encrypted and kconv is not None:
        tail_start = _decrypt_tail_start(conv, summaries, raw_messages)

    messages: list[dict[str, Any]] = []
    for i, m in enumerate(raw_messages):
        if kconv is not None and i < tail_start:
            pass  # 窗口外：保留密文形态，不解密（形状与 kconv=None 时完全一致）
        else:
            m = _apply_encryption_view(m, encrypted=encrypted, kconv=kconv)
        messages.append(_strip_for_api(m))

    out = _flatten_conv_meta(conv)
    out["messages"] = messages
    out["context_summaries"] = summaries
    return out


def load_conversation_messages_slice(
    conv_id: str,
    conv_meta: dict[str, Any],
    *,
    msg_start: int,
    msg_end: int,
) -> list[dict[str, Any]]:
    """Load and format only ``[msg_start, msg_end)`` using an already-fetched ``conv_meta``.

    Avoids the redundant ``get_conversation`` lookup, ``list_conv_compactions``
    query, and ``_flatten_conv_meta`` work incurred by ``load_merged_conversation``
    for scroll-up pagination (``GET /api/conversations/{id}/messages/before``).
    """
    from agent.crypto_system.crypto_context import get_active_kconv

    encrypted = bool(conv_meta.get("encrypted"))
    kconv = get_active_kconv() if encrypted else None
    raw_messages = get_conv_messages(conv_id, start=msg_start, end=msg_end)
    return [
        _strip_for_api(_apply_encryption_view(m, encrypted=encrypted, kconv=kconv))
        for m in raw_messages
    ]


def load_conversation_meta(
    redis_client: Any,
    user_id: str,
    conv_id: str,
    *,
    include_summaries: bool = True,
    perf: Callable[[str], None] | None = None,
) -> dict[str, Any] | None:
    """Meta-only view of a conversation: same conv-level top-level fields as
    ``load_merged_conversation`` (``encrypted`` / ``k_conv_blob`` /
    ``bound_agent_id`` / ``cowriter_layout`` / ``title`` …) but **without** the
    ``messages`` list — and crucially without the heavy per-conversation
    SQLite message scan (``get_conv_messages``) and per-message decryption.

    For paths that only need conv-level meta (Desktop Core resume, subscribe's
    encryption setup): loading 100+ messages + decrypting each just to read
    ``k_conv_blob`` is the ~3s cost this skips.

    ``context_summaries`` (compactions) are small and conv-level, so they're
    included by default for shape parity with the merged view; pass
    ``include_summaries=False`` to skip that one extra SQLite query.

    ``redis_client`` is accepted for signature symmetry with
    ``load_merged_conversation``; the implementation uses
    ``redis_clients.redis_client_user`` internally via the cache-aside helpers.
    Owner mismatch → None, matching the legacy per-user keyspace partitioning.
    """
    if not isinstance(conv_id, str) or not conv_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None

    # 临时埋点（仅 /meta 端点会传 perf；其它 caller perf=None 全程 no-op）：
    # 把 load 拆成 get_conversation(redis get/sqlite) vs flatten vs list_compactions(sqlite)。
    conv = get_conversation(conv_id)
    if perf:
        perf("load.get_conversation")
    if conv is None:
        return None
    if user_id and conv.get("user_id") != user_id:
        return None

    out = _flatten_conv_meta(conv)
    if perf:
        perf("load.flatten")
    # Deliberately no ``messages`` key — callers asking for meta must not pay
    # for (nor accidentally persist) a messages snapshot. See server-side
    # /meta endpoint: it never writes this payload back.
    out["context_summaries"] = list_conv_compactions(conv_id) if include_summaries else []
    if perf:
        perf("load.list_compactions")
    return out


# ===========================================================================
# User / access_token (SQLite-direct; no Redis cache layer in v1)
# ===========================================================================
# Users and tokens are not yet dual-written by user_apis.py — the legacy
# Redis ``user:{uid}`` and ``access_token:{uid}:{tok}`` keys remain the
# source of truth for live writes. SQLite is a one-shot snapshot from the
# migration script (rerunnable). Hybrid_store user/token reads therefore
# go straight to SQLite without populating a Redis cache key, because the
# obvious cache key (``user:{uid}``) is already in use by the legacy live
# data and we must not clobber it.

def get_user(user_id: str) -> dict[str, Any] | None:
    """SQLite-direct read of a user row. Returns Redis-blob-compatible
    dict shape (camelCase ``avatarUrl``, etc.)."""
    if not isinstance(user_id, str) or not user_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None
    return user_data.get_user(user_id)


def list_users(page: int = 1, page_size: int = 50) -> list[dict[str, Any]]:
    return user_data.list_users(page, page_size)


def count_users() -> int:
    return user_data.count_users()


def get_token(token: str) -> dict[str, Any] | None:
    """SQLite-direct read of an access_token row."""
    if not isinstance(token, str) or not token:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None
    return token_data.get_token(token)


def list_user_tokens(user_id: str) -> list[dict[str, Any]]:
    """All tokens for one user (newest-first), SQLite-direct."""
    if not isinstance(user_id, str) or not user_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return []
    return token_data.list_user_tokens(user_id)


def list_all_tokens(page: int = 1, page_size: int = 100) -> list[dict[str, Any]]:
    return token_data.list_all_tokens(page, page_size)


def count_user_tokens(user_id: str) -> int:
    if not isinstance(user_id, str) or not user_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return 0
    return token_data.count_user_tokens(user_id)


# ─── User/Token write-through (用于 user_apis.py 双写) ─────────────────────
# 跟 conversation/message/compaction 不同，users/tokens 当前不维护 Redis 缓存
# （hybrid_store 上面的读方法是 SQLite-direct，不读 cache key），因为 legacy
# `user:{uid}` / `access_token:{uid}:{tok}` Redis key 仍是 user_apis 写入的
# 源头——避免缓存层污染源数据。
# 这里的 save_* / delete_* 只走 SQLite DAO，由 user_apis.py 在 Redis 写完
# 之后调用，实现"先 Redis 后 SQLite"的 dual-write。
# 失败由调用方决定如何处理（推荐 try/except + warning，不影响 Redis 主路径）。

def save_user(user: dict[str, Any]) -> None:
    """SQLite-direct UPSERT。caller 可传 camelCase (avatarUrl) 或 snake_case
    (avatar_url)；非 promoted 字段进 meta_json。"""
    user_data.save_user(user)


def delete_user(user_id: str) -> bool:
    """SQLite-direct DELETE。返回 True iff 实际删了行。"""
    if not isinstance(user_id, str) or not user_id:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return False
    return user_data.delete_user(user_id)


def save_token(token_row: dict[str, Any]) -> None:
    """SQLite-direct UPSERT。token_row 必须含 ``token`` 与 ``user_id``。"""
    token_data.save_token(token_row)


def delete_token(token: str) -> bool:
    """SQLite-direct DELETE。返回 True iff 实际删了行。"""
    if not isinstance(token, str) or not token:  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return False
    return token_data.delete_token(token)
