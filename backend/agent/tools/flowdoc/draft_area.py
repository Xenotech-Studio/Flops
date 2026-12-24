"""FlowDoc 对话级独立草稿区域（/tmp/session-drafts-<sessionid>/）。

核心契约：
- 逻辑路径位于用户 FlowDoc 根目录下：`/tmp/session-drafts-<sessionid>/`（非 OS `/tmp`）。
- 面向用户展示名：「对话草稿箱」；按稳定 `conversation_id` 绑定。
- 按需创建、同会话并发幂等（进程内 asyncio.Lock + Redis 分布式锁）、跨轮保留。
- 当前对话稳定入口：`@drafts`（别名解析）与 `doc_get_draft_area` 工具。
- 权限隔离（防绕过，默认拒绝）：
  - 当前对话：可自主读写自己草稿区内的文档/子目录；不可删/移/改名 `/tmp` 或自身草稿根容器。
  - 其他对话：仅当当前对话持有对目标对话**完整正文**的有效读取授权时才可见且**严格只读**；
    明文自有对话沿用既有正文免授权可读语义（仍只读）；仅标题授权、仅单条/单轮引用
    （`conversation_message`）、已删除/跨用户/加密无钥/撤权或轮换密钥均立即拒绝。
  - 覆盖树枚举、搜索（含缓存结果过滤）、直接按 ID 访问（含 subdoc / flowbase / sync）、
    附件转存（目标 doc 与 `DOC_ATTACHMENTS/<src_doc_id>/` 源链接）与 read-gate 缓存。
"""
from __future__ import annotations

import asyncio
import base64
from collections import defaultdict
from dataclasses import dataclass
import logging
import re
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Literal, Optional, Set, Tuple, cast
from urllib.parse import unquote, urlparse

from agent.conversation_system import conversation_grants as _grants
from agent.conversation_system import conversation_refs as _refs
from agent.conversation_system.data import conversation as _conversation_data
from agent.conversation_system.data.hybrid_store import get_conv_messages
from agent.crypto_system.crypto_context import get_active_kconv
from agent.tools.flowdoc.client import (
    create_tree_item,
    delete_item,
    get_item,
    get_tree,
    update_tree_item,
)
from infra import redis_clients

logger = logging.getLogger(__name__)

DRAFT_ROOT_FOLDER_NAME = "tmp"
DRAFT_ROOT_DISPLAY_NAME = "对话草稿箱"
SESSION_DRAFT_PREFIX = "session-drafts-"
DRAFT_ALIAS = "@drafts"

SYSTEM_ROLE_DRAFTS_ROOT = "session_drafts_root"
SYSTEM_ROLE_SESSION_DRAFT_AREA = "session_draft_area"

_COOPERATE_INBOX_FOLDER_ID = "__flowdoc_coop_inbox__"
_DRAFT_FOLDER_CACHE_PREFIX = "flowdoc_session_draft_folder"
_DRAFT_LOCK_PREFIX = "flowdoc_session_draft_lock"
_DRAFT_LOCK_TTL_MS = 15_000
_DRAFT_LOCK_WAIT_SEC = 10.0

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,128}$")
_DOC_ATTACHMENTS_KEY_RE = re.compile(r"(?:^|/)DOC_ATTACHMENTS/([^/]+)/", re.IGNORECASE)

_LOCAL_USER_LOCKS: Dict[str, asyncio.Lock] = {}

_LUA_RELEASE_LOCK = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)

AccessMode = Literal["read", "write"]


class DraftAreaError(Exception):
    """草稿区域解析、创建或权限校验失败（必须 fail-closed，禁止静默回退用户根目录）。"""

    def __init__(self, message: str, *, code: str = "draft_area_error") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _local_lock_for_user(user_id: str) -> asyncio.Lock:
    key = (user_id or "").strip() or "__anon__"
    lock = _LOCAL_USER_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LOCAL_USER_LOCKS[key] = lock
    return lock


def _normalize_session_id(session_id: Optional[str]) -> str:
    sid = str(session_id or "").strip()
    if not sid or not _SAFE_SESSION_ID_RE.match(sid) or ".." in sid:
        return ""
    return sid


def session_draft_folder_name(session_id: str) -> str:
    sid = _normalize_session_id(session_id)
    if not sid:
        raise DraftAreaError("无效的对话 session_id，无法绑定草稿区域", code="invalid_session_id")
    return f"{SESSION_DRAFT_PREFIX}{sid}"


def session_draft_logical_path(session_id: str) -> str:
    return f"/{DRAFT_ROOT_FOLDER_NAME}/{session_draft_folder_name(session_id)}/"


def is_draft_alias(raw: Optional[str], current_session_id: Optional[str] = None) -> bool:
    """判断传入的 parent_id / root_id 是否指代当前对话草稿入口（`@drafts` 或本会话逻辑路径）。"""
    val = str(raw or "").strip()
    if not val:
        return False
    low = val.lower().rstrip("/")
    if low == DRAFT_ALIAS:
        return True
    sid = _normalize_session_id(current_session_id)
    if sid:
        logical = f"/{DRAFT_ROOT_FOLDER_NAME}/{SESSION_DRAFT_PREFIX}{sid}"
        if val.rstrip("/") == logical or val.lstrip("/").rstrip("/") == logical.lstrip("/"):
            return True
    return False


def _extract_logical_session_path(raw: Optional[str]) -> Optional[str]:
    """若调用方传入类似 `/tmp/session-drafts-<sid>` 的逻辑路径，提取 `<sid>`。"""
    val = str(raw or "").strip().rstrip("/")
    if not val:
        return None
    norm = val[1:] if val.startswith("/") else val
    prefix = f"{DRAFT_ROOT_FOLDER_NAME}/{SESSION_DRAFT_PREFIX}"
    if norm.startswith(prefix):
        rest = norm[len(prefix):]
        if "/" not in rest and _normalize_session_id(rest):
            return rest
    return None


def _draft_folder_cache_key(user_id: str, session_id: str) -> str:
    return f"{_DRAFT_FOLDER_CACHE_PREFIX}:{user_id}:{session_id}"


def _read_cached_draft_folder_id(user_id: str, session_id: str) -> Optional[str]:
    r = redis_clients.redis_client_user
    if not r or not user_id or not session_id:
        return None
    try:
        raw = r.get(_draft_folder_cache_key(user_id, session_id))
    except Exception:
        return None
    if raw is None:
        return None
    val = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    val = val.strip()
    return val or None


def _write_cached_draft_folder_id(user_id: str, session_id: str, folder_id: str) -> None:
    r = redis_clients.redis_client_user
    if not r or not user_id or not session_id or not folder_id:
        return
    try:
        r.set(_draft_folder_cache_key(user_id, session_id), folder_id)
    except Exception:
        pass


def _clear_cached_draft_folder_id(user_id: str, session_id: str) -> None:
    r = redis_clients.redis_client_user
    if not r or not user_id or not session_id:
        return
    try:
        r.delete(_draft_folder_cache_key(user_id, session_id))
    except Exception:
        pass


