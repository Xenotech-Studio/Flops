"""
对话在 Redis 中的存储：根 key 仅存会话元数据；每条消息独立 key；压缩归档独立 key；顺序由 LIST 维护。

键：
- conversation:{user_id}:{conversation_id}
  元数据 JSON（不含 messages / context_summaries 数组；含 message_count 等）
- conversation:{user_id}:{conversation_id}:message_order
  LIST，元素为 message id（字符串），顺序即对话顺序
- message:{user_id}:{conversation_id}:{msg_id}
  单条消息的 JSON（可含内部字段 _msg_id / _msg_index，合并返回 API 时会剥离）
- conversation:{user_id}:{conversation_id}:compaction_order
  LIST，compaction 记录 id
- compaction:{user_id}:{conversation_id}:{compaction_id}
  单条压缩归档（context_summaries 元素）

对外仍使用合并后的 dict：messages、context_summaries 与 HTTP API 形状一致。
"""
from __future__ import annotations

import hashlib
import json
from uuid import uuid4
import logging
import os
import threading
import time as _mono_time
from flops_agent.crypto import aes_gcm_encrypt
import secrets
from functools import wraps
from typing import Callable, Concatenate, ParamSpec, Sequence, TypeVar
from infra.sqlite import after_commit, get_conn, transaction
from redis.exceptions import WatchError

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple, cast

from agent.crypto_system.crypto_context import get_active_kconv
from infra.time_policy import naive_clock_matches_utc, normalize_instant, parse_instant
from agent.conversation_system.message_crypto import (
    ENCRYPTED_FIELDS,
    decrypt_message_for_use,
    encrypt_message_for_storage,
    merge_preexisting_ciphertext,
)

# ── SQLite canonical persistence ────────────────────────────────────────────
# Message/history failures propagate. Redis caches and order indexes publish
# after the SQLite batch commits; they never determine canonical positions.
from agent.conversation_system.data import hybrid_store as _hs
from agent.conversation_system.data import message as _message_data
from agent.conversation_system.message_semantics import VISIBLE_ENCRYPTED_FIELDS, compare_stored

_hs_logger = logging.getLogger("flops.store.dualwrite")
logger = logging.getLogger(__name__)

_P = ParamSpec("_P")
_T = TypeVar("_T")


def _atomic_messages(
    fn: Callable[Concatenate[Any, str, _P], _T],
) -> Callable[Concatenate[Any, str, _P], _T]:
    @wraps(fn)
    def wrapped(r: Any, conv_key: str, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        from .agent_run_crypto import active_agent_run_crypto
        from .protected_reply import active_run_authorization

        run_crypto = active_agent_run_crypto.get()
        authorization = run_crypto.authorization if run_crypto is not None else active_run_authorization.get()
        check = run_crypto if run_crypto is not None else authorization
        if authorization is not None and parse_conversation_key(conv_key) != (
            authorization.account_id, authorization.conversation_id,
        ):
            check = None

        # Allocate positions and mutate canonical history under the same DB lock.
        with transaction(immediate=True):
            if check is not None and not check.authorized(r):
                raise PermissionError("Agent authorization expired before message persistence")
            result = fn(r, conv_key, *args, **kwargs)
            if check is not None and not check.authorized(r):
                raise PermissionError("Agent authorization expired during message persistence")
            return result
    return wrapped


# 跟 hybrid_store / migration script 同口径的 conv promoted columns
_CONV_PROMOTED = frozenset({
    "id", "user_id", "title", "title_ciphertext", "encrypted", "k_conv_blob",
    "model", "message_count", "active_context_summary_id",
    "forked_from_conv_id", "forked_from_msg_id", "lineage_root_id",
    "created_at", "updated_at",
})
_CONV_DROP = frozenset({"messages", "context_summaries", "storage_layout"})

# 列表中的预览是一个固定上限的小字段，不能把最后一条消息整段带进会话根 meta。
_CONVERSATION_PREVIEW_MAX_CHARS = 80

# 智能概括是会话卡片的小标量；与 preview 同走 K_conv 加密和窄投影。
CONVERSATION_SMART_SUMMARY_FIELDS = ("summary_overall", "summary_latest")


def _parse_iso_or_pass(v: Any) -> Optional[float]:
    """ISO 8601 naive 字符串 → float epoch；数字 pass through；其他 None。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return parse_instant(v).timestamp()
        except (ValueError, TypeError):
            return None
    return None


def _coerce_text_for_sqlite(v: Any) -> Any:
    """复杂类型（list/dict，如多模态 content）→ JSON 字符串；str/None 透传。"""
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(v, ensure_ascii=False)


def _seal_pending_meta(meta: Dict[str, Any], owner: Optional[Tuple[str, str]]) -> Dict[str, Any]:
    from .agent_run_crypto import active_agent_run_crypto, seal_interaction

    scope = active_agent_run_crypto.get()
    pending = meta.get("pending_user_interaction")
    if (scope is not None and owner == (scope.authorization.account_id, scope.authorization.conversation_id)
            and isinstance(pending, dict)):
        return {**meta, "pending_user_interaction": seal_interaction(cast(Dict[str, Any], pending), "suspend", scope)}
    return meta


def _hs_double_write_conv(user_id: str, conv_id: str, meta_flat: Dict[str, Any]) -> None:
    """Redis r.set(conv_key, meta) 之后调用：把 flat meta 转 hybrid_store shape 写 SQLite。"""
    try:
        promoted: Dict[str, Any] = {}
        extras: Dict[str, Any] = {}
        for k, v in _seal_pending_meta(meta_flat, (user_id, conv_id)).items():
            if k in _CONV_DROP:
                continue
            if k in _CONV_PROMOTED:
                promoted[k] = v
            else:
                extras[k] = v
        promoted["id"] = conv_id
        promoted["user_id"] = user_id
        # 时间戳：legacy 存 ISO 字符串，SQLite 要 float epoch
        for ts in ("created_at", "updated_at"):
            v = promoted.get(ts)
            if isinstance(v, str):
                parsed = _parse_iso_or_pass(v)
                if parsed is not None:
                    promoted[ts] = parsed
                else:
                    promoted.pop(ts, None)  # DAO 会用 now() 兜底
            elif isinstance(v, bool):
                promoted.pop(ts, None)
        if extras:
            promoted["meta"] = extras
        _hs.save_conversation(promoted)
    except Exception as e:
        _hs_logger.warning("dual-write conv failed uid=%s cid=%s: %s",
                           user_id, conv_id, e)
        raise


def _prepare_msg_for_sqlite_row(
    user_id: str, conv_id: str, stored: Dict[str, Any], msg_index: int
) -> Optional[Dict[str, Any]]:
    """Normalize a stored message dict into the exact SQLite row payload used by ``save_message``."""
    m = dict(stored)
    m["conversation_id"] = conv_id
    m["user_id"] = user_id
    if not isinstance(m.get("_msg_id"), str) or not m["_msg_id"]:
        return None
    if "_msg_index" not in m or not isinstance(m["_msg_index"], int):
        m["_msg_index"] = msg_index
    if not isinstance(m.get("role"), str) or not m["role"]:
        return None
    _content_meta: Dict[str, Any] = dict(m.get("metadata") or {})
    if isinstance(m.get("content"), (list, dict)):
        _content_meta["_inbound_content_json"] = True
    elif isinstance(m.get("content"), str):
        _content_meta.pop("_inbound_content_json", None)
    if _content_meta:
        m["metadata"] = _content_meta
    for fld in ("content", "reasoning_content"):
        m[fld] = _coerce_text_for_sqlite(m.get(fld))
    ca = m.get("created_at")
    if isinstance(ca, str):
        parsed = _parse_iso_or_pass(ca)
        if parsed is not None:
            m["created_at"] = parsed
        else:
            m.pop("created_at", None)
    elif isinstance(ca, bool):
        m.pop("created_at", None)
    return m


def prepare_bulk_msg_rows(
    user_id: str, conv_id: str, messages: List[Dict[str, Any]]
) -> List[Tuple[Any, ...]]:
    """Pre-serialize messages into SQLite INSERT tuples outside the write lock."""
    out: List[Tuple[Any, ...]] = []
    for idx, msg in enumerate(messages):
        msg["_msg_index"] = idx
        prepared = _prepare_msg_for_sqlite_row(user_id, conv_id, msg, idx)
        if prepared is not None:
            out.append(_message_data.prepare_bulk_insert_row(prepared))
    return out


def _hs_double_write_msg(user_id: str, conv_id: str, stored: Dict[str, Any], msg_index: int,
                         *, reencode_key: bytes | None = None,
                         defer_head_sync: bool = False) -> None:
    """_write_messages 循环里每条 exe.set/rpush 之后调用。
    传 `stored`（已加密形态，与 Redis SET 内容一致）而非原始 msg。"""
    try:
        m = _prepare_msg_for_sqlite_row(user_id, conv_id, stored, msg_index)
        if m is None:
            return
        _hs.save_message(m, reencode_key=reencode_key, defer_head_sync=defer_head_sync)
    except _message_data.MessageIdentityViolation:
        raise  # never swallow an identity-invariant breach like an ordinary dual-write miss
    except Exception as e:
        _hs_logger.warning("dual-write msg failed uid=%s cid=%s mid=%s: %s",
                           user_id, conv_id, stored.get("_msg_id"), e)
        raise


def _hs_double_write_comp(conv_id: str, summary: Dict[str, Any]) -> None:
    """_write_compactions 循环里每条 exe.set/rpush 之后调用。"""
    try:
        c = dict(summary)
        c["conversation_id"] = conv_id
        if not isinstance(c.get("id"), str) or not c["id"]:
            return
        if not isinstance(c.get("summary_text"), str) or not c["summary_text"]:
            return
        cee = c.get("covers_exclusive_end")
        if not isinstance(cee, int) or isinstance(cee, bool) or cee < 0:
            return
        ca = c.get("created_at")
        if isinstance(ca, str):
            parsed = _parse_iso_or_pass(ca)
            if parsed is not None:
                c["created_at"] = parsed
            else:
                c.pop("created_at", None)
        elif isinstance(ca, bool):
            c.pop("created_at", None)
        _hs.save_compaction(c)
    except Exception as e:
        _hs_logger.warning("dual-write comp failed cid=%s comp_id=%s: %s",
                           conv_id, summary.get("id"), e)


def _hs_double_write_delete_conv(conv_id: str) -> None:
    """delete_conversation_completely 全 Redis 清完后调用：SQLite FK CASCADE 自动清子表。"""
    try:
        _hs.delete_conversation(conv_id)
    except Exception as e:
        _hs_logger.warning("dual-write delete conv failed cid=%s: %s", conv_id, e)


def _hs_trim_orphan_msgs(conv_id: str, canonical_msg_ids: List[str]) -> None:
    """_write_messages 完成一轮 dual-write 之后调用：把 SQLite messages 表里所有
    msg_id 不在 canonical 列表里的行**降级为 orphan**（is_canonical=0），而不是删除。

    背景：chat read 走 hybrid_store（SQLite canonical）。`_write_messages` 单条
    INSERT OR REPLACE 只写当前 canonical；regenerate/截断后旧版本行会残留。
    本函数在每轮 save 末尾把这些残留行标 is_canonical=0——它们**留在 SQLite 里**
    作为分支历史/审计/硬找回的真理，而常规读（get_conv_messages 等）只取
    is_canonical=1，所以旧版本不会被当 canonical 捞回来。

    （旧实现是 DELETE——那会让「Redis 有、SQLite 没有」的旧版本永远只活在 Redis、
    挡住 Redis 退役为纯缓存。改为降级后 SQLite 成为真·全量 source of truth。）

    canonical_msg_ids 可空：意味"这个 conv 现在没有效消息"，把全部行降级为 orphan。
    caller 必须给完整 list（_write_messages 由 save_merged_conversation 单调用、
    入参 messages 一定是 conv 全量）。只动当前 is_canonical=1 的行，已是 orphan 的不重写。
    """
    try:
        _message_data.demote_non_canonical_except(conv_id, canonical_msg_ids)
    except Exception as e:
        _hs_logger.warning("dual-write demote orphan msgs failed cid=%s: %s", conv_id, e)
        raise
# ── end dual-write helpers ───────────────────────────────────────────────────

# _msg_id：每条消息的唯一 redis key 标识，写一次定终生（一旦 _write_messages 给它分配，
#   后续重写不再改；保证不同分支不会共享同一 redis key）。**不能在 load 出口剥掉**——
#   否则 round-trip save 时会被当成新消息分配新 id，原 redis key 立刻 orphan。
# _parent_msg_id：在自己所属分支里的前驱 msg_id；首条为 None。同理 round-trip 需要保留。
# _msg_index：当前 active branch 里的位置；rewrite-on-save，跨分支复用同一数字（无害），
#   可以在 API 出口剥掉。
INTERNAL_MSG_KEYS = frozenset({"_msg_index"})


def _generate_msg_id() -> str:
    """生成一个 conv 内唯一的 msg_id。

    格式 m_<16 hex>，64 bits 随机熵；在单 conv 的生命周期里碰撞概率 ~ 2^-32（即便累计
    10 万条消息），实际可忽略。需要严格无碰撞可以改 uuid4 或 ulid。
    """
    return f"m_{secrets.token_hex(8)}"


def _decode_redis(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _preview_text_from_message_content(content: Any) -> str:
    """提取可展示的消息正文，并限制为会话列表可承受的小预览。

    与聊天消息的多模态 ``content`` 形态兼容：只收 text part，不把图片 URL、工具参数等
    非正文信息塞进列表。连续空白折成一个空格，使 hover 卡的两行截断稳定可读。
    """
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: List[str] = []
        for part_raw in cast(List[Any], content):
            if isinstance(part_raw, str):
                parts.append(part_raw)
            elif isinstance(part_raw, dict):
                part = cast(Dict[str, Any], part_raw)
                value = part.get("text")
                if part.get("type") in ("text", "input_text", "output_text") and isinstance(value, str):
                    parts.append(value)
        text = " ".join(parts)
    else:
        text = ""
    try:
        payload = json.loads(text)
        if isinstance(payload, dict) and "ok" in payload:
            return ""
    except (ValueError, TypeError):
        pass
    text = " ".join(text.split())
    if len(text) <= _CONVERSATION_PREVIEW_MAX_CHARS:
        return text
    return f"{text[:_CONVERSATION_PREVIEW_MAX_CHARS].rstrip()}…"


def _set_conversation_preview(meta: Dict[str, Any], messages: Iterable[Any]) -> None:
    """从新到旧查找用户可见正文；过滤必须发生在截断和加密之前。"""
    from .agent_run_crypto import active_agent_run_crypto, message_scope

    scope = active_agent_run_crypto.get()
    preview = ""
    for raw in messages:
        if not isinstance(raw, dict):
            continue
        message = cast(Dict[str, Any], raw)
        if message_scope(message) is not None or (
            scope is not None and scope.owns(
                scope.authorization.account_id, scope.authorization.conversation_id,
                {**message, "run_id": scope.run_id} if not message.get("_msg_id") and not message.get("run_id") else message,
            )
        ):
            continue
        if message.get("role") not in ("user", "assistant") or message.get("tool_call_id"):
            continue
        if message.get("type") not in (None, "message"):
            continue
        preview = _preview_text_from_message_content(message.get("content"))
        if preview:
            break
    # 旧 ciphertext 必须清除，否则加密器会把新明文当作 GET 回环而丢弃。
    meta.pop("preview_ciphertext", None)
    if preview:
        meta["preview"] = preview
    else:
        meta.pop("preview", None)


def _stored_preview_messages_recent(
    user_id: str,
    conversation_id: str,
    encrypted: bool,
    *,
    max_storage_index: Optional[int] = None,
    overrides: Optional[Dict[int, Dict[str, Any]]] = None,
    limit: int = 20,
) -> Iterator[Any]:
    """Bounded reverse preview lookup (at most ``limit`` newest canonical rows)."""
    kconv = get_active_kconv() if encrypted else None
    recent = _message_data.canonical_recent_messages(
        conversation_id,
        limit=limit,
        max_storage_index=max_storage_index,
        owner_id=user_id,
    )
    for row in recent:
        pos = row.get("_msg_index")
        if overrides and isinstance(pos, int) and pos in overrides:
            yield overrides[pos]
            continue
        if encrypted and kconv is None:
            continue
        try:
            if encrypted and kconv is not None:
                row = decrypt_message_for_use(row, kconv)
            yield row
        except (TypeError, ValueError):
            continue


def _order_cache_matches_head(
    r: Any, order_k: str, expected_count: int, expected_leaf: Optional[str],
) -> bool:
    """O(1) health check for disposable Redis ``message_order`` against SQLite head."""
    try:
        cached_len = int(r.llen(order_k) or 0)
    except Exception:
        return False
    if cached_len != expected_count:
        return False
    if expected_count == 0:
        return True
    try:
        tail_raw: List[Any] = r.lrange(order_k, -1, -1) or []
    except Exception:
        return False
    return bool(tail_raw) and (_decode_redis(tail_raw[0]) or "") == (expected_leaf or "")


def _queue_order_rebuild(
    pipe: Any, order_k: str, conversation_id: str, user_id: str,
) -> None:
    """Self-heal disposable Redis ``message_order`` from SQLite canonical IDs on mismatch."""
    canonical_ids = _message_data.canonical_message_ids(conversation_id, owner_id=user_id)
    pipe.delete(order_k)
    if canonical_ids:
        pipe.rpush(order_k, *canonical_ids)


def parse_conversation_key(conv_key: str) -> Optional[Tuple[str, str]]:
    """conversation:{user_id}:{conversation_id} -> (user_id, conversation_id)。"""
    if not conv_key.startswith("conversation:"):
        return None
    rest = conv_key[len("conversation:") :]
    idx = rest.find(":")
    if idx <= 0 or idx >= len(rest) - 1:
        return None
    return rest[:idx], rest[idx + 1 :]


def conversation_meta_key(user_id: str, conversation_id: str) -> str:
    return f"conversation:{user_id}:{conversation_id}"


def message_order_key(user_id: str, conversation_id: str) -> str:
    return f"conversation:{user_id}:{conversation_id}:message_order"


def compaction_order_key(user_id: str, conversation_id: str) -> str:
    return f"conversation:{user_id}:{conversation_id}:compaction_order"


def message_data_key(user_id: str, conversation_id: str, msg_id: str) -> str:
    return f"message:{user_id}:{conversation_id}:{msg_id}"


def compaction_data_key(user_id: str, conversation_id: str, compaction_id: str) -> str:
    return f"compaction:{user_id}:{conversation_id}:{compaction_id}"


# ---- FlowTask 项目归属反向索引 -----------------------------------------------
# 设计：
#   每条会话最多归属一个 FlowTask 项目（meta.flowtask_project_id），
#   反向索引按 (user_id, project_id) 维护一个 SET<conversation_id>，
#   仅用来 O(1) 算「该项目下会话计数」。读列表仍以会话为权威源。
#
# 风险/兜底：
#   - FlowTask 项目可能被外部删除；此时本侧索引仍存指向已不存在的 project_id 的成员，
#     上层在拉项目列表时会过滤掉这种孤儿（不影响会话本身展示）。
#   - 个人项目（{uid}_personal）与普通项目一样可写入反向索引；侧栏与分配接口均允许。

def flowtask_project_conversations_key(user_id: str, project_id: str) -> str:
    return f"ftproj_conversations:{user_id}:{project_id}"


def is_personal_flowtask_project_id(user_id: str, project_id: str) -> bool:
    """与 FlowTaskServer 约定：'{user_id}_personal' 判定为个人项目。"""
    if not project_id:
        return False
    return str(project_id) == f"{user_id}_personal"


def add_conversation_to_flowtask_project(
    r: Any, user_id: str, project_id: str, conversation_id: str
) -> None:
    if not user_id or not project_id or not conversation_id:
        return
    r.sadd(flowtask_project_conversations_key(user_id, project_id), conversation_id)


def remove_conversation_from_flowtask_project(
    r: Any, user_id: str, project_id: str, conversation_id: str
) -> None:
    if not user_id or not project_id or not conversation_id:
        return
    r.srem(flowtask_project_conversations_key(user_id, project_id), conversation_id)


def count_conversations_in_flowtask_project(
    r: Any, user_id: str, project_id: str
) -> int:
    if not user_id or not project_id:
        return 0
    try:
        return int(r.scard(flowtask_project_conversations_key(user_id, project_id)) or 0)
    except Exception:
        return 0


# ---- FlowTask 项目内子文件夹（Flops 自有） -----------------------------------
# 设计：
#   每个 FlowTask 项目下可建若干文件夹（仅 Flops 概念，不与 FlowTask 同步）。
#   每条会话最多归属一个文件夹（meta.flowtask_folder_id），且该文件夹的 project_id
#   必须等于会话的 flowtask_project_id（移项目时清空 folder_id 维持不变量）。
#   v1 不支持嵌套：parent_id 始终为 null。
#
# Redis 键：
#   ftfolder:{user_id}:{folder_id}                 STRING(JSON) 文件夹元数据
#   ftfolders_by_project:{user_id}:{project_id}    SET<folder_id>      项目下的文件夹
#   ftfolder_conversations:{user_id}:{folder_id}   SET<conversation_id> 反向索引（计数）

def flowtask_folder_meta_key(user_id: str, folder_id: str) -> str:
    return f"ftfolder:{user_id}:{folder_id}"


def flowtask_folders_by_project_key(user_id: str, project_id: str) -> str:
    return f"ftfolders_by_project:{user_id}:{project_id}"


def flowtask_folder_conversations_key(user_id: str, folder_id: str) -> str:
    return f"ftfolder_conversations:{user_id}:{folder_id}"


def load_flowtask_folder(r: Any, user_id: str, folder_id: str) -> Optional[Dict[str, Any]]:
    if not user_id or not folder_id:
        return None
    raw = _decode_redis(r.get(flowtask_folder_meta_key(user_id, folder_id)))
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    return cast(Dict[str, Any], obj)


def save_flowtask_folder(r: Any, user_id: str, folder: Dict[str, Any]) -> None:
    """覆盖写入文件夹元数据（created_at / updated_at 由调用方填充）。"""
    if not isinstance(folder, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 公共入口防御，调用方未必遵守声明类型
        raise ValueError("folder must be dict")
    fid = str(folder.get("id") or "").strip()
    pid = str(folder.get("project_id") or "").strip()
    if not user_id or not fid or not pid:
        raise ValueError("folder missing id / project_id")
    pipe = r.pipeline(transaction=True)
    pipe.set(flowtask_folder_meta_key(user_id, fid), json.dumps(folder, ensure_ascii=False))
    pipe.sadd(flowtask_folders_by_project_key(user_id, pid), fid)
    pipe.execute()


def delete_flowtask_folder(r: Any, user_id: str, folder_id: str) -> Optional[Dict[str, Any]]:
    """
    删除文件夹及其反向索引；返回被删除的 folder dict。
    不修改属于该文件夹的会话 meta：调用方应在调用前/后把成员会话的
    flowtask_folder_id 清掉。
    """
    folder = load_flowtask_folder(r, user_id, folder_id)
    if folder is None:
        return None
    pid = str(folder.get("project_id") or "").strip()
    pipe = r.pipeline(transaction=True)
    pipe.delete(flowtask_folder_meta_key(user_id, folder_id))
    if pid:
        pipe.srem(flowtask_folders_by_project_key(user_id, pid), folder_id)
    pipe.delete(flowtask_folder_conversations_key(user_id, folder_id))
    pipe.execute()
    return folder


def list_flowtask_folder_ids_for_project(
    r: Any, user_id: str, project_id: str
) -> List[str]:
    if not user_id or not project_id:
        return []
    raw: Set[Any] = r.smembers(flowtask_folders_by_project_key(user_id, project_id)) or set()
    out: List[str] = []
    for x in raw:
        s = _decode_redis(x) or ""
        if s:
            out.append(s)
    return out


def list_flowtask_folders_for_project(
    r: Any, user_id: str, project_id: str
) -> List[Dict[str, Any]]:
    """读取项目下所有文件夹（带 conversation_count）。

    排序：先按 sort_key 数值升序（用户拖拽指定）；sort_key 为 None 的历史
    folder 落在 sort 段之后，内部仍按 created_at + name 兜底。
    """
    folders: List[Dict[str, Any]] = []
    for fid in list_flowtask_folder_ids_for_project(r, user_id, project_id):
        f = load_flowtask_folder(r, user_id, fid)
        if not isinstance(f, dict):
            try:
                r.srem(flowtask_folders_by_project_key(user_id, project_id), fid)
            except Exception:
                pass
            continue
        f = dict(f)
        f["conversation_count"] = count_conversations_in_flowtask_folder(r, user_id, fid)
        folders.append(f)

    def _sort_key(x: Dict[str, Any]) -> Tuple[int, float, Any, Any]:
        sk = x.get("sort_key")
        try:
            if sk is None:
                raise TypeError("sort_key is None")
            sk_num = float(sk)
            has_sk = True
        except (TypeError, ValueError):
            sk_num = 0.0
            has_sk = False
        return (
            0 if has_sk else 1,
            sk_num,
            x.get("created_at") or "",
            x.get("name") or "",
        )

    folders.sort(key=_sort_key)
    return folders


def add_conversation_to_flowtask_folder(
    r: Any, user_id: str, folder_id: str, conversation_id: str
) -> None:
    if not user_id or not folder_id or not conversation_id:
        return
    r.sadd(flowtask_folder_conversations_key(user_id, folder_id), conversation_id)


def remove_conversation_from_flowtask_folder(
    r: Any, user_id: str, folder_id: str, conversation_id: str
) -> None:
    if not user_id or not folder_id or not conversation_id:
        return
    r.srem(flowtask_folder_conversations_key(user_id, folder_id), conversation_id)


def count_conversations_in_flowtask_folder(
    r: Any, user_id: str, folder_id: str
) -> int:
    if not user_id or not folder_id:
        return 0
    try:
        return int(
            r.scard(flowtask_folder_conversations_key(user_id, folder_id)) or 0
        )
    except Exception:
        return 0


def list_conversation_ids_in_flowtask_folder(
    r: Any, user_id: str, folder_id: str
) -> List[str]:
    if not user_id or not folder_id:
        return []
    raw: Set[Any] = r.smembers(flowtask_folder_conversations_key(user_id, folder_id)) or set()
    out: List[str] = []
    for x in raw:
        s = _decode_redis(x) or ""
        if s:
            out.append(s)
    return out


def _strip_internal_msg_fields(msg: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in msg.items() if k not in INTERNAL_MSG_KEYS}


def load_merged_conversation(r: Any, conv_key: str) -> Optional[Dict[str, Any]]:
    """读取对话，返回合并 dict（含 messages、context_summaries）。"""
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return None
    user_id, conversation_id = parsed
    if not r.exists(conv_key):
        return None
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return None
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(meta, dict):
        return None
    meta = cast(Dict[str, Any], meta)
    return _assemble_from_child_keys(r, user_id, conversation_id, meta)


def _assemble_from_child_keys(
    r: Any, user_id: str, conversation_id: str, meta: Dict[str, Any]
) -> Dict[str, Any]:
    base = _meta_for_persistence(meta)
    out = dict(base)
    order_k = message_order_key(user_id, conversation_id)
    msg_ids: List[Any] = r.lrange(order_k, 0, -1) or []
    # 加密对话：读消息时用 K_conv 把 content_ciphertext 反解出 content
    # K_conv 不在 contextvar 里 = 调用方没解开加密对话权限，回的 content 是 sentinel 字符串
    encrypted_conv = bool(meta.get("encrypted"))
    kconv = get_active_kconv() if encrypted_conv else None
    messages: List[Dict[str, Any]] = []
    # 逐条 r.get() 曾是 N 次同步往返（N=19459 时实测 ~2.7s，占 load_merged_conversation
    # 总耗时的九成）；改成一次 MGET 批量取，同一批 key 一次往返，逐条处理逻辑不变。
    _valid_idx_mid: List[Tuple[int, str]] = []
    _fetch_keys: List[str] = []
    for i, mid_raw in enumerate(msg_ids):
        mid = _decode_redis(mid_raw) or ""
        if not mid:
            continue
        _valid_idx_mid.append((i, mid))
        _fetch_keys.append(message_data_key(user_id, conversation_id, mid))
    _blobs: List[Any] = r.mget(_fetch_keys) if _fetch_keys else []
    for (i, mid), blob_raw in zip(_valid_idx_mid, _blobs):
        blob = _decode_redis(blob_raw)
        if not blob:
            continue
        try:
            one = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if not isinstance(one, dict):
            continue
        one = cast(Dict[str, Any], one)
        if "_msg_index" not in one:
            one = {**one, "_msg_index": i}
        if encrypted_conv and kconv is not None:
            one = decrypt_message_for_use(one, kconv)
            # ── zombie assistant 修复 ─────────────────────────────────
            # 解密后如果 assistant msg 既无 content 又无 tool_calls，给
            # 它注入一段 sentinel content。已知成因：2026-06-22 服务端
            # SQLite schema 缺失 ciphertext 列 bug 的历史残留（不可恢复）；
            # 曾有 send-queue 工具步末补空 assistant 的活 bug（2026-07-23
            # 已修，见 flops_runner.pending_input）。文案保持中性不预设
            # 成因 —— 误导过一次排查。直接喂给 LLM 会触发 "Invalid
            # assistant message: content or tool_calls must be set" →
            # 整 chat run 卡死；注入 sentinel 后 LLM wire 合法（content 不为空）。
            if one.get("role") == "assistant":
                _c = one.get("content")
                _tc = one.get("tool_calls")
                _has_content = isinstance(_c, str) and _c.strip() != ""
                _has_tc = isinstance(_tc, list) and len(cast(List[Any], _tc)) > 0
                if not _has_content and not _has_tc:
                    # 有思考没正文 ≠ 数据损坏：那是模型把回复写进思考通道就
                    # 收嘴的静默步（新历史已由框架静默救回拦截，这里兜存量
                    # 与救回失败的退化轮）。两种成因分开说，别误导模型。
                    _r = one.get("reasoning_content")
                    if isinstance(_r, str) and _r.strip():
                        one["content"] = (
                            "[此条助手消息只有内部思考、没有输出正文"
                            "（用户未看到任何回复）。请基于前后文继续。]"
                        )
                    else:
                        one["content"] = (
                            "[此条助手消息内容缺失（历史数据损坏或运行中断），"
                            "原 content 与 tool_calls 不可恢复。请基于前后文继续，"
                            "如果缺失上下文影响判断请向用户确认。]"
                        )
        elif encrypted_conv:
            # 没有 K_conv 但 conv 是加密的：
            # - 保留 content_ciphertext / tool_calls_ciphertext 原文 → Phase 1+ 前端
            #   用本机 K_user → K_conv 在 client 侧解（GET 路径不发 k_conv_wire）
            # - 同时设个 sentinel `content` 让加密体系不感知的老前端不崩
            if "content_ciphertext" in one and "content" not in one:
                one = {**one}
                one["content"] = "[encrypted content — needs decryption client-side]"
        messages.append(_strip_internal_msg_fields(one))

    # ── orphan tool 修复 ─────────────────────────────────────────────────
    # 上面给 zombie assistant 注入 sentinel content 后，tool_calls 仍是 None。
    # 跟在它们后面的 role=tool 消息（with tool_call_id 指向已丢失的 call）
    # 进 DeepSeek wire 时会被拒：
    #   "Messages with role 'tool' must be a response to a preceding message
    #    with 'tool_calls'"
    # 扫所有 assistant 的 tool_calls 收集合法 call_id 集合；任何 tool 消息
    # 的 tool_call_id 不在这个集合 → 改成 assistant role + sentinel content。
    # 这样 wire 把它当 assistant 文本处理，不再触发 tool/call 配对校验。
    if encrypted_conv and kconv is not None:
        _valid_call_ids: Set[str] = set()
        for _m in messages:
            if _m.get("role") != "assistant":
                continue
            _calls = _m.get("tool_calls")
            if not isinstance(_calls, list):
                continue
            _calls = cast(List[Any], _calls)
            for _c in _calls:
                if not isinstance(_c, dict):
                    continue
                _c = cast(Dict[str, Any], _c)
                _id = _c.get("id")
                if isinstance(_id, str) and _id:
                    _valid_call_ids.add(_id)
        for _m in messages:
            if _m.get("role") != "tool":
                continue
            _tcid = _m.get("tool_call_id")
            if isinstance(_tcid, str) and _tcid and _tcid in _valid_call_ids:
                continue  # 正常配对
            # 孤儿：原 assistant 的 tool_calls 丢了。把它降级成 assistant 文本，
            # 让前端/LLM 知道这里有过工具结果但工具调用的请求已经丢失。
            _orig = _m.get("content")
            _orig_preview = ""
            if isinstance(_orig, str) and _orig.strip():
                _orig_preview = _orig[:200] + ("..." if len(_orig) > 200 else "")
            _m["role"] = "assistant"
            _m["content"] = (
                "[孤儿工具结果：原 assistant 的 tool_calls 在 2026-06-22 数据迁移"
                f"中丢失，配对调用 id={_tcid!r} 已无 anchor。原 tool 结果片段: "
                f"{_orig_preview!r}]" if _orig_preview else
                "[孤儿工具结果：原 assistant 的 tool_calls 已丢失]"
            )
            _m["tool_call_id"] = None  # 防 wire builder 仍按 tool 角色处理
    out["messages"] = messages

    comp_k = compaction_order_key(user_id, conversation_id)
    cids: List[Any] = r.lrange(comp_k, 0, -1) or []
    summaries: List[Dict[str, Any]] = []
    _comp_keys: List[str] = []
    for cid_raw in cids:
        cid = _decode_redis(cid_raw) or ""
        if not cid:
            continue
        _comp_keys.append(compaction_data_key(user_id, conversation_id, cid))
    _comp_blobs: List[Any] = r.mget(_comp_keys) if _comp_keys else []
    for cb_raw in _comp_blobs:
        cb = _decode_redis(cb_raw)
        if not cb:
            continue
        try:
            rec = json.loads(cb)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            summaries.append(cast(Dict[str, Any], rec))
    out["context_summaries"] = summaries
    return out


def _preserve_or_normalize_clock(value: Any, epoch: Any = None) -> Any:
    if value is None or value == "":
        return value
    try:
        if naive_clock_matches_utc(value, epoch):
            return normalize_instant(value, naive_time_zone="UTC")
        return normalize_instant(value)
    except (TypeError, ValueError, OverflowError, OSError):
        # Preserve malformed historical data for the migration audit.
        return value


def _serialize_root_meta(meta: Dict[str, Any], conv_key: str) -> str:
    """Canonicalize known timestamp leaves on every root-save path."""
    evidence: Dict[str, Any] = {}
    key = parse_conversation_key(conv_key)
    meta = _seal_pending_meta(meta, key)
    if key is not None and any(isinstance(meta.get(name), str) and
                               not str(meta[name]).endswith(("Z", "z")) and
                               not any(sign in str(meta[name])[10:] for sign in ("+", "-"))
                               for name in ("created_at", "updated_at")):
        from .data.conversation import get_conversation

        row = get_conversation(key[1])
        if row is not None and row.get("user_id") == key[0]:
            evidence = row
    for field in ("created_at", "updated_at", "active_chat_v2_run_started_at"):
        if field in meta:
            meta[field] = _preserve_or_normalize_clock(meta[field], evidence.get(field))
    segments = meta.get("memory_impressions")
    if isinstance(segments, list):
        normalized: List[Any] = []
        for segment in cast(List[Any], segments):
            if not isinstance(segment, dict):
                normalized.append(segment)
                continue
            item = dict(cast(Dict[str, Any], segment))
            for field in ("started_at", "ended_at"):
                if field in item:
                    item[field] = _preserve_or_normalize_clock(item[field])
            normalized.append(item)
        meta["memory_impressions"] = normalized
    return json.dumps(meta, ensure_ascii=False)


def _meta_for_persistence(meta: Dict[str, Any]) -> Dict[str, Any]:
    """写回根 key 前的元数据：去掉不应存放在根 key 的字段。"""
    m = dict(meta)
    m.pop("messages", None)
    m.pop("context_summaries", None)
    m.pop("storage_layout", None)
    return m


_INCR_FLAG_KEY = "flops:flags:incremental_msg_write"
_INCR_FLAG_CACHE = {"val": False, "ts": 0.0}
_INCR_FLAG_TTL = 5.0  # 秒：Redis flag 读缓存，避免每 save 一次 GET；翻 flag 最多 5s 生效


def _incremental_msg_write_enabled(r: Any = None) -> bool:
    """Phase 2 树迁移：纯追加增量写快路径开关。默认关——开前先让 Phase 1 影子读 soak 干净。
    可即时 live 翻：SET flops:flags:incremental_msg_write 1/0（≤5s 生效，便于异常秒回滚）。
    env FLOPS_INCREMENTAL_MSG_WRITE 若显式设则覆盖 Redis（永久配置/逃生口）。
    见 MESSAGE_TREE_MIGRATION_DESIGN.md。"""
    env = os.environ.get("FLOPS_INCREMENTAL_MSG_WRITE")
    if env is not None and env.strip() != "":
        return env.strip().lower() in ("1", "true", "yes", "on")
    if r is None:
        return False
    import time
    now = time.time()
    if now - _INCR_FLAG_CACHE["ts"] < _INCR_FLAG_TTL:
        return bool(_INCR_FLAG_CACHE["val"])
    try:
        raw = r.get(_INCR_FLAG_KEY)
        s = (raw.decode("utf-8") if isinstance(raw, bytes) else raw) if raw is not None else ""
        val = str(s).strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        val = False
    _INCR_FLAG_CACHE["val"] = val
    _INCR_FLAG_CACHE["ts"] = now
    return val


def _persist_one_message(
    r: Any,
    exe: Any,
    order_k: str,
    user_id: str,
    conversation_id: str,
    msg: Dict[str, Any],
    idx: int,
    prev_id: Optional[str],
    encrypted: bool,
    kconv: Any,
    *,
    push_order: bool = True,
    defer_head_sync: bool = False,
) -> str:
    """落一条 canonical 消息：发 _msg_id（缺则生成、回写）、定 parent、加密、ratchet 防覆盖、
    SET message:* + RPUSH order + SQLite dual-write。返回最终 msg_id。

    **全量重写与增量追加共用此函数**，保证两条路径对单条消息的写字节完全一致（见等价测试）。
    ``push_order=False``：只重写消息体，不动 message_order（就地替换既有位置用）。

    **身份不变量**（消息写入的唯一入口）：同一对话里一个 msg_id 永远只对应一份模型可见内容。
    覆盖写已存在的 id 时按 ``message_semantics.compare_stored`` 比较：模型可见内容变了就
    发新 id（旧行由同位降级留作 orphan、子行 parent 改指新 id），没变就保留 id 并沿用旧密文
    字节（纯重编码不换 id、不改字节）。
    """
    msg_id = msg.get("_msg_id")
    had_id = isinstance(msg_id, str) and bool(msg_id)
    if not isinstance(msg_id, str) or not msg_id:
        msg_id = _generate_msg_id()
    # parent：canonical 历史是线性的，已知前驱时以前驱为准（前驱可能刚换过 id）；
    # 首条/未知前驱时尊重显式值。
    parent_id = msg.get("_parent_msg_id")
    if prev_id is not None:
        parent_id = prev_id
    elif parent_id is None and idx > 0:
        parent_id = prev_id
    stored = dict(msg)
    stored["_msg_id"] = msg_id
    stored["_msg_index"] = idx
    stored["_parent_msg_id"] = parent_id
    metadata = stored.get("metadata")
    if isinstance(metadata, dict) and "timestamp" in metadata:
        plain_metadata = dict(cast(Dict[str, Any], metadata))
        plain_metadata["timestamp"] = _preserve_or_normalize_clock(plain_metadata["timestamp"], stored.get("created_at"))
        stored["metadata"] = plain_metadata
    content_is_replacement = stored.pop("_content_is_replacement", False) is True
    existing_row: Optional[Dict[str, Any]] = None
    if had_id or encrypted:
        # 覆盖写前看一眼 **SQLite（SoT）** 旧值：加密 ratchet 防丢 + 身份不变量比较。
        # （加密路径对新 id 也读：读失败时含 Ref 的消息必须拒写，见 flops_refs 写闸。）
        try:
            existing_row = _message_data.get_message(conversation_id, msg_id)
        except Exception:
            # SQLite is authoritative: a failed identity read must defer the write.
            raise
    from .agent_run_crypto import (
        METADATA_CIPHERTEXT, active_agent_run_crypto, message_scope, public_metadata,
    )

    run_crypto = active_agent_run_crypto.get()
    existing_scope = message_scope(existing_row) if existing_row is not None else None
    if (not encrypted and run_crypto is not None and existing_row is None and not stored.get("run_id")
            and run_crypto.owns(user_id, conversation_id, {**stored, "run_id": run_crypto.run_id})):
        stored["run_id"] = run_crypto.run_id
        msg["run_id"] = run_crypto.run_id
    if not encrypted and run_crypto is not None and run_crypto.owns(user_id, conversation_id, stored):
        if not run_crypto.authorized(r):
            raise PermissionError("Agent authorization expired before protected message persistence")
        if existing_scope is not None and existing_scope != run_crypto.marker:
            raise PermissionError("Cannot overwrite a protected message under another run key")
        kconv = run_crypto.key
        stored = run_crypto.seal(stored, existing_row)
    elif existing_scope is not None:
        # A keyless whole-history save can only carry forward protected metadata.
        existing_meta = cast(Dict[str, Any], (existing_row or {}).get("metadata") or {})
        stored["metadata"] = public_metadata(existing_meta)
    # A sealed message can live in otherwise plaintext history. Whole-history
    # saves and replacements must retain its protection even without its key.
    sealed = encrypted or message_scope(stored) is not None or any(
        stored.get(cipher) or (existing_row or {}).get(cipher)
        for _, cipher in ENCRYPTED_FIELDS
    )
    if sealed:
        key_label = "K_conv" if encrypted else "A message key"
        if content_is_replacement and kconv is None:
            raise ValueError(f"{key_label} is required to persist an explicit content replacement")
        if kconv is None and any(stored.get(plain) is not None and not stored.get(cipher)
                                 for plain, cipher in ENCRYPTED_FIELDS):
            raise ValueError(f"{key_label} is required to persist protected plaintext")
        # Ratchet 防御：密文字段被清空时从 SQLite 旧值拷回，防丢。get_message 返回的 row dict
        # 带 content_ciphertext/tool_calls_ciphertext/... 与 ENCRYPTED_FIELDS 对齐。
        old_existing = existing_row
        stored = encrypt_message_for_storage(stored, kconv, existing=old_existing)
        if isinstance(old_existing, dict):
            if content_is_replacement:
                # An explicit edit must not be mistaken for accidental null-like
                # ciphertext by the length heuristic. Keep every other ratchet.
                old_existing = {k: v for k, v in old_existing.items() if k != "content_ciphertext"}
            stored = merge_preexisting_ciphertext(stored, old_existing)
    key_verified_reencode = False
    if existing_row is not None:
        comparison = compare_stored(stored, existing_row, kconv if sealed else None)
        if comparison.same:
            # Pure re-encoding: keep the stored bytes, never plaintext over ciphertext.
            for plain_key, ct_key in VISIBLE_ENCRYPTED_FIELDS:
                if ct_key in comparison.reencoded:
                    stored[ct_key] = existing_row[ct_key]
                    stored.pop(plain_key, None)
                elif ct_key in comparison.empty_encrypted:
                    stored.pop(ct_key, None)
                    stored[plain_key] = existing_row.get(plain_key)
            key_verified_reencode = bool(comparison.newly_encrypted)
            if kconv is not None and message_scope(stored) is not None:
                new_meta = cast(Dict[str, Any], stored.get("metadata") or {})
                old_meta = cast(Dict[str, Any], existing_row.get("metadata") or {})
                key_verified_reencode |= new_meta.get(METADATA_CIPHERTEXT) != old_meta.get(METADATA_CIPHERTEXT)
        else:
            if msg_id.startswith("task-event-"):
                raise _message_data.MessageIdentityViolation("completion identity changed")
            msg_id = _reissue_message_id(conversation_id, msg_id, stored)
    # 身份字段回写 in-memory dict（同一 messages list 后续 save 认得出，不重发 id）
    msg["_msg_id"] = msg_id
    msg["_msg_index"] = idx
    msg["_parent_msg_id"] = parent_id
    # message:* body 已退役：不再写 Redis 消息体（读全切 SQLite/hybrid_store）。
    # 仍维护 message_order（写路径 truncate/prefix 的承重件）+ SQLite 双写（SoT）。
    reissued_from = stored.pop("_reissued_from", None)
    if push_order:
        exe.rpush(order_k, msg_id)
    _hs_double_write_msg(user_id, conversation_id, stored, idx,
                         reencode_key=kconv if key_verified_reencode else None,
                         defer_head_sync=defer_head_sync)
    if isinstance(reissued_from, str):
        _relink_reissued_children(conversation_id, reissued_from, msg_id)
    return msg_id


def _reissue_message_id(conversation_id: str, old_id: str, stored: Dict[str, Any]) -> str:
    """Model-visible content changed (or could not be compared): issue a fresh id.

    The old row keeps its content under its old id; writing the new id at the same
    position demotes it to an orphan (``message_data.save_message``)."""
    new_id = _generate_msg_id()
    stored["_msg_id"] = new_id
    stored["_reissued_from"] = old_id
    _hs_logger.info("message identity reissued cid=%s old=%s new=%s", conversation_id, old_id, new_id)
    return new_id


def _relink_reissued_children(conversation_id: str, old_id: str, new_id: str) -> None:
    """Canonical successors of a reissued message now point at its new id."""
    try:
        _message_data.relink_parent(conversation_id, old_id, new_id)
    except Exception as e:
        _hs_logger.warning("relink after identity reissue failed cid=%s old=%s: %s", conversation_id, old_id, e)
    try:
        _hs.forget_message_index(conversation_id, old_id)
    except Exception as e:
        _hs_logger.warning("cache index cleanup after identity reissue failed cid=%s: %s", conversation_id, e)


def _append_messages_incremental(
    r: Any,
    user_id: str,
    conversation_id: str,
    messages: Sequence[Any],
    *,
    pipe: Any = None,
    encrypted: bool = False,
) -> bool:
    """纯追加快路径：当已存 message_order 是 incoming 的严格 id 前缀（incoming 更长）时，
    只写新增尾巴 [n_stored:]，不 delete、不 trim、不碰前缀 → O(新增条数)。

    返回 True=走了快路径；False=非纯追加（截断/编辑/原地改/中段分叉/含非 dict），
    调用方据此回退到全量 _write_messages（当前正确行为）。安全性：所有 False 判据都在
    任何写之前返回，pipe 保持干净；只有判定通过才进写循环。
    """
    if any(not isinstance(m, dict) for m in messages):
        return False  # 非全 dict：下标对齐不可靠，回退全量
    exe = pipe or r
    order_k = message_order_key(user_id, conversation_id)
    from .data.message import canonical_message_positions
    positions = canonical_message_positions(conversation_id, owner_id=user_id)
    stored_ids = [mid for mid, _ in positions]
    next_position = positions[-1][1] + 1 if positions else 0
    n_stored = len(stored_ids)
    n_in = len(messages)
    if n_in <= n_stored:
        # 同长/更短 = 可能截断或原地改 → 回退全量（安全）。大会话时把原因留痕：
        # 全量重写是秒级税（8k 条 ≈ 8s 且钉事件循环），谁触发的必须可追。
        if n_stored > 500:
            logger.info(
                "append fast path miss: n_in=%d <= n_stored=%d conv=%s（回退全量重写）",
                n_in, n_stored, conversation_id,
            )
        return False
    for i in range(n_stored):
        if messages[i].get("_msg_id") != stored_ids[i]:
            if n_stored > 500:
                logger.info(
                    "append fast path miss: 前缀 id 分叉 idx=%d in=%r stored=%r conv=%s（回退全量重写）",
                    i, messages[i].get("_msg_id"), stored_ids[i], conversation_id,
                )
            return False  # 前缀 id 不一致 = 中段变了 → 回退全量
    cached_raw: List[Any] = r.lrange(order_k, 0, -1) or []
    cached_ids = [(_decode_redis(x) or "") for x in cached_raw]
    if cached_ids != stored_ids:
        exe.delete(order_k)
        if stored_ids:
            exe.rpush(order_k, *stored_ids)
    kconv = get_active_kconv() if encrypted else None
    prev_id: Optional[str] = stored_ids[-1] if n_stored > 0 else None
    for idx in range(n_stored, n_in):
        prev_id = _persist_one_message(
            r, exe, order_k, user_id, conversation_id, messages[idx], next_position + idx - n_stored, prev_id, encrypted, kconv
        )
    return True


def _write_messages_prefix_trim(
    r: Any,
    user_id: str,
    conversation_id: str,
    messages: Sequence[Any],
    *,
    unchanged_prefix_len: int,
    pipe: Any = None,
    encrypted: bool = False,
) -> bool:
    """前缀截断 / 尾段编辑快路径（regenerate 主场景）。

    **调用方语义契约**：``messages[0:K]``（K=unchanged_prefix_len）与当前已存储的前 K 条
    **内容完全一致**——本轮只截断了尾部、并/或只改动了 ``[K:]`` 段（典型：plain regenerate
    截断 → K=len(messages)；编辑后 regenerate → K=被改 user 消息的下标，其后是改动正文 +
    新增 isMeta）。在此前提下，``[0:K]`` 的 Redis body / SQLite 行已经正确，无需 re-encrypt +
    ratchet GET + upsert，**整段跳过**；只做：

      - 重建 message_order = 全部 incoming id（``[0:K]`` body 不动，仅恢复顺序；``[K:]`` 现写）
      - 写 ``[K:n_in]`` 这段变更 / 新增消息（_persist_one_message，与全量重写字节一致）
      - SQLite orphan trim 到 incoming（删掉被截断的尾巴行）

    返回 True=走了快路径；False=前提不满足（含非 dict / K 越界 / ``[0:K]`` id 与已存储前缀
    不匹配）→ 调用方回退全量 ``_write_messages``。所有 False 判据都在任何写之前返回，pipe
    保持干净。

    安全性：id 前缀校验只能挡住"K 指向了与已存储不同的消息序列"这类误用；它**挡不住**
    "调用方谎称某条 in-place 改了正文的消息仍属 unchanged 前缀"——所以 K 必须由调用方按
    "本轮实际改了哪些"如实计算（见 server.py regenerate 落点）。
    """
    if any(not isinstance(m, dict) for m in messages):
        return False  # 非全 dict：下标对齐不可靠，回退全量
    n_in = len(messages)
    K = unchanged_prefix_len
    if (
        not isinstance(K, int)  # pyright: ignore[reportUnnecessaryIsInstance] —— K 源自公共入口 save_merged_conversation 的 Optional[int] 参数，运行时未必遵守声明类型
        or isinstance(K, bool)
        or K < 0
        or K > n_in
    ):
        return False
    exe = pipe or r
    order_k = message_order_key(user_id, conversation_id)
    from .data.message import canonical_message_positions
    positions = canonical_message_positions(conversation_id, owner_id=user_id)
    stored_ids = [mid for mid, _ in positions]
    if K > len(stored_ids):
        return False  # 声称 unchanged 的前缀比已存储还长 → 不可能，回退全量
    incoming_ids = [m.get("_msg_id") for m in messages]
    for i in range(K):
        if not incoming_ids[i] or incoming_ids[i] != stored_ids[i]:
            return False  # [0:K] 不是已存储严格前缀 → body 不对应，回退全量（安全）
    kconv = get_active_kconv() if encrypted else None
    # 重建顺序：先清，再 rpush 不变前缀 id（body 不重写），随后 _persist_one_message 现写尾段
    exe.delete(order_k)
    if K > 0:
        exe.rpush(order_k, *incoming_ids[:K])
    prev_id: Optional[str] = incoming_ids[K - 1] if K > 0 else None
    next_position = positions[K - 1][1] + 1 if K else 0
    for idx in range(K, n_in):
        prev_id = _persist_one_message(
            r, exe, order_k, user_id, conversation_id, messages[idx], next_position + idx - K, prev_id, encrypted, kconv
        )
    # [K:] 段 _persist 可能为新消息生成并回写 _msg_id，故循环后再收集 canonical 全集。
    canonical_ids = [
        m.get("_msg_id") for m in messages if isinstance(m.get("_msg_id"), str) and m.get("_msg_id")
    ]
    _hs_trim_orphan_msgs(conversation_id, canonical_ids)
    return True


def _write_messages(
    r: Any,
    user_id: str,
    conversation_id: str,
    messages: Sequence[Any],
    *,
    pipe: Any = None,
    encrypted: bool = False,
) -> None:
    """覆盖 message_order，按需写入 message:* 子 key。

    与早期版本不同：**不再删除 message_order 之外的 message:* 子键**——历史分支保留为
    orphan（_parent_msg_id 仍能链回），仅在 conv 级删除（delete_conversation_completely）
    时才会真删。这是 regenerate 截断后能"硬找回"老消息的兜底。

    TODO(orphan-gc): 目前 orphan 永久驻留 Redis，长期会缓慢累积冷数据。下一步在这里
    把"本次 save 之前 message_order 里被淘汰的 msg_id（含其上游断裂段）"显式登记到
    conversation:{...}:archived_branches（zset，score=丢弃时间），让将来加冷数据 GC
    时只清这个集合里超过 N 天的成员；同时把保留期写进 UI 兜底文案（让用户知道
    "误丢的 N 天内可联系开发者还原"）。

    每条消息的 _msg_id 一次定终生（已有保留；缺则用 _generate_msg_id 生成唯一 id），
    _parent_msg_id 默认按 active branch 的 messages[i-1] 推；已显式赋值则保留。

    encrypted=True 时每条 message 落盘前用 active K_conv 加密待加密字段；
    K_conv 不在也照样能落 —— 那些已经是 ciphertext 形态 / "明文+密文同在(GET 回环)"
    的消息不需要 K_conv。只有 "明文-无密文" 才需要，由 encrypt_message_for_storage
    抛错。这样 GET conv 路径里的 server 内部回环 save（如 active_skill 清理）也能跑。
    """
    exe = pipe or r
    order_k = message_order_key(user_id, conversation_id)
    kconv = get_active_kconv() if encrypted else None
    # 只清空 message_order；老 message:* 子键留着，作为 orphan
    exe.delete(order_k)

    prev_id: Optional[str] = None
    # 收集本轮 canonical 全部 msg_id，循环结束后做 SQLite orphan trim。
    _canonical_ids: List[str] = []
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        msg = cast(Dict[str, Any], msg)
        # 单条写逻辑与增量追加快路径共用 _persist_one_message，保证两路字节一致。
        msg_id = _persist_one_message(
            r, exe, order_k, user_id, conversation_id, msg, idx, prev_id, encrypted, kconv,
        )
        _canonical_ids.append(msg_id)
        prev_id = msg_id

    # SQLite 反向清扫：删掉所有 msg_id 不在 canonical 列表里的 SQLite 行。
    # 防止 regenerate 截断后旧 msg 留在 SQLite 里，下次 hybrid_store load 把它们
    # 当 canonical 全捞回来引发顺序错乱。Redis 这边已经被上面的 exe.delete(order_k)
    # + rpush 重写，与新 canonical 一致；这一步让 SQLite 也对齐。
    _hs_trim_orphan_msgs(conversation_id, _canonical_ids)


def delete_conversation_completely(r: Any, conv_key: str, *, sqlite_first: bool = False) -> int:
    """彻底删除一个 conv：根 meta + 顺序 list + 已知 compaction:* / 遗留 message:* 子键 + SQLite 级联删。

    不再做全 Redis DB ``SCAN``：单消息 Redis 键 ``message:{uid}:{cid}:*`` 已在 SQLite 化后停写，
    按 ``compaction_order`` / 遗留 ``message_order`` 精确批量删除，避免 O(total_redis_keys) 扫描。
    返回删除的 redis key 数。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return 0
    user_id, conversation_id = parsed
    if sqlite_first:
        # Leave Redis metadata available for a retry if the canonical delete fails.
        _hs.delete_conversation(conversation_id, user_id=user_id)
    deleted = 0
    msg_order_k = message_order_key(user_id, conversation_id)
    comp_order_k = compaction_order_key(user_id, conversation_id)

    keys_to_delete: List[str] = []
    try:
        comp_ids: List[Any] = r.lrange(comp_order_k, 0, -1) or []
        for raw_cid in comp_ids:
            cid_s = _decode_redis(raw_cid) or ""
            if cid_s:
                keys_to_delete.append(compaction_data_key(user_id, conversation_id, cid_s))
    except Exception:
        pass
    try:
        legacy_mids: List[Any] = r.lrange(msg_order_k, 0, -1) or []
        for raw_mid in legacy_mids:
            mid_s = _decode_redis(raw_mid) or ""
            if mid_s:
                keys_to_delete.append(message_data_key(user_id, conversation_id, mid_s))
    except Exception:
        pass
    keys_to_delete.extend((msg_order_k, comp_order_k, conv_key))

    # Batch DEL in 500-key chunks so large legacy conversations don't stall Redis.
    for start in range(0, len(keys_to_delete), 500):
        chunk = keys_to_delete[start : start + 500]
        try:
            res = r.delete(*chunk)
            if isinstance(res, int):
                deleted += res
        except Exception:
            for k in chunk:
                try:
                    if r.delete(k):
                        deleted += 1
                except Exception:
                    pass
    # SQLite cascade-delete (best-effort). FK ON DELETE CASCADE removes msgs + comps + child tables.
    if not sqlite_first:
        _hs_double_write_delete_conv(conversation_id)
    return deleted


def list_all_message_ids_including_orphans(
    r: Any, user_id: str, conversation_id: str
) -> List[str]:
    """扫描某 conv 下所有 message:* 子键（含已不在 message_order 里的 orphan）的 msg_id 列表。

    供 admin / debug / 找回老消息的脚本使用；O(n) scan，请勿在热路径调。
    """
    prefix = f"message:{user_id}:{conversation_id}:"
    out: List[str] = []
    for k in r.scan_iter(match=f"{prefix}*"):
        ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        if ks.startswith(prefix):
            out.append(ks[len(prefix):])
    return out


def _write_compactions(
    r: Any,
    user_id: str,
    conversation_id: str,
    summaries: List[Any],
    *,
    pipe: Any = None,
) -> None:
    exe = pipe or r
    order_k = compaction_order_key(user_id, conversation_id)
    if pipe is None:
        old: List[Any] = r.lrange(order_k, 0, -1) or []
        for x in old:
            cid = _decode_redis(x) or ""
            if cid:
                r.delete(compaction_data_key(user_id, conversation_id, cid))
        r.delete(order_k)
    else:
        old = r.lrange(order_k, 0, -1) or []
        for x in old:
            cid = _decode_redis(x) or ""
            if cid:
                pipe.delete(compaction_data_key(user_id, conversation_id, cid))
        pipe.delete(order_k)

    from .agent_run_crypto import seal_summary

    for rec in summaries:
        if not isinstance(rec, dict):
            continue
        rec = cast(Dict[str, Any], rec)
        cid = rec.get("id")
        if not isinstance(cid, str) or not cid:
            continue
        if "created_at" in rec:
            rec = {**rec, "created_at": _preserve_or_normalize_clock(rec["created_at"])}
        body = rec.get("summary_text")
        if isinstance(body, str):
            rec = {**rec, "summary_text": seal_summary(body, user_id, conversation_id, cid)}
        exe.set(
            compaction_data_key(user_id, conversation_id, cid),
            json.dumps(rec, ensure_ascii=False),
        )
        exe.rpush(order_k, cid)
        # SQLite dual-write per compaction (best-effort).
        _hs_double_write_comp(conversation_id, rec)


def pending_task_events_key(user_id: str, conversation_id: str) -> str:
    """后台任务完成事件的 isMeta user 注入队列。
    LIST，元素为 JSON 字符串（task_finished payload）。每次 LLM 回合开始前 drain 并追加为 isMeta user。
    """
    return f"pending_task_events:{user_id}:{conversation_id}"


def push_pending_task_event(r: Any, user_id: str, conversation_id: str, payload: Dict[str, Any]) -> None:
    """把一个 task_finished payload 排进会话的 pending 队列。"""
    if (
        r is None or not user_id or not conversation_id
        or not isinstance(payload, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 公共入口防御，调用方未必遵守声明类型
    ):
        return
    r.rpush(
        pending_task_events_key(user_id, conversation_id),
        json.dumps(payload, ensure_ascii=False),
    )
    # A missing key/offline consumer must not expire an unacknowledged receipt.
    r.persist(pending_task_events_key(user_id, conversation_id))


def drain_pending_task_events(r: Any, user_id: str, conversation_id: str,
                              *, consume: bool = True) -> List[Dict[str, Any]]:
    """Legacy drain, or a recoverable peek for message-delivery consumers."""
    if r is None or not user_id or not conversation_id:
        return []
    key = pending_task_events_key(user_id, conversation_id)
    raw_list: List[Any]
    if consume:
        pipe = r.pipeline(transaction=True)
        pipe.lrange(key, 0, -1)
        pipe.delete(key)
        raw_list = pipe.execute()[0] or []
    else:
        raw_list = r.lrange(key, 0, -1) or []
    out: List[Dict[str, Any]] = []
    for raw in raw_list or []:
        s = _decode_redis(raw)
        if not s:
            continue
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            event = cast(Dict[str, Any], d)
            if not consume:
                event["_queue_receipt"] = s
            out.append(event)
    return out


def has_wakeable_pending_task_events(r: Any, user_id: str, conversation_id: str) -> bool:
    """队列里是否有**可以单独唤醒** agent 的事件。

    事件带 ``wake: False`` 表示只投递、不唤醒（如外部网站等待租约过期、直调 subagent 完成）：它们照样被
    活跃 run 的 Inbox / 下一次 run 的入口 drain 消费，但不能成为自主起 run 的理由。缺省（所有既有事件）
    视为可唤醒，行为不变。"""
    return any(ev.get("wake") is not False
               for ev in drain_pending_task_events(r, user_id, conversation_id, consume=False))


def ack_pending_task_event_receipts(
    r: Any, user_id: str, conversation_id: str, receipts: Iterable[str],
) -> int:
    """Remove specific already-persisted raw receipts from ``pending_task_events`` without touching newer items."""
    if r is None or not user_id or not conversation_id:
        return 0
    key = pending_task_events_key(user_id, conversation_id)
    removed = 0
    for raw in receipts:
        if not raw:
            continue
        try:
            removed += int(r.lrem(key, 1, raw) or 0)
        except Exception:
            pass
    return removed


_PUSH_ONCE_LUA = """
local items = redis.call('LRANGE', KEYS[1], 0, -1)
for _, raw in ipairs(items) do
  local ok, ev = pcall(cjson.decode, raw)
  if ok and type(ev) == 'table' and ev['notification_id'] == ARGV[2] then return 0 end
end
redis.call('RPUSH', KEYS[1], ARGV[1])
redis.call('PERSIST', KEYS[1])
return 1
"""


def push_pending_task_event_once(r: Any, user_id: str, conversation_id: str, payload: Dict[str, Any]) -> bool:
    """按 ``notification_id`` 原子去重入队（Redis 端 Lua，检查与 RPUSH 不可被其它 worker 插入）。

    返回是否真的推入。用于 outbox 补投：并发派发 / 重启重放 / 多进程同时补投都只会留一份。"""
    nid = str(payload.get("notification_id") or "")
    if r is None or not user_id or not conversation_id or not nid:
        return False
    return bool(r.eval(_PUSH_ONCE_LUA, 1, pending_task_events_key(user_id, conversation_id),
                       json.dumps(payload, ensure_ascii=False), nid))


def pending_task_event_queued(r: Any, user_id: str, conversation_id: str, notification_id: str) -> bool:
    """按稳定 notification_id 判断某事件是否已在队列里（outbox 重放去重用）。"""
    return any(str(ev.get("notification_id") or "") == notification_id
               for ev in drain_pending_task_events(r, user_id, conversation_id, consume=False))


# ── 后台任务「运行中」集合（会话级）──────────────────────────────────────────
# task_finished 队列（上面）只在任务*结束*时排一条；而 tab ⏳ / pill 脉冲需要「agent 未跑
# 但后台任务还在跑」这个*进行中*状态。执行端 task_started/task_finished 两个 WS 事件维护本集合：
# SADD 于 started、SREM 于 finished。SET 元素为 task_id。幂等（SADD/SREM 天然去重），
# 执行端重连时对全部 running 任务重发 task_started，服务端重启后借此重建集合。TTL 兜底防僵尸。
def running_bg_tasks_key(user_id: str, conversation_id: str) -> str:
    return f"running_bg_tasks:{user_id}:{conversation_id}"


def add_running_bg_task(r: Any, user_id: str, conversation_id: str, task_id: str) -> None:
    if r is None or not user_id or not conversation_id or not task_id:
        return
    try:
        key = running_bg_tasks_key(user_id, conversation_id)
        r.sadd(key, task_id)
        # 与 pending_task_events 同款 24h 兜底：正常结束时 SREM 清掉，僵尸集合最多留一天
        r.expire(key, 86400)
    except Exception:
        pass


def remove_running_bg_task(r: Any, user_id: str, conversation_id: str, task_id: str) -> None:
    if r is None or not user_id or not conversation_id or not task_id:
        return
    try:
        r.srem(running_bg_tasks_key(user_id, conversation_id), task_id)
    except Exception:
        pass


def has_running_bg_tasks(r: Any, user_id: str, conversation_id: str) -> bool:
    """单会话是否有运行中的后台任务（get_conversation 的 has_running_tasks 用）。"""
    state = running_bg_tasks_state(r, user_id, conversation_id)
    return bool(state)


def running_bg_tasks_state(r: Any, user_id: str, conversation_id: str) -> Optional[bool]:
    """Tri-state background-task check: True/False when verified, None when Redis is unavailable/errors."""
    if r is None or not user_id or not conversation_id:
        return None
    try:
        return bool(r.scard(running_bg_tasks_key(user_id, conversation_id)))
    except Exception:
        return None


def running_bg_task_ids_by_conversation_checked(
    r: Any, user_id: str, conversation_ids: Any, *, logical: bool = True
) -> Optional[Dict[str, List[str]]]:
    """Batch running background tasks; returns None instead of {} when Redis query fails."""
    if r is None or not user_id:
        return None
    ids = list(conversation_ids) if conversation_ids else []
    if not ids:
        return {}
    try:
        pipe = r.pipeline(transaction=False)
        for cid in ids:
            pipe.smembers(running_bg_tasks_key(user_id, cid))
        results = pipe.execute()
    except Exception:
        return None
    if not isinstance(results, list):
        return None
    result_rows = cast(List[Any], results)
    if len(result_rows) != len(ids):
        return None
    out: Dict[str, List[str]] = {}
    for cid, members in zip(ids, result_rows):
        tids: List[str] = []
        if isinstance(members, (set, frozenset, list, tuple)):
            for m in cast(Iterable[Any], members):
                s = m.decode("utf-8") if isinstance(m, (bytes, bytearray)) else str(m)
                if s:
                    tids.append(s)
        if tids:
            out[cid] = tids
    if logical and out:
        try:
            aliases = background_task_aliases(r, user_id, [tid for tids in out.values() for tid in tids])
        except Exception:
            return None
        return {cid: list(dict.fromkeys(aliases.get(tid, tid) for tid in tids)) for cid, tids in out.items()}
    return out


def running_bg_task_ids_by_conversation(
    r: Any, user_id: str, conversation_ids: Any, *, logical: bool = True
) -> Dict[str, List[str]]:
    """批量取「有运行中后台任务的会话 → [task_id,...]」，单次 SMEMBERS pipeline。

    inbox_snapshot 用它把 tasks 字段种到客户端（带具体 task_id，接收端可精确按 id 增删，
    不会因粗粒度布尔种子在部分任务结束后残留 ⏳）。会话列表只取 keys 判布尔即可。
    仅返回非空集合的会话。"""
    checked = running_bg_task_ids_by_conversation_checked(r, user_id, conversation_ids, logical=logical)
    return checked if checked is not None else {}


# ── 统一 subagent 会话注册表（S2）────────────────────────────────────────────────
# CLI 型（claude/cursor）与云端对话型（flops）共用一张记录，表达 kind/track/spawner 与状态。
# 用途：① 异步 subagent 完成信号定向（track=notify 时 push 到 spawner_conversation_id）；
#      ② none 档主动查询（subagent_get_session/find_sessions 读状态与结果摘要）。
# key: subagent_session:{user}:{session_id} = JSON；索引 subagent_sessions:{user}=SET(session_id)。
# 30 天 TTL，与旧 subagent_session_device 对齐（旁写，不替换旧表）。
SUBAGENT_SESSION_TTL_SECONDS = 30 * 24 * 3600


def subagent_session_key(user_id: str, session_id: str) -> str:
    return f"subagent_session:{user_id}:{session_id}"


def subagent_sessions_index_key(user_id: str) -> str:
    return f"subagent_sessions:{user_id}"


def upsert_subagent_session(
    r: Any, user_id: str, session_id: str, rec: Dict[str, Any], *, terminal_task_id: str = ""
) -> Optional[Dict[str, Any]]:
    """新建/合并更新一条 subagent 会话记录（浅合并，只覆盖 rec 里给的字段）。

    首次写入自动补 created_at；每次刷新 updated_at 与 TTL、并把 session_id 记进用户索引。
    返回合并后的完整记录（失败返回 None）。
    """
    if (
        r is None or not user_id or not session_id
        or not isinstance(rec, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 公共入口防御，调用方未必遵守声明类型
    ):
        return None
    key = subagent_session_key(user_id, session_id)
    now = datetime.now(timezone.utc).isoformat()
    idx = subagent_sessions_index_key(user_id)
    try:
        with r.pipeline() as pipe:
            while True:
                try:
                    pipe.watch(key)
                    merged = _decode_subagent_session(pipe.get(key)) or {}
                    old_task = merged.get("task_id")
                    old_sequence = merged.get("turn_sequence")
                    sequence = rec.get("turn_sequence")
                    if terminal_task_id and old_task and old_task != terminal_task_id:
                        if not isinstance(sequence, int) or (isinstance(old_sequence, int) and sequence <= old_sequence):
                            return None
                    if isinstance(sequence, int) and isinstance(old_sequence, int) and sequence < old_sequence:
                        return None
                    if (not terminal_task_id and rec.get("status") == "running"
                            and rec.get("task_id") and rec.get("task_id") == old_task
                            and merged.get("status") in TERMINAL_SUBAGENT_STATUSES):
                        return None
                    merged.update({k: v for k, v in rec.items() if v is not None})
                    merged["session_id"] = session_id
                    merged.setdefault("created_at", now)
                    merged["updated_at"] = now
                    pipe.multi()
                    pipe.set(key, json.dumps(merged, ensure_ascii=False), ex=SUBAGENT_SESSION_TTL_SECONDS)
                    pipe.sadd(idx, session_id)
                    pipe.expire(idx, SUBAGENT_SESSION_TTL_SECONDS)
                    pipe.execute()
                    return merged
                except WatchError:
                    continue
    except Exception:
        return None


def get_subagent_session(r: Any, user_id: str, session_id: str) -> Optional[Dict[str, Any]]:
    """读一条 subagent 会话记录；查无返回 None。"""
    if r is None or not user_id or not session_id:
        return None
    try:
        raw = r.get(subagent_session_key(user_id, session_id))
    except Exception:
        return None
    return _decode_subagent_session(raw)


KNOWN_SUBAGENT_KINDS: frozenset[str] = frozenset({"flops", "grok", "claude", "cursor", "codex", "agy"})
RUNNING_SUBAGENT_STATUSES: frozenset[str] = frozenset({"spawned", "running", "awaiting_input"})
TERMINAL_SUBAGENT_STATUSES: frozenset[str] = frozenset({
    "done", "completed", "failed", "partial", "cancelled", "canceled",
    "interrupted", "stopped", "archived", "killed", "exited", "error", "timeout",
})
KNOWN_SUBAGENT_STATUSES: frozenset[str] = RUNNING_SUBAGENT_STATUSES | TERMINAL_SUBAGENT_STATUSES


def _decode_subagent_session(raw: Any, *, raise_on_error: bool = False) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    try:
        d = json.loads(_decode_redis(raw) or "{}")
    except json.JSONDecodeError:
        if raise_on_error:
            raise
        return None
    if not isinstance(d, dict):
        if raise_on_error:
            raise ValueError("invalid subagent session payload")
        return None
    rec = cast(Dict[str, Any], d)
    if raise_on_error:
        kind = rec.get("kind")
        status = rec.get("status")
        if (
            not rec
            or not isinstance(kind, str) or kind not in KNOWN_SUBAGENT_KINDS
            or not isinstance(status, str) or status not in KNOWN_SUBAGENT_STATUSES
        ):
            raise ValueError("incomplete or unknown subagent session record")
    return rec


def _read_subagent_session_batches(
    r: Any, user_id: str, ids: List[str], *, raise_on_error: bool = False,
) -> Iterator[Optional[Dict[str, Any]]]:
    for start in range(0, len(ids), 256):
        batch = ids[start:start + 256]
        try:
            values = r.mget([subagent_session_key(user_id, sid) for sid in batch])
        except Exception:
            if raise_on_error:
                raise
            yield from (get_subagent_session(r, user_id, sid) for sid in batch)
        else:
            if raise_on_error and (not isinstance(values, list) or len(cast(List[Any], values)) != len(batch)):
                raise RuntimeError("subagent session batch read mismatch")
            rows = cast(Iterable[Any], values)
            yield from (_decode_subagent_session(raw, raise_on_error=raise_on_error) for raw in rows)


def list_subagent_sessions(
    r: Any,
    user_id: str,
    *,
    kind: Optional[str] = None,
    status: Optional[str] = None,
    spawner_conversation_id: Optional[str] = None,
    running: Optional[bool] = None,
    limit: int = 50,
    prune_stale: bool = True,
    raise_on_error: bool = False,
) -> List[Dict[str, Any]]:
    """列出用户的 subagent 会话记录，支持按 kind/status/spawner/是否运行中过滤。

    running=True 视作 status ∈ {spawned, running, awaiting_input}。按 updated_at 倒序返回。
    仅覆盖注册表内记录（flops 全量；CLI 型自 S3B 起旁写，早期 CLI 会话可能不在表内）。
    """
    if r is None or not user_id:
        if raise_on_error and r is None:
            raise RuntimeError("redis unavailable")
        return []
    try:
        sids: List[Any] = r.smembers(subagent_sessions_index_key(user_id)) or []
    except Exception:
        if raise_on_error:
            raise
        return []
    running_states = {"spawned", "running", "awaiting_input"}
    out: List[Dict[str, Any]] = []
    stale: List[str] = []
    ids = [m.decode("utf-8") if isinstance(m, (bytes, bytearray)) else str(m) for m in sids if m]
    if prune_stale:
        records = (get_subagent_session(r, user_id, sid) for sid in ids)
    else:
        # Projection may run concurrently with registry updates. Read in bounded
        # batches and leave missing index entries alone.
        records = _read_subagent_session_batches(r, user_id, ids, raise_on_error=raise_on_error)
    for sid, rec in zip(ids, records):
        if rec is None:
            if raise_on_error:
                raise RuntimeError(f"missing subagent session record: {sid}")
            stale.append(sid)  # 记录已过期/被删，顺手清索引
            continue
        if kind is not None and rec.get("kind") != kind:
            continue
        st = rec.get("status")
        if status is not None and st != status:
            continue
        if spawner_conversation_id is not None and rec.get("spawner_conversation_id") != spawner_conversation_id:
            continue
        if running is not None:
            is_running = st in running_states
            if bool(running) != is_running:
                continue
        out.append(rec)
    if prune_stale and stale:
        try:
            r.srem(subagent_sessions_index_key(user_id), *stale)
        except Exception:
            pass
    out.sort(key=lambda d: str(d.get("updated_at") or ""), reverse=True)
    return out[: max(1, int(limit or 50))]


# ── 加密 flops 子对话的「未升级」反向索引（S9 删父自愈）──────────────────────────
# 加密 child 的 K_conv 存在父对话 meta 的加密 map 里；父删 → 那把 key 永久丢失。
# 客户端首次访问 child 时会「升级 direct」（用 K_user 重包 child 自己的 k_conv_blob，独立于父）。
# 这里维护一个**明文** SET：父 → 尚未升级的加密 child id（只是 id，不敏感）。删父时据此拦截/级联，
# 堵住「从没被打开过、来不及升级」的 child 变孤儿。升级成功 / child 删除时 SREM。
def subagent_children_index_key(user_id: str, parent_conversation_id: str) -> str:
    return f"subagent_enc_children:{user_id}:{parent_conversation_id}"


def add_encrypted_child_of_parent(r: Any, user_id: str, parent_id: str, child_id: str) -> None:
    if r is None or not user_id or not parent_id or not child_id:
        return
    try:
        r.sadd(subagent_children_index_key(user_id, parent_id), child_id)
    except Exception:
        pass


def remove_encrypted_child_of_parent(r: Any, user_id: str, parent_id: str, child_id: str) -> None:
    if r is None or not user_id or not parent_id or not child_id:
        return
    try:
        r.srem(subagent_children_index_key(user_id, parent_id), child_id)
    except Exception:
        pass


def list_unupgraded_encrypted_children(r: Any, user_id: str, parent_id: str) -> List[str]:
    """列出父对话名下**尚未升级 direct** 的加密 child id（删父护栏用）。

    以索引为候选，再逐个校验 child 仍存在且仍是「parent_meta 且无 k_conv_blob」——升级后 child 会
    带上 k_conv_blob（此时视为已独立，索引本应 SREM，这里再核一遍防漏），已删的 child 顺手清索引。
    """
    if r is None or not user_id or not parent_id:
        return []
    try:
        members: List[Any] = r.smembers(subagent_children_index_key(user_id, parent_id)) or []
    except Exception:
        return []
    out: List[str] = []
    stale: List[str] = []
    for m in members:
        cid = m.decode("utf-8") if isinstance(m, (bytes, bytearray)) else str(m)
        if not cid:
            continue
        try:
            raw = r.get(conversation_meta_key(user_id, cid))
        except Exception:
            raw = None
        if not raw:
            stale.append(cid)  # child 已删
            continue
        try:
            cm = json.loads(_decode_redis(raw) or "{}")
        except json.JSONDecodeError:
            cm = {}
        if not isinstance(cm, dict):
            stale.append(cid)
            continue
        cm = cast(Dict[str, Any], cm)
        # 已升级（有 k_conv_blob）或不再是 parent_meta → 不再依赖父，从索引剔除
        if cm.get("k_conv_blob") or cm.get("k_conv_source") != "parent_meta":
            stale.append(cid)
            continue
        out.append(cid)
    if stale:
        try:
            r.srem(subagent_children_index_key(user_id, parent_id), *stale)
        except Exception:
            pass
    return out


# ── 对话订阅（多对多）──────────────────────────────────────────────────────────────
# 与「子对话 meta 里的 subagent_spawner_conversation_id + subagent_track」那条**原生 1对1** 通知并存：
# 那条是 spawn 时定死的单一 spawner（只能表达一个父），这里让**任意对话 A 订阅任意对话 B**（含非 A
# 自建的 B），B 每轮 run 落幕时 fan-out 通知全部订阅者。两条并存、互不替代：原生那条保持向后兼容。
#
# 双向索引（成对维护，缺一不可）：
#   正向 conv_subscriptions:{user}:{A} = SET(B…)  —— A 订阅了谁；列举 / 退订 / 删对话时清理用
#   反向 conv_subscribers:{user}:{B}   = SET(A…)  —— 谁订阅了 B；**B 落幕 fan-out 的热路径**
#
# 无 TTL：订阅是 agent/用户的显式意图，不该自己过期（与凭证 authorized_conversations 同样无 TTL —
# 取消订阅只删这里的关系，绝不碰凭证，故「退订后仍能访问」是天然结果，见 server 的退订实现）。
def conversation_subscribers_key(user_id: str, target_id: str) -> str:
    """反向索引：谁订阅了 target（fan-out 用）。"""
    return f"conv_subscribers:{user_id}:{target_id}"


def conversation_subscriptions_key(user_id: str, subscriber_id: str) -> str:
    """正向索引：subscriber 订阅了谁（列举/清理用）。"""
    return f"conv_subscriptions:{user_id}:{subscriber_id}"


def add_conversation_subscription(
    r: Any, user_id: str, subscriber_id: str, target_id: str
) -> bool:
    """登记 subscriber → target 的订阅。返回 True=本次新增，False=早已存在（幂等）。

    正反两个索引一起写；自订阅（subscriber == target）无意义，直接拒。
    """
    if r is None or not user_id or not subscriber_id or not target_id:
        return False
    if subscriber_id == target_id:
        return False
    try:
        added = int(
            r.sadd(conversation_subscribers_key(user_id, target_id), subscriber_id) or 0
        )
        r.sadd(conversation_subscriptions_key(user_id, subscriber_id), target_id)
        return added > 0
    except Exception:
        return False


def remove_conversation_subscription(
    r: Any, user_id: str, subscriber_id: str, target_id: str
) -> bool:
    """解除 subscriber → target 的订阅。返回 True=本次确有删除。

    **只删关系，不动任何密钥/凭证**（child_K_conv 镜像、authorized_conversations 都不碰）——
    退订语义是「不再提醒」，不是「以后访问不到」。
    """
    if r is None or not user_id or not subscriber_id or not target_id:
        return False
    try:
        removed = int(
            r.srem(conversation_subscribers_key(user_id, target_id), subscriber_id) or 0
        )
        r.srem(conversation_subscriptions_key(user_id, subscriber_id), target_id)
        return removed > 0
    except Exception:
        return False


def _smembers_str(r: Any, key: str) -> List[str]:
    try:
        members: List[Any] = r.smembers(key) or []
    except Exception:
        return []
    out: List[str] = []
    for m in members:
        s = _decode_redis(m)
        if s:
            out.append(s)
    out.sort()
    return out


def get_conversation_subscribers(r: Any, user_id: str, target_id: str) -> List[str]:
    """谁订阅了 target（fan-out 读这个）。"""
    if r is None or not user_id or not target_id:
        return []
    return _smembers_str(r, conversation_subscribers_key(user_id, target_id))


def get_conversation_subscriptions(r: Any, user_id: str, subscriber_id: str) -> List[str]:
    """subscriber 订阅了哪些对话。"""
    if r is None or not user_id or not subscriber_id:
        return []
    return _smembers_str(r, conversation_subscriptions_key(user_id, subscriber_id))


def is_conversation_subscribed(
    r: Any, user_id: str, subscriber_id: str, target_id: str
) -> bool:
    if r is None or not user_id or not subscriber_id or not target_id:
        return False
    try:
        return bool(r.sismember(conversation_subscribers_key(user_id, target_id), subscriber_id))
    except Exception:
        return False


def purge_conversation_subscriptions(r: Any, user_id: str, conversation_id: str) -> None:
    """删对话时把它在订阅网里的两侧痕迹都清掉（它订的、订它的），避免悬空关系。"""
    if r is None or not user_id or not conversation_id:
        return
    for target in get_conversation_subscriptions(r, user_id, conversation_id):
        try:
            r.srem(conversation_subscribers_key(user_id, target), conversation_id)
        except Exception:
            pass
    for sub in get_conversation_subscribers(r, user_id, conversation_id):
        try:
            r.srem(conversation_subscriptions_key(user_id, sub), conversation_id)
        except Exception:
            pass
    try:
        r.delete(
            conversation_subscriptions_key(user_id, conversation_id),
            conversation_subscribers_key(user_id, conversation_id),
        )
    except Exception:
        pass


# ── 异步 CLI subagent 的 task_id → 关联记录（S3B）─────────────────────────────────
# CLI 型（claude/cursor）异步 spawn 时，执行端把 CLI 进程交给 bg_task_registry 托管，完成时
# 发 task_finished(task_id)。track（notify/none）是服务端概念，执行端不知道；故服务端在 spawn
# 拿到 task_id 时记一条 task→{session_id, track, spawner, kind}，供 task_finished 到达时查表分流。
# key: subagent_task:{user}:{task_id} = JSON。7 天 TTL（与 task_finished_dedup 对齐，容忍迟到）。
SUBAGENT_TASK_ASSOC_TTL_SECONDS = 7 * 24 * 3600


def subagent_task_assoc_key(user_id: str, task_id: str) -> str:
    return f"subagent_task:{user_id}:{task_id}"


def set_subagent_task_assoc(r: Any, user_id: str, task_id: str, assoc: Dict[str, Any]) -> None:
    if (
        r is None or not user_id or not task_id
        or not isinstance(assoc, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 公共入口防御，调用方未必遵守声明类型
    ):
        return
    try:
        r.set(
            subagent_task_assoc_key(user_id, task_id),
            json.dumps(assoc, ensure_ascii=False),
            ex=SUBAGENT_TASK_ASSOC_TTL_SECONDS,
        )
    except Exception:
        pass


def get_subagent_task_assoc(r: Any, user_id: str, task_id: str) -> Optional[Dict[str, Any]]:
    if r is None or not user_id or not task_id:
        return None
    try:
        raw = r.get(subagent_task_assoc_key(user_id, task_id))
    except Exception:
        return None
    if raw is None:
        return None
    try:
        d = json.loads(_decode_redis(raw) or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(d, dict):
        return None
    return cast(Dict[str, Any], d)


def del_subagent_task_assoc(r: Any, user_id: str, task_id: str) -> None:
    if r is None or not user_id or not task_id:
        return
    try:
        r.delete(subagent_task_assoc_key(user_id, task_id))
    except Exception:
        pass


# ── 设备级「运行中后台任务」反向索引 + 执行端掉线对账 ────────────────────────────
# 会话 SET（上面）只知道 task_id，不知道任务归属哪台执行端 → 执行端 WS 掉线时无法反查
# 该设备名下有哪些运行任务去熄灯。这里加一个「设备 → {conv|task}」反向索引，与会话 SET
# 双写（task_started 时 SADD 两处、task_finished 时 SREM 两处）。执行端断电（≠ 干净 SIGTERM，
# 不发 task_finished）时，服务端据此把该设备的僵尸任务从各会话运行集里剔除，让 tab ⏳ / pill 熄灭。
#
# 断线 ≠ 任务死（可能只是网抖 / server reload）：断线不立即清，而是登记 executor_pending_death
# ZSET（member=user|device，score=宽限到期时刻）；宽限内重连即撤销，逾期未回才由 sweeper 对账。
# 断电重启的执行端内存注册表是空的，重连时补发一条 task_snapshot（当前 running 全量），服务端拿它
# 跟反向索引做差集，索引有而快照无 = 已死 → 立即剔除，比宽限计时更快收敛。
def running_bg_tasks_by_device_key(user_id: str, device_id: str) -> str:
    return f"running_bg_tasks_by_device:{user_id}:{device_id}"


def _device_index_member(conversation_id: str, task_id: str) -> str:
    # conv_id / task_id 都是 hex，不含 '|'，用 '|' 作分隔安全
    return f"{conversation_id}|{task_id}"


def _parse_device_index_member(raw: Any) -> Optional[Tuple[str, str]]:
    s = _decode_redis(raw)
    if not s or "|" not in s:
        return None
    conv_id, _, task_id = s.partition("|")
    if not conv_id or not task_id:
        return None
    return conv_id, task_id


def add_running_bg_task_device_index(
    r: Any, user_id: str, device_id: str, conversation_id: str, task_id: str
) -> None:
    """task_started 时与会话 SET 同步双写：把 {conv|task} 记进设备反向索引。"""
    if r is None or not user_id or not device_id or not conversation_id or not task_id:
        return
    try:
        key = running_bg_tasks_by_device_key(user_id, device_id)
        r.sadd(key, _device_index_member(conversation_id, task_id))
        # 与会话 SET 同款 24h 兜底；正常结束 SREM 清掉
        r.expire(key, 86400)
    except Exception:
        pass


def remove_running_bg_task_device_index(
    r: Any, user_id: str, device_id: str, conversation_id: str, task_id: str
) -> None:
    """task_finished / 对账剔除时与会话 SET 同步双删。"""
    if r is None or not user_id or not device_id or not conversation_id or not task_id:
        return
    try:
        r.srem(
            running_bg_tasks_by_device_key(user_id, device_id),
            _device_index_member(conversation_id, task_id),
        )
    except Exception:
        pass


def get_running_bg_tasks_for_device(
    r: Any, user_id: str, device_id: str
) -> List[Tuple[str, str]]:
    """取该设备名下所有运行中后台任务，返回 [(conv_id, task_id), ...]。"""
    if r is None or not user_id or not device_id:
        return []
    try:
        members = r.smembers(running_bg_tasks_by_device_key(user_id, device_id))
    except Exception:
        return []
    out: List[Tuple[str, str]] = []
    for m in members or ():
        parsed = _parse_device_index_member(m)
        if parsed is not None:
            out.append(parsed)
    return out


# Execution IDs remain members of the running and device sets. Every live
# member contributes to its session's logical task until its own terminal event.
def subagent_background_id(device_id: str, conversation_id: Any, kind: Any, session_id: Any) -> Optional[str]:
    if not device_id or not conversation_id or kind not in ("claude", "codex", "cursor", "agy") or not session_id:
        return None
    key = json.dumps([device_id, str(conversation_id), kind, str(session_id).strip()], ensure_ascii=False)
    return "subagent:" + hashlib.sha256(key.encode()).hexdigest()


def remember_subagent_background(
    r: Any, user_id: str, task_id: str, device_id: str, conversation_id: str, kind: Any, session_id: Any,
) -> Optional[str]:
    identity = subagent_background_id(device_id, conversation_id, kind, session_id)
    if identity and r is not None and user_id and task_id:
        r.set(f"background_task_identity:{user_id}:{task_id}", identity, ex=604800)
    return identity


def background_task_aliases(r: Any, user_id: str, task_ids: List[str]) -> Dict[str, str]:
    ids = list(dict.fromkeys(task_ids))
    if not ids:
        return {}
    keys = [f"background_task_identity:{user_id}:{tid}" for tid in ids]
    values = cast(List[Any], r.mget(keys))
    aliases = {tid: alias for tid, raw in zip(ids, values) if (alias := _decode_redis(raw))}
    missing = [tid for tid in ids if tid not in aliases]
    if missing:
        # Compatibility for tasks registered before the logical identity was stored.
        old = cast(List[Any], r.mget([subagent_task_assoc_key(user_id, tid) for tid in missing]))
        for tid, raw in zip(missing, old):
            assoc = _decode_subagent_session(raw) or {}
            identity = subagent_background_id(str(assoc.get("device_id") or ""), assoc.get("spawner_conversation_id"), assoc.get("kind"),
                                              assoc.get("session_id"))
            if identity:
                aliases[tid] = identity
    return aliases


def logical_executor_task_rows(tasks: List[Any], device_id: str) -> List[Any]:
    """Use the inbox ID as the list key expected by existing clients."""
    groups: Dict[str, Tuple[int, Tuple[bool, float, float]]] = {}
    rows: List[Any] = []
    for value in tasks:
        if not isinstance(value, dict):
            rows.append(value)
            continue
        row = cast(Dict[str, Any], value)
        identity = subagent_background_id(
            device_id, row.get("conversation_id"), row.get("subagent_kind"), row.get("session_id"),
        ) if row.get("kind") == "subagent" else None
        if identity is None:
            rows.append(row)
            continue
        sequence = row.get("turn_sequence")
        started = row.get("started_at_ts")
        priority = (row.get("status") == "running",
                    float(sequence) if isinstance(sequence, (int, float)) else 0.0,
                    float(started) if isinstance(started, (int, float)) else 0.0)
        entry = {**row, "task_id": identity, "logical_task_id": identity, "execution_task_id": row.get("task_id")}
        previous = groups.get(identity)
        if previous is None:
            groups[identity] = (len(rows), priority)
            rows.append(entry)
        elif priority > previous[1]:
            rows[previous[0]] = entry
            groups[identity] = (previous[0], priority)
    return rows


# 执行端掉线待对账 ZSET：member=f"{user_id}|{device_id}"，score=宽限到期的 epoch 秒。
# 全局单键（服务端内部控制结构，非用户数据），sweeper 用 ZRANGEBYSCORE 0..now 拉到期项，无需 SCAN。
EXECUTOR_PENDING_DEATH_ZSET = "executor_pending_death_zset"


def _pending_death_member(user_id: str, device_id: str) -> str:
    return f"{user_id}|{device_id}"


def mark_executor_pending_death(
    r: Any, user_id: str, device_id: str, eligible_at_epoch: float
) -> None:
    """执行端 WS 掉线时登记：eligible_at_epoch 之后仍未重连即对账其僵尸任务。"""
    if r is None or not user_id or not device_id:
        return
    try:
        r.zadd(
            EXECUTOR_PENDING_DEATH_ZSET,
            {_pending_death_member(user_id, device_id): float(eligible_at_epoch)},
        )
    except Exception:
        pass


def clear_executor_pending_death(r: Any, user_id: str, device_id: str) -> None:
    """执行端重连（auth_ok）时撤销待对账标记。"""
    if r is None or not user_id or not device_id:
        return
    try:
        r.zrem(EXECUTOR_PENDING_DEATH_ZSET, _pending_death_member(user_id, device_id))
    except Exception:
        pass


def due_executor_pending_deaths(r: Any, now_epoch: float) -> List[Tuple[str, str]]:
    """拉出所有宽限已到期（score <= now）的待对账设备，返回 [(user_id, device_id), ...]。"""
    if r is None:
        return []
    try:
        members = r.zrangebyscore(EXECUTOR_PENDING_DEATH_ZSET, 0, float(now_epoch))
    except Exception:
        return []
    out: List[Tuple[str, str]] = []
    for m in members or ():
        s = _decode_redis(m)
        if not s or "|" not in s:
            continue
        user_id, _, device_id = s.partition("|")
        if user_id and device_id:
            out.append((user_id, device_id))
    return out


# ── P2：用户待发队列（Cursor 式）+ 用户穿插队列 ──────────────────────────────
# 待发队列：agent 在跑时用户发的消息先排这里（服务端存，多端可见），本段 run 结束后按序
# 自动作为「触发」起新 run（一次一条）。每项含 content（K_conv 加密后的密文，明文不落盘）+
# k_conv_wire（transport.pub 包的 K_conv，供自动发时服务端解出 K_conv 起 run）。


def pending_send_queue_key(user_id: str, conversation_id: str) -> str:
    return f"pending_send_queue:{user_id}:{conversation_id}"


def push_send_queue_item(
    r: Any, user_id: str, conversation_id: str, item: Dict[str, Any],
    *, front: bool = False,
) -> Optional[str]:
    """Durable compatibility entry. Redis never owns the only copy."""
    from .data import inbound
    from .durable_input import fingerprint
    mid = str(item.get("client_msg_id") or item.get("id") or _generate_msg_id())
    inbound.accept(user_id, conversation_id, mid, item, fingerprint(item),
                   encrypted=bool(item.get("content_ciphertext")))
    return mid


def list_send_queue_items(r: Any, user_id: str, conversation_id: str) -> List[Dict[str, Any]]:
    from .data import inbound
    return inbound.pending(user_id, conversation_id)


def send_queue_count(user_id: str, conversation_id: str) -> int:
    from .data import inbound
    return len(inbound.pending(user_id, conversation_id))


def remove_send_queue_item(r: Any, user_id: str, conversation_id: str, item_id: str) -> Optional[Dict[str, Any]]:
    """Legacy destructive receive is retired. Explicit cancellation has its own API."""
    return None


def pop_send_queue_head(r: Any, user_id: str, conversation_id: str) -> Optional[Dict[str, Any]]:
    """No destructive pop is permitted; use inbound.next_input + transactional deliver."""
    raise RuntimeError("durable input requires a recoverable claim")


def pending_user_injection_key(user_id: str, conversation_id: str) -> str:
    """用户穿插队列：点「立刻穿插」后排这里，活跃 run 的 tool-loop 边界 drain 成 role=user /
    arrival=injection 的真实消息喂进当前 run。元素 JSON 含 content（密文/明文）+ flops_refs 等。"""
    return f"pending_user_injection:{user_id}:{conversation_id}"


def push_user_injection(r: Any, user_id: str, conversation_id: str, payload: Dict[str, Any]) -> None:
    if (
        r is None or not user_id or not conversation_id
        or not isinstance(payload, dict)  # pyright: ignore[reportUnnecessaryIsInstance] —— 公共入口防御，调用方未必遵守声明类型
    ):
        return
    try:
        r.rpush(
            pending_user_injection_key(user_id, conversation_id),
            json.dumps(payload, ensure_ascii=False),
        )
        r.expire(pending_user_injection_key(user_id, conversation_id), 86400)
        from agent.conversation_system.data.inbound import notify_injection
        notify_injection(user_id, conversation_id)
    except Exception:
        pass


def drain_user_injections(r: Any, user_id: str, conversation_id: str) -> List[Dict[str, Any]]:
    """一次性取出并清空用户穿插队列。"""
    if r is None or not user_id or not conversation_id:
        return []
    key = pending_user_injection_key(user_id, conversation_id)
    try:
        pipe = r.pipeline(transaction=True)
        pipe.lrange(key, 0, -1)
        pipe.delete(key)
        results = pipe.execute()
        raw_list: List[Any] = results[0] if results else []
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for raw in raw_list or []:
        s = _decode_redis(raw)
        if not s:
            continue
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            out.append(cast(Dict[str, Any], d))
    return out


def sweep_user_injections_into_send_queue(
    r: Any, user_id: str, conversation_id: str
) -> int:
    """把残留的穿插条目扫回待发队列队首，返回搬运条数。

    穿插条目只有活跃 run 的间隔点/收束点会消费。run 落幕（正常收束的竞态窗口、
    取消、挂起、报错）后残留在穿插队列里的条目就再没有消费者了 —— 旧行为是它们
    静默躺到**下一轮** run 的第一个工具步才被 drain 出来，用户看到的是「消息丢了，
    然后莫名其妙在下一轮冒出来」。扫回待发队列后：条目在 UI 里可见（待发行），
    并由待发队列那套既有机械（撤标复查 → drain run）按序发出。

    队首而非队尾：见 :func:`push_send_queue_item` 的 ``front``。倒序 lpush 让这批
    条目在队首保持原有先后。"""
    items = drain_user_injections(r, user_id, conversation_id)
    if not items:
        return 0
    moved = 0
    for it in reversed(items):
        if push_send_queue_item(r, user_id, conversation_id, it, front=True):
            moved += 1
    return moved


def pop_root_meta_skill_user_injection(r: Any, conv_key: str) -> Optional[str]:
    """
    从会话根 meta JSON 读出并移除 active_skill_user_injection，同时清空 active_skill_prompt。
    不读写 message 子 key，避免在 chat_stream 已追加 tool 消息但尚未 save 时，用旧 messages 覆盖 Redis。
    """
    if not r.exists(conv_key):
        return None
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return None
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(meta, dict):
        return None
    meta = cast(Dict[str, Any], meta)
    inj = meta.pop("active_skill_user_injection", None)
    meta["active_skill_prompt"] = ""
    r.set(conv_key, _serialize_root_meta(meta, conv_key))
    # SQLite dual-write of updated meta (the popped field + cleared prompt
    # both live in meta_json on the SQLite side).
    parsed_uc = parse_conversation_key(conv_key)
    if parsed_uc:
        _hs_double_write_conv(parsed_uc[0], parsed_uc[1], meta)
    if inj is None:
        return None
    s = str(inj).strip()
    return s if s else None


@_atomic_messages
def save_merged_conversation(
    r: Any, conv_key: str, merged: Dict[str, Any], *, unchanged_prefix_len: Optional[int] = None,
) -> None:
    """将合并态对话写回 Redis（根 meta + 分条 message + compaction）。

    ``unchanged_prefix_len``：调用方可选断言"``messages[0:K]`` 与已存储前 K 条内容完全一致、
    本轮只动了 ``[K:]`` 段 / 截断了尾部"。提供且增量开关开时走 ``_write_messages_prefix_trim``
    前缀截断快路径（跳过不变前缀的 re-encrypt + ratchet + upsert，O(改动+新增)），典型用于
    regenerate 截断 / 编辑后重生。None=不声明 → 沿用纯追加自动探测 + 非追加全量重写（旧行为）。
    K 必须如实反映"哪些前缀真没变"——谎报会持久化陈旧正文（见函数内安全性说明）。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        raise ValueError(f"invalid conversation key: {conv_key}")
    user_id, conversation_id = parsed
    _messages_raw = merged.get("messages")
    messages: Sequence[Any] = (
        cast(Sequence[Any], _messages_raw)
        if isinstance(_messages_raw, Sequence) and not isinstance(_messages_raw, (str, bytes))
        else []
    )
    _summaries_raw = merged.get("context_summaries")
    summaries: List[Any] = cast(List[Any], _summaries_raw) if isinstance(_summaries_raw, list) else []

    meta = _meta_for_persistence(merged)
    meta["message_count"] = sum(1 for m in messages if isinstance(m, dict))
    encrypted = bool(meta.get("encrypted"))
    _set_conversation_preview(meta, reversed(messages))
    # 加密对话的 title 也走 K_conv 加密：跟 message 字段同形态（plain → ct + sentinel；
    # GET 回环 plain+ct 都在则丢 plain；K_conv 缺 + plain-only 则保持原状不抛）
    if encrypted:
        _encrypt_conv_meta_string_field(meta, "title")
        _encrypt_conv_meta_string_field(meta, "preview")
    # Establish the FK parent before the first message; failures must propagate.
    _hs_double_write_conv(user_id, conversation_id, meta)
    pipe = r.pipeline(transaction=True)
    # 排查留痕（2026-07-24）：大会话每一次整存都点名调用方 —— 等长全量重写与
    # "谁在中途把尾巴先存了"的问题靠它闭环；小会话零噪音。
    if len(messages) > 500:
        try:
            import traceback as _tb
            _callers = " <- ".join(
                f.name for f in _tb.extract_stack(limit=6)[:-1] if f.name != "<module>"
            )
            logger.info(
                "save_merged n_in=%d conv_key=%s callers=[%s]",
                len(messages), conv_key, _callers,
            )
        except Exception:
            pass
    # Phase 2：纯追加走增量快路径（O(新增)），非纯追加回退全量重写（当前正确行为）。
    # 默认关；开关 + leaf_msg_id 维护一起 gate，关时与改前字节一致。
    _incr_on = _incremental_msg_write_enabled(r)
    took_fast = False
    if _incr_on and unchanged_prefix_len is not None:
        # 前缀截断 / 尾段编辑快路径：调用方明确声明不变前缀长度时优先尝试。
        try:
            took_fast = _write_messages_prefix_trim(
                r, user_id, conversation_id, messages,
                unchanged_prefix_len=unchanged_prefix_len, pipe=pipe, encrypted=encrypted,
            )
        except Exception:
            logger.warning("prefix-trim write failed, falling back to full rewrite", exc_info=False)
            took_fast = False
    if _incr_on and not took_fast:
        try:
            took_fast = _append_messages_incremental(
                r, user_id, conversation_id, messages, pipe=pipe, encrypted=encrypted
            )
        except Exception:
            logger.warning("incremental append failed, falling back to full rewrite", exc_info=False)
            took_fast = False
    if not took_fast:
        _write_messages(r, user_id, conversation_id, messages, pipe=pipe, encrypted=encrypted)
    _write_compactions(r, user_id, conversation_id, summaries, pipe=pipe)
    if _incr_on:
        # leaf 指针：两路写后 messages 末条都已回写 _msg_id（Phase 3 读模型用）。
        _last_raw = messages[-1] if messages else None
        _last = cast(Dict[str, Any], _last_raw) if isinstance(_last_raw, dict) else None
        meta["leaf_msg_id"] = _last.get("_msg_id") if _last else None
    pipe.set(conv_key, _serialize_root_meta(meta, conv_key))
    after_commit(pipe.execute)
    # SQLite dual-write of conv meta. Messages/compactions were already
    # SQLite-written inside _write_messages / _write_compactions per-iteration.
    _hs_double_write_conv(user_id, conversation_id, meta)


# ── 细粒度写原语（框架 Database 协议适配用）─────────────────────────────────
# append / truncate / replace 三个操作各自独立落库，O(改动条数)，不装载、不重写全量。
# 单条消息的写字节与全量重写完全一致（共用 _persist_one_message）。
# 与 save_merged_conversation 的差别：调用方直接声明"做什么"，不需要送全量 messages
# 让实现去猜哪段变了 —— 这正是框架协议拆细的意义（见 flops_agent/database.py 模块注释）。


def _load_root_meta_strict(r: Any, conv_key: str) -> Tuple[str, str, Dict[str, Any]]:
    """读根 meta；key 非法 / 会话不存在 / 解析失败一律抛错。

    细粒度写的前提是会话已存在（框架 create_session 先行）。判定不出来时选择拒绝
    而不是放行 —— 静默把消息写进不存在的会话，等于造出一个没有根 meta 的半截会话。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        raise ValueError(f"invalid conversation key: {conv_key}")
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        raise ValueError(f"conversation not found: {conv_key}")
    meta = json.loads(raw)
    if not isinstance(meta, dict):
        raise ValueError(f"conversation meta is not a dict: {conv_key}")
    return parsed[0], parsed[1], cast(Dict[str, Any], meta)


@_atomic_messages
def append_conversation_messages(
    r: Any,
    conv_key: str,
    new_messages: List[Dict[str, Any]],
    *,
    head: Optional[_message_data.HistoryHead] = None,
) -> Optional[_message_data.HistoryHead]:
    """只追加：把 new_messages 落到既有历史之后，不读不写既有前缀。O(新增条数)。

    加密对话沿用 contextvar 里的 active K_conv（与 save_merged_conversation 同源）。
    根 meta 的 message_count 同步推进；leaf_msg_id 仅在增量开关开时维护（与
    save_merged_conversation 同口径）。
    """
    msgs = [m for m in new_messages if isinstance(m, dict)]  # pyright: ignore[reportUnnecessaryIsInstance] —— 公共入口防御，调用方未必遵守声明类型
    if not msgs:
        return head
    user_id, conversation_id, meta = _load_root_meta_strict(r, conv_key)
    encrypted = bool(meta.get("encrypted"))
    kconv = get_active_kconv() if encrypted else None
    order_k = message_order_key(user_id, conversation_id)
    cur_head = head or _message_data.load_head_state(conversation_id, owner_id=user_id)
    if cur_head is None:
        cur_head = _message_data.HistoryHead(0, 0, 0, None, -1)
    unique: List[Dict[str, Any]] = []
    event_ids: Set[str] = set()
    for message in msgs:
        mid = str(message.get("_msg_id") or "")
        if mid.startswith("task-event-"):
            if mid in event_ids or _message_data.get_message(conversation_id, mid) is not None:
                continue
            event_ids.add(mid)
        unique.append(message)
    msgs = unique
    if not msgs:
        return cur_head
    n_stored = cur_head.canonical_count
    next_position = cur_head.leaf_storage_index + 1 if n_stored > 0 else 0
    prev_id: Optional[str] = cur_head.leaf_msg_id if n_stored > 0 else None
    cache_aligned = _order_cache_matches_head(r, order_k, n_stored, prev_id)
    pipe = r.pipeline(transaction=True)
    for offset, msg in enumerate(msgs):
        prev_id = _persist_one_message(
            r, pipe, order_k, user_id, conversation_id,
            msg, next_position + offset, prev_id, encrypted, kconv,
            push_order=cache_aligned,
            defer_head_sync=True,
        )
    new_head = _message_data.sync_head_state(
        get_conn(),
        conversation_id,
        branch_changed=False,
        count_delta=len(msgs),
        new_leaf=(prev_id, next_position + len(msgs) - 1),
        pre_head=cur_head,
    )
    if not cache_aligned:
        _queue_order_rebuild(pipe, order_k, conversation_id, user_id)
    meta["message_count"] = new_head.canonical_count if new_head is not None else n_stored + len(msgs)
    has_existing_preview = bool(meta.get("preview_ciphertext") if encrypted else meta.get("preview"))
    needs_preview_refresh = (not has_existing_preview) or any(
        m.get("role") in ("user", "assistant") for m in msgs
    )
    if needs_preview_refresh:
        from itertools import chain
        _set_conversation_preview(meta, chain(
            reversed(msgs),
            _stored_preview_messages_recent(
                user_id, conversation_id, encrypted,
                max_storage_index=cur_head.leaf_storage_index if n_stored > 0 else None,
            ) if n_stored > 0 else (),
        ))
        if encrypted:
            _encrypt_conv_meta_string_field(meta, "preview")
    if _incremental_msg_write_enabled(r):
        meta["leaf_msg_id"] = msgs[-1].get("_msg_id")
    pipe.set(conv_key, _serialize_root_meta(meta, conv_key))
    after_commit(pipe.execute)
    _hs_double_write_conv(user_id, conversation_id, meta)
    return new_head


@_atomic_messages
def truncate_conversation_messages(
    r: Any,
    conv_key: str,
    keep: int,
    *,
    head: Optional[_message_data.HistoryHead] = None,
) -> Optional[_message_data.HistoryHead]:
    """只保留前 keep 条（重新生成的截断形态）。不重写任何消息体，O(被截条数) 写。

    被截掉的行保留为 orphan（is_canonical=0）；SQLite 侧通过范围 UPDATE 局部降级。
    """
    if (
        not isinstance(keep, int)  # pyright: ignore[reportUnnecessaryIsInstance] —— keep 是公共入口参数，运行时未必遵守声明类型
        or isinstance(keep, bool) or keep < 0
    ):
        raise ValueError(f"keep must be a non-negative int, got {keep!r}")
    user_id, conversation_id, meta = _load_root_meta_strict(r, conv_key)
    order_k = message_order_key(user_id, conversation_id)
    cur_head = head or _message_data.load_head_state(conversation_id, owner_id=user_id)
    if cur_head is None:
        cur_head = _message_data.HistoryHead(0, 0, 0, None, -1)
    n_stored = cur_head.canonical_count
    n_keep = min(keep, n_stored)
    cache_aligned = _order_cache_matches_head(r, order_k, n_stored, cur_head.leaf_msg_id)
    if n_keep == n_stored and meta.get("message_count") == n_keep and cache_aligned:
        return cur_head  # 没有可截的，meta 与缓存也已对齐
    anchor_id: Optional[str] = None
    anchor_pos: Optional[int] = None
    if n_keep > 0:
        slot = _message_data.canonical_slot_at_logical_index(
            conversation_id, n_keep - 1, owner_id=user_id, canonical_count=n_stored,
        )
        if slot is not None:
            anchor_id, anchor_pos = slot
    demoted = _message_data.demote_canonical_after(
        conversation_id,
        after_storage_index=anchor_pos,
        owner_id=user_id,
        defer_head_sync=True,
    )
    if demoted > 0:
        new_head = _message_data.sync_head_state(
            get_conn(),
            conversation_id,
            branch_changed=True,
            count_delta=-demoted,
            new_leaf=(anchor_id, anchor_pos if anchor_pos is not None else -1),
            pre_head=cur_head,
            mutated_from_storage_index=(anchor_pos + 1) if anchor_pos is not None else 0,
        )
    else:
        new_head = cur_head
    pipe = r.pipeline(transaction=True)
    if cache_aligned:
        if n_keep == 0:
            pipe.delete(order_k)
        else:
            pipe.ltrim(order_k, 0, n_keep - 1)
    else:
        _queue_order_rebuild(pipe, order_k, conversation_id, user_id)
    meta["message_count"] = new_head.canonical_count if new_head is not None else n_keep
    _set_conversation_preview(
        meta,
        _stored_preview_messages_recent(
            user_id, conversation_id, bool(meta.get("encrypted")),
            max_storage_index=anchor_pos,
        ) if n_keep > 0 else (),
    )
    if bool(meta.get("encrypted")):
        _encrypt_conv_meta_string_field(meta, "preview")
    if _incremental_msg_write_enabled(r):
        meta["leaf_msg_id"] = anchor_id
    pipe.set(conv_key, _serialize_root_meta(meta, conv_key))
    after_commit(pipe.execute)
    _hs_double_write_conv(user_id, conversation_id, meta)
    return new_head


@_atomic_messages
def replace_conversation_message(
    r: Any,
    conv_key: str,
    index: int,
    message: Dict[str, Any],
    *,
    head: Optional[_message_data.HistoryHead] = None,
) -> Optional[_message_data.HistoryHead]:
    """就地改写第 index 条（续写落位 / 编辑用）。只重写这一条的消息体，O(1) 定位与索引更新。

    身份保持：这条消息沿用存储中该位置的 _msg_id。incoming 若带着**不同的** _msg_id，
    视为调用方持有过期状态，抛错而不是静默改错人。越界同理抛 IndexError ——
    "替换"静默落空是一类数据丢失。
    """
    if not isinstance(message, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 公共入口防御，调用方未必遵守声明类型
        raise TypeError("message must be a dict")
    user_id, conversation_id, meta = _load_root_meta_strict(r, conv_key)
    order_k = message_order_key(user_id, conversation_id)
    cur_head = head or _message_data.load_head_state(conversation_id, owner_id=user_id)
    if cur_head is None:
        cur_head = _message_data.HistoryHead(0, 0, 0, None, -1)
    n_stored = cur_head.canonical_count
    if not (0 <= index < n_stored):
        raise IndexError(
            f"message index {index} out of range (0..{n_stored - 1}) in {conv_key}"
        )
    slot = _message_data.canonical_slot_at_logical_index(
        conversation_id, index, owner_id=user_id, canonical_count=n_stored,
    )
    if slot is None:
        raise IndexError(
            f"message index {index} out of range (0..{n_stored - 1}) in {conv_key}"
        )
    stored_id, storage_pos = slot
    incoming_id = message.get("_msg_id")
    if incoming_id and incoming_id != stored_id:
        raise ValueError(
            f"replace at index {index}: incoming _msg_id {incoming_id!r} != stored {stored_id!r} "
            "(caller state is stale)"
        )
    message["_msg_id"] = stored_id
    encrypted = bool(meta.get("encrypted"))
    kconv = get_active_kconv() if encrypted else None
    prev_slot = (
        _message_data.canonical_predecessor_slot(conversation_id, storage_pos, owner_id=user_id)
        if index > 0 else None
    )
    prev_id: Optional[str] = prev_slot[0] if prev_slot is not None else None
    cache_aligned = _order_cache_matches_head(r, order_k, n_stored, cur_head.leaf_msg_id)
    pipe = r.pipeline(transaction=True)
    final_id = _persist_one_message(
        r, pipe, order_k, user_id, conversation_id,
        message, storage_pos, prev_id, encrypted, kconv,
        push_order=False,
        defer_head_sync=True,
    )
    is_leaf = index == n_stored - 1
    new_leaf: Tuple[Optional[str], int] = (
        (final_id, storage_pos) if is_leaf else (cur_head.leaf_msg_id, cur_head.leaf_storage_index)
    )
    new_head = _message_data.sync_head_state(
        get_conn(),
        conversation_id,
        branch_changed=True,
        count_delta=0,
        new_leaf=new_leaf,
        pre_head=cur_head,
        mutated_from_storage_index=storage_pos,
    )
    if final_id != stored_id:
        if cache_aligned:
            if is_leaf:
                if index == 0:
                    pipe.delete(order_k)
                else:
                    pipe.ltrim(order_k, 0, index - 1)
                pipe.rpush(order_k, final_id)
            elif hasattr(r, "lset"):
                pipe.lset(order_k, index, final_id)
            else:
                _queue_order_rebuild(pipe, order_k, conversation_id, user_id)
        else:
            _queue_order_rebuild(pipe, order_k, conversation_id, user_id)
        if meta.get("leaf_msg_id") == stored_id:
            meta["leaf_msg_id"] = final_id
    elif not cache_aligned:
        _queue_order_rebuild(pipe, order_k, conversation_id, user_id)
    _set_conversation_preview(meta, _stored_preview_messages_recent(
        user_id, conversation_id, encrypted, overrides={storage_pos: message},
    ))
    if encrypted:
        _encrypt_conv_meta_string_field(meta, "preview")
    pipe.set(conv_key, _serialize_root_meta(meta, conv_key))
    after_commit(pipe.execute)
    _hs_double_write_conv(user_id, conversation_id, meta)
    return new_head


@_atomic_messages
def splice_conversation_tail(
    r: Any,
    conv_key: str,
    *,
    cut_logical_index: int,
    new_tail: Sequence[Dict[str, Any]],
    overlay_edits: Sequence[Tuple[int, Dict[str, Any]]] = (),
    anchor_msg_id: Optional[str] = None,
    head: Optional[_message_data.HistoryHead] = None,
) -> Optional[_message_data.HistoryHead]:
    """Atomic O(k) tail splice + optional prefix overlay edits in one SQLite transaction.

    Handles tail insertion (e.g. ``task_event`` before a queued user turn), truncate+append,
    and combined in-place edits + append without reading or rewriting the untouched prefix.
    """
    user_id, conversation_id, meta = _load_root_meta_strict(r, conv_key)
    encrypted = bool(meta.get("encrypted"))
    kconv = get_active_kconv() if encrypted else None
    order_k = message_order_key(user_id, conversation_id)
    cur_head = head or _message_data.load_head_state(conversation_id, owner_id=user_id)
    if cur_head is None:
        cur_head = _message_data.HistoryHead(0, 0, 0, None, -1)
    n_stored = cur_head.canonical_count
    if not (0 <= cut_logical_index <= n_stored):
        raise IndexError(
            f"splice cut {cut_logical_index} out of range (0..{n_stored}) in {conv_key}"
        )
    cache_aligned = _order_cache_matches_head(r, order_k, n_stored, cur_head.leaf_msg_id)
    pipe = r.pipeline(transaction=True)
    need_order_rebuild = not cache_aligned
    overlay_by_pos: Dict[int, Dict[str, Any]] = {}
    reissued_overlays: List[Tuple[int, str]] = []

    # 1. Apply any in-place edits strictly before cut_logical_index.
    for edit_idx, edit_msg in overlay_edits:
        if not (0 <= edit_idx < cut_logical_index):
            continue
        incoming_id = edit_msg.get("_msg_id")
        storage_pos: Optional[int] = None
        stored_id: Optional[str] = None
        if isinstance(incoming_id, str) and incoming_id:
            slot_pos = _message_data.canonical_message_slot(
                conversation_id, incoming_id, owner_id=user_id,
            )
            if slot_pos is not None:
                stored_id, storage_pos = incoming_id, slot_pos
        if stored_id is None or storage_pos is None:
            resolved = _message_data.canonical_slot_at_logical_index(
                conversation_id, edit_idx, owner_id=user_id, canonical_count=n_stored,
            )
            if resolved is None:
                raise IndexError(f"overlay edit index {edit_idx} out of range in {conv_key}")
            stored_id, storage_pos = resolved
            if incoming_id and incoming_id != stored_id:
                raise ValueError(
                    f"replace at index {edit_idx}: incoming _msg_id {incoming_id!r} != stored {stored_id!r}"
                )
            edit_msg["_msg_id"] = stored_id
        prev_slot = (
            _message_data.canonical_predecessor_slot(conversation_id, storage_pos, owner_id=user_id)
            if edit_idx > 0 else None
        )
        prev_id = prev_slot[0] if prev_slot is not None else None
        final_id = _persist_one_message(
            r, pipe, order_k, user_id, conversation_id,
            edit_msg, storage_pos, prev_id, encrypted, kconv,
            push_order=False,
            defer_head_sync=True,
        )
        overlay_by_pos[storage_pos] = edit_msg
        if final_id != stored_id:
            if not need_order_rebuild and hasattr(r, "lset"):
                reissued_overlays.append((edit_idx, final_id))
            else:
                need_order_rebuild = True

    # 2. Resolve anchor right before cut_logical_index.
    anchor_id: Optional[str] = None
    anchor_pos: Optional[int] = None
    if cut_logical_index > 0:
        if cut_logical_index == n_stored:
            anchor_id = cur_head.leaf_msg_id
            anchor_pos = cur_head.leaf_storage_index
            # If the leaf itself was reissued in overlay_edits above, refresh its id.
            if anchor_pos in overlay_by_pos:
                anchor_id = str(overlay_by_pos[anchor_pos].get("_msg_id") or anchor_id or "")
        else:
            if anchor_msg_id:
                pos = _message_data.canonical_message_slot(
                    conversation_id, anchor_msg_id, owner_id=user_id,
                )
                if pos is not None:
                    anchor_id, anchor_pos = anchor_msg_id, pos
            if anchor_pos is None:
                slot = _message_data.canonical_slot_at_logical_index(
                    conversation_id, cut_logical_index - 1,
                    owner_id=user_id, canonical_count=n_stored,
                )
                if slot is not None:
                    anchor_id, anchor_pos = slot
    start_pos = (anchor_pos + 1) if anchor_pos is not None else 0

    # 3. Demote old tail [cut_logical_index .. n_stored - 1] FIRST to clear uniq_msg_canon_pos.
    demoted = 0
    if cut_logical_index < n_stored:
        demoted = _message_data.demote_canonical_after(
            conversation_id,
            after_storage_index=anchor_pos,
            owner_id=user_id,
            defer_head_sync=True,
        )

    # 4. Write new_tail sequentially from start_pos, chaining parent_msg_id from anchor_id.
    tail_msgs = [m for m in new_tail if isinstance(m, dict)]  # pyright: ignore[reportUnnecessaryIsInstance]
    prev_id = anchor_id
    for offset, msg in enumerate(tail_msgs):
        prev_id = _persist_one_message(
            r, pipe, order_k, user_id, conversation_id,
            msg, start_pos + offset, prev_id, encrypted, kconv,
            push_order=False,
            defer_head_sync=True,
        )

    # 5. Finalize authoritative head state once for the entire transaction.
    branch_changed = (cut_logical_index < n_stored) or bool(overlay_edits)
    cut_candidates: List[int] = []
    if overlay_by_pos:
        cut_candidates.append(min(overlay_by_pos))
    if cut_logical_index < n_stored:
        cut_candidates.append(start_pos)
    mutated_from = min(cut_candidates) if cut_candidates else (0 if branch_changed else None)
    new_leaf_pair: Tuple[Optional[str], int] = (
        (prev_id, start_pos + len(tail_msgs) - 1)
        if tail_msgs
        else (anchor_id, anchor_pos if anchor_pos is not None else -1)
    )
    new_head = _message_data.sync_head_state(
        get_conn(),
        conversation_id,
        branch_changed=branch_changed,
        count_delta=len(tail_msgs) - demoted,
        new_leaf=new_leaf_pair,
        pre_head=cur_head,
        mutated_from_storage_index=mutated_from,
    )

    # 6. Schedule incremental post-commit Redis index update.
    if need_order_rebuild:
        _queue_order_rebuild(pipe, order_k, conversation_id, user_id)
    else:
        for edit_idx, new_id in reissued_overlays:
            pipe.lset(order_k, edit_idx, new_id)
        if cut_logical_index < n_stored:
            if cut_logical_index == 0:
                pipe.delete(order_k)
            else:
                pipe.ltrim(order_k, 0, cut_logical_index - 1)
        if tail_msgs:
            pipe.rpush(order_k, *(str(m["_msg_id"]) for m in tail_msgs))

    # 7. Update conversation root meta + SQLite mirror.
    meta["message_count"] = (
        new_head.canonical_count if new_head is not None else cut_logical_index + len(tail_msgs)
    )
    from itertools import chain
    _set_conversation_preview(meta, chain(
        reversed(tail_msgs),
        _stored_preview_messages_recent(
            user_id, conversation_id, encrypted,
            max_storage_index=anchor_pos,
            overrides=overlay_by_pos or None,
        ) if cut_logical_index > 0 else (),
    ))
    if encrypted:
        _encrypt_conv_meta_string_field(meta, "preview")
    if _incremental_msg_write_enabled(r):
        meta["leaf_msg_id"] = new_leaf_pair[0]
    pipe.set(conv_key, _serialize_root_meta(meta, conv_key))
    after_commit(pipe.execute)
    _hs_double_write_conv(user_id, conversation_id, meta)
    return new_head


def encrypted_meta_sentinel(field: str) -> str:
    """加密 meta string 字段落库后 plain 位置放的哨兵值。调用方判断"这个字段还是
    加密占位、本轮没被改成新明文"时，必须用这个口径（别自己拼字符串）。"""
    return f"[encrypted {field}]"


def _encrypt_conv_meta_string_field(meta: Dict[str, Any], field: str) -> None:
    """加密对话 meta 里的 string 字段：plain → field_ciphertext (base64) + plain=sentinel。
    幂等；K_conv 缺时只在已有 ct 时收尾（drop plain sentinel 留 ct），别的状态原样。"""
    import base64
    ct_key = f"{field}_ciphertext"
    sentinel = encrypted_meta_sentinel(field)
    has_plain = field in meta and meta[field] not in (None, "", sentinel)
    has_ct = ct_key in meta and meta[ct_key]
    if has_plain and has_ct:
        meta[field] = sentinel  # GET 回环 save：drop plain，保留密文
        return
    if has_ct and not has_plain:
        meta[field] = sentinel  # 已加密：plain 字段 always sentinel
        return
    if not has_plain:
        return
    kconv = get_active_kconv()
    if kconv is None:
        return  # 老数据 / 无 K_conv 时：不强加密；保持明文（避免 GET 路径 save 失败）
    plain = meta[field]
    blob = aes_gcm_encrypt(json.dumps(plain, ensure_ascii=False).encode("utf-8"), kconv)
    meta[ct_key] = base64.b64encode(blob).decode("ascii")
    meta[field] = sentinel


def create_empty_conversation(
    r: Any,
    user_id: str,
    conversation_id: str,
    meta_fields: Dict[str, Any],
) -> None:
    """新建会话（无消息、无压缩归档）。"""
    conv_key = conversation_meta_key(user_id, conversation_id)
    meta = _meta_for_persistence(dict(meta_fields))
    meta["message_count"] = 0
    pipe = r.pipeline(transaction=True)
    order_k = message_order_key(user_id, conversation_id)
    comp_k = compaction_order_key(user_id, conversation_id)
    pipe.delete(order_k)
    pipe.delete(comp_k)
    pipe.set(conv_key, _serialize_root_meta(meta, conv_key))
    pipe.execute()
    # SQLite dual-write of the new conv meta.
    _hs_double_write_conv(user_id, conversation_id, meta)


def read_message_count_only(r: Any, conv_key: str) -> int:
    """列表页用：不加载全部 message body。"""
    parsed = parse_conversation_key(conv_key)
    if not parsed or not r.exists(conv_key):
        return 0
    uid, cid = parsed
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return 0
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    if not isinstance(meta, dict):
        return 0
    meta = cast(Dict[str, Any], meta)
    mc = meta.get("message_count")
    if isinstance(mc, int) and mc >= 0:
        return mc
    try:
        return int(r.llen(message_order_key(uid, cid)) or 0)
    except Exception:
        return 0


def list_conversation_root_keys(r: Any) -> List[str]:
    """返回 conversation:uid:cid 形式的根 key（排除 message_order 等子 key）。"""
    out: List[str] = []
    for k in r.scan_iter(match="conversation:*"):
        ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        if ks.count(":") != 2:
            continue
        out.append(ks)
    return sorted(out)


def update_root_meta_active_summary_id(
    r: Any,
    conv_key: str,
    new_active_id: Optional[str],
) -> bool:
    """
    仅更新根 meta 的 active_context_summary_id 字段（不动 messages / compactions）。
    用于 repair 等只想改这一个字段的场景，避免与并发主请求互相覆盖 message:* 子键。
    返回是否实际写入（值未变化时为 False）。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return False
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return False
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(meta, dict):
        return False
    meta = cast(Dict[str, Any], meta)
    cur = meta.get("active_context_summary_id")
    if cur == new_active_id:
        return False
    meta["active_context_summary_id"] = new_active_id
    r.set(conv_key, _serialize_root_meta(meta, conv_key))
    # SQLite dual-write: active_context_summary_id is a promoted column.
    _hs_double_write_conv(parsed[0], parsed[1], meta)
    return True


def patch_conversation_root_meta(
    r: Any,
    conv_key: str,
    patch: Optional[Dict[str, Any]] = None,
    *,
    remove_fields: Optional[List[str]] = None,
    encrypt_fields: Optional[List[str]] = None,
) -> bool:
    """仅 patch 会话根 meta 的若干字段 / 删除若干字段（**不读写 message:* / compaction:* 子键**）。

    用于 usage_runs / title / opened_tool_packages / skill_* / client_context / 设备绑定 等纯 meta
    更新，避开 ``save_merged_conversation`` 对大会话的全量重写（逐条 re-encrypt + ratchet + SQLite
    dual-write，数千条 ≈ 3s+；meta-only 改动会落进 n_in==n_stored 慢路径全量重写）。

    流程：读根 meta → 合并 ``patch`` / 删 ``remove_fields``（带 change-guard：值未变则整次跳过写）
    → ``r.set`` → ``_hs_double_write_conv`` 同步 SQLite。

    ``encrypt_fields``：加密对话里需随 K_conv 加密的 string 字段（如 ``title``）。被 ``patch`` 设到的
    加密字段会先丢掉旧 ``{field}_ciphertext`` 再以新明文重新加密——否则 plain + 旧 ct 共存会被
    ``_encrypt_conv_meta_string_field`` 判为"GET 回环 save"而保留旧密文、丢掉新明文。

    返回是否实际写入（key 不存在 / 解析失败 / 无变更 → False）。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return False
    user_id, conversation_id = parsed

    def _apply_to_raw(raw_val: Any) -> Optional[Tuple[Dict[str, Any], str, Dict[str, Any], List[str]]]:
        raw_str = _decode_redis(raw_val)
        if not raw_str:
            return None
        try:
            meta_obj = json.loads(raw_str)
        except json.JSONDecodeError:
            return None
        if not isinstance(meta_obj, dict):
            return None
        meta_d = cast(Dict[str, Any], meta_obj)
        applied_patch: Dict[str, Any] = {}
        applied_removes: List[str] = []
        changed = False
        if patch:
            for k, v in patch.items():
                if meta_d.get(k) != v:
                    if k == "bound_agent_id":
                        rev = uuid4().hex
                        meta_d["agent_binding_revision"] = rev
                        applied_patch["agent_binding_revision"] = rev
                    meta_d[k] = v
                    applied_patch[k] = v
                    changed = True
        if remove_fields:
            for k in remove_fields:
                if k in meta_d:
                    if k == "bound_agent_id":
                        rev = uuid4().hex
                        meta_d["agent_binding_revision"] = rev
                        applied_patch["agent_binding_revision"] = rev
                    meta_d.pop(k, None)
                    applied_removes.append(k)
                    changed = True
        if not changed:
            return None
        if encrypt_fields and bool(meta_d.get("encrypted")):
            for f in encrypt_fields:
                ct_key = f"{f}_ciphertext"
                if patch and f in patch:
                    meta_d.pop(ct_key, None)  # 丢旧密文，强制对新明文重新加密
                elif ct_key in meta_d:
                    # 未改动该加密字段且密文已存在：跳过，防止把 promoted 列（如 title/title_ciphertext）
                    # 带入 applied_patch，导致加密对话的纯 meta patch 退化为整行 UPSERT 覆盖并发写者。
                    continue
                before_f = meta_d.get(f)
                before_ct = meta_d.get(ct_key)
                _encrypt_conv_meta_string_field(meta_d, f)
                if meta_d.get(f) != before_f and f in meta_d:
                    applied_patch[f] = meta_d[f]
                if meta_d.get(ct_key) != before_ct and ct_key in meta_d:
                    applied_patch[ct_key] = meta_d[ct_key]
        return meta_d, _serialize_root_meta(meta_d, conv_key), applied_patch, applied_removes

    committed: Optional[Tuple[Dict[str, Any], Dict[str, Any], List[str]]] = None
    if hasattr(r, "pipeline"):
        try:
            from redis.exceptions import WatchError
        except Exception:
            WatchError = Exception  # type: ignore[assignment]
        for _ in range(8):
            try:
                with r.pipeline() as pipe:
                    pipe.watch(conv_key)
                    res = _apply_to_raw(pipe.get(conv_key))
                    if res is None:
                        return False
                    meta_d, serialized, applied_patch, applied_removes = res
                    pipe.multi()
                    pipe.set(conv_key, serialized)
                    pipe.execute()
                    committed = (meta_d, applied_patch, applied_removes)
                    break
            except WatchError:
                continue
        if committed is None:
            raise RuntimeError(f"Root metadata busy for {conv_key}")
    else:
        res = _apply_to_raw(r.get(conv_key))
        if res is None:
            return False
        meta_d, serialized, applied_patch, applied_removes = res
        r.set(conv_key, serialized)
        committed = (meta_d, applied_patch, applied_removes)

    meta, applied_patch, applied_removes = committed
    touched_keys = set(applied_patch.keys()) | set(applied_removes)
    # 纯非 promoted meta 字段（如 chat_v2_unread / chat_v2_unread_manual / active_chat_v2_run_id 等）
    # 直接走 SQLite 事务内字段级 patch，避免并发写者以略旧 Redis 快照整行覆盖 SQLite 其它列/meta。
    meta_only_sqlite = bool(touched_keys) and not (touched_keys & (_CONV_PROMOTED | _CONV_DROP))
    if meta_only_sqlite:
        sealed_patch = _seal_pending_meta(applied_patch, (user_id, conversation_id))
        from agent.conversation_system.data import conversation as _conv_dao
        patched_sql = _conv_dao.patch_conversation_meta_fields(
            conversation_id,
            user_id,
            patch=sealed_patch or None,
            remove_fields=applied_removes or None,
        )
        if patched_sql is True:
            _hs.invalidate_conversation_meta_cache(conversation_id)
        # patched_sql is None 表示 SQLite 行不存在（如刚刚被 DELETE sqlite_first 删掉）：
        # 纯 meta patch 绝不可回退 _hs_double_write_conv 整行 UPSERT，防止复活已删对话。
    else:
        # 涉及 promoted 列（如 title/model/updated_at）：沿用整行双写（保持 title_rev 等列更新逻辑）。
        _hs_double_write_conv(user_id, conversation_id, meta)
    return True


def sync_conversation_unread_flags(
    r: Any,
    user_id: str,
    conversation_id: str,
    *,
    unread: bool,
    manual: bool = False,
    remove_run_fields: bool = False,
    restore_if_missing: bool = False,
) -> Tuple[bool, bool]:
    """以 SQLite 写事务为权威源，再用 Redis WATCH/MULTI/EXEC 镜像最新已提交的未读标记。

    与 ``conversation_grants.py`` 同构，一次收口三类并发问题：
    1) 同键并发（POST unread=true/false 与 GET mark_read=true 交错）：SQLite 写事务串行定序，
       Redis CAS 循环每次重读 SQLite 最新已提交态并镜像，绝不出现 Redis/SQLite 状态反转；
    2) 与 DELETE（sqlite_first=True）并发：SQLite 行已删则返回 (False, False)，不写 Redis、
       不 SADD、不复活已删对话，也不产生虚假 200 / 误广播；
    3) 加密对话零退化：仅触碰 chat_v2_unread / chat_v2_unread_manual（及可选 stale run 字段），
       不碰 title / title_ciphertext / updated_at / messages。

    返回 ``(exists, committed_unread)``。
    """
    from datetime import datetime, timezone
    from agent.conversation_system.data import conversation as _conv_dao

    conv_key = f"conversation:{user_id}:{conversation_id}"
    sql_patch: Optional[Dict[str, Any]] = None
    sql_removes: Optional[List[str]] = None
    if unread:
        sql_patch = {"chat_v2_unread": True}
        if manual:
            sql_patch["chat_v2_unread_manual"] = True
        else:
            sql_removes = ["chat_v2_unread_manual"]
    else:
        sql_removes = ["chat_v2_unread", "chat_v2_unread_manual"]
    if remove_run_fields:
        sql_removes = list(sql_removes or []) + ["active_chat_v2_run_id", "active_chat_v2_run_started_at"]

    # Step 1: SQLite 事务内字段级原子提交（若已被删除或非本用户，返回 None）
    patched_sql = _conv_dao.patch_conversation_meta_fields(
        conversation_id,
        user_id,
        patch=sql_patch,
        remove_fields=sql_removes,
    )
    if patched_sql is None:
        return (False, False)
    if patched_sql is True:
        _hs.invalidate_conversation_meta_cache(conversation_id)

    def _build_restored_payload(row: Dict[str, Any]) -> str:
        raw_sub: Any = row.get("meta")
        sub_meta: Dict[str, Any] = cast(Dict[str, Any], raw_sub) if isinstance(raw_sub, dict) else {}
        meta: Dict[str, Any] = {**row, **sub_meta}
        meta.pop("meta", None)
        for ts_key in ("created_at", "updated_at"):
            v: Any = meta.get(ts_key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                meta[ts_key] = datetime.fromtimestamp(float(v), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return json.dumps(meta, ensure_ascii=False)

    def _extract_unread_pair(row: Dict[str, Any]) -> Tuple[bool, bool]:
        raw_sub: Any = row.get("meta")
        sub_meta: Dict[str, Any] = cast(Dict[str, Any], raw_sub) if isinstance(raw_sub, dict) else {}
        u = bool(sub_meta.get("chat_v2_unread"))
        return u, u and bool(sub_meta.get("chat_v2_unread_manual"))

    def _mirror_meta_dict(meta_d: Dict[str, Any], latest_unread: bool, latest_manual: bool) -> bool:
        changed = False
        if latest_unread:
            if meta_d.get("chat_v2_unread") is not True:
                meta_d["chat_v2_unread"] = True
                changed = True
            if latest_manual:
                if meta_d.get("chat_v2_unread_manual") is not True:
                    meta_d["chat_v2_unread_manual"] = True
                    changed = True
            elif "chat_v2_unread_manual" in meta_d:
                meta_d.pop("chat_v2_unread_manual", None)
                changed = True
        else:
            if "chat_v2_unread" in meta_d:
                meta_d.pop("chat_v2_unread", None)
                changed = True
            if "chat_v2_unread_manual" in meta_d:
                meta_d.pop("chat_v2_unread_manual", None)
                changed = True
        if remove_run_fields:
            for rk in ("active_chat_v2_run_id", "active_chat_v2_run_started_at"):
                if rk in meta_d:
                    meta_d.pop(rk, None)
                    changed = True
        return changed

    # Step 2: Redis CAS 镜像 SQLite 最新已提交态
    if hasattr(r, "pipeline"):
        import random
        import time as _time
        try:
            from redis.exceptions import WatchError
        except Exception:
            WatchError = Exception  # type: ignore[assignment]
        for attempt in range(32):
            if attempt > 0:
                _time.sleep(min(0.01, 0.0005 * attempt) * (0.5 + random.random()))
            try:
                with r.pipeline() as pipe:
                    pipe.watch(conv_key)
                    raw = _decode_redis(pipe.get(conv_key))
                    row = _conv_dao.get_conversation(conversation_id)
                    if row is None or str(row.get("user_id") or "") != user_id:
                        pipe.unwatch()
                        return (False, False)
                    latest_unread, latest_manual = _extract_unread_pair(row)
                    if not raw:
                        if not restore_if_missing:
                            pipe.unwatch()
                            return (True, latest_unread)
                        restored_payload = _build_restored_payload(row)
                        pipe.multi()
                        pipe.set(conv_key, restored_payload, nx=True)
                        pipe.sadd(f"conversations:{user_id}", conversation_id)
                        pipe.execute()
                        # 二次核验：防 DELETE 复活，也防冷恢复期间并发相反写导致 Redis/SQLite 状态倒挂
                        verify_row = _conv_dao.get_conversation(conversation_id)
                        if verify_row is None or str(verify_row.get("user_id") or "") != user_id:
                            try:
                                r.delete(conv_key)
                                r.srem(f"conversations:{user_id}", conversation_id)
                            except Exception:
                                pass
                            return (False, False)
                        if _extract_unread_pair(verify_row) != (latest_unread, latest_manual):
                            continue
                        return (True, latest_unread)
                    meta_obj = json.loads(raw)
                    if not isinstance(meta_obj, dict):
                        pipe.unwatch()
                        return (True, latest_unread)
                    meta_d = cast(Dict[str, Any], meta_obj)
                    changed = _mirror_meta_dict(meta_d, latest_unread, latest_manual)
                    # 防 Redis WATCH ABA：即便 changed=False（如线程 A 读到旧态未 EXEC、线程 B 提交相反值
                    # 令 SQLite 回到原态导致 Redis 当前值恰好等于最新态），仍须对 conv_key 原样 SET
                    # 使并发 watcher 的 WATCH 失效，否则线程 A 的陈旧 EXEC 会成功并反转镜像。
                    payload_to_write = _serialize_root_meta(meta_d, conv_key) if changed else raw
                    pipe.multi()
                    pipe.set(conv_key, payload_to_write)
                    if restore_if_missing:
                        pipe.sadd(f"conversations:{user_id}", conversation_id)
                    pipe.execute()
                    # 二次核验：同时兜底 DELETE 复活与冷/热切换窗口内的并发状态推进（一次本地 SQLite 主键读）
                    verify_row = _conv_dao.get_conversation(conversation_id)
                    if verify_row is None or str(verify_row.get("user_id") or "") != user_id:
                        if restore_if_missing:
                            try:
                                r.delete(conv_key)
                                r.srem(f"conversations:{user_id}", conversation_id)
                            except Exception:
                                pass
                        return (False, False)
                    if _extract_unread_pair(verify_row) != (latest_unread, latest_manual):
                        continue
                    return (True, latest_unread)
            except WatchError:
                continue
        raise RuntimeError(f"Unread mirror busy for {conv_key}")

    # 极简无 pipeline mock 兜底
    row = _conv_dao.get_conversation(conversation_id)
    if row is None or str(row.get("user_id") or "") != user_id:
        return (False, False)
    latest_unread, latest_manual = _extract_unread_pair(row)
    raw = _decode_redis(r.get(conv_key))
    if raw:
        meta_obj = json.loads(raw)
        if isinstance(meta_obj, dict):
            meta_d = cast(Dict[str, Any], meta_obj)
            if _mirror_meta_dict(meta_d, latest_unread, latest_manual):
                r.set(conv_key, _serialize_root_meta(meta_d, conv_key))
    elif restore_if_missing:
        r.set(conv_key, _build_restored_payload(row))
    if restore_if_missing:
        try:
            r.sadd(f"conversations:{user_id}", conversation_id)
        except Exception:
            pass
    return (True, latest_unread)


def _norm_placement_opt(val: Any) -> Optional[str]:
    if isinstance(val, str):
        s = val.strip()
        return s or None
    return None


# 短生命周期 SQLite 删除墓碑：防止 SQLite 删除刚提交、Redis 根 key 清理尚未完成的时间窗内，
# 并发 placement 请求误入“遗留 Redis-only 兜底”返回虚假 200。
_RECENTLY_DELETED_SQLITE_LOCK = threading.Lock()
_RECENTLY_DELETED_SQLITE_CONVS: Dict[Tuple[str, str], float] = {}
_RECENTLY_DELETED_SQLITE_TTL_SECONDS = 30.0


def _mark_sqlite_conversation_deleted(user_id: str, conversation_id: str) -> None:
    now = _mono_time.monotonic()
    with _RECENTLY_DELETED_SQLITE_LOCK:
        if len(_RECENTLY_DELETED_SQLITE_CONVS) > 4096:
            expired = [k for k, ts in _RECENTLY_DELETED_SQLITE_CONVS.items() if now - ts > _RECENTLY_DELETED_SQLITE_TTL_SECONDS]
            for k in expired:
                _RECENTLY_DELETED_SQLITE_CONVS.pop(k, None)
        _RECENTLY_DELETED_SQLITE_CONVS[(user_id, conversation_id)] = now


def _is_recently_deleted_sqlite_conversation(user_id: str, conversation_id: str) -> bool:
    now = _mono_time.monotonic()
    key = (user_id, conversation_id)
    with _RECENTLY_DELETED_SQLITE_LOCK:
        ts = _RECENTLY_DELETED_SQLITE_CONVS.get(key)
        if ts is None:
            return False
        if now - ts > _RECENTLY_DELETED_SQLITE_TTL_SECONDS:
            _RECENTLY_DELETED_SQLITE_CONVS.pop(key, None)
            return False
        return True


def _mirror_placement_dict(
    meta_d: Dict[str, Any],
    latest_pid: Optional[str],
    latest_fid: Optional[str],
) -> bool:
    changed = False
    if latest_pid is None:
        if "flowtask_project_id" in meta_d:
            meta_d.pop("flowtask_project_id", None)
            changed = True
    elif meta_d.get("flowtask_project_id") != latest_pid:
        meta_d["flowtask_project_id"] = latest_pid
        changed = True

    eff_fid = latest_fid if latest_pid is not None else None
    if eff_fid is None:
        if "flowtask_folder_id" in meta_d:
            meta_d.pop("flowtask_folder_id", None)
            changed = True
    elif meta_d.get("flowtask_folder_id") != eff_fid:
        meta_d["flowtask_folder_id"] = eff_fid
        changed = True
    return changed


def _reconcile_placement_reverse_indices(
    r: Any,
    user_id: str,
    conversation_id: str,
    *,
    stale_pids: Iterable[Optional[str]],
    latest_pid: Optional[str],
    stale_fids: Iterable[Optional[str]],
    latest_fid: Optional[str],
) -> None:
    """尽力将 Redis 反向索引对齐到最新已提交的 (latest_pid, latest_fid)。

    SQLite 与 Redis 无跨库 2PC；调用方仅在 SQLite 已提交后调用本函数，索引更新失败仅告警降级。
    """
    for old_p in set(stale_pids):
        if old_p and old_p != latest_pid:
            try:
                remove_conversation_from_flowtask_project(r, user_id, old_p, conversation_id)
            except Exception as exc:
                logger.warning(
                    "Placement reverse-index remove project failed uid=%s cid=%s pid=%s: %s",
                    user_id, conversation_id, old_p, exc,
                )
    if latest_pid:
        try:
            add_conversation_to_flowtask_project(r, user_id, latest_pid, conversation_id)
        except Exception as exc:
            logger.warning(
                "Placement reverse-index add project failed uid=%s cid=%s pid=%s: %s",
                user_id, conversation_id, latest_pid, exc,
            )
    for old_f in set(stale_fids):
        if old_f and old_f != latest_fid:
            try:
                remove_conversation_from_flowtask_folder(r, user_id, old_f, conversation_id)
            except Exception as exc:
                logger.warning(
                    "Placement reverse-index remove folder failed uid=%s cid=%s fid=%s: %s",
                    user_id, conversation_id, old_f, exc,
                )
    if latest_fid:
        try:
            add_conversation_to_flowtask_folder(r, user_id, latest_fid, conversation_id)
        except Exception as exc:
            logger.warning(
                "Placement reverse-index add folder failed uid=%s cid=%s fid=%s: %s",
                user_id, conversation_id, latest_fid, exc,
            )


def load_conversation_placement(
    r: Any,
    user_id: str,
    conversation_id: str,
) -> Optional[Tuple[Optional[str], Optional[str]]]:
    """读取会话当前 (flowtask_project_id, flowtask_folder_id)（fail-closed）。

    SQLite 优先（权威源）；若 SQLite 存在且属于其他用户直接返回 None（严守跨账号隔离）；
    若 SQLite 行属于本用户但 meta_json 损坏或非对象，立即抛 ValueError；
    仅当 SQLite 无该会话（且非刚提交删除的 SQLite 会话）时才兼容回退读取遗留 Redis-only 根 key。
    """
    from agent.conversation_system.data import conversation as _conv_dao

    sql_status, sql_pid, sql_fid = _conv_dao.get_conversation_placement_strict(
        conversation_id, user_id
    )
    if sql_status == "ok":
        return sql_pid, sql_fid
    if sql_status == "other_user":
        return None
    if _is_recently_deleted_sqlite_conversation(user_id, conversation_id):
        return None

    conv_key = f"conversation:{user_id}:{conversation_id}"
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return None
    try:
        meta_obj = json.loads(raw)
    except Exception:
        raise ValueError("conversation_meta_unreadable")
    if not isinstance(meta_obj, dict):
        raise ValueError("conversation_meta_invalid")
    meta_d = cast(Dict[str, Any], meta_obj)
    pid = _norm_placement_opt(meta_d.get("flowtask_project_id"))
    fid = _norm_placement_opt(meta_d.get("flowtask_folder_id")) if pid is not None else None
    return pid, fid


def list_all_conversation_ids_in_flowtask_folder(
    r: Any,
    user_id: str,
    folder_id: str,
) -> List[str]:
    """联合 SQLite（含冷驱逐/缺反向索引行）与 Redis 反向索引，返回文件夹内全部候选会话 id。"""
    from agent.conversation_system.data import conversation as _conv_dao

    sql_ids = _conv_dao.list_conversation_ids_in_folder(user_id, folder_id)
    redis_ids = list_conversation_ids_in_flowtask_folder(r, user_id, folder_id)
    return sorted(set(sql_ids) | set(redis_ids))


def sync_conversation_placement(
    r: Any,
    user_id: str,
    conversation_id: str,
    *,
    has_project: bool = False,
    project_id: Optional[str] = None,
    has_folder: bool = False,
    folder_id: Optional[str] = None,
    expected_folder_id: Optional[str] = None,
    required_folder_project_id: Optional[str] = None,
) -> Optional[Tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]]:
    """以 SQLite 写事务为权威源更新 flowtask_project_id / flowtask_folder_id，随后 CAS 镜像 Redis 根 key 与反向索引。

    一致性边界说明（诚实声明）：
    - SQLite 与 Redis 是两个独立存储，不存在跨库原子事务（2PC）；
    - SQLite 写事务先提交并串行定序（同时作为 ``GET /api/conversations`` 与 ``hybrid_store`` 的权威读源）；
      若 SQLite 写失败或校验不变量失败，直接抛错，绝不触碰 Redis 根 key 或反向索引；
    - SQLite 提交后，使用 Redis ``WATCH/MULTI/EXEC`` 每次重读 SQLite 最新已提交态进行镜像
      （仅镜像已存在的 Redis 根 key，绝不把冷驱逐/已删会话复活到 Redis），再按最新已提交态对齐反向索引；
      若提交后发生瞬时 Redis 故障，仅记录告警降级，权威 SQLite 状态不受影响；
    - 遗留兼容：仅当 SQLite 中完全不存在该会话（且非他人会话）但 Redis 根 key 存在时，
      退化为仅更新该遗留 Redis 根 key 及反向索引，绝不写入/复活 SQLite 行。

    返回 ``(prev_pid, prev_fid, new_pid, new_fid, changed)``；会话不存在或不属于该用户返回 ``None``。
    """
    import random
    import time as _time
    from agent.conversation_system.data import conversation as _conv_dao

    conv_key = f"conversation:{user_id}:{conversation_id}"

    # Step 1: SQLite 写事务内权威提交（不改 updated_at、不触碰加密字段/消息）
    sql_res = _conv_dao.update_conversation_placement(
        conversation_id,
        user_id,
        has_project=has_project,
        project_id=project_id,
        has_folder=has_folder,
        folder_id=folder_id,
        expected_folder_id=expected_folder_id,
        required_folder_project_id=required_folder_project_id,
    )

    if sql_res is not None:
        prev_pid, prev_fid, new_pid, new_fid, changed = sql_res
        if changed:
            _hs.invalidate_conversation_meta_cache(conversation_id)

        # Step 2: SQLite 提交后，CAS 镜像 SQLite 最新已提交态到已存在的 Redis 根 key
        latest_pid: Optional[str] = new_pid
        latest_fid: Optional[str] = new_fid
        still_exists = True

        if hasattr(r, "pipeline"):
            mirrored = False
            for attempt in range(32):
                if attempt > 0:
                    _time.sleep(min(0.01, 0.0005 * attempt) * (0.5 + random.random()))
                try:
                    with r.pipeline() as pipe:
                        pipe.watch(conv_key)
                        raw = _decode_redis(pipe.get(conv_key))
                        sql_status, latest_pid, latest_fid = _conv_dao.get_conversation_placement_strict(
                            conversation_id, user_id
                        )
                        if sql_status != "ok":
                            pipe.unwatch()
                            still_exists = False
                            mirrored = True
                            break
                        if not raw:
                            # 冷驱逐行：不向 Redis 复活根 key
                            pipe.unwatch()
                            mirrored = True
                            break
                        meta_obj = json.loads(raw)
                        if not isinstance(meta_obj, dict):
                            pipe.unwatch()
                            mirrored = True
                            break
                        meta_d = cast(Dict[str, Any], meta_obj)
                        redis_changed = _mirror_placement_dict(meta_d, latest_pid, latest_fid)
                        if not redis_changed and not changed:
                            pipe.unwatch()
                            mirrored = True
                            break
                        # 防 Redis WATCH ABA：若本次确实改了 SQLite，即便 Redis 当前恰好相等也写一次使陈旧 watcher 失效
                        payload_to_write = _serialize_root_meta(meta_d, conv_key) if redis_changed else raw
                        pipe.multi()
                        pipe.set(conv_key, payload_to_write)
                        pipe.execute()

                        v_status, v_pid, v_fid = _conv_dao.get_conversation_placement_strict(
                            conversation_id, user_id
                        )
                        if v_status != "ok":
                            still_exists = False
                            mirrored = True
                            break
                        if (v_pid, v_fid) != (latest_pid, latest_fid):
                            latest_pid, latest_fid = v_pid, v_fid
                            continue
                        mirrored = True
                        break
                except WatchError:
                    continue
                except Exception as exc:
                    logger.warning(
                        "Placement Redis mirror failed after SQLite commit uid=%s cid=%s: %s",
                        user_id, conversation_id, exc,
                    )
                    mirrored = True
                    break
            if not mirrored:
                logger.warning(
                    "Placement Redis mirror busy after SQLite commit uid=%s cid=%s",
                    user_id, conversation_id,
                )
        else:
            try:
                sql_status, latest_pid, latest_fid = _conv_dao.get_conversation_placement_strict(
                    conversation_id, user_id
                )
                if sql_status != "ok":
                    still_exists = False
                else:
                    raw = _decode_redis(r.get(conv_key))
                    if raw:
                        meta_obj = json.loads(raw)
                        if isinstance(meta_obj, dict):
                            meta_d = cast(Dict[str, Any], meta_obj)
                            if _mirror_placement_dict(meta_d, latest_pid, latest_fid):
                                r.set(conv_key, _serialize_root_meta(meta_d, conv_key))
            except Exception as exc:
                logger.warning(
                    "Placement Redis fallback mirror failed after SQLite commit uid=%s cid=%s: %s",
                    user_id, conversation_id, exc,
                )

        # Step 3: 对齐 Redis 反向索引到最新已提交态
        if still_exists:
            _reconcile_placement_reverse_indices(
                r,
                user_id,
                conversation_id,
                stale_pids=(prev_pid, new_pid),
                latest_pid=latest_pid,
                stale_fids=(prev_fid, new_fid),
                latest_fid=latest_fid,
            )
        return (prev_pid, prev_fid, new_pid, new_fid, changed)

    # Step 4: SQLite 无行——先确认非其他用户所有、也非刚提交删除的 SQLite 会话，再兼容遗留 Redis-only 根 key（绝不复活 SQLite）
    if _is_recently_deleted_sqlite_conversation(user_id, conversation_id):
        return None
    existing_status, _, _ = _conv_dao.get_conversation_placement_strict(conversation_id, user_id)
    if existing_status == "other_user":
        return None

    norm_expected_fid = _norm_placement_opt(expected_folder_id)
    norm_req_folder_pid = _norm_placement_opt(required_folder_project_id)
    norm_pid = _norm_placement_opt(project_id)
    norm_fid = _norm_placement_opt(folder_id)

    def _compute_legacy_update(
        meta_d: Dict[str, Any],
    ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
        l_prev_pid = _norm_placement_opt(meta_d.get("flowtask_project_id"))
        l_prev_fid = _norm_placement_opt(meta_d.get("flowtask_folder_id"))
        if norm_expected_fid is not None and l_prev_fid != norm_expected_fid:
            return (l_prev_pid, l_prev_fid, l_prev_pid, l_prev_fid, False)
        l_new_pid = norm_pid if has_project else l_prev_pid
        l_new_fid = norm_fid if has_folder else l_prev_fid
        if l_new_pid != l_prev_pid and not has_folder:
            l_new_fid = None
        if l_new_pid is None:
            if has_folder and l_new_fid is not None:
                raise ValueError("folder_requires_project")
            l_new_fid = None
        if l_new_fid is not None and norm_req_folder_pid is not None and l_new_pid != norm_req_folder_pid:
            raise ValueError("folder_project_mismatch")
        l_changed = _mirror_placement_dict(meta_d, l_new_pid, l_new_fid)
        return (l_prev_pid, l_prev_fid, l_new_pid, l_new_fid, l_changed)

    if hasattr(r, "pipeline"):
        for attempt in range(32):
            if attempt > 0:
                _time.sleep(min(0.01, 0.0005 * attempt) * (0.5 + random.random()))
            try:
                with r.pipeline() as pipe:
                    pipe.watch(conv_key)
                    raw = _decode_redis(pipe.get(conv_key))
                    if not raw:
                        pipe.unwatch()
                        return None
                    try:
                        meta_obj = json.loads(raw)
                    except Exception:
                        pipe.unwatch()
                        raise ValueError("conversation_meta_unreadable")
                    if not isinstance(meta_obj, dict):
                        pipe.unwatch()
                        raise ValueError("conversation_meta_invalid")
                    meta_d = cast(Dict[str, Any], meta_obj)
                    l_prev_pid, l_prev_fid, l_new_pid, l_new_fid, l_changed = _compute_legacy_update(meta_d)
                    if l_changed:
                        pipe.multi()
                        pipe.set(conv_key, _serialize_root_meta(meta_d, conv_key))
                        pipe.execute()
                    else:
                        pipe.unwatch()
                    _reconcile_placement_reverse_indices(
                        r,
                        user_id,
                        conversation_id,
                        stale_pids=(l_prev_pid,),
                        latest_pid=l_new_pid,
                        stale_fids=(l_prev_fid,),
                        latest_fid=l_new_fid,
                    )
                    return (l_prev_pid, l_prev_fid, l_new_pid, l_new_fid, l_changed)
            except WatchError:
                continue
        raise RuntimeError(f"Legacy placement update busy for {conv_key}")

    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return None
    try:
        meta_obj = json.loads(raw)
    except Exception:
        raise ValueError("conversation_meta_unreadable")
    if not isinstance(meta_obj, dict):
        raise ValueError("conversation_meta_invalid")
    meta_d = cast(Dict[str, Any], meta_obj)
    l_prev_pid, l_prev_fid, l_new_pid, l_new_fid, l_changed = _compute_legacy_update(meta_d)
    if l_changed:
        r.set(conv_key, _serialize_root_meta(meta_d, conv_key))
    _reconcile_placement_reverse_indices(
        r,
        user_id,
        conversation_id,
        stale_pids=(l_prev_pid,),
        latest_pid=l_new_pid,
        stale_fids=(l_prev_fid,),
        latest_fid=l_new_fid,
    )
    return (l_prev_pid, l_prev_fid, l_new_pid, l_new_fid, l_changed)


def _delete_conversation_redis_keys_only(
    r: Any,
    user_id: str,
    conversation_id: str,
    *,
    include_root: bool = True,
) -> int:
    """仅清理 Redis 侧会话根键及已知 message/compaction 子键（不再二次触碰 SQLite）。"""
    conv_key = f"conversation:{user_id}:{conversation_id}"
    msg_order_k = message_order_key(user_id, conversation_id)
    comp_order_k = compaction_order_key(user_id, conversation_id)

    keys_to_delete: List[str] = []
    try:
        comp_ids: List[Any] = r.lrange(comp_order_k, 0, -1) or []
        for raw_cid in comp_ids:
            cid_s = _decode_redis(raw_cid) or ""
            if cid_s:
                keys_to_delete.append(compaction_data_key(user_id, conversation_id, cid_s))
    except Exception:
        pass
    try:
        legacy_mids: List[Any] = r.lrange(msg_order_k, 0, -1) or []
        for raw_mid in legacy_mids:
            mid_s = _decode_redis(raw_mid) or ""
            if mid_s:
                keys_to_delete.append(message_data_key(user_id, conversation_id, mid_s))
    except Exception:
        pass
    keys_to_delete.extend((msg_order_k, comp_order_k))
    if include_root:
        keys_to_delete.append(conv_key)

    deleted = 0
    for start in range(0, len(keys_to_delete), 500):
        chunk = keys_to_delete[start : start + 500]
        try:
            res = r.delete(*chunk)
            if isinstance(res, int):
                deleted += res
        except Exception:
            for k in chunk:
                try:
                    if r.delete(k):
                        deleted += 1
                except Exception:
                    pass
    return deleted


def delete_conversation_in_folder(
    r: Any,
    user_id: str,
    conversation_id: str,
    expected_folder_id: str,
    *,
    fallback_project_id: Optional[str] = None,
) -> str:
    """条件式原子硬删除文件夹内会话（消除 load_conversation_placement -> delete 间 TOCTOU）。

    一致性边界（诚实声明）：
    - SQLite 侧：单条 ``BEGIN IMMEDIATE`` 事务内持写锁核验 ``flowtask_folder_id == expected_folder_id``
      并执行级联删除（与 ``update_conversation_placement`` 串行化）。若期间会话已被并发移出该文件夹，
      直接返回 ``"moved"``，绝不删除 SQLite 或 Redis 根 key；若 ``meta_json`` 损坏/非对象，fail-closed
      回滚并抛出 ``ValueError``，绝不盲删；若 SQLite 写失败，绝不触碰 Redis。
    - SQLite 删除提交后：在 ``after_commit`` 中登记短周期删除墓碑（防清理窗口内并发 placement 误入
      遗留 Redis-only 路径返回虚假 200），随后尽力清理 hybrid_store 缓存、Redis 根/子键与反向索引
      （SQLite 与 Redis 无跨库 2PC，提交后瞬时 Redis 清理失败仅告警降级）。
    - 遗留 Redis-only 会话（SQLite 无行且非他人所有）：通过 Redis ``WATCH/MULTI/EXEC`` CAS 核验
      ``flowtask_folder_id == expected_folder_id`` 后原子删除根 key，并发移出触发 ``WatchError`` 重试并
      安全返回 ``"moved"``。

    返回 ``"deleted"`` | ``"moved"`` | ``"not_found"``。
    """
    import random
    import time as _time
    from agent.conversation_system.data import conversation as _conv_dao

    norm_expected_fid = _norm_placement_opt(expected_folder_id)
    if norm_expected_fid is None:
        raise ValueError("expected_folder_id must be a non-empty string")

    # Step 1: SQLite IMMEDIATE 事务内原子条件删除
    with transaction(immediate=True):
        status, curr_pid, _curr_fid, msg_ids, comp_ids = _conv_dao.delete_conversation_if_in_folder(
            conversation_id, user_id, norm_expected_fid
        )
        if status == "deleted":
            after_commit(lambda: _mark_sqlite_conversation_deleted(user_id, conversation_id))

    if status == "other_user":
        return "not_found"

    if status == "moved":
        try:
            remove_conversation_from_flowtask_folder(r, user_id, norm_expected_fid, conversation_id)
        except Exception as exc:
            logger.warning(
                "Stale folder index cleanup failed after moved check uid=%s fid=%s cid=%s: %s",
                user_id, norm_expected_fid, conversation_id, exc,
            )
        return "moved"

    if status == "deleted":
        # SQLite 已原子提交删除；尽力清理 hybrid_store 缓存、Redis 根/子键与反向索引
        _hs.cleanup_deleted_conversation_caches(
            conversation_id, user_id, msg_ids=msg_ids, comp_ids=comp_ids
        )
        try:
            _delete_conversation_redis_keys_only(r, user_id, conversation_id, include_root=True)
            r.srem(f"conversations:{user_id}", conversation_id)
            eff_pid = curr_pid or _norm_placement_opt(fallback_project_id)
            if eff_pid:
                remove_conversation_from_flowtask_project(r, user_id, eff_pid, conversation_id)
            remove_conversation_from_flowtask_folder(r, user_id, norm_expected_fid, conversation_id)
        except Exception as exc:
            logger.warning(
                "Folder hard-delete Redis cleanup failed after SQLite commit uid=%s fid=%s cid=%s: %s",
                user_id, norm_expected_fid, conversation_id, exc,
            )
        return "deleted"

    # Step 2: SQLite 无该行——若非刚删除的 SQLite 会话，则对遗留 Redis-only 会话执行 WATCH/MULTI/EXEC CAS 条件删除
    if _is_recently_deleted_sqlite_conversation(user_id, conversation_id):
        return "not_found"

    conv_key = f"conversation:{user_id}:{conversation_id}"
    if hasattr(r, "pipeline"):
        for attempt in range(32):
            if attempt > 0:
                _time.sleep(min(0.01, 0.0005 * attempt) * (0.5 + random.random()))
            try:
                with r.pipeline() as pipe:
                    pipe.watch(conv_key)
                    raw = _decode_redis(pipe.get(conv_key))
                    if not raw:
                        pipe.unwatch()
                        try:
                            remove_conversation_from_flowtask_folder(r, user_id, norm_expected_fid, conversation_id)
                        except Exception:
                            pass
                        return "not_found"
                    try:
                        meta_obj = json.loads(raw)
                    except Exception:
                        pipe.unwatch()
                        raise ValueError("conversation_meta_unreadable")
                    if not isinstance(meta_obj, dict):
                        pipe.unwatch()
                        raise ValueError("conversation_meta_invalid")
                    meta_d = cast(Dict[str, Any], meta_obj)
                    l_pid = _norm_placement_opt(meta_d.get("flowtask_project_id"))
                    l_fid = _norm_placement_opt(meta_d.get("flowtask_folder_id"))
                    if l_fid != norm_expected_fid:
                        pipe.unwatch()
                        try:
                            remove_conversation_from_flowtask_folder(r, user_id, norm_expected_fid, conversation_id)
                        except Exception:
                            pass
                        return "moved"
                    pipe.multi()
                    pipe.delete(conv_key)
                    pipe.srem(f"conversations:{user_id}", conversation_id)
                    pipe.execute()

                try:
                    _delete_conversation_redis_keys_only(r, user_id, conversation_id, include_root=False)
                    eff_pid = l_pid or _norm_placement_opt(fallback_project_id)
                    if eff_pid:
                        remove_conversation_from_flowtask_project(r, user_id, eff_pid, conversation_id)
                    remove_conversation_from_flowtask_folder(r, user_id, norm_expected_fid, conversation_id)
                except Exception as exc:
                    logger.warning(
                        "Legacy folder hard-delete subkey cleanup failed uid=%s fid=%s cid=%s: %s",
                        user_id, norm_expected_fid, conversation_id, exc,
                    )
                return "deleted"
            except WatchError:
                continue
        raise RuntimeError(f"Legacy folder hard-delete busy for {conv_key}")

    # 无 pipeline 的极简 mock 兜底
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return "not_found"
    try:
        meta_obj = json.loads(raw)
    except Exception:
        raise ValueError("conversation_meta_unreadable")
    if not isinstance(meta_obj, dict):
        raise ValueError("conversation_meta_invalid")
    meta_d = cast(Dict[str, Any], meta_obj)
    l_pid = _norm_placement_opt(meta_d.get("flowtask_project_id"))
    l_fid = _norm_placement_opt(meta_d.get("flowtask_folder_id"))
    if l_fid != norm_expected_fid:
        return "moved"
    _delete_conversation_redis_keys_only(r, user_id, conversation_id, include_root=True)
    r.srem(f"conversations:{user_id}", conversation_id)
    eff_pid = l_pid or _norm_placement_opt(fallback_project_id)
    if eff_pid:
        remove_conversation_from_flowtask_project(r, user_id, eff_pid, conversation_id)
    remove_conversation_from_flowtask_folder(r, user_id, norm_expected_fid, conversation_id)
    return "deleted"


def append_conversation_attachment_to_root_meta(
    r: Any,
    conv_key: str,
    *,
    url: str,
    filename: str,
    source: str,
    mime_type: Optional[str] = None,
    size_bytes: Optional[int] = None,
    created_at: Optional[str] = None,
) -> bool:
    """把一条附件立即 append 进 Redis 根 meta（读基线 + append + 写回），不等 run 收尾的窄 patch。

    背景：``on_tool_result`` 对 ``session.meta["attachments"]`` 的 append 只改内存
    ——工具步收尾（``_prepare_step`` 之后的 ``on_step_end``）与 run 收尾的手术写都只
    patch 白名单字段（``updated_at`` / usage 等），不含 ``attachments``；本步之后只要
    还有下一步（几乎总有——模型上传完常再确认一句），下一步顶 ``_prepare_step`` 的
    ``_refresh_meta_from_database`` 会用 Redis 里的旧 ``attachments`` 整字段覆盖回内存，
    把刚 append 的这条**悄悄冲掉**（本函数即为该 bug 的修复：2026-09-11 排查 colmap4d
    交付包链接未生成附件卡片，定位到这条链路——工具结果 ok/success 判定本身没问题，
    问题是 append 从未落过 Redis）。

    套用与 ``patch_conversation_root_meta`` 相同的"读根 key 基线 + 立刻写回根 key"
    套路，让 append 在工具结果落地的当下就成为 Redis 上的事实，后续任何刷新读到的
    都已经是含新附件的版本。去重按 URL（``_append_conversation_attachment`` 语义）。

    返回是否找到并写入了根 key（key 不存在/解析失败 → False；写入本身对空 url 静默
    跳过，与 ``_append_conversation_attachment`` 一致，此时同样返回 False）。
    """
    if not (url or "").strip():
        return False
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return False
    user_id, conversation_id = parsed
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return False
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(meta, dict):
        return False
    meta = cast(Dict[str, Any], meta)
    # 延迟导入：message_normalize 模块级 import agent.tools.executor_routing →
    # agent.tools（package __init__）→ agent.tools.navigation 又 import 本模块的
    # patch_conversation_root_meta，顶层 import 会成环；函数内导入避开。
    from agent.conversation_system.message_normalize import _append_conversation_attachment  # pyright: ignore[reportPrivateUsage]
    _append_conversation_attachment(
        meta, url=url, filename=filename, mime_type=mime_type,
        size_bytes=size_bytes, source=source, created_at=created_at,
    )
    r.set(conv_key, _serialize_root_meta(meta, conv_key))
    _hs_double_write_conv(user_id, conversation_id, meta)
    return True


#: 布局字段对（值与 seq 同生共死，任何合并/剔除都必须整对处理）。
#:
#: 这两个字段的唯一真相是会话根 key：HTTP 端点 ``POST /api/conversations/{cid}/cowriter_layout``
#: 与 run 内 agent 工具（``llm_system.cowriter_layout.apply_*``）都在改动发生的当下经
#: ``patch_conversation_root_meta`` 直接落根 key，谁后写谁赢。故 run 收尾的整体 meta 回写必须
#: 把这一对整对剔除（见 flops_runner），别拿 ``session.meta`` 里的内存投影去盖根 key。
LAYOUT_META_FIELDS = ("cowriter_layout", "cowriter_layout_seq")


def append_compaction_record_and_set_active(
    r: Any,
    conv_key: str,
    *,
    record: Dict[str, Any],
    prune_above_exclusive_end: int,
    new_active_id: Optional[str],
) -> bool:
    """
    增量追加一条 compaction 归档（compaction:{...} key + RPUSH compaction_order）；
    同时 prune 掉 covers_exclusive_end > prune_above_exclusive_end 的更激进归档；
    最后更新根 meta 的 active_context_summary_id。

    **不写** message:* / message_order，避免与并发主请求互相覆盖造成消息丢失。
    返回是否成功写入。
    """
    parsed = parse_conversation_key(conv_key)
    if not parsed:
        return False
    user_id, conversation_id = parsed
    if not isinstance(record, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 公共入口防御，调用方未必遵守声明类型
        return False
    cid = record.get("id")
    if not isinstance(cid, str) or not cid:
        return False
    raw = _decode_redis(r.get(conv_key))
    if not raw:
        return False
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(meta, dict):
        return False
    meta = cast(Dict[str, Any], meta)

    order_k = compaction_order_key(user_id, conversation_id)
    prune_ids: List[str] = []
    cids_raw: List[Any] = r.lrange(order_k, 0, -1) or []
    for x in cids_raw:
        old_cid = _decode_redis(x) or ""
        if not old_cid:
            continue
        ck = compaction_data_key(user_id, conversation_id, old_cid)
        cb = _decode_redis(r.get(ck))
        if not cb:
            continue
        try:
            old_rec = json.loads(cb)
        except json.JSONDecodeError:
            continue
        if isinstance(old_rec, dict):
            old_rec = cast(Dict[str, Any], old_rec)
            ee = old_rec.get("covers_exclusive_end")
        else:
            ee = None
        if isinstance(ee, int) and ee > prune_above_exclusive_end:
            prune_ids.append(old_cid)

    pipe = r.pipeline(transaction=True)
    new_ck = compaction_data_key(user_id, conversation_id, cid)
    pipe.set(new_ck, json.dumps(record, ensure_ascii=False))
    pipe.rpush(order_k, cid)
    for old_cid in prune_ids:
        pipe.lrem(order_k, 0, old_cid)
        pipe.delete(compaction_data_key(user_id, conversation_id, old_cid))
    meta["active_context_summary_id"] = new_active_id
    pipe.set(conv_key, _serialize_root_meta(meta, conv_key))
    pipe.execute()
    # SQLite dual-write: new compaction + updated conv meta. Prunes are
    # NOT mirrored to SQLite this round — old comps stay as harmless
    # historical rows (covered by FK CASCADE when the conv is deleted).
    _hs_double_write_comp(conversation_id, record)
    _hs_double_write_conv(user_id, conversation_id, meta)
    return True
def apply_flowdoc_auth_meta(
    redis_client: Any, conv_key: str, conversation: Dict[str, Any], auth_header: str,
    *, log: Optional[logging.Logger] = None, log_prefix: str = "",
) -> None:
    """[已废弃 · 空实现] FlowDoc 认证不再走「登录凭证快照进会话 meta」这套复杂机制——
    改为工具调用时按 user_id 实时查库（见 helpers/flowdoc_gate._get_flowdoc_config /
    _flowdoc_token_for_user），凭证与对话彻底解耦，子对话/后台 run 只要有 user_id 即可认证。

    保留空实现仅为兼容 server.py 现存 import/调用点（避免 ImportError 崩热重载）；调用点与
    老对话里已写入的 flowdoc_auth_header 字段是无害残留，可在后续清理。**本函数不再写任何 meta。**"""
    return


def apply_client_context_meta(
    redis_client: Any, conv_key: str, conversation: Dict[str, Any], raw_client_ctx: Any,
    *, log: Optional[logging.Logger] = None, log_prefix: str = "",
) -> None:
    """宿主上下文（FlowDoc CoWriter / FlopsWeb 手动 CoWriter）落进会话 meta，进入 system
    运行时简报。空 dict = 显式清除。

    CoWriter 每轮都带 → 原先无条件 save_merged_conversation 全量重写（加密大会话 ~3s+）。
    meta-only patch 自带 change-guard：值未变（CoWriter 常态）整次跳过写。"""
    if raw_client_ctx is None:
        return
    from agent.llm_system.prompts import normalize_client_context_payload

    if isinstance(raw_client_ctx, dict):
        raw_client_ctx = cast(Dict[str, Any], raw_client_ctx)
        if len(raw_client_ctx) == 0:
            conversation.pop("client_context", None)  # in-memory：本请求 system 简报用
            patch_conversation_root_meta(redis_client, conv_key, remove_fields=["client_context"])
        else:
            norm = normalize_client_context_payload(raw_client_ctx)
            if norm:
                conversation["client_context"] = norm
                patch_conversation_root_meta(redis_client, conv_key, {"client_context": norm})
            elif log is not None:
                log.warning(f"{log_prefix}client_context 无效，已忽略")
    elif log is not None:
        log.warning(f"{log_prefix}client_context 类型无效，已忽略")