async def _acquire_distributed_lock(user_id: str) -> Optional[Tuple[str, str]]:
    r = redis_clients.redis_client_user
    if not r or not user_id:
        return None
    lock_key = f"{_DRAFT_LOCK_PREFIX}:{user_id}"
    token = uuid.uuid4().hex
    deadline = time.monotonic() + _DRAFT_LOCK_WAIT_SEC
    while True:
        try:
            acquired = bool(r.set(lock_key, token, nx=True, px=_DRAFT_LOCK_TTL_MS))
        except Exception:
            return None
        if acquired:
            return (lock_key, token)
        if time.monotonic() >= deadline:
            raise DraftAreaError("草稿区域正在并发初始化，请稍后重试", code="draft_lock_timeout")
        await asyncio.sleep(0.05)


def _release_distributed_lock(handle: Optional[Tuple[str, str]]) -> None:
    if handle is None:
        return
    r = redis_clients.redis_client_user
    if not r:
        return
    lock_key, token = handle
    try:
        eval_fn = getattr(r, "eval", None)
        if callable(eval_fn):
            eval_fn(_LUA_RELEASE_LOCK, 1, lock_key, token)
        else:
            cur = r.get(lock_key)
            cur_s = cur.decode("utf-8", "replace") if isinstance(cur, (bytes, bytearray)) else str(cur or "")
            if cur_s == token:
                r.delete(lock_key)
    except Exception:
        pass


def _node_meta(node: Dict[str, Any]) -> Dict[str, Any]:
    raw = node.get("meta")
    return cast(Dict[str, Any], raw) if isinstance(raw, dict) else {}


def _is_drafts_root_candidate(node: Dict[str, Any], user_root_id: Optional[str]) -> bool:
    if str(node.get("type") or "") != "folder":
        return False
    pid = node.get("parentId")
    pid_s = str(pid) if pid not in (None, "") else ""
    if user_root_id and pid_s != user_root_id:
        return False
    meta = _node_meta(node)
    if str(meta.get("systemRole") or "") == SYSTEM_ROLE_DRAFTS_ROOT:
        return True
    return str(node.get("name") or "").strip() == DRAFT_ROOT_FOLDER_NAME


def _parse_session_draft_folder(node: Dict[str, Any]) -> Tuple[Optional[str], bool]:
    """解析 session 草稿文件夹绑定。返回 `(session_id, is_conflicting)`。

    同时检查 `name` (`session-drafts-<sid>`) 与 `meta.sessionId`：
    若两者均存在但不一致，标记 `is_conflicting=True` 以 fail-closed 拒绝所有会话。
    """
    if str(node.get("type") or "") != "folder":
        return None, False
    name = str(node.get("name") or "").strip()
    meta = _node_meta(node)

    name_sid: Optional[str] = None
    if name.startswith(SESSION_DRAFT_PREFIX):
        cand = name[len(SESSION_DRAFT_PREFIX):].strip()
        if _normalize_session_id(cand):
            name_sid = cand

    meta_sid: Optional[str] = None
    raw_meta_sid = meta.get("sessionId")
    if isinstance(raw_meta_sid, str) and raw_meta_sid.strip():
        cand_m = raw_meta_sid.strip()
        if _normalize_session_id(cand_m):
            meta_sid = cand_m
        else:
            return None, True

    is_role_marked = str(meta.get("systemRole") or "") == SYSTEM_ROLE_SESSION_DRAFT_AREA
    if name_sid and meta_sid and name_sid != meta_sid:
        return None, True
    sid = meta_sid or name_sid
    if sid:
        return sid, False
    if is_role_marked:
        return None, True
    return None, False


def _pick_canonical_folder(
    nodes: List[Dict[str, Any]], *, prefer_role: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    if not nodes:
        return None

    def _sort_key(n: Dict[str, Any]) -> Tuple[int, float, str]:
        role_match = 0
        if prefer_role:
            role_match = 0 if str(_node_meta(n).get("systemRole") or "") == prefer_role else 1
        raw_ca = n.get("createdAt")
        ca = float(raw_ca) if isinstance(raw_ca, (int, float)) else float("inf")
        return (role_match, ca, str(n.get("id") or ""))

    return min(nodes, key=_sort_key)


@dataclass
class DraftTreeIndex:
    """单次请求内对 FlowDoc 扁平树建立的草稿区归属索引。"""

    by_id: Dict[str, Dict[str, Any]]
    user_root_id: Optional[str]
    tmp_root_ids: Set[str]
    primary_tmp_root_id: Optional[str]
    session_folder_ids_by_session: Dict[str, List[str]]
    primary_session_folder_by_session: Dict[str, str]
    session_folder_owner: Dict[str, str]
    # 节点 ID -> 归属的 session_id（包含 session 草稿文件夹自身及其全部后代/subdoc）
    node_owner_session: Dict[str, str]
    # 位于 /tmp 下但归属冲突或无法识别归属的节点（一律 fail-closed 拒绝）
    ambiguous_draft_node_ids: Set[str]
    # FlowBase base_id -> tree node id
    flowbase_node_by_base_id: Dict[str, str]

    def owner_of_node(self, node_id: str) -> Optional[str]:
        return self.node_owner_session.get(str(node_id).strip())

    def is_ambiguous(self, node_id: str) -> bool:
        return str(node_id).strip() in self.ambiguous_draft_node_ids

    def is_tmp_root(self, node_id: str) -> bool:
        return str(node_id).strip() in self.tmp_root_ids

    def is_session_container(self, node_id: str) -> bool:
        return str(node_id).strip() in self.session_folder_owner

    def is_draft_system_container(self, node_id: str) -> bool:
        nid = str(node_id).strip()
        return nid in self.tmp_root_ids or nid in self.session_folder_owner or nid in self.ambiguous_draft_node_ids

    def is_in_any_draft_area(self, node_id: str) -> bool:
        nid = str(node_id).strip()
        return (
            nid in self.tmp_root_ids
            or nid in self.node_owner_session
            or nid in self.ambiguous_draft_node_ids
        )


def classify_draft_tree(flat: List[Any]) -> DraftTreeIndex:
    """扫描 FlowDoc 扁平树，计算 `/tmp`、全部 `session-drafts-<sid>` 及其后代归属。"""
    by_id: Dict[str, Dict[str, Any]] = {}
    children_of: Dict[str, Set[str]] = defaultdict(set)
    flowbase_node_by_base_id: Dict[str, str] = {}

    for raw in flat:
        if not isinstance(raw, dict):
            continue
        node = cast(Dict[str, Any], raw)
        nid_raw = node.get("id")
        if nid_raw is None or str(nid_raw).strip() == "":
            continue
        nid = str(nid_raw).strip()
        by_id[nid] = node

    for nid, node in by_id.items():
        p = node.get("parentId")
        if p not in (None, ""):
            children_of[str(p).strip()].add(nid)
        raw_children = node.get("children")
        if isinstance(raw_children, list):
            for c in cast(List[Any], raw_children):
                if c not in (None, ""):
                    children_of[nid].add(str(c).strip())
        meta = _node_meta(node)
        subdoc_of = meta.get("subdocOf")
        if isinstance(subdoc_of, str) and subdoc_of.strip():
            children_of[subdoc_of.strip()].add(nid)
        raw_subdocs = meta.get("subdocs")
        if isinstance(raw_subdocs, list):
            for sd in cast(List[Any], raw_subdocs):
                if isinstance(sd, dict):
                    sd_id = cast(Dict[str, Any], sd).get("id")
                    if sd_id not in (None, ""):
                        children_of[nid].add(str(sd_id).strip())
        if str(node.get("type") or "") == "flowbase":
            bid = str(meta.get("base_id") or "").strip()
            if bid:
                flowbase_node_by_base_id[bid] = nid
            flowbase_node_by_base_id[nid] = nid

    # 找用户根文件夹（parentId 为空、type=folder、排除协作收件箱占位）
    root_candidates: List[Dict[str, Any]] = [
        n
        for nid, n in by_id.items()
        if nid != _COOPERATE_INBOX_FOLDER_ID
        and str(n.get("type") or "") == "folder"
        and n.get("parentId") in (None, "")
    ]
    user_root = _pick_canonical_folder(root_candidates)
    user_root_id = str(user_root["id"]).strip() if user_root else None

    tmp_candidates = [
        n for n in by_id.values() if _is_drafts_root_candidate(n, user_root_id)
    ]
    tmp_root_ids: Set[str] = {str(n["id"]).strip() for n in tmp_candidates}
    primary_tmp = _pick_canonical_folder(tmp_candidates, prefer_role=SYSTEM_ROLE_DRAFTS_ROOT)
    primary_tmp_root_id = str(primary_tmp["id"]).strip() if primary_tmp else None

    session_folder_ids_by_session: Dict[str, List[str]] = defaultdict(list)
    session_folder_owner: Dict[str, str] = {}
    node_owner_session: Dict[str, str] = {}
    ambiguous_draft_node_ids: Set[str] = set()

    def _collect_subtree(start_id: str) -> Set[str]:
        visited: Set[str] = {start_id}
        stack: List[str] = list(children_of.get(start_id, ()))
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            stack.extend(children_of.get(cur, ()))
        return visited

    # 遍历所有 /tmp 下的直接子节点
    for tmp_id in tmp_root_ids:
        for child_id in children_of.get(tmp_id, ()):
            child = by_id.get(child_id)
            if child is None:
                ambiguous_draft_node_ids.add(child_id)
                continue
            sid, conflict = _parse_session_draft_folder(child)
            if conflict or not sid:
                # /tmp 下存在未按契约命名/冲突的节点：全部标为 ambiguous，fail-closed
                ambiguous_draft_node_ids.update(_collect_subtree(child_id))
                continue
            session_folder_ids_by_session[sid].append(child_id)
            session_folder_owner[child_id] = sid
            for desc_id in _collect_subtree(child_id):
                prev = node_owner_session.get(desc_id)
                if prev is not None and prev != sid:
                    ambiguous_draft_node_ids.add(desc_id)
                else:
                    node_owner_session[desc_id] = sid

    # 额外防御：任何标有 systemRole=session_draft_area 但意外挂在非 /tmp 处的文件夹同样收拢识别
    for nid, node in by_id.items():
        if nid in session_folder_owner or nid in tmp_root_ids or nid in ambiguous_draft_node_ids:
            continue
        meta = _node_meta(node)
        if str(meta.get("systemRole") or "") == SYSTEM_ROLE_SESSION_DRAFT_AREA:
            sid, conflict = _parse_session_draft_folder(node)
            if conflict or not sid:
                ambiguous_draft_node_ids.update(_collect_subtree(nid))
            else:
                session_folder_ids_by_session[sid].append(nid)
                session_folder_owner[nid] = sid
                for desc_id in _collect_subtree(nid):
                    prev = node_owner_session.get(desc_id)
                    if prev is not None and prev != sid:
                        ambiguous_draft_node_ids.add(desc_id)
                    else:
                        node_owner_session[desc_id] = sid

    primary_session_folder_by_session: Dict[str, str] = {}
    for sid, fids in session_folder_ids_by_session.items():
        # 优先选位于 primary_tmp_root_id 下的规范目录
        under_primary = [
            by_id[fid]
            for fid in fids
            if fid in by_id
            and (primary_tmp_root_id is None or str(by_id[fid].get("parentId") or "") == primary_tmp_root_id)
        ]
        pool = under_primary or [by_id[fid] for fid in fids if fid in by_id]
        chosen = _pick_canonical_folder(pool, prefer_role=SYSTEM_ROLE_SESSION_DRAFT_AREA)
        if chosen is not None:
            primary_session_folder_by_session[sid] = str(chosen["id"]).strip()

    return DraftTreeIndex(
        by_id=by_id,
        user_root_id=user_root_id,
        tmp_root_ids=tmp_root_ids,
        primary_tmp_root_id=primary_tmp_root_id,
        session_folder_ids_by_session=dict(session_folder_ids_by_session),
        primary_session_folder_by_session=primary_session_folder_by_session,
        session_folder_owner=session_folder_owner,
        node_owner_session=node_owner_session,
        ambiguous_draft_node_ids=ambiguous_draft_node_ids,
        flowbase_node_by_base_id=flowbase_node_by_base_id,
    )


def _has_legacy_conversation_full_ref(
    user_id: str,
    current_conversation_id: str,
    target_session_id: str,
    current_key: bytes,
) -> bool:
    """兼容历史已存 `authorized_conversation_scopes[target] == ['read']` 但尚未写入
    `authorized_conversation_granularity` 的会话：仅当本对话权威消息历史中确实存在指向
    `target_session_id` 的 `conversation_full` 引用时返回 True，否则 fail-closed 返回 False。"""
    try:
        rows = get_conv_messages(current_conversation_id)
    except Exception:
        return False
    for msg in rows:
        if msg.get("user_id") != user_id:
            continue
        meta_raw = msg.get("metadata")
        if not isinstance(meta_raw, dict):
            continue
        meta = cast(Dict[str, Any], meta_raw)
        ref_list: Optional[List[Any]] = None
        ct = meta.get("flops_refs_ciphertext")
        if isinstance(ct, str) and ct:
            try:
                dec = _grants.decrypt_value(ct, current_key)
                if isinstance(dec, list):
                    ref_list = cast(List[Any], dec)
            except Exception:
                continue
        elif isinstance(meta.get("flops_refs"), list):
            ref_list = cast(List[Any], meta.get("flops_refs"))
        if not ref_list:
            continue
        for item in ref_list:
            if not isinstance(item, dict):
                continue
            item_d = cast(Dict[str, Any], item)
            if item_d.get("kind") != "conversation_full":
                continue
            src = item_d.get("source")
            if isinstance(src, dict) and str(cast(Dict[str, Any], src).get("conversation_id") or "") == target_session_id:
                return True
    return False


def _validate_target_key_against_row(
    target_row: Dict[str, Any], target_session_id: str, target_key: Optional[bytes]
) -> bool:
    """用目标对话的权威 SQLite 密文校验 target_key 真实有效（撤权或轮换密钥立即失败）。"""
    target_meta: Dict[str, Any] = {
        **cast(Dict[str, Any], target_row.get("meta") or {}),
        **{k: v for k, v in target_row.items() if k != "meta"},
    }
    try:
        _refs._validate_key(target_meta, target_session_id, target_key)  # pyright: ignore[reportPrivateUsage]
    except Exception:
        return False
    return True


def _resolve_encrypted_child_key(
    current_meta: Dict[str, Any],
    current_key: bytes,
    target_meta: Dict[str, Any],
    current_conversation_id: str,
    target_session_id: str,
) -> Optional[bytes]:
    parent_ptr = str(target_meta.get("k_conv_parent") or "").strip()
    if parent_ptr != current_conversation_id:
        return None
    try:
        child_map = _grants.credential_map(current_meta, current_key, "subagent_children")
    except Exception:
        return None
    b64 = child_map.get(target_session_id)
    if not b64:
        return None
    try:
        key = base64.b64decode(b64, validate=True)
    except Exception:
        return None
    return key if len(key) == 32 else None


def authorize_session_draft_access(
    *,
    user_id: str,
    current_conversation_id: str,
    target_session_id: str,
    access_mode: AccessMode,
    redis_client: Any = None,
) -> Tuple[bool, str]:
    """实时判定 `current_conversation_id` 对 `target_session_id` 草稿区的访问权限。

    绝不缓存跨请求正向授权结论；撤权、改密或删除对话立即生效。
    """
    uid = (user_id or "").strip()
    cur_cid = _normalize_session_id(current_conversation_id)
    tgt_cid = _normalize_session_id(target_session_id)
    if not uid or not cur_cid or not tgt_cid:
        return False, "missing_identity"

    # 当前对话自身草稿区：允许自主读写
    if tgt_cid == cur_cid:
        return True, "self_session"

    # 其他对话草稿区严格只读，任何写操作直接拒绝
    if access_mode != "read":
        return False, "other_session_draft_read_only"

    # 权威查询目标对话（仅信 SQLite，不信客户端或过期缓存）
    try:
        target_row = _conversation_data.get_conversation(tgt_cid)
    except Exception:
        return False, "target_lookup_failed"
    if target_row is None or str(target_row.get("user_id") or "") != uid:
        return False, "target_conversation_unavailable"

    # 明文自有对话：沿用既有正文免授权可读性（对草稿区仍仅只读）
    if not bool(target_row.get("encrypted")):
        return True, "plaintext_own_readonly"

    # 加密目标对话：必须持有当前对话有效 ambient K_conv + 完整正文读取授权
    current_key = get_active_kconv()
    if current_key is None or len(current_key) != 32:
        return False, "current_kconv_missing"

    r = redis_client if redis_client is not None else redis_clients.redis_client_user
    if r is None:
        return False, "storage_unavailable"

    if _refs.validated_self_key(r, uid, cur_cid, current_key) is None:
        return False, "current_kconv_invalid"

    try:
        current_meta = _grants.authoritative_meta(r, uid, cur_cid)
    except Exception:
        return False, "grant_lookup_failed"

    target_meta: Dict[str, Any] = {
        **cast(Dict[str, Any], target_row.get("meta") or {}),
        **{k: v for k, v in target_row.items() if k != "meta"},
    }

    # 路径 1：本对话自 spawn 的加密子对话（父镜像密钥，具备完整正文访问权）
    child_k = _resolve_encrypted_child_key(current_meta, current_key, target_meta, cur_cid, tgt_cid)
    if child_k is not None and _validate_target_key_against_row(target_row, tgt_cid, child_k):
        return True, "own_subagent_child_readonly"

    # 路径 2：持久化 authorized_conversations 完整正文读取授权
    try:
        granted_k = _grants.grant_key(current_meta, current_key, tgt_cid, scope="read")
    except Exception:
        granted_k = None
    if granted_k is None:
        return False, "no_full_content_grant"

    # 严格区分完整正文授权 vs 仅单条/单轮引用（conversation_message 不足以开放草稿区）
    scopes_raw = current_meta.get("authorized_conversation_scopes")
    full_granularity = False
    if not isinstance(scopes_raw, dict) or tgt_cid not in cast(Dict[str, Any], scopes_raw):
        # 历史无 scopes 记录的持久化授权（原 read/send 完整访问语义）
        full_granularity = True
    else:
        allowed_scopes = cast(Dict[str, Any], scopes_raw).get(tgt_cid)
        if isinstance(allowed_scopes, list) and "send" in cast(List[Any], allowed_scopes):
            # 显式完整对话访问/发送授权
            full_granularity = True
        else:
            gran_raw = current_meta.get("authorized_conversation_granularity")
            if isinstance(gran_raw, dict) and tgt_cid in cast(Dict[str, Any], gran_raw):
                full_granularity = str(cast(Dict[str, Any], gran_raw).get(tgt_cid) or "") == "full"
            else:
                # 历史未记录 granularity 的 read-only 授权：核查权威消息里是否存在 conversation_full
                full_granularity = _has_legacy_conversation_full_ref(uid, cur_cid, tgt_cid, current_key)

    if not full_granularity:
        return False, "single_message_grant_insufficient"

    if not _validate_target_key_against_row(target_row, tgt_cid, granted_k):
        return False, "target_key_revoked_or_invalid"

    return True, "authorized_full_content_readonly"


def _make_request_authorizer(
    user_id: str,
    current_conversation_id: str,
    access_mode: AccessMode,
    redis_client: Any = None,
) -> Callable[[str], Tuple[bool, str]]:
    """单次工具调用内的短期记忆化包装（不跨请求持久化，撤权下次调用立即生效）。"""
    memo: Dict[str, Tuple[bool, str]] = {}

    def _check(target_session_id: str) -> Tuple[bool, str]:
        hit = memo.get(target_session_id)
        if hit is not None:
            return hit
        res = authorize_session_draft_access(
            user_id=user_id,
            current_conversation_id=current_conversation_id,
            target_session_id=target_session_id,
            access_mode=access_mode,
            redis_client=redis_client,
        )
        memo[target_session_id] = res
        return res

    return _check


async def _ensure_folder_meta(
    base_url: str,
    auth_header: str,
    folder_id: str,
    desired_meta: Dict[str, Any],
    existing_meta: Optional[Dict[str, Any]] = None,
) -> None:
    cur = existing_meta or {}
    if all(cur.get(k) == v for k, v in desired_meta.items()):
        return
    try:
        await update_tree_item(base_url, auth_header, folder_id, meta=desired_meta)
    except Exception as exc:
        # 元数据补标失败不影响物理目录归属（仍按 /tmp/session-drafts-<sid> 强识别）
        logger.debug("draft_area: best-effort meta update skipped for %s: %s", folder_id, exc)


async def find_session_draft_folder(
    *,
    base_url: str,
    auth_header: str,
    user_id: str,
    conversation_id: str,
    flat_tree: Optional[List[Any]] = None,
) -> Tuple[Optional[str], DraftTreeIndex]:
    """按需只读查找当前对话的草稿文件夹（不创建）。"""
    sid = _normalize_session_id(conversation_id)
    if not sid:
        raise DraftAreaError("缺少有效的 conversation_id，无法定位草稿区域", code="invalid_session_id")
    flat = flat_tree if flat_tree is not None else await get_tree(base_url, auth_header)
    index = classify_draft_tree(flat)
    cached_id = _read_cached_draft_folder_id(user_id, sid)
    if cached_id and index.session_folder_owner.get(cached_id) == sid and not index.is_ambiguous(cached_id):
        return cached_id, index
    found = index.primary_session_folder_by_session.get(sid)
    if found:
        _write_cached_draft_folder_id(user_id, sid, found)
        return found, index
    if cached_id:
        _clear_cached_draft_folder_id(user_id, sid)
    return None, index


async def ensure_session_draft_folder(
    *,
    base_url: str,
    auth_header: str,
    user_id: str,
    conversation_id: str,
) -> Dict[str, Any]:
    """按需、并发幂等地确保 `/tmp/session-drafts-<sessionid>/` 存在并返回其信息。

    失败一律抛出 `DraftAreaError`，绝不回退到用户根目录。
    """
    uid = (user_id or "").strip()
    sid = _normalize_session_id(conversation_id)
    if not uid or not sid:
        raise DraftAreaError("缺少有效的用户或对话身份，无法创建对话草稿箱", code="invalid_identity")

    folder_name = session_draft_folder_name(sid)
    logical_path = session_draft_logical_path(sid)

    local_lock = _local_lock_for_user(uid)
    async with local_lock:
        dist_handle = await _acquire_distributed_lock(uid)
        try:
            try:
                flat = await get_tree(base_url, auth_header)
            except Exception as exc:
                raise DraftAreaError(f"无法读取 FlowDoc 文档树以定位草稿区: {exc}", code="tree_fetch_failed") from exc

            index = classify_draft_tree(flat)
            if not index.user_root_id:
                raise DraftAreaError("无法定位 FlowDoc 用户根目录，已拒绝回退写入", code="user_root_missing")

            # 1) 确保 /tmp 草稿根存在
            tmp_id = index.primary_tmp_root_id
            tmp_created = False
            if not tmp_id:
                try:
                    tmp_item = await create_tree_item(
                        base_url,
                        auth_header,
                        name=DRAFT_ROOT_FOLDER_NAME,
                        item_type="folder",
                        parent_id=index.user_root_id,
                    )
                except Exception as exc:
                    raise DraftAreaError(f"创建草稿根目录 /tmp 失败: {exc}", code="tmp_root_create_failed") from exc
                tmp_id = str(tmp_item.get("id") or "").strip()
                if not tmp_id:
                    raise DraftAreaError("FlowDoc 创建 /tmp 未返回节点 ID", code="tmp_root_create_failed")
                tmp_created = True
                await _ensure_folder_meta(
                    base_url,
                    auth_header,
                    tmp_id,
                    {"systemRole": SYSTEM_ROLE_DRAFTS_ROOT, "displayName": DRAFT_ROOT_DISPLAY_NAME},
                )
            else:
                tmp_node = index.by_id.get(tmp_id)
                await _ensure_folder_meta(
                    base_url,
                    auth_header,
                    tmp_id,
                    {"systemRole": SYSTEM_ROLE_DRAFTS_ROOT, "displayName": DRAFT_ROOT_DISPLAY_NAME},
                    _node_meta(tmp_node) if tmp_node else None,
                )

            # 2) 确保 /tmp/session-drafts-<sid>/ 存在
            cached_id = _read_cached_draft_folder_id(uid, sid)
            session_folder_id: Optional[str] = None
            if cached_id and index.session_folder_owner.get(cached_id) == sid and not index.is_ambiguous(cached_id):
                session_folder_id = cached_id
            elif sid in index.primary_session_folder_by_session:
                session_folder_id = index.primary_session_folder_by_session[sid]

            created = False
            if not session_folder_id:
                try:
                    sf_item = await create_tree_item(
                        base_url,
                        auth_header,
                        name=folder_name,
                        item_type="folder",
                        parent_id=tmp_id,
                    )
                except Exception as exc:
                    raise DraftAreaError(f"创建对话草稿箱 {logical_path} 失败: {exc}", code="session_draft_create_failed") from exc
                session_folder_id = str(sf_item.get("id") or "").strip()
                if not session_folder_id:
                    raise DraftAreaError("FlowDoc 创建对话草稿箱未返回节点 ID", code="session_draft_create_failed")
                created = True
                await _ensure_folder_meta(
                    base_url,
                    auth_header,
                    session_folder_id,
                    {
                        "systemRole": SYSTEM_ROLE_SESSION_DRAFT_AREA,
                        "sessionId": sid,
                        "displayName": DRAFT_ROOT_DISPLAY_NAME,
                    },
                )
            else:
                sf_node = index.by_id.get(session_folder_id)
                await _ensure_folder_meta(
                    base_url,
                    auth_header,
                    session_folder_id,
                    {
                        "systemRole": SYSTEM_ROLE_SESSION_DRAFT_AREA,
                        "sessionId": sid,
                        "displayName": DRAFT_ROOT_DISPLAY_NAME,
                    },
                    _node_meta(sf_node) if sf_node else None,
                )

            _write_cached_draft_folder_id(uid, sid, session_folder_id)
            return {
                "folder_id": session_folder_id,
                "tmp_root_id": tmp_id,
                "session_id": sid,
                "alias": DRAFT_ALIAS,
                "logical_path": logical_path,
                "display_name": DRAFT_ROOT_DISPLAY_NAME,
                "created": created,
                "tmp_created": tmp_created,
            }
        finally:
            _release_distributed_lock(dist_handle)


def friendly_draft_display_name(
    node: Dict[str, Any],
    index: DraftTreeIndex,
    current_conversation_id: str,
) -> Optional[str]:
    """为草稿区系统目录生成面向用户的友好展示名；普通节点返回 None。"""
    nid = str(node.get("id") or "").strip()
    if nid in index.tmp_root_ids:
        return f"{DRAFT_ROOT_DISPLAY_NAME} (/{DRAFT_ROOT_FOLDER_NAME})"
    owner_sid = index.session_folder_owner.get(nid)
    if owner_sid:
        if owner_sid == _normalize_session_id(current_conversation_id):
            return f"当前{DRAFT_ROOT_DISPLAY_NAME} ({DRAFT_ALIAS})"
        short_sid = owner_sid[:8]
        return f"{DRAFT_ROOT_DISPLAY_NAME} · {short_sid} (只读)"
    return None


def filter_tree_for_session(
    flat: List[Any],
    *,
    user_id: str,
    current_conversation_id: str,
    redis_client: Any = None,
) -> Tuple[List[Dict[str, Any]], DraftTreeIndex, Set[str]]:
    """过滤掉当前对话无权查看的草稿文件夹及其全部后代，并在无可见草稿时隐藏空 `/tmp`。

    返回 `(filtered_nodes, index, visible_ids)`。
    """
    index = classify_draft_tree(flat)
    check_read = _make_request_authorizer(user_id, current_conversation_id, "read", redis_client)

    allowed_sessions: Set[str] = set()
    for sid in index.session_folder_ids_by_session.keys():
        ok, _ = check_read(sid)
        if ok:
            allowed_sessions.add(sid)

    # 判断哪些 /tmp 根目录下至少有一个可见 session 草稿文件夹
    visible_tmp_roots: Set[str] = set()
    for sid in allowed_sessions:
        for fid in index.session_folder_ids_by_session.get(sid, ()):
            node = index.by_id.get(fid)
            if node is None:
                continue
            pid = str(node.get("parentId") or "").strip()
            if pid in index.tmp_root_ids:
                visible_tmp_roots.add(pid)

    filtered: List[Dict[str, Any]] = []
    visible_ids: Set[str] = set()
    for raw in flat:
        if not isinstance(raw, dict):
            continue
        node = cast(Dict[str, Any], raw)
        nid = str(node.get("id") or "").strip()
        if not nid:
            continue
        if nid in index.ambiguous_draft_node_ids:
            continue
        if nid in index.tmp_root_ids:
            if nid not in visible_tmp_roots:
                continue
        else:
            owner_sid = index.node_owner_session.get(nid)
            if owner_sid is not None and owner_sid not in allowed_sessions:
                continue
        visible_ids.add(nid)
        filtered.append(node)

    # 同步清理父节点 children 列表里被过滤掉的 ID，避免暴露不可见草稿节点 ID
    sanitized: List[Dict[str, Any]] = []
    for node in filtered:
        nid = str(node.get("id") or "").strip()
        copy_node = dict(node)
        raw_ch = copy_node.get("children")
        if isinstance(raw_ch, list):
            copy_node["children"] = [c for c in cast(List[Any], raw_ch) if str(c).strip() in visible_ids]
        friendly = friendly_draft_display_name(copy_node, index, current_conversation_id)
        if friendly is not None:
            copy_node["_draft_display_name"] = friendly
            copy_node["name"] = friendly
        sanitized.append(copy_node)

    return sanitized, index, visible_ids


async def _resolve_item_owner_session(
    item_id: str,
    index: DraftTreeIndex,
    *,
    base_url: str,
    auth_header: str,
) -> Tuple[Optional[str], bool, bool]:
    """解析任意节点（含不在扁平树里的 subdoc）的草稿归属。

    返回 `(owner_session_id, is_ambiguous_or_tmp_root, is_session_container)`。
    """
    iid = str(item_id or "").strip()
    if not iid:
        return None, False, False
    if iid in index.ambiguous_draft_node_ids or iid in index.tmp_root_ids:
        return None, True, False
    owner = index.node_owner_session.get(iid)
    if owner is not None:
        return owner, False, iid in index.session_folder_owner

    # FlowBase base_id 映射
    mapped_fb = index.flowbase_node_by_base_id.get(iid)
    if mapped_fb and mapped_fb != iid:
        if mapped_fb in index.ambiguous_draft_node_ids or mapped_fb in index.tmp_root_ids:
            return None, True, False
        fb_owner = index.node_owner_session.get(mapped_fb)
        if fb_owner is not None:
            return fb_owner, False, False

    # 可能是未挂在树里的 subdoc（meta.subdocOf / parentId 指向草稿内文档）
    if iid not in index.by_id:
        try:
            item = await get_item(base_url, auth_header, iid)
        except Exception:
            return None, False, False
        meta = _node_meta(item)
        anchor = str(meta.get("subdocOf") or item.get("parentId") or "").strip()
        if anchor:
            if anchor in index.ambiguous_draft_node_ids or anchor in index.tmp_root_ids:
                return None, True, False
            anc_owner = index.node_owner_session.get(anchor)
            if anc_owner is not None:
                return anc_owner, False, False
    return None, False, False


async def guard_item_access(
    item_id: str,
    *,
    access_mode: AccessMode,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
    flat_tree: Optional[List[Any]] = None,
    allow_system_container_write: bool = False,
    allow_own_session_container_as_parent: bool = False,
    redis_client: Any = None,
) -> Optional[Dict[str, Any]]:
    """校验对任意节点的读/写权限；合法返回 None，拒绝返回 `{success: False, error, error_code}`。"""
    iid = str(item_id or "").strip()
    if not iid:
        return None
    try:
        flat = flat_tree if flat_tree is not None else await get_tree(base_url, auth_header)
    except Exception as exc:
        # 无法校验草稿归属时 fail-closed，绝不放行可能属于他会话草稿的节点
        return {
            "success": False,
            "error_code": "draft_auth_check_unavailable",
            "error": f"无法校验文档草稿权限，已拒绝访问: {exc}",
        }
    index = classify_draft_tree(flat)

    # /tmp 根目录：禁止直接写入/改名/删除/移动；作为读 root_id 仅在有可见草稿时可看
    if index.is_tmp_root(iid):
        if access_mode == "write":
            return {
                "success": False,
                "error_code": "draft_root_protected",
                "error": "禁止直接修改或写入 /tmp 草稿根目录；请写入当前对话草稿箱（@drafts）。",
            }
        # read 模式检查是否有任一可见草稿
        check_read = _make_request_authorizer(user_id, conversation_id, "read", redis_client)
        has_any = any(check_read(sid)[0] for sid in index.session_folder_ids_by_session.keys())
        if not has_any:
            return {
                "success": False,
                "error_code": "draft_access_denied",
                "error": "草稿区域不存在或无权访问。",
            }
        return None

    owner_sid, is_ambiguous, is_container = await _resolve_item_owner_session(
        iid, index, base_url=base_url, auth_header=auth_header
    )
    if is_ambiguous:
        return {
            "success": False,
            "error_code": "draft_access_denied",
            "error": "目标位于受保护草稿区域且归属无法安全校验，已默认拒绝。",
        }
    if owner_sid is None:
        return None

    allowed, reason = authorize_session_draft_access(
        user_id=user_id,
        current_conversation_id=conversation_id,
        target_session_id=owner_sid,
        access_mode=access_mode,
        redis_client=redis_client,
    )
    if not allowed:
        if reason == "other_session_draft_read_only":
            return {
                "success": False,
                "error_code": "draft_read_only",
                "error": "其他对话的草稿区域为严格只读，禁止写入、编辑、删除或移动。",
            }
        return {
            "success": False,
            "error_code": "draft_access_denied",
            "error": "无权访问该对话草稿区域（需要目标对话的完整正文读取授权，且仅标题或单条引用授权不足）。",
        }

    # 保护 session-drafts-<self> 容器本身不被误删/移动/改名；但允许作为新建子项的 parent_id
    if (
        access_mode == "write"
        and is_container
        and not allow_system_container_write
        and not allow_own_session_container_as_parent
    ):
        return {
            "success": False,
            "error_code": "draft_container_protected",
            "error": "禁止删除、移动或重命名对话草稿箱根文件夹本身；请操作其内部文档或将文档移动到正式目录。",
        }
    return None


async def resolve_parent_id_for_write(
    raw_parent_id: Optional[str],
    *,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
    default_to_drafts: bool = False,
    redis_client: Any = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """解析写入目标 `parent_id`：
    - 识别 `@drafts` / 当前会话逻辑路径 → 按需幂等创建当前对话草稿箱；
    - `default_to_drafts=True` 且未指定目的地时自动归当前对话草稿箱（失败不回退根目录！）；
    - 若传入其他会话逻辑路径 `/tmp/session-drafts-<other>` → 直接拒绝；
    - 若显式传入节点 ID → 校验写权限（允许正式目录或当前会话草稿区及其子目录，拒绝 `/tmp` 及他会话草稿区）。
    """
    val = str(raw_parent_id or "").strip()
    if is_draft_alias(val, conversation_id) or (default_to_drafts and not val):
        try:
            info = await ensure_session_draft_folder(
                base_url=base_url,
                auth_header=auth_header,
                user_id=user_id,
                conversation_id=conversation_id,
            )
        except DraftAreaError as exc:
            return None, {"success": False, "error_code": exc.code, "error": exc.message}
        return str(info["folder_id"]), None

    logical_other = _extract_logical_session_path(val)
    if logical_other is not None:
        return None, {
            "success": False,
            "error_code": "draft_read_only",
            "error": "禁止向其他对话的草稿区域写入。",
        }
    if val.rstrip("/") in (f"/{DRAFT_ROOT_FOLDER_NAME}", DRAFT_ROOT_FOLDER_NAME):
        return None, {
            "success": False,
            "error_code": "draft_root_protected",
            "error": "禁止直接写入 /tmp 草稿根目录；请使用 @drafts 写入当前对话草稿箱。",
        }

    if not val:
        return "", None

    err = await guard_item_access(
        val,
        access_mode="write",
        user_id=user_id,
        conversation_id=conversation_id,
        base_url=base_url,
        auth_header=auth_header,
        allow_own_session_container_as_parent=True,
        redis_client=redis_client,
    )
    if err:
        return None, err
    return val, None


async def resolve_root_id_for_read(
    raw_root_id: Optional[str],
    *,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
    flat_tree: List[Any],
    redis_client: Any = None,
) -> Tuple[Optional[str], bool, Optional[Dict[str, Any]]]:
    """解析 `doc_get_tree` / `doc_search` 的 `root_id`。

    返回 `(resolved_root_id, is_empty_uncreated_drafts, error)`：
    - `root_id="@drafts"` 且草稿箱尚未创建 → `(None, True, None)`（按需创建：纯读不建空目录！）
    - `root_id="@drafts"` 且草稿箱已存在 → `(folder_id, False, None)`
    - 逻辑路径指向他会话草稿 → 校验只读权限后解析或拒绝
    - 普通 ID → 校验读权限
    """
    val = str(raw_root_id or "").strip()
    if not val:
        return None, False, None

    index = classify_draft_tree(flat_tree)
    if is_draft_alias(val, conversation_id):
        sid = _normalize_session_id(conversation_id)
        if not sid:
            return None, False, {"success": False, "error_code": "invalid_session_id", "error": "缺少有效对话 ID"}
        folder_id = index.primary_session_folder_by_session.get(sid)
        if not folder_id:
            return None, True, None
        return folder_id, False, None

    logical_sid = _extract_logical_session_path(val)
    if logical_sid is not None:
        ok, _ = authorize_session_draft_access(
            user_id=user_id,
            current_conversation_id=conversation_id,
            target_session_id=logical_sid,
            access_mode="read",
            redis_client=redis_client,
        )
        if not ok:
            return None, False, {
                "success": False,
                "error_code": "draft_access_denied",
                "error": "无权访问该对话草稿区域。",
            }
        folder_id = index.primary_session_folder_by_session.get(logical_sid)
        if not folder_id:
            return None, True, None
        return folder_id, False, None

    err = await guard_item_access(
        val,
        access_mode="read",
        user_id=user_id,
        conversation_id=conversation_id,
        base_url=base_url,
        auth_header=auth_header,
        flat_tree=flat_tree,
        redis_client=redis_client,
    )
    if err:
        return None, False, err
    return val, False, None


async def guard_items_delete(
    item_ids: Iterable[str],
    *,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
    redis_client: Any = None,
) -> Optional[Dict[str, Any]]:
    """删除前全量预检，任一节点无权或为草稿系统容器则整批拒绝（防部分删除绕过）。"""
    ids = [str(i or "").strip() for i in item_ids if str(i or "").strip()]
    if not ids:
        return None
    try:
        flat = await get_tree(base_url, auth_header)
    except Exception as exc:
        return {"success": False, "error_code": "draft_auth_check_unavailable", "error": f"无法校验删除权限: {exc}"}
    for iid in ids:
        err = await guard_item_access(
            iid,
            access_mode="write",
            user_id=user_id,
            conversation_id=conversation_id,
            base_url=base_url,
            auth_header=auth_header,
            flat_tree=flat,
            allow_system_container_write=False,
            allow_own_session_container_as_parent=False,
            redis_client=redis_client,
        )
        if err:
            return err
    return None


async def guard_move(
    item_id: str,
    raw_parent_id: str,
    *,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
    redis_client: Any = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """移动校验：
    - 允许当前对话把草稿箱内节点移动到正式目录（保持 ID/subdocs/附件/历史引用）或移入 `@drafts`；
    - 禁止移动 `/tmp` 或 `session-drafts-*` 容器本身；
    - 禁止移动其他对话草稿区内的任何节点，或将节点移入其他对话草稿区。
    """
    iid = str(item_id or "").strip()
    if not iid:
        return None, {"success": False, "error": "item_id 不能为空"}
    try:
        flat = await get_tree(base_url, auth_header)
    except Exception as exc:
        return None, {"success": False, "error_code": "draft_auth_check_unavailable", "error": f"无法校验移动权限: {exc}"}

    err_src = await guard_item_access(
        iid,
        access_mode="write",
        user_id=user_id,
        conversation_id=conversation_id,
        base_url=base_url,
        auth_header=auth_header,
        flat_tree=flat,
        allow_system_container_write=False,
        allow_own_session_container_as_parent=False,
        redis_client=redis_client,
    )
    if err_src:
        return None, err_src

    resolved_parent, err_dst = await resolve_parent_id_for_write(
        raw_parent_id,
        user_id=user_id,
        conversation_id=conversation_id,
        base_url=base_url,
        auth_header=auth_header,
        default_to_drafts=False,
        redis_client=redis_client,
    )
    if err_dst:
        return None, err_dst
    return resolved_parent, None


def extract_doc_id_from_attachment_url(source_url: Optional[str]) -> Optional[str]:
    """若 COS URL 位于 `DOC_ATTACHMENTS/<doc_id>/...`，提取源 `doc_id` 以防附件越权搬运。"""
    raw = str(source_url or "").strip()
    if not raw:
        return None
    try:
        path = unquote(urlparse(raw).path or "")
    except Exception:
        path = raw
    m = _DOC_ATTACHMENTS_KEY_RE.search(path)
    if not m:
        return None
    did = m.group(1).strip()
    return did or None


async def guard_attach_file(
    doc_id: str,
    source_url: str,
    *,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
    redis_client: Any = None,
) -> Optional[Dict[str, Any]]:
    """校验附件挂载：目标 doc 必须可写，且若源 URL 指向另一篇文档的 `DOC_ATTACHMENTS/<src_id>/` 则源 doc 必须可读。"""
    try:
        flat = await get_tree(base_url, auth_header)
    except Exception as exc:
        return {"success": False, "error_code": "draft_auth_check_unavailable", "error": f"无法校验附件权限: {exc}"}

    err_dst = await guard_item_access(
        doc_id,
        access_mode="write",
        user_id=user_id,
        conversation_id=conversation_id,
        base_url=base_url,
        auth_header=auth_header,
        flat_tree=flat,
        redis_client=redis_client,
    )
    if err_dst:
        return err_dst

    src_doc_id = extract_doc_id_from_attachment_url(source_url)
    if src_doc_id:
        err_src = await guard_item_access(
            src_doc_id,
            access_mode="read",
            user_id=user_id,
            conversation_id=conversation_id,
            base_url=base_url,
            auth_header=auth_header,
            flat_tree=flat,
            redis_client=redis_client,
        )
        if err_src:
            return {
                "success": False,
                "error_code": "draft_attachment_denied",
                "error": "无权引用该来源文档的附件（来源文档属于未授权的对话草稿区域）。",
            }
    return None


async def filter_sync_overview_docs(
    docs: List[Dict[str, Any]],
    *,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
    redis_client: Any = None,
) -> List[Dict[str, Any]]:
    """过滤 `sync_overview` 返回列表，剔除当前对话无权读取的草稿文档。"""
    if not docs:
        return []
    try:
        flat = await get_tree(base_url, auth_header)
    except Exception:
        return []
    _, index, visible_ids = filter_tree_for_session(
        flat,
        user_id=user_id,
        current_conversation_id=conversation_id,
        redis_client=redis_client,
    )
    out: List[Dict[str, Any]] = []
    for entry in docs:
        did = str(entry.get("doc_id") or entry.get("flowdoc_doc_id") or "").strip()
        if not did:
            continue
        if index.is_in_any_draft_area(did) and did not in visible_ids:
            continue
        out.append(entry)
    return out


async def cleanup_session_draft_folder(
    *,
    base_url: str,
    auth_header: str,
    user_id: str,
    conversation_id: str,
) -> Dict[str, Any]:
    """显式清理指定对话的 `/tmp/session-drafts-<sessionid>/`（仅在用户明确选择删除草稿时调用）。

    严格只删除匹配该 `conversation_id` 的会话草稿文件夹，绝不删除 `/tmp` 或其他会话草稿。
    """
    uid = (user_id or "").strip()
    sid = _normalize_session_id(conversation_id)
    if not uid or not sid:
        return {"deleted": False, "reason": "invalid_identity"}
    if not base_url or not auth_header:
        return {"deleted": False, "reason": "flowdoc_unconfigured"}

    local_lock = _local_lock_for_user(uid)
    async with local_lock:
        dist_handle = await _acquire_distributed_lock(uid)
        try:
            flat = await get_tree(base_url, auth_header)
            index = classify_draft_tree(flat)
            folder_ids = [
                fid
                for fid in index.session_folder_ids_by_session.get(sid, ())
                if not index.is_tmp_root(fid) and not index.is_ambiguous(fid)
            ]
            if not folder_ids:
                _clear_cached_draft_folder_id(uid, sid)
                return {"deleted": False, "reason": "not_found", "deleted_folder_ids": []}

            deleted_ids: List[str] = []
            errors: List[str] = []
            for fid in folder_ids:
                try:
                    await delete_item(base_url, auth_header, fid)
                    deleted_ids.append(fid)
                except Exception as exc:
                    errors.append(f"{fid}: {exc}")
            _clear_cached_draft_folder_id(uid, sid)
            return {
                "deleted": len(deleted_ids) > 0 and not errors,
                "deleted_folder_ids": deleted_ids,
                "errors": errors or None,
            }
        except Exception as exc:
            return {"deleted": False, "reason": str(exc)}
        finally:
            _release_distributed_lock(dist_handle)


# ── 工具定义与处理器：当前对话稳定入口 ──────────────────────────────────────────

TOOL_DOC_GET_DRAFT_AREA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "doc_get_draft_area",
        "description": (
            "获取当前对话专属的 FlowDoc「对话草稿箱」稳定入口（逻辑路径 `/tmp/session-drafts-<sessionid>/`，别名 `@drafts`）。"
            "默认 `create=false` 仅检查草稿箱是否已存在（按需创建，不空建目录）；传 `create=true` 时幂等创建并返回 `folder_id`。"
            "也可直接在 `doc_create_from_md` / `doc_create_folder` / `doc_move` / `doc_get_tree` / `doc_search` / "
            "`doc_transcription_create` / `flowbase_base_create` 中将 `parent_id` 或 `root_id` 设为 `\"@drafts\"`。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "create": {
                    "type": "boolean",
                    "description": "可选，默认 false。为 true 时按需幂等创建当前对话草稿箱并返回 folder_id。",
                    "default": False,
                },
            },
            "required": [],
        },
    },
}


async def doc_get_draft_area_handler(
    create: bool = False,
    *,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
) -> Dict[str, Any]:
    sid = _normalize_session_id(conversation_id)
    if not sid:
        return {"success": False, "error_code": "invalid_session_id", "error": "缺少有效的 conversation_id"}
    logical_path = session_draft_logical_path(sid)
    if create:
        try:
            info = await ensure_session_draft_folder(
                base_url=base_url,
                auth_header=auth_header,
                user_id=user_id,
                conversation_id=sid,
            )
        except DraftAreaError as exc:
            return {"success": False, "error_code": exc.code, "error": exc.message}
        return {
            "success": True,
            "exists": True,
            "created": bool(info.get("created")),
            "folder_id": info["folder_id"],
            "alias": DRAFT_ALIAS,
            "logical_path": logical_path,
            "display_name": DRAFT_ROOT_DISPLAY_NAME,
            "session_id": sid,
            "message": (
                f"当前对话草稿箱已就绪（{DRAFT_ROOT_DISPLAY_NAME}，逻辑路径 {logical_path}，"
                f"folder_id={info['folder_id']}，也可直接使用 parent_id=\"{DRAFT_ALIAS}\"）。"
            ),
        }

    try:
        folder_id, index = await find_session_draft_folder(
            base_url=base_url,
            auth_header=auth_header,
            user_id=user_id,
            conversation_id=sid,
        )
    except DraftAreaError as exc:
        return {"success": False, "error_code": exc.code, "error": exc.message}
    except Exception as exc:
        return {"success": False, "error": f"查询当前对话草稿箱失败: {exc}"}

    if not folder_id:
        return {
            "success": True,
            "exists": False,
            "folder_id": None,
            "alias": DRAFT_ALIAS,
            "logical_path": logical_path,
            "display_name": DRAFT_ROOT_DISPLAY_NAME,
            "session_id": sid,
            "message": (
                f"当前对话草稿箱尚未创建（按需创建，逻辑路径 {logical_path}）。"
                f"首次写入时传 parent_id=\"{DRAFT_ALIAS}\" 或调 doc_get_draft_area(create=true) 即可自动幂等创建。"
            ),
        }

    direct_children = [
        {
            "id": str(n.get("id")),
            "name": str(n.get("name") or "(未命名)"),
            "type": str(n.get("type") or "node"),
        }
        for n in index.by_id.values()
        if str(n.get("parentId") or "").strip() == folder_id
    ]
    return {
        "success": True,
        "exists": True,
        "folder_id": folder_id,
        "alias": DRAFT_ALIAS,
        "logical_path": logical_path,
        "display_name": DRAFT_ROOT_DISPLAY_NAME,
        "session_id": sid,
        "item_count": len(direct_children),
        "items": direct_children[:50],
        "message": (
            f"当前对话草稿箱（{DRAFT_ROOT_DISPLAY_NAME}，逻辑路径 {logical_path}，"
            f"folder_id={folder_id}，含 {len(direct_children)} 个直接子项）。"
        ),
    }
