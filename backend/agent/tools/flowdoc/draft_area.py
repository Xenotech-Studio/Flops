"""FlowDoc 对话级独立草稿区域（/tmp/session-drafts-<sessionid>/）。

核心契约与访问隔离边界：
- 逻辑路径位于用户 FlowDoc 根目录下：`/tmp/session-drafts-<sessionid>/`（非 OS `/tmp`）。
- 面向用户展示名：「Flops草稿区」；按稳定 `conversation_id` 绑定，支持明文对话与加密对话。
- **明文存储事实**：FlowDoc 文档与 COS 附件沿用既有明文存储架构（不对草稿额外做 `K_conv` 加密），
  不削弱既有正式 FlowDoc 的读写体验。
- **按需创建与并发幂等**：首次写入前不空建目录；并发初始化使用有界进程内锁 + 非阻塞 Redis 分布式锁
  （Redis 异常时 fail-closed，绝不回退写入用户根目录）；跨轮保留。
- **同用户跨对话访问授权语义**：
  - 当前对话（明文或加密）：对自有草稿区正常读写（仍校验对话归属当前用户，空 `conversation_id` /
    `test_tool` / `test_tool_stream` 拒绝访问草稿区）。
  - 其他对话：严格只读；明文目标沿用既有正文免授权可读语义；加密目标仅在当前对话持有有效的
    **完整正文访问授权**（`conversation_full` 引用、显式 `send+read` 全量授权、或自 spawn 加密子对话
    父镜像密钥，且目标密钥仍与权威密文匹配）时可见且只读；仅标题解密或仅单条消息引用
    （`conversation_message`）一律拒绝；撤权、改密或删对话立即生效（不缓存跨请求正向授权）。
- **全路径防绕过与系统容器保护**：覆盖目录、搜索（含 50 条截断标题补全）、直接按 ID 读写删移改 meta、
  多跳嵌套 subdoc 与 `get_item` 异常 fail-closed、FlowBase / Sync / Transcription / Paper、
  附件 `DOC_ATTACHMENTS/<doc_id>/` URL 路径规范化与 HTTP 重定向逐跳校验、read-gate 缓存防代读、
  系统目录命名劫持防护，以及 Flops 代理层对 `/tmp`（含混存既有正式文档的 `/tmp`）与
  `session-drafts-*` 容器的防误删/防误改名/防 `meta` 篡改保护。
"""
from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
import inspect
import logging
import os
import posixpath
import re
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Literal, Optional, Sequence, Set, Tuple, cast
from urllib.parse import unquote, urlparse

import httpx

from agent.conversation_system import conversation_grants as _grants
from agent.conversation_system import conversation_refs as _refs
from agent.conversation_system.data import conversation as _conversation_data
from agent.conversation_system.data import deletions as _deletion_data
from agent.conversation_system.data.hybrid_store import get_conv_messages
from agent.crypto_system.crypto_context import get_active_kconv
from agent.tools.flowdoc.client import (
    FlowDocBatchDeleteError,
    batch_delete_items,
    create_tree_item,
    get_item,
    get_tree,
    update_tree_item,
)
from infra import redis_clients

logger = logging.getLogger(__name__)

DRAFT_ROOT_FOLDER_NAME = "tmp"
DRAFT_ROOT_DISPLAY_NAME = "Flops草稿区"
SESSION_DRAFT_PREFIX = "session-drafts-"
DRAFT_ALIAS = "@drafts"

SYSTEM_ROLE_DRAFTS_ROOT = "session_drafts_root"
SYSTEM_ROLE_SESSION_DRAFT_AREA = "session_draft_area"

_COOPERATE_INBOX_FOLDER_ID = "__flowdoc_coop_inbox__"
_DRAFT_FOLDER_CACHE_PREFIX = "flowdoc_session_draft_folder"
_DRAFT_LOCK_PREFIX = "flowdoc_session_draft_lock"


def is_draft_cascade_delete_killswitch_active() -> bool:
    """运维紧急止血开关：置 1 时强制退回 fail-closed 409 拦截，不执行任何 FlowDoc 草稿删除。"""
    return str(os.getenv("FLOPS_DISABLE_DRAFT_CASCADE_DELETE", "0")).strip().lower() in (
        "1",
        "true",
        "yes",
    )
_DRAFT_LOCK_TTL_MS = 30_000
_DRAFT_LOCK_WAIT_SEC = 10.0
_LOCAL_LOCKS_MAX = 2048
_MAX_ANCESTOR_HOPS = 16

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,128}$")
_DOC_ATTACHMENTS_KEY_RE = re.compile(r"(?:^|/)DOC_ATTACHMENTS/([^/?#]+)/", re.IGNORECASE)

_LOCAL_USER_LOCKS: "OrderedDict[str, asyncio.Lock]" = OrderedDict()

_LUA_RELEASE_LOCK = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
_LUA_RENEW_LOCK = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end"
)

AccessMode = Literal["read", "write"]
ConvEncryptionStatus = Literal["plaintext", "encrypted", "missing"]


class DraftAreaError(Exception):
    """草稿区域解析、创建或权限校验失败（必须 fail-closed，禁止静默回退用户根目录）。"""

    def __init__(self, message: str, *, code: str = "draft_area_error") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _local_lock_for_user(user_id: str) -> asyncio.Lock:
    key = (user_id or "").strip() or "__anon__"
    lock = _LOCAL_USER_LOCKS.get(key)
    if lock is not None:
        _LOCAL_USER_LOCKS.move_to_end(key)
        return lock
    lock = asyncio.Lock()
    _LOCAL_USER_LOCKS[key] = lock
    # 有界淘汰：仅清理空闲锁，避免长驻进程内存线性增长
    if len(_LOCAL_USER_LOCKS) > _LOCAL_LOCKS_MAX:
        for old_k in list(_LOCAL_USER_LOCKS.keys()):
            if old_k == key:
                continue
            cand = _LOCAL_USER_LOCKS.get(old_k)
            if cand is not None and not cand.locked():
                _LOCAL_USER_LOCKS.pop(old_k, None)
                if len(_LOCAL_USER_LOCKS) <= _LOCAL_LOCKS_MAX:
                    break
    return lock


def _normalize_session_id(session_id: Optional[str]) -> str:
    sid = str(session_id or "").strip()
    if not sid or not _SAFE_SESSION_ID_RE.match(sid) or ".." in sid:
        return ""
    return sid


def conversation_encryption_status(user_id: str, conversation_id: Optional[str]) -> ConvEncryptionStatus:
    """查权威 SQLite 判断对话是否存在及是否为加密对话；查询异常一律按 missing（fail-closed）。"""
    uid = (user_id or "").strip()
    cid = _normalize_session_id(conversation_id)
    if not uid or not cid:
        return "missing"
    try:
        row = _conversation_data.get_conversation(cid)
    except Exception:
        return "missing"
    if row is None or str(row.get("user_id") or "") != uid:
        return "missing"
    if bool(row.get("encrypted")):
        return "encrypted"
    return "plaintext"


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


def _redis_set_nx_px(r: Any, key: str, token: str, ttl_ms: int) -> bool:
    return bool(r.set(key, token, nx=True, px=ttl_ms))


def _redis_release_lock_sync(r: Any, key: str, token: str) -> None:
    eval_fn = getattr(r, "eval", None)
    if callable(eval_fn):
        eval_fn(_LUA_RELEASE_LOCK, 1, key, token)
    else:
        cur = r.get(key)
        cur_s = cur.decode("utf-8", "replace") if isinstance(cur, (bytes, bytearray)) else str(cur or "")
        if cur_s == token:
            r.delete(key)


async def _acquire_distributed_lock(
    user_id: str, *, wait_sec: Optional[float] = None
) -> Optional[Tuple[str, str]]:
    """通过线程池执行 Redis 分布式锁，避免阻塞事件循环；已配置 Redis 但锁异常时 fail-closed。"""
    r = redis_clients.redis_client_user
    if r is None or not user_id:
        return None
    lock_key = f"{_DRAFT_LOCK_PREFIX}:{user_id}"
    token = uuid.uuid4().hex
    wait_budget = _DRAFT_LOCK_WAIT_SEC if wait_sec is None else max(0.05, float(wait_sec))
    deadline = time.monotonic() + wait_budget
    while True:
        try:
            acquired = await asyncio.to_thread(_redis_set_nx_px, r, lock_key, token, _DRAFT_LOCK_TTL_MS)
        except Exception as exc:
            raise DraftAreaError(
                f"草稿区分布式互斥锁不可用，已拒绝并发创建以防重复目录: {exc}",
                code="draft_lock_unavailable",
            ) from exc
        if acquired:
            return (lock_key, token)
        if time.monotonic() >= deadline:
            raise DraftAreaError("草稿区域正在并发初始化，请稍后重试", code="draft_lock_timeout")
        await asyncio.sleep(0.05)


def _redis_renew_lock_sync(r: Any, key: str, token: str, ttl_ms: int) -> bool:
    eval_fn = getattr(r, "eval", None)
    if callable(eval_fn):
        return bool(eval_fn(_LUA_RENEW_LOCK, 1, key, token, ttl_ms))
    cur = r.get(key)
    cur_s = cur.decode("utf-8", "replace") if isinstance(cur, (bytes, bytearray)) else str(cur or "")
    if cur_s == token:
        pexpire_fn = getattr(r, "pexpire", None)
        if callable(pexpire_fn):
            return bool(pexpire_fn(key, ttl_ms))
        return True
    return False


async def _renew_distributed_lock(handle: Optional[Tuple[str, str]]) -> bool:
    """在长分块清理每轮刷新 Redis 锁 TTL；若锁已被抢占/丢失返回 False 触发安全中止。"""
    if handle is None:
        return True
    r = redis_clients.redis_client_user
    if r is None:
        return True
    lock_key, token = handle
    try:
        return await asyncio.to_thread(_redis_renew_lock_sync, r, lock_key, token, _DRAFT_LOCK_TTL_MS)
    except Exception:
        return False


async def _release_distributed_lock(handle: Optional[Tuple[str, str]]) -> None:
    if handle is None:
        return
    r = redis_clients.redis_client_user
    if r is None:
        return
    lock_key, token = handle
    try:
        await asyncio.to_thread(_redis_release_lock_sync, r, lock_key, token)
    except Exception:
        pass


def _node_meta(node: Dict[str, Any]) -> Dict[str, Any]:
    raw = node.get("meta")
    return cast(Dict[str, Any], raw) if isinstance(raw, dict) else {}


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
        else:
            return None, True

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


def _is_drafts_root_candidate(
    node: Dict[str, Any],
    user_root_id: Optional[str],
    children_of: Dict[str, Set[str]],
    by_id: Dict[str, Dict[str, Any]],
) -> bool:
    """判定根下目录是否为草稿根目录 `/tmp`：
    - 显式 `meta.systemRole == "session_drafts_root"`；或
    - `name == "tmp"` 且位于用户根下，同时包含至少一个 `session-drafts-*` / `session_draft_area` 子目录。
    用户原有的普通 `tmp` 正式目录（含空目录或普通文档且无草稿标记）不会被误判隐藏或锁死。
    """
    if str(node.get("type") or "") != "folder":
        return False
    pid = node.get("parentId")
    pid_s = str(pid) if pid not in (None, "") else ""
    if user_root_id and pid_s != user_root_id:
        return False
    meta = _node_meta(node)
    if str(meta.get("systemRole") or "") == SYSTEM_ROLE_DRAFTS_ROOT:
        return True
    if str(node.get("name") or "").strip() != DRAFT_ROOT_FOLDER_NAME:
        return False
    nid = str(node.get("id") or "").strip()
    kids = children_of.get(nid, set())
    if not kids:
        return False
    for cid in kids:
        ch = by_id.get(cid)
        if ch is None:
            continue
        sid, conflict = _parse_session_draft_folder(ch)
        if sid or conflict:
            return True
    return False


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
    # /tmp 目录下存在非草稿的既有正式子节点（用于不覆盖历史用户 /tmp 的系统标签与不误隐藏）
    tmp_has_legacy_formal_children: Set[str]
    session_folder_ids_by_session: Dict[str, List[str]]
    primary_session_folder_by_session: Dict[str, str]
    session_folder_owner: Dict[str, str]
    # 节点 ID -> 归属的 session_id（包含 session 草稿文件夹自身及其全部后代/subdoc）
    node_owner_session: Dict[str, str]
    # 归属冲突或异常的草稿节点（一律 fail-closed 拒绝）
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
        n
        for n in by_id.values()
        if _is_drafts_root_candidate(n, user_root_id, children_of, by_id)
    ]
    tmp_root_ids: Set[str] = {str(n["id"]).strip() for n in tmp_candidates}
    primary_tmp = _pick_canonical_folder(tmp_candidates, prefer_role=SYSTEM_ROLE_DRAFTS_ROOT)
    primary_tmp_root_id = str(primary_tmp["id"]).strip() if primary_tmp else None

    session_folder_ids_by_session: Dict[str, List[str]] = defaultdict(list)
    session_folder_owner: Dict[str, str] = {}
    node_owner_session: Dict[str, str] = {}
    ambiguous_draft_node_ids: Set[str] = set()
    tmp_has_legacy_formal_children: Set[str] = set()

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

    for tmp_id in tmp_root_ids:
        tmp_node = by_id.get(tmp_id)
        tmp_is_explicit_system = bool(
            tmp_node and str(_node_meta(tmp_node).get("systemRole") or "") == SYSTEM_ROLE_DRAFTS_ROOT
        )
        for child_id in children_of.get(tmp_id, ()):
            child = by_id.get(child_id)
            if child is None:
                ambiguous_draft_node_ids.add(child_id)
                continue
            sid, conflict = _parse_session_draft_folder(child)
            if conflict:
                ambiguous_draft_node_ids.update(_collect_subtree(child_id))
                continue
            if not sid:
                if tmp_is_explicit_system:
                    # 显式系统草稿根下的异常直接子节点：保守 fail-closed
                    ambiguous_draft_node_ids.update(_collect_subtree(child_id))
                else:
                    # 既有用户普通 /tmp 目录里的原有正式文档：不锁死
                    tmp_has_legacy_formal_children.add(tmp_id)
                continue
            session_folder_ids_by_session[sid].append(child_id)
            session_folder_owner[child_id] = sid
            for desc_id in _collect_subtree(child_id):
                prev = node_owner_session.get(desc_id)
                if prev is not None and prev != sid:
                    ambiguous_draft_node_ids.add(desc_id)
                else:
                    node_owner_session[desc_id] = sid

    # 额外防御：任何标有 systemRole=session_draft_area 或命名 session-drafts-* 的文件夹均收拢识别
    for nid, node in by_id.items():
        if nid in session_folder_owner or nid in tmp_root_ids or nid in ambiguous_draft_node_ids:
            continue
        meta = _node_meta(node)
        name = str(node.get("name") or "").strip()
        if str(meta.get("systemRole") or "") == SYSTEM_ROLE_SESSION_DRAFT_AREA or (
            str(node.get("type") or "") == "folder" and name.startswith(SESSION_DRAFT_PREFIX)
        ):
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
        tmp_has_legacy_formal_children=tmp_has_legacy_formal_children,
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
    access_mode: AccessMode = "read",
    redis_client: Any = None,
) -> Tuple[bool, str]:
    """实时判定 `current_conversation_id` 对 `target_session_id` 草稿区的**目录可见性**。

    产品语义（仅控制聊天侧栏草稿区列表与 Agent 目录树可见性，不用于按文档 ID 的文件操作准入）：
    - 空 `conversation_id` 一律不可见（不回退全量）。
    - 当前对话自身（经 SQLite 核实归属当前用户）：始终可见。
    - 其他对话：依赖独立草稿区可见授权状态（`draft_visibility_grants` / `draft_visibility_revoked`），
      并兼容历史已授完整对话访问权限 / 原生派生子对话的平滑迁移；用户手动移除后立即不可见，
      且不影响对话内容访问授权或按文档 ID 的 FlowDoc 读写。
    - 目标对话已删除或不属于当前用户时，立即不可见（跨用户与删除保护）。
    """
    _ = access_mode
    uid = (user_id or "").strip()
    cur_cid = _normalize_session_id(current_conversation_id)
    tgt_cid = _normalize_session_id(target_session_id)
    if not uid or not cur_cid or not tgt_cid:
        return False, "missing_identity"

    r = redis_client if redis_client is not None else redis_clients.redis_client_user
    validated_cur_key: Optional[bytes] = None
    active_k = get_active_kconv()
    if active_k is not None and len(active_k) == 32 and r is not None:
        validated_cur_key = _refs.validated_self_key(r, uid, cur_cid, active_k)

    ok, reason = _grants.is_draft_visibility_granted(
        r,
        uid,
        cur_cid,
        tgt_cid,
        current_key=validated_cur_key,
    )
    if ok or reason != "no_draft_visibility_grant":
        return ok, reason

    # 额外兼容：最早一批未写 granularity 字段的 read-only 授权，若当前有效 K_conv 可核实消息中存在 conversation_full 引用则迁为可见
    if validated_cur_key is not None and r is not None:
        try:
            current_meta = _grants.authoritative_meta(r, uid, cur_cid)
            scopes_raw = current_meta.get("authorized_conversation_scopes")
            gran_raw = current_meta.get("authorized_conversation_granularity")
            has_scope_entry = isinstance(scopes_raw, dict) and tgt_cid in cast(Dict[str, Any], scopes_raw)
            has_gran_entry = isinstance(gran_raw, dict) and tgt_cid in cast(Dict[str, Any], gran_raw)
            if (
                has_scope_entry
                and not has_gran_entry
                and _grants.grant_key(current_meta, validated_cur_key, tgt_cid, scope="read") is not None
                and _has_legacy_conversation_full_ref(uid, cur_cid, tgt_cid, validated_cur_key)
            ):
                return True, "migrated_legacy_full_ref"
        except Exception:
            pass

    return False, reason


def is_draft_session_visible(
    *,
    user_id: str,
    current_conversation_id: str,
    target_session_id: str,
    redis_client: Any = None,
) -> Tuple[bool, str]:
    """语义清晰的草稿区目录可见性判定入口（等价于 `authorize_session_draft_access(..., access_mode="read")`）。"""
    return authorize_session_draft_access(
        user_id=user_id,
        current_conversation_id=current_conversation_id,
        target_session_id=target_session_id,
        access_mode="read",
        redis_client=redis_client,
    )


def _make_request_authorizer(
    user_id: str,
    current_conversation_id: str,
    access_mode: AccessMode,
    redis_client: Any = None,
) -> Callable[[str], Tuple[bool, str]]:
    """单次工具调用内的短期记忆化包装（不跨请求持久化，撤权/状态变化立即生效）。"""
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
        logger.debug("draft_area: best-effort meta update skipped for %s: %s", folder_id, exc)


async def find_session_draft_folder(
    *,
    base_url: str,
    auth_header: str,
    user_id: str,
    conversation_id: str,
    flat_tree: Optional[List[Any]] = None,
) -> Tuple[Optional[str], DraftTreeIndex]:
    """按需只读查找当前对话的草稿文件夹（不创建；支持明文与加密对话）。"""
    uid = (user_id or "").strip()
    sid = _normalize_session_id(conversation_id)
    if not uid or not sid:
        raise DraftAreaError("缺少有效的 conversation_id，无法定位草稿区域", code="invalid_session_id")
    if conversation_encryption_status(uid, sid) == "missing":
        raise DraftAreaError("目标对话不存在或无权定位草稿区域", code="invalid_session_id")

    flat = flat_tree if flat_tree is not None else await get_tree(base_url, auth_header)
    index = classify_draft_tree(flat)
    cached_id = _read_cached_draft_folder_id(uid, sid)
    if cached_id and index.session_folder_owner.get(cached_id) == sid and not index.is_ambiguous(cached_id):
        return cached_id, index
    found = index.primary_session_folder_by_session.get(sid)
    if found:
        _write_cached_draft_folder_id(uid, sid, found)
        return found, index
    if cached_id:
        _clear_cached_draft_folder_id(uid, sid)
    return None, index


async def ensure_session_draft_folder(
    *,
    base_url: str,
    auth_header: str,
    user_id: str,
    conversation_id: str,
) -> Dict[str, Any]:
    """按需、并发幂等地确保 `/tmp/session-drafts-<sessionid>/` 存在并返回其信息。

    支持明文与加密对话（FlowDoc 草稿沿用明文存储）；无效/跨用户会话或创建失败严格 fail-closed，
    绝不回退写入用户根目录。
    """
    uid = (user_id or "").strip()
    sid = _normalize_session_id(conversation_id)
    if not uid or not sid:
        raise DraftAreaError("缺少有效的用户或对话身份，无法创建对话草稿箱", code="invalid_identity")

    if await asyncio.to_thread(conversation_encryption_status, uid, sid) == "missing":
        raise DraftAreaError("目标对话不存在或不属于当前用户，已拒绝创建草稿箱", code="invalid_identity")
    if await asyncio.to_thread(_deletion_data.is_conversation_deleting, sid, user_id=uid):
        raise DraftAreaError("当前对话正在删除，已禁止新建或写入草稿区", code="conversation_deleting")

    folder_name = session_draft_folder_name(sid)
    logical_path = session_draft_logical_path(sid)

    local_lock = _local_lock_for_user(uid)
    async with local_lock:
        dist_handle = await _acquire_distributed_lock(uid)
        try:
            # 持锁后再核一次删除墓碑与对话存在性，彻底关闭 ACTIVE→DELETING→PURGED 窗口
            if await asyncio.to_thread(_deletion_data.is_conversation_deleting, sid, user_id=uid):
                raise DraftAreaError("当前对话正在删除，已禁止新建或写入草稿区", code="conversation_deleting")
            if await asyncio.to_thread(conversation_encryption_status, uid, sid) == "missing":
                raise DraftAreaError("目标对话已删除或不存在，已拒绝创建草稿箱", code="invalid_identity")
            try:
                flat = await get_tree(base_url, auth_header)
            except Exception as exc:
                raise DraftAreaError(f"无法读取 FlowDoc 文档树以定位草稿区: {exc}", code="tree_fetch_failed") from exc

            index = classify_draft_tree(flat)
            if not index.user_root_id:
                raise DraftAreaError("无法定位 FlowDoc 用户根目录，已拒绝回退写入", code="user_root_missing")

            # 1) 确保 /tmp 草稿根存在（若用户根下已有普通正式 tmp 目录则复用容器但不覆盖其系统标签）
            tmp_id = index.primary_tmp_root_id
            tmp_created = False
            if not tmp_id:
                existing_root_tmp = [
                    n
                    for n in index.by_id.values()
                    if str(n.get("type") or "") == "folder"
                    and str(n.get("parentId") or "").strip() == index.user_root_id
                    and str(n.get("name") or "").strip() == DRAFT_ROOT_FOLDER_NAME
                ]
                chosen_existing = _pick_canonical_folder(existing_root_tmp)
                if chosen_existing is not None:
                    tmp_id = str(chosen_existing["id"]).strip()
                else:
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
            elif tmp_id not in index.tmp_has_legacy_formal_children:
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
            await _release_distributed_lock(dist_handle)


def friendly_draft_display_name(
    node: Dict[str, Any],
    index: DraftTreeIndex,
    current_conversation_id: str,
) -> Optional[str]:
    """为草稿区系统目录生成面向用户的友好展示名；普通节点或含历史正式文件的 /tmp 返回 None。"""
    nid = str(node.get("id") or "").strip()
    if nid in index.tmp_root_ids:
        if nid in index.tmp_has_legacy_formal_children:
            return None
        return f"{DRAFT_ROOT_DISPLAY_NAME} (/{DRAFT_ROOT_FOLDER_NAME})"
    owner_sid = index.session_folder_owner.get(nid)
    if owner_sid:
        if owner_sid == _normalize_session_id(current_conversation_id):
            return f"本对话草稿区 ({DRAFT_ALIAS})"
        short_sid = owner_sid[:8]
        return f"{DRAFT_ROOT_DISPLAY_NAME} · {short_sid}"
    return None


def filter_tree_for_session(
    flat: List[Any],
    *,
    user_id: str,
    current_conversation_id: str,
    redis_client: Any = None,
) -> Tuple[List[Dict[str, Any]], DraftTreeIndex, Set[str]]:
    """过滤掉当前对话无权查看（及所有加密对话）的草稿文件夹及其全部后代，并在无可见子节点时隐藏空 `/tmp`。"""
    index = classify_draft_tree(flat)
    check_read = _make_request_authorizer(user_id, current_conversation_id, "read", redis_client)

    allowed_sessions: Set[str] = set()
    for sid in index.session_folder_ids_by_session.keys():
        ok, _ = check_read(sid)
        if ok:
            allowed_sessions.add(sid)

    visible_tmp_roots: Set[str] = set(index.tmp_has_legacy_formal_children)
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

    sanitized: List[Dict[str, Any]] = []
    for node in filtered:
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


def _is_explicit_404_error(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 404
    return False


async def _resolve_item_owner_session(
    item_id: str,
    index: DraftTreeIndex,
    *,
    base_url: str,
    auth_header: str,
) -> Tuple[Optional[str], bool, bool]:
    """解析任意节点（含多跳未挂树 subdoc）的草稿归属。

    返回 `(owner_session_id, is_ambiguous_or_error, is_session_container)`。
    安全原则：
    - 非 404 的 `get_item()` 上游异常一律 fail-closed（`is_ambiguous_or_error=True`）。
    - 多跳向上递归溯源 `meta.subdocOf` 与 `parentId`（上限 16 跳 + 环检测），超过上限或成环 fail-closed。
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

    if iid in index.by_id:
        return None, False, False

    # 节点不在扁平树内（如 1 跳或多跳 subdoc / 刚建节点）：必须循环溯源，异常一律 fail-closed
    frontier: List[str] = [iid]
    visited: Set[str] = set()
    hops = 0
    while frontier:
        cur_id = frontier.pop()
        if cur_id in visited:
            return None, True, False
        visited.add(cur_id)
        hops += 1
        if hops > _MAX_ANCESTOR_HOPS:
            return None, True, False

        try:
            item = await get_item(base_url, auth_header, cur_id)
        except Exception as exc:
            # 仅初始目标明确返回 HTTP 404（不存在）时允许交由下游报 404；其余异常一律 fail-closed
            if cur_id == iid and _is_explicit_404_error(exc):
                return None, False, False
            return None, True, False

        sid_self, conflict_self = _parse_session_draft_folder(item)
        if conflict_self:
            return None, True, False
        if sid_self:
            return sid_self, False, cur_id == iid

        meta = _node_meta(item)
        if str(meta.get("systemRole") or "") == SYSTEM_ROLE_DRAFTS_ROOT:
            return None, True, False

        parent_refs: List[str] = []
        subdoc_of = meta.get("subdocOf")
        if isinstance(subdoc_of, str) and subdoc_of.strip():
            parent_refs.append(subdoc_of.strip())
        pid_raw = item.get("parentId")
        if pid_raw not in (None, ""):
            pid_s = str(pid_raw).strip()
            if pid_s and pid_s not in parent_refs:
                parent_refs.append(pid_s)

        if not parent_refs:
            # 不在扁平树内却无父指针（非用户根）→ 无法确认安全归属，保守 fail-closed
            if index.user_root_id and cur_id == index.user_root_id:
                return None, False, False
            return None, True, False

        for pref in parent_refs:
            if pref in index.ambiguous_draft_node_ids or pref in index.tmp_root_ids:
                return None, True, False
            anc_owner = index.node_owner_session.get(pref)
            if anc_owner is not None:
                return anc_owner, False, False
            if pref in index.by_id:
                # 已命中的正式非草稿树节点：安全（但若有多父引用，继续核对其余引用）
                continue
            frontier.append(pref)

    return None, False, False


def _is_reserved_system_name(name: Optional[str]) -> Tuple[bool, str]:
    nm = str(name or "").strip()
    low = nm.lower()
    if low.startswith(SESSION_DRAFT_PREFIX):
        return True, "禁止将普通文件夹或文档命名/重命名为系统保留前缀 session-drafts-*。"
    return False, ""


async def guard_reserved_name_change(
    new_name: Optional[str],
    *,
    parent_id: Optional[str] = None,
    item_id: Optional[str] = None,
    base_url: str,
    auth_header: str,
    flat_tree: Optional[List[Any]] = None,
) -> Optional[Dict[str, Any]]:
    """防止命名劫持：禁止 Agent 创建/重命名/移动普通目录为根下 `tmp` 或任意 `session-drafts-*`。"""
    nm = str(new_name or "").strip()
    if not nm:
        return None
    bad_prefix, reason = _is_reserved_system_name(nm)
    if bad_prefix:
        return {"success": False, "error_code": "reserved_draft_name", "error": reason}

    if nm != DRAFT_ROOT_FOLDER_NAME:
        return None

    try:
        flat = flat_tree if flat_tree is not None else await get_tree(base_url, auth_header)
    except Exception as exc:
        return {
            "success": False,
            "error_code": "draft_auth_check_unavailable",
            "error": f"无法校验保留目录名约束: {exc}",
        }
    index = classify_draft_tree(flat)

    effective_parent: Optional[str] = str(parent_id).strip() if parent_id not in (None, "") else None
    if effective_parent is None and item_id:
        existing = index.by_id.get(str(item_id).strip())
        if existing is not None:
            p = existing.get("parentId")
            effective_parent = str(p).strip() if p not in (None, "") else ""
        else:
            return {
                "success": False,
                "error_code": "reserved_draft_name",
                "error": "无法核实节点父目录，已拒绝重命名为系统保留名 tmp。",
            }

    if effective_parent in (None, "") or (index.user_root_id and effective_parent == index.user_root_id):
        return {
            "success": False,
            "error_code": "reserved_draft_name",
            "error": "用户根目录下的 tmp 为对话草稿箱保留路径，禁止通过普通目录创建/重命名/移动占用。",
        }
    return None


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
    """系统目录保护（不作为按文档 ID 文件操作的草稿可见性准入）。

    - `access_mode == "read"`：直接按文档 ID 读取由 FlowDoc 账户鉴权负责，不受草稿区可见授权限制。
    - `access_mode == "write"`：普通文档无论位于正式目录还是任意草稿目录内，均按既有 FlowDoc 账户权限正常读写/移动/删除；
      仅保护草稿系统容器本身（`/tmp` 草稿根与 `session-drafts-*` 文件夹自身不可被删除、重命名或移位）。
    """
    _ = user_id, conversation_id, redis_client
    iid = str(item_id or "").strip()
    if not iid:
        return None
    if access_mode == "read":
        return None

    try:
        flat = flat_tree if flat_tree is not None else await get_tree(base_url, auth_header)
    except Exception as exc:
        return {
            "success": False,
            "error_code": "draft_auth_check_unavailable",
            "error": f"无法校验草稿系统目录保护约束，已拒绝写入: {exc}",
        }
    index = classify_draft_tree(flat)

    if index.is_tmp_root(iid):
        return {
            "success": False,
            "error_code": "draft_root_protected",
            "error": "禁止直接修改、删除或写入 /tmp 草稿根目录；请写入当前对话草稿区（@drafts）。",
        }

    # deleting 墓碑栅栏：禁止任何直接按 ID 的写入/编辑/新建子文档/移入操作落到正在删除的对话草稿区
    uid = str(user_id or "").strip()
    if uid:
        try:
            deleting_ids = await asyncio.to_thread(_deletion_data.list_deleting_conversation_ids, uid)
        except Exception as exc:
            return {
                "success": False,
                "error_code": "conversation_deleting_check_unavailable",
                "error": f"无法核验对话删除状态，已拒绝写入: {exc}",
            }
        if deleting_ids:
            owner_sid = index.owner_of_node(iid)
            is_ambig = index.is_ambiguous(iid)
            if owner_sid is None and not is_ambig and iid not in index.by_id:
                owner_sid, is_ambig, _is_cont = await _resolve_item_owner_session(
                    iid, index, base_url=base_url, auth_header=auth_header
                )
            if is_ambig:
                return {
                    "success": False,
                    "error_code": "draft_access_denied",
                    "error": "目标草稿归属异常或无法校验，已拒绝写入。",
                }
            if owner_sid and owner_sid in deleting_ids:
                return {
                    "success": False,
                    "error_code": "conversation_deleting",
                    "error": "该草稿所属对话正在删除，已禁止写入、修改或新建内容。",
                }

    if iid in index.session_folder_owner:
        if allow_system_container_write or allow_own_session_container_as_parent:
            return None
        return {
            "success": False,
            "error_code": "draft_container_protected",
            "error": "禁止删除、移动或重命名对话草稿区根文件夹本身；请操作其内部文档或将文档移动到正式目录。",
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
    """解析写入目标 `parent_id`（支持 `@drafts` 路由到本对话草稿区；禁止直写 `/tmp` 系统根，普通文档/目录按 FlowDoc 账户权限放行）。"""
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

    if val.rstrip("/") in (f"/{DRAFT_ROOT_FOLDER_NAME}", DRAFT_ROOT_FOLDER_NAME):
        return None, {
            "success": False,
            "error_code": "draft_root_protected",
            "error": "禁止直接写入 /tmp 草稿根目录；请使用 @drafts 写入当前对话草稿区。",
        }

    if not val:
        return "", None

    # guard_item_access 在单次 get_tree() 内统一校验系统容器保护 + deleting 墓碑栅栏；
    # 上游树读取异常一律 fail-closed（绝不在跨会话写入时 fail-open）。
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
    enforce_tree_visibility: bool = True,
) -> Tuple[Optional[str], bool, Optional[Dict[str, Any]]]:
    """解析 `doc_get_tree` / `doc_search` 的 `root_id`。

    - `enforce_tree_visibility=True`（`doc_get_tree`）：受草稿区目录可见授权控制。
    - `enforce_tree_visibility=False`（`doc_search`）：仅解析 `@drafts` 别名，不把树可见性升级为全局搜索门禁。
    """
    _ = base_url, auth_header
    val = str(raw_root_id or "").strip()
    if not val:
        return None, False, None

    index = classify_draft_tree(flat_tree)
    if is_draft_alias(val, conversation_id):
        sid = _normalize_session_id(conversation_id)
        if not sid:
            return None, False, {"success": False, "error_code": "invalid_session_id", "error": "缺少有效对话 ID"}
        if conversation_encryption_status(user_id, sid) == "missing":
            return None, False, {"success": False, "error_code": "invalid_session_id", "error": "对话不存在或无权访问"}
        folder_id = index.primary_session_folder_by_session.get(sid)
        if not folder_id:
            return None, True, None
        return folder_id, False, None

    logical_sid = _extract_logical_session_path(val)
    if logical_sid is not None:
        if enforce_tree_visibility:
            ok, _ = is_draft_session_visible(
                user_id=user_id,
                current_conversation_id=conversation_id,
                target_session_id=logical_sid,
                redis_client=redis_client,
            )
            if not ok:
                return None, False, {
                    "success": False,
                    "error_code": "draft_access_denied",
                    "error": "当前对话未获得该对话草稿区的目录可见授权。",
                }
        folder_id = index.primary_session_folder_by_session.get(logical_sid)
        if not folder_id:
            return None, True, None
        return folder_id, False, None

    if enforce_tree_visibility:
        if index.is_tmp_root(val):
            if val not in index.tmp_has_legacy_formal_children:
                check_vis = _make_request_authorizer(user_id, conversation_id, "read", redis_client)
                if not any(check_vis(sid)[0] for sid in index.session_folder_ids_by_session.keys()):
                    return None, False, {
                        "success": False,
                        "error_code": "draft_access_denied",
                        "error": "当前对话无可查看的草稿区域。",
                    }
        else:
            owner_sid = index.node_owner_session.get(val)
            if owner_sid is not None:
                ok, _ = is_draft_session_visible(
                    user_id=user_id,
                    current_conversation_id=conversation_id,
                    target_session_id=owner_sid,
                    redis_client=redis_client,
                )
                if not ok:
                    return None, False, {
                        "success": False,
                        "error_code": "draft_access_denied",
                        "error": "当前对话未获得该对话草稿区的目录可见授权。",
                    }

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
    """删除前全量预检，任一节点无权或为草稿系统容器则整批拒绝。"""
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
    """移动校验（含防止将名为 tmp 的普通目录移入用户根造成劫持）。"""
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

    # 防止把名为 tmp 或 session-drafts-* 的目录移入受保护位置造成命名劫持
    index = classify_draft_tree(flat)
    src_node = index.by_id.get(iid)
    if src_node is not None and str(src_node.get("type") or "") == "folder":
        name_err = await guard_reserved_name_change(
            str(src_node.get("name") or ""),
            parent_id=resolved_parent,
            base_url=base_url,
            auth_header=auth_header,
            flat_tree=flat,
        )
        if name_err:
            return None, name_err

    return resolved_parent, None


def _canonicalize_attachment_url_path(source_url: Optional[str]) -> Tuple[str, bool]:
    """对 URL path 执行循环解码 + 反斜杠归一 + 连续斜杠折叠 + RFC 3986 normpath。

    返回 `(normalized_path, mentions_doc_attachments)`：
    - 只要解码前或规范化后任一形态提及 `DOC_ATTACHMENTS` 即标记 `mentions_doc_attachments=True`，
      供上层在无法可靠解析 `doc_id`（例如 `DOC_ATTACHMENTS/..` 或 `DOC_ATTACHMENTS/`）时 fail-closed。
    """
    raw = str(source_url or "").strip()
    if not raw:
        return "", False
    try:
        parsed = urlparse(raw)
        path = parsed.path or ""
        if not path and "://" not in raw:
            path = raw.split("?", 1)[0].split("#", 1)[0]
    except Exception:
        path = raw

    decoded = path
    for _ in range(4):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    decoded = decoded.replace("\\", "/")
    collapsed = re.sub(r"/{2,}", "/", decoded)
    norm = posixpath.normpath(collapsed) if collapsed else ""
    if collapsed.endswith("/") and norm not in ("", "/"):
        norm = norm + "/"
    mentions = ("doc_attachments" in collapsed.lower()) or ("doc_attachments" in norm.lower())
    return norm, mentions


def url_mentions_doc_attachments(source_url: Optional[str]) -> bool:
    """判断 URL（经解码/归一化前后）是否涉及 `DOC_ATTACHMENTS` 路径。"""
    _, mentions = _canonicalize_attachment_url_path(source_url)
    return mentions


def extract_doc_id_from_attachment_url(source_url: Optional[str]) -> Optional[str]:
    """规范化 URL 路径后提取 `DOC_ATTACHMENTS/<doc_id>/...` 中的源 `doc_id`。

    注意：仅用于应用层防跨对话工具误用/绕过，**不能**替代公网 COS 桶的对象级鉴权。
    """
    norm, mentions = _canonicalize_attachment_url_path(source_url)
    if not mentions or not norm:
        return None
    m = _DOC_ATTACHMENTS_KEY_RE.search(norm)
    if not m:
        return None
    did = m.group(1).strip()
    if not did or did in (".", ".."):
        return None
    return did


async def guard_attachment_urls(
    urls: Sequence[str],
    *,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
    flat_tree: Optional[List[Any]] = None,
    redis_client: Any = None,
    require_draft_write: bool = False,
) -> Optional[Dict[str, Any]]:
    """结构化校验 `DOC_ATTACHMENTS` 链接，仅拦截畸形路径穿越；不将公网附件当作草稿可见授权门禁。"""
    _ = user_id, conversation_id, base_url, auth_header, flat_tree, redis_client, require_draft_write
    for u in urls:
        norm, mentions = _canonicalize_attachment_url_path(u)
        if not mentions:
            continue
        m = _DOC_ATTACHMENTS_KEY_RE.search(norm) if norm else None
        did = m.group(1).strip() if m else ""
        if not did or did in (".", ".."):
            return {
                "success": False,
                "error_code": "draft_attachment_denied",
                "error": "检测到畸形或含路径穿越的 DOC_ATTACHMENTS 链接，已拒绝访问。",
            }
    return None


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
    """校验附件挂载：目标 doc 必须可写，且源 URL 若指向 `DOC_ATTACHMENTS/<src_id>/` 则源 doc 必须具备读权限。"""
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

    return await guard_attachment_urls(
        [source_url],
        user_id=user_id,
        conversation_id=conversation_id,
        base_url=base_url,
        auth_header=auth_header,
        flat_tree=flat,
        redis_client=redis_client,
        require_draft_write=False,
    )


async def filter_sync_overview_docs(
    docs: List[Dict[str, Any]],
    *,
    user_id: str,
    conversation_id: str,
    base_url: str,
    auth_header: str,
    redis_client: Any = None,
) -> List[Dict[str, Any]]:
    """过滤 `sync_overview` 返回列表，剔除当前对话无权读取（及全部加密对话）的草稿文档。"""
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


# ── Flops HTTP/WS 代理层安全边界（双视角目录树 + 系统容器与异常冲突节点保护）────

def _decrypt_title_ciphertext(raw_ct: Any, key: bytes) -> Optional[str]:
    if not isinstance(raw_ct, str) or not raw_ct.strip():
        return None
    try:
        dec = _grants.decrypt_value(raw_ct.strip(), key)
        if isinstance(dec, str) and dec.strip():
            return dec.strip()
    except Exception:
        return None
    return None


def _resolve_draft_session_title(
    user_id: str,
    session_id: str,
    *,
    current_conversation_id: Optional[str] = None,
    redis_client: Any = None,
) -> Optional[str]:
    """解析草稿分组对应的对话标题（仅用于 UI 展示，解密失败安全回退 None）。

    - 明文对话：读取 SQLite `title`。
    - 加密对话：仅当当前请求上下文已通过 `X-Flops-K-Conv-Wire` 提供有效 `K_conv` 且
      为本对话自身或已获完整正文授权（含自 spawn 加密子对话）时，用已验真密钥解密 `title_ciphertext`。
    """
    uid = (user_id or "").strip()
    sid = _normalize_session_id(session_id)
    if not uid or not sid:
        return None
    try:
        row = _conversation_data.get_conversation(sid)
    except Exception:
        return None
    if row is None or str(row.get("user_id") or "") != uid:
        return None
    if not bool(row.get("encrypted")):
        title = str(row.get("title") or "").strip()
        return title or None

    cur_cid = _normalize_session_id(current_conversation_id)
    if not cur_cid:
        return None
    current_key = get_active_kconv()
    if current_key is None or len(current_key) != 32:
        return None
    r = redis_client if redis_client is not None else redis_clients.redis_client_user
    if r is None:
        return None
    if _refs.validated_self_key(r, uid, cur_cid, current_key) is None:
        return None

    if sid == cur_cid:
        return _decrypt_title_ciphertext(row.get("title_ciphertext"), current_key)

    try:
        current_meta = _grants.authoritative_meta(r, uid, cur_cid)
    except Exception:
        return None
    target_meta: Dict[str, Any] = {
        **cast(Dict[str, Any], row.get("meta") or {}),
        **{k: v for k, v in row.items() if k != "meta"},
    }
    child_k = _resolve_encrypted_child_key(current_meta, current_key, target_meta, cur_cid, sid)
    if child_k is not None and _validate_target_key_against_row(row, sid, child_k):
        return _decrypt_title_ciphertext(row.get("title_ciphertext"), child_k)
    try:
        granted_k = _grants.grant_key(current_meta, current_key, sid, scope="read")
    except Exception:
        granted_k = None
    if granted_k is not None and _validate_target_key_against_row(row, sid, granted_k):
        return _decrypt_title_ciphertext(row.get("title_ciphertext"), granted_k)
    return None


def _attach_draft_section_meta(node: Dict[str, Any], section_info: Dict[str, Any]) -> Dict[str, Any]:
    """在节点浅拷贝的 `meta._draftSection` 上写入草稿区结构化元信息，不改写原始 `name`。"""
    copy_node = dict(node)
    raw_meta = copy_node.get("meta")
    meta_copy: Dict[str, Any] = dict(cast(Dict[str, Any], raw_meta)) if isinstance(raw_meta, dict) else {}
    meta_copy["_draftSection"] = section_info
    copy_node["meta"] = meta_copy
    return copy_node


def filter_proxy_tree_for_session(
    flat: List[Any],
    *,
    user_id: str,
    current_conversation_id: str,
    redis_client: Any = None,
) -> List[Dict[str, Any]]:
    """聊天内文档侧栏视角（Perspective A）：供 `GET /api/flowdoc/tx/tree?conversation_id=<cid>` 使用。

    - 严格按 `authorize_session_draft_access` 服务端过滤：仅保留当前对话自有草稿与当前对话
      已获有效完整正文访问授权的其他对话草稿（只读）；未授权对话草稿彻底剔除，不返回给前端；
    - 不改写节点原始 `name`，通过 `meta._draftSection` 提供结构化草稿区元信息，由前端在
      正常用户目录下方独立渲染「Flops草稿区」；
    - 当无任何可访问草稿且 `/tmp` 不含既有正式文档时，连同 `/tmp` 一并隐藏。
    """
    cur_cid = _normalize_session_id(current_conversation_id)
    index = classify_draft_tree(flat)
    check_read = _make_request_authorizer(user_id, current_conversation_id, "read", redis_client)

    allowed_sessions: Set[str] = set()
    for sid in index.session_folder_ids_by_session.keys():
        ok, _ = check_read(sid)
        if ok:
            allowed_sessions.add(sid)

    visible_tmp_roots: Set[str] = set(index.tmp_has_legacy_formal_children)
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
        if not nid or nid in index.ambiguous_draft_node_ids:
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

    title_cache: Dict[str, Optional[str]] = {}
    out: List[Dict[str, Any]] = []
    for node in filtered:
        nid = str(node.get("id") or "").strip()
        copy_node = dict(node)
        raw_ch = copy_node.get("children")
        if isinstance(raw_ch, list):
            copy_node["children"] = [c for c in cast(List[Any], raw_ch) if str(c).strip() in visible_ids]
        if nid in index.tmp_root_ids:
            copy_node = _attach_draft_section_meta(
                copy_node,
                {
                    "role": "root",
                    "hasLegacyFormalChildren": nid in index.tmp_has_legacy_formal_children,
                },
            )
        elif nid in index.session_folder_owner:
            sid = index.session_folder_owner[nid]
            if sid not in title_cache:
                title_cache[sid] = _resolve_draft_session_title(
                    user_id,
                    sid,
                    current_conversation_id=cur_cid,
                    redis_client=redis_client,
                )
            is_cur = bool(cur_cid and sid == cur_cid)
            copy_node = _attach_draft_section_meta(
                copy_node,
                {
                    "role": "session",
                    "sessionId": sid,
                    "isCurrent": is_cur,
                    "readOnly": False,
                    "canRevokeVisibility": not is_cur,
                    "conversationTitle": title_cache[sid],
                },
            )
        out.append(copy_node)
    return out


def prepare_proxy_children_order_request(
    flat: List[Any],
    *,
    target_item_id: str,
    requested_children: List[str],
    user_id: str,
    current_conversation_id: str,
    tree_scope: str = "",
    redis_client: Any = None,
) -> Tuple[List[str], Set[str]]:
    """为代理转发的 `PUT /api/flowdoc/tx/item/{id}/children-order` 透明保留被隐藏的系统草稿根 `/tmp`。

    安全与兼容约束：
    - 仅在 `target_item_id` 确为当前登录用户自身根目录（`parentId is None`、`type == "folder"`、非虚拟节点）
      时生效；对任何子目录或他人共享/寄居目录不做任何补齐，原样透传由 flowdoc-server 事务校验；
    - 仅允许补齐本用户根目录下**不含既有正式文档的纯系统 `/tmp` 草稿根**（`tmp_root_ids - tmp_has_legacy_formal_children`），
      绝不补齐任何普通正式文档、含正式文档的旧 `/tmp` 或其他存活项，因此无法借此静默删除其他存活项；
    - 不剔除 `requested_children` 中的未知/非法/外挂 ID，交由 flowdoc-server 在 Redis WATCH 事务内统一拒绝对账；
    - 返回 `(merged_children, response_strip_ids)`：合并时按原 `root.children` 相对位置插回被隐藏 `/tmp`、保持所有可见项顺序不变，
      且 `response_strip_ids` 标记所有对当前视图不可见的 `/tmp` ID，由代理在 `200` 响应中剥离以防泄漏隐藏目录。
    """
    tid_target = str(target_item_id or "").strip()
    req_list = [str(c).strip() for c in requested_children]
    if not tid_target:
        return (req_list, set())

    own_root: Optional[Dict[str, Any]] = None
    for raw in flat:
        if not isinstance(raw, dict):
            continue
        node = cast(Dict[str, Any], raw)
        if node.get("parentId") is None and node.get("type") == "folder" and not node.get("isVirtual"):
            own_root = node
            break
    if own_root is None or str(own_root.get("id") or "").strip() != tid_target:
        return (req_list, set())

    raw_ch_val = own_root.get("children")
    raw_root_children: List[str] = (
        [str(c).strip() for c in cast(List[Any], raw_ch_val) if str(c).strip()]
        if isinstance(raw_ch_val, list)
        else []
    )
    if not raw_root_children:
        return (req_list, set())

    index = classify_draft_tree(flat)
    eligible_tmp_ids: Set[str] = set()
    for tmp_id in index.tmp_root_ids:
        if tmp_id in index.tmp_has_legacy_formal_children:
            continue
        if tmp_id not in raw_root_children:
            continue
        tmp_node = index.by_id.get(tmp_id)
        if tmp_node is None or str(tmp_node.get("parentId") or "").strip() != tid_target:
            continue
        eligible_tmp_ids.add(tmp_id)

    if not eligible_tmp_ids:
        return (req_list, set())

    cid = str(current_conversation_id or "").strip()
    scope_norm = str(tree_scope or "").strip().lower()
    is_session_view = bool(cid or scope_norm == "session")

    session_hidden_tmp_ids: Set[str] = set()
    if is_session_view:
        check_read = _make_request_authorizer(user_id, cid, "read", redis_client)
        allowed_sessions: Set[str] = set()
        for sid in index.session_folder_ids_by_session.keys():
            ok, _ = check_read(sid)
            if ok:
                allowed_sessions.add(sid)
        visible_tmp_roots: Set[str] = set(index.tmp_has_legacy_formal_children)
        for sid in allowed_sessions:
            for fid in index.session_folder_ids_by_session.get(sid, ()):
                fnode = index.by_id.get(fid)
                if fnode is None:
                    continue
                fpid = str(fnode.get("parentId") or "").strip()
                if fpid in index.tmp_root_ids:
                    visible_tmp_roots.add(fpid)
        session_hidden_tmp_ids = {t for t in eligible_tmp_ids if t not in visible_tmp_roots}
        preserve_candidates = session_hidden_tmp_ids
    else:
        # 兼容未落库新对话（Desktop treeScope=session 隐藏了 /tmp，但旧客户端 updateChildrenOrder
        # 未带 conversation_id/scope 参数）：若客户端未包含纯系统 /tmp 则透明保留并在响应中剥离；
        # Docs 模式客户端原本已含 /tmp，req_set 已命中故原样透传不改写。
        preserve_candidates = eligible_tmp_ids

    req_set = set(req_list)
    to_insert: List[Tuple[int, str]] = []
    auto_preserved: Set[str] = set()
    for tmp_id in preserve_candidates:
        if tmp_id not in req_set:
            to_insert.append((raw_root_children.index(tmp_id), tmp_id))
            auto_preserved.add(tmp_id)

    merged = list(req_list)
    to_insert.sort(key=lambda pair: pair[0])
    for orig_idx, tmp_id in to_insert:
        merged.insert(min(orig_idx, len(merged)), tmp_id)

    response_strip_ids = set(session_hidden_tmp_ids) | auto_preserved
    return (merged, response_strip_ids)


def filter_proxy_tree_nodes(
    flat: List[Any],
    *,
    user_id: str,
    annotate_draft_sections: bool = False,
) -> List[Dict[str, Any]]:
    """Docs 全量视角（Perspective B）：供 `GET /api/flowdoc/tx/tree`（无 conversation_id）使用。

    - 保留用户本人全部正式文档及明文/加密对话草稿（不以某条聊天授权筛选）；
    - 仅剔除归属冲突或元信息损坏的异常草稿节点（`ambiguous_draft_node_ids`）；
    - `annotate_draft_sections=True` 时，为 `/tmp` 与 `session-drafts-*` 附加 `meta._draftSection`
      （含明文对话标题），供 Docs 模式底部独立「Flops草稿区」按对话分组展示。
    """
    index = classify_draft_tree(flat)
    if not index.ambiguous_draft_node_ids and not annotate_draft_sections:
        return [cast(Dict[str, Any], n) for n in flat if isinstance(n, dict)]

    visible_ids: Set[str] = set()
    kept: List[Dict[str, Any]] = []
    for raw in flat:
        if not isinstance(raw, dict):
            continue
        node = cast(Dict[str, Any], raw)
        nid = str(node.get("id") or "").strip()
        if not nid or nid in index.ambiguous_draft_node_ids:
            continue
        visible_ids.add(nid)
        kept.append(node)

    title_cache: Dict[str, Optional[str]] = {}
    out: List[Dict[str, Any]] = []
    for node in kept:
        nid = str(node.get("id") or "").strip()
        copy_node = dict(node)
        raw_ch = copy_node.get("children")
        if isinstance(raw_ch, list):
            copy_node["children"] = [c for c in cast(List[Any], raw_ch) if str(c).strip() in visible_ids]
        if annotate_draft_sections:
            if nid in index.tmp_root_ids:
                copy_node = _attach_draft_section_meta(
                    copy_node,
                    {
                        "role": "root",
                        "hasLegacyFormalChildren": nid in index.tmp_has_legacy_formal_children,
                    },
                )
            elif nid in index.session_folder_owner:
                sid = index.session_folder_owner[nid]
                if sid not in title_cache:
                    title_cache[sid] = _resolve_draft_session_title(user_id, sid)
                copy_node = _attach_draft_section_meta(
                    copy_node,
                    {
                        "role": "session",
                        "sessionId": sid,
                        "isCurrent": False,
                        "readOnly": False,
                        "conversationTitle": title_cache[sid],
                    },
                )
        out.append(copy_node)
    return out


def list_proxy_blocked_draft_ids(flat: List[Any], *, user_id: str) -> Tuple[Set[str], Set[str]]:
    """返回代理层应屏蔽的异常冲突草稿节点集合 `(blocked_node_ids, blocked_base_ids)`。

    正常归属的明文与加密对话草稿均允许用户本人通过代理读写，不在此集合中。
    """
    _ = user_id
    index = classify_draft_tree(flat)
    blocked_nodes: Set[str] = set(index.ambiguous_draft_node_ids)
    blocked_bases: Set[str] = set()
    for bid, nid in index.flowbase_node_by_base_id.items():
        if nid in blocked_nodes:
            blocked_bases.add(bid)
            blocked_bases.add(nid)
    return blocked_nodes, blocked_bases


def is_protected_proxy_meta_mutation(
    meta_dict: Dict[str, Any], *, is_draft_or_container: bool
) -> Optional[str]:
    """阻止经代理直接篡改草稿系统元信息（systemRole / sessionId），防止命名/归属劫持。"""
    _ = is_draft_or_container
    for reserved_key in ("systemRole", "sessionId"):
        if reserved_key in meta_dict:
            return f"禁止经代理直接写入或篡改草稿系统元信息字段 {reserved_key}。"
    return None


async def guard_proxy_attachment_urls(
    urls: Sequence[str],
    *,
    user_id: str,
    base_url: str,
    auth_header: str,
    flat_tree: Optional[List[Any]] = None,
) -> Optional[Tuple[int, str, str]]:
    """供 Flops 代理路由（如 `/api/paper/debug-extract-meta`）拦截畸形/路径穿越或异常草稿附件链接。"""
    src_doc_ids: List[str] = []
    for u in urls:
        norm, mentions = _canonicalize_attachment_url_path(u)
        if not mentions:
            continue
        m = _DOC_ATTACHMENTS_KEY_RE.search(norm) if norm else None
        did = m.group(1).strip() if m else ""
        if not did or did in (".", ".."):
            return (
                403,
                "draft_attachment_denied",
                "检测到畸形或含路径穿越的 DOC_ATTACHMENTS 链接，已拒绝代理转发。",
            )
        if did not in src_doc_ids:
            src_doc_ids.append(did)
    if not src_doc_ids:
        return None
    try:
        flat = flat_tree if flat_tree is not None else await get_tree(base_url, auth_header)
    except Exception as exc:
        return (503, "draft_auth_check_unavailable", f"无法校验附件草稿权限: {exc}")
    for did in src_doc_ids:
        pb = await guard_proxy_item_access(
            did,
            user_id=user_id,
            base_url=base_url,
            auth_header=auth_header,
            is_mutation=False,
            flat_tree=flat,
        )
        if pb is not None:
            return pb
    return None


async def guard_proxy_item_access(
    item_id: str,
    *,
    user_id: str,
    base_url: str,
    auth_header: str,
    is_mutation: bool,
    allow_session_container_as_parent: bool = False,
    flat_tree: Optional[List[Any]] = None,
) -> Optional[Tuple[int, str, str]]:
    """供 Flops 代理路由（`/api/flowdoc/*`, `/api/base/*`, `/api/paper/*`, `/api/feishu/*`）使用。

    返回 `None` 表示允许放行；否则返回 `(http_status, error_code, error_message)`：
    - 用户本人可正常读写自己名下的正式文档及明文/加密对话草稿；
    - 任何对 `/tmp` 草稿根（含混存既有正式文档与草稿箱的 `/tmp`）或 `session-drafts-*` 容器本身的删/改名/移位一律 403 拦截；
    - 归属冲突/异常草稿节点 403 拦截；上游校验失败 503 fail-closed。
    """
    _ = user_id
    iid = str(item_id or "").strip()
    if not iid:
        return None
    try:
        flat = flat_tree if flat_tree is not None else await get_tree(base_url, auth_header)
    except Exception as exc:
        return (503, "draft_auth_check_unavailable", f"无法校验草稿区安全策略: {exc}")

    index = classify_draft_tree(flat)
    if index.is_tmp_root(iid):
        if is_mutation:
            has_any_session_drafts = any(
                str(index.by_id.get(fid, {}).get("parentId") or "").strip() == iid
                for fids in index.session_folder_ids_by_session.values()
                for fid in fids
            )
            if iid not in index.tmp_has_legacy_formal_children:
                return (
                    403,
                    "draft_root_protected",
                    "禁止经代理删除、重命名或移动对话草稿箱根目录 /tmp。",
                )
            if has_any_session_drafts and not allow_session_container_as_parent:
                return (
                    403,
                    "draft_root_protected",
                    "该 /tmp 目录内包含对话草稿箱，禁止经代理删除、重命名或移动 /tmp 本身。",
                )
        return None

    owner_sid, is_ambiguous, is_container = await _resolve_item_owner_session(
        iid, index, base_url=base_url, auth_header=auth_header
    )
    if is_ambiguous:
        return (403, "draft_access_denied", "目标草稿归属异常或无法校验，已拒绝访问。")
    if owner_sid is None:
        return None

    if is_mutation:
        uid = str(user_id or "").strip()
        if uid:
            try:
                is_del = await asyncio.to_thread(
                    _deletion_data.is_conversation_deleting, owner_sid, user_id=uid
                )
            except Exception as exc:
                return (
                    503,
                    "conversation_deleting_check_unavailable",
                    f"无法核验草稿所属对话删除状态，已拒绝代理写入: {exc}",
                )
            if is_del:
                return (
                    409,
                    "conversation_deleting",
                    "目标对话正在删除，已禁止经代理向该对话草稿区写入、新建、编辑或移入内容。",
                )

    if is_mutation and is_container and not allow_session_container_as_parent:
        return (
            403,
            "draft_container_protected",
            "禁止经代理删除、移动或重命名对话草稿箱容器目录本身；请操作其内部文档或显式清理对话草稿。",
        )
    return None


async def inspect_session_draft_folders(
    *,
    base_url: str,
    auth_header: str,
    user_id: str,
    conversation_ids: Iterable[str],
) -> Dict[str, Any]:
    """只读检查给定对话集合在 FlowDoc 中是否存在会话草稿目录或歧义草稿节点（绝不执行任何删除）。

    用于安全止血期 fail-closed 护栏：
    - 未配置 `base_url`（非 FlowDoc 环境/隔离单测）→ `ok=True, has_drafts=False`；
    - 配置了 `base_url` 但缺 `auth_header` 或 `get_tree` 异常 → `ok=False, has_drafts=True`（保守拒绝）；
    - 任一目标对话存在草稿目录，或树中存在歧义草稿节点导致无法可靠识别草稿归属 → `ok=True, has_drafts=True`（保守拒绝）。
    """
    uid = (user_id or "").strip()
    cids: List[str] = []
    seen: Set[str] = set()
    for raw_cid in conversation_ids:
        sid = _normalize_session_id(raw_cid)
        if sid and sid not in seen:
            seen.add(sid)
            cids.append(sid)
    if not uid or not cids:
        return {
            "ok": False,
            "has_drafts": True,
            "error_code": "invalid_identity",
            "http_status": 400,
            "reason": "invalid_identity",
            "draft_cids": [],
            "ambiguous_ids": [],
        }
    if not base_url:
        return {
            "ok": True,
            "has_drafts": False,
            "reason": "flowdoc_unconfigured",
            "draft_cids": [],
            "ambiguous_ids": [],
        }
    if not auth_header:
        return {
            "ok": False,
            "has_drafts": True,
            "error_code": "flowdoc_auth_unavailable",
            "http_status": 503,
            "reason": "FlowDoc auth header unavailable",
            "draft_cids": [],
            "ambiguous_ids": [],
        }
    try:
        flat = await get_tree(base_url, auth_header)
    except Exception as exc:
        return {
            "ok": False,
            "has_drafts": True,
            "error_code": "flowdoc_tree_unavailable",
            "http_status": 503,
            "reason": str(exc),
            "draft_cids": [],
            "ambiguous_ids": [],
        }
    index = classify_draft_tree(flat)
    draft_cids = [sid for sid in cids if bool(index.session_folder_ids_by_session.get(sid))]
    ambiguous_ids = sorted(index.ambiguous_draft_node_ids)
    target_fids: List[str] = []
    for sid in draft_cids:
        for fid in index.session_folder_ids_by_session.get(sid, ()):
            if not index.is_tmp_root(fid) and not index.is_ambiguous(fid):
                target_fids.append(fid)
    oversized_anchors = _find_oversized_atomic_anchors(index, target_fids) if target_fids else []
    oversized_anchor_ids = [str(a["id"]) for a in oversized_anchors]
    return {
        "ok": True,
        "has_drafts": bool(draft_cids or ambiguous_ids),
        "draft_cids": draft_cids,
        "ambiguous_ids": ambiguous_ids,
        "oversized_anchor_ids": oversized_anchor_ids,
        "oversized_anchors": oversized_anchors,
    }


# 单个非文件夹锚点文档（含其所有挂树子项与未挂树 `meta.subdocs`）允许单次原子删除的节点上限。
# 严格低于 `flowdoc-server` `MAX_DELETE_NODES = 1000` 事务上限，留足祖先/元数据读取余量。
# 超过此上限的单锚点绝不可拆分子文档分批删除（防止分块间隙用户转正导致子文档部分丢失）。
MAX_ATOMIC_ANCHOR_NODES = 900


def _build_draft_tree_weights(
    index: DraftTreeIndex,
) -> Tuple[Dict[str, List[str]], Dict[str, List[str]], Callable[[str], int]]:
    children_map: Dict[str, List[str]] = {}
    unattached_subdocs: Dict[str, List[str]] = {}
    for nid, node in index.by_id.items():
        kids: List[str] = []
        seen_k: Set[str] = set()
        raw_children = node.get("children")
        if isinstance(raw_children, list):
            for c in cast(List[Any], raw_children):
                cs = str(c or "").strip()
                if cs and cs in index.by_id and cs not in seen_k:
                    seen_k.add(cs)
                    kids.append(cs)
        unattached: List[str] = []
        seen_u: Set[str] = set()
        raw_subdocs = _node_meta(node).get("subdocs")
        if isinstance(raw_subdocs, list):
            for entry in cast(List[Any], raw_subdocs):
                sid_s = ""
                if isinstance(entry, str):
                    sid_s = entry.strip()
                elif isinstance(entry, dict):
                    sid_s = str(cast(Dict[str, Any], entry).get("id") or "").strip()
                if not sid_s:
                    continue
                if sid_s in index.by_id:
                    if sid_s not in seen_k:
                        seen_k.add(sid_s)
                        kids.append(sid_s)
                elif sid_s not in seen_u:
                    seen_u.add(sid_s)
                    unattached.append(sid_s)
        children_map[nid] = kids
        if unattached:
            unattached_subdocs[nid] = unattached

    subtree_size: Dict[str, int] = {}
    visiting: Set[str] = set()

    def _size(nid: str) -> int:
        if nid in subtree_size:
            return subtree_size[nid]
        if nid in visiting:
            return 1
        visiting.add(nid)
        total = 1 + len(unattached_subdocs.get(nid, ()))
        for cid in children_map.get(nid, ()):
            total += _size(cid)
        visiting.discard(nid)
        subtree_size[nid] = total
        return total

    return children_map, unattached_subdocs, _size


def _find_oversized_atomic_anchors(
    index: DraftTreeIndex,
    root_folder_ids: Sequence[str],
    *,
    max_atomic_nodes: int = MAX_ATOMIC_ANCHOR_NODES,
) -> List[Dict[str, Any]]:
    """扫描草稿子树中所有不可作为单次 Redis WATCH 事务原子删除的超大非文件夹锚点文档。"""
    children_map, _unattached, _size = _build_draft_tree_weights(index)
    oversized: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    stack: List[str] = [str(fid).strip() for fid in root_folder_ids if str(fid or "").strip()]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        node = index.by_id.get(cur)
        if not isinstance(node, dict):
            continue
        is_folder = str(node.get("type") or "").strip() == "folder"
        if not is_folder:
            unit_nodes = _size(cur)
            if unit_nodes > max_atomic_nodes:
                oversized.append({"id": cur, "unit_nodes": unit_nodes})
            # 非文件夹锚点本身已是最小不可拆原子单位，不继续下钻其子项
            continue
        for cid in children_map.get(cur, ()):
            if cid not in seen:
                stack.append(cid)
    oversized.sort(key=lambda item: str(item.get("id") or ""))
    return oversized


def _plan_bottom_up_delete_chunk(
    index: DraftTreeIndex,
    root_folder_ids: List[str],
    *,
    max_batch_items: int = 90,
    max_chunk_nodes: int = 400,
    max_atomic_anchor_nodes: int = MAX_ATOMIC_ANCHOR_NODES,
) -> Tuple[List[str], str, Optional[str], Dict[str, str]]:
    """为 `flowdoc-server` `POST /api/tree/items/batch-delete` 规划单次受 WATCH 前置条件保护的原子批次。

    返回 `(chunk_ids, required_ancestor_id, required_ancestor_parent_id, expected_parents)`：
    - 每轮只针对单一草稿根文件夹 `target_root = root_folder_ids[0]` 规划，因此可向 `flowdoc-server`
      传递严格 `required_ancestor_id = target_root`、`required_ancestor_parent_id = tmp_root_id`
      与 `expected_parents`；
    - 精确计入未挂侧栏树（`skipTreeAttach=True`、不在 `index.by_id` 中）的 `meta.subdocs` 节点权重，
      防止多子文档草稿箱（如 350 篇 paper 各带 3 个 subdoc = 1,401 节点）被低估触发 `413 batch_too_large`；
    - **非文件夹锚点绝对不可拆**：绝不下钻非文件夹锚点文档，绝不将其 `meta.subdocs` 或子项拆散到
      多轮分块中删除；当单个锚点 `max_chunk_nodes < unit_nodes <= max_atomic_anchor_nodes` 时，
      单独以 `[anchor_id]` 提交单次原子 Redis WATCH 事务（转正则 0 子项受损，未转正则整体删净）；
      超过 `max_atomic_anchor_nodes` 的超大锚点由调用方在发批前直接 fail-closed 中止。
    """
    target_root = str(root_folder_ids[0]).strip()
    root_node = index.by_id.get(target_root)
    target_root_parent_id = (
        str(root_node.get("parentId") or "").strip() or None
        if isinstance(root_node, dict)
        else None
    )
    children_map, _unattached_subdocs, _size = _build_draft_tree_weights(index)

    def _expected_parents_for(ids: List[str]) -> Dict[str, str]:
        ep: Dict[str, str] = {}
        for iid in ids:
            nd = index.by_id.get(iid)
            pid = str(nd.get("parentId") or "").strip() if isinstance(nd, dict) else ""
            if pid:
                ep[iid] = pid
        return ep

    if _size(target_root) <= max_chunk_nodes:
        return [target_root], target_root, target_root_parent_id, _expected_parents_for([target_root])

    chunk: List[str] = []
    chunk_set: Set[str] = set()
    chunk_nodes = 0

    def _collect(parent_id: str) -> None:
        nonlocal chunk_nodes
        if len(chunk) >= max_batch_items or chunk_nodes >= max_chunk_nodes:
            return
        for child_id in children_map.get(parent_id, ()):
            if len(chunk) >= max_batch_items or chunk_nodes >= max_chunk_nodes:
                return
            if child_id in chunk_set:
                continue
            child_node = index.by_id.get(child_id)
            child_is_folder = isinstance(child_node, dict) and str(child_node.get("type") or "").strip() == "folder"
            sz = _size(child_id)
            if not child_is_folder:
                # 单个非文件夹锚点必须作为不可拆原子单位提交，绝不下钻拆分其子文档
                if sz <= max_chunk_nodes:
                    if chunk_nodes + sz <= max_chunk_nodes:
                        chunk.append(child_id)
                        chunk_set.add(child_id)
                        chunk_nodes += sz
                elif sz <= max_atomic_anchor_nodes:
                    if not chunk:
                        chunk.append(child_id)
                        chunk_set.add(child_id)
                        chunk_nodes += sz
                        return
                continue
            if sz <= max_chunk_nodes:
                if chunk_nodes + sz <= max_chunk_nodes:
                    chunk.append(child_id)
                    chunk_set.add(child_id)
                    chunk_nodes += sz
            else:
                _collect(child_id)

    _collect(target_root)
    chosen = chunk if chunk else [target_root]
    return chosen, target_root, target_root_parent_id, _expected_parents_for(chosen)


async def cleanup_session_draft_folder(
    *,
    base_url: str,
    auth_header: str,
    user_id: str,
    conversation_id: str,
    max_conflict_retries: int = 5,
    max_chunk_rounds: int = 200,
    lock_wait_sec: Optional[float] = None,
    on_round_tick: Optional[Callable[[], Any]] = None,
) -> Dict[str, Any]:
    """清理指定对话的 `/tmp/session-drafts-<sessionid>/`（仅在持久化删除墓碑提交后调用）。

    安全与并发保证：
    - 严格只定位仍直属 `/tmp` 草稿根且归属该 `conversation_id` 的会话草稿文件夹，绝不删除 `/tmp`、
      歧义目录、脱离 `/tmp` 的位移草稿目录、其他对话草稿，或已移入正式目录的转正文档；
    - 树中存在任何歧义草稿节点或脱离 `/tmp` 的位移草稿目录时 fail-closed 返回 `ok=False`；
    - 使用 FlowDoc 原子 `POST /api/tree/items/batch-delete`（同 Redis WATCH 事务内校验
      `required_ancestor_id` + `required_ancestor_parent_id` + `expected_parents` + FlowBase 软删恢复），
      精确计入未挂树 `meta.subdocs` 并对 `413 batch_too_large` 自适应折半缩块；
    - 每轮分块前均复查应急止血开关、续期 Redis 分布式锁、并回调 `on_round_tick` 续期 SQLite 租约；
    - 分布式锁异常/争用/超时未知结果统一转为结构化失败（409/503），交由调用方落退避而非抛未捕获 500；
    - 公共 COS 附件与 FlowDoc 历史 Yjs 快照沿用 FlowDoc 删除语义保留，避免误删共享附件。
    """
    uid = (user_id or "").strip()
    sid = _normalize_session_id(conversation_id)
    if not uid or not sid:
        return {
            "ok": False,
            "deleted": False,
            "error_code": "invalid_identity",
            "http_status": 400,
            "reason": "invalid_identity",
            "deleted_folder_ids": [],
        }
    if not base_url:
        return {
            "ok": True,
            "deleted": False,
            "reason": "flowdoc_unconfigured",
            "deleted_folder_ids": [],
        }
    if not auth_header:
        return {
            "ok": False,
            "deleted": False,
            "error_code": "flowdoc_auth_unavailable",
            "http_status": 503,
            "reason": "FlowDoc auth header unavailable",
            "deleted_folder_ids": [],
        }

    conflict_limit = max(1, int(max_conflict_retries))
    rounds_limit = max(1, int(max_chunk_rounds))
    deleted_folder_ids: Set[str] = set()
    deleted_all_ids: List[str] = []
    chunks_executed = 0
    consecutive_conflicts = 0
    cur_max_batch_items = 90
    cur_max_chunk_nodes = 400

    local_lock = _local_lock_for_user(uid)
    async with local_lock:
        try:
            dist_handle = await _acquire_distributed_lock(uid, wait_sec=lock_wait_sec)
        except DraftAreaError as exc:
            st_lock = 409 if exc.code in ("draft_lock_timeout", "draft_lock_busy") else 503
            return {
                "ok": False,
                "deleted": False,
                "error_code": exc.code or "draft_lock_unavailable",
                "http_status": st_lock,
                "reason": exc.message,
                "deleted_folder_ids": sorted(deleted_folder_ids),
            }
        except Exception as exc:
            return {
                "ok": False,
                "deleted": False,
                "error_code": "draft_lock_unavailable",
                "http_status": 503,
                "reason": str(exc),
                "deleted_folder_ids": sorted(deleted_folder_ids),
            }
        try:
            for _round in range(rounds_limit):
                if is_draft_cascade_delete_killswitch_active():
                    return {
                        "ok": False,
                        "deleted": False,
                        "error_code": "draft_cascade_delete_temporarily_blocked",
                        "http_status": 409,
                        "reason": "应急止血开关已开启，已中止后续分块草稿清理",
                        "deleted_folder_ids": sorted(deleted_folder_ids),
                        "partial_deleted_ids": deleted_all_ids,
                    }
                if _round > 0:
                    if not await _renew_distributed_lock(dist_handle):
                        return {
                            "ok": False,
                            "deleted": False,
                            "error_code": "draft_lock_lost",
                            "http_status": 409,
                            "reason": "长分块清理期间 Redis 分布式锁续期失败，已安全中止交由后续恢复",
                            "deleted_folder_ids": sorted(deleted_folder_ids),
                            "partial_deleted_ids": deleted_all_ids,
                        }
                    if on_round_tick is not None:
                        tick_res: Any = on_round_tick()
                        if inspect.isawaitable(tick_res):
                            tick_res = await tick_res
                        if isinstance(tick_res, dict):
                            tick_dict = cast(Dict[str, Any], tick_res)
                            if not tick_dict.get("ok", True):
                                return {
                                    "ok": False,
                                    "deleted": False,
                                    "error_code": str(tick_dict.get("error_code") or "round_tick_aborted"),
                                    "http_status": int(tick_dict.get("http_status") or 409),
                                    "reason": str(tick_dict.get("reason") or "round tick aborted cleanup"),
                                    "deleted_folder_ids": sorted(deleted_folder_ids),
                                    "partial_deleted_ids": deleted_all_ids,
                                }
                try:
                    flat = await get_tree(base_url, auth_header)
                except Exception as exc:
                    return {
                        "ok": False,
                        "deleted": False,
                        "error_code": "flowdoc_tree_unavailable",
                        "http_status": 503,
                        "reason": str(exc),
                        "deleted_folder_ids": sorted(deleted_folder_ids),
                        "partial_deleted_ids": deleted_all_ids,
                    }
                index = classify_draft_tree(flat)
                if index.ambiguous_draft_node_ids:
                    return {
                        "ok": False,
                        "deleted": False,
                        "error_code": "ambiguous_draft_nodes",
                        "http_status": 409,
                        "ambiguous_ids": sorted(index.ambiguous_draft_node_ids),
                        "reason": "树中存在无法可靠识别归属的歧义草稿节点，已中止清理",
                        "deleted_folder_ids": sorted(deleted_folder_ids),
                    }
                raw_folder_ids = [
                    fid
                    for fid in index.session_folder_ids_by_session.get(sid, ())
                    if not index.is_tmp_root(fid) and not index.is_ambiguous(fid)
                ]
                # 保守防误删：若会话草稿目录本身已脱离 `/tmp` 草稿根（如被历史直连拖进正式目录），
                # 绝不从正式目录删除，立即 409 fail-closed！
                displaced_ids = [
                    fid
                    for fid in raw_folder_ids
                    if str(index.by_id.get(fid, {}).get("parentId") or "").strip() not in index.tmp_root_ids
                ]
                if displaced_ids:
                    return {
                        "ok": False,
                        "deleted": False,
                        "error_code": "displaced_draft_folder",
                        "http_status": 409,
                        "displaced_folder_ids": sorted(displaced_ids),
                        "reason": "检测到会话草稿目录已脱离 /tmp 草稿根，为防误删正式目录已拒绝清理",
                        "deleted_folder_ids": sorted(deleted_folder_ids),
                    }
                folder_ids = raw_folder_ids
                if not folder_ids:
                    _clear_cached_draft_folder_id(uid, sid)
                    return {
                        "ok": True,
                        "deleted": bool(deleted_all_ids),
                        "reason": "deleted" if deleted_all_ids else "not_found",
                        "deleted_folder_ids": sorted(deleted_folder_ids),
                        "deleted_ids": deleted_all_ids,
                        "chunks_executed": chunks_executed,
                    }

                # 保守防丢子文档：发任何删除批之前，全量扫描草稿树中是否存在不可作为单次 Redis WATCH
                # 事务原子删除的超大非文件夹锚点（> MAX_ATOMIC_ANCHOR_NODES）。一旦命中立即 fail-closed
                # 中止，绝不拆分子文档分批删除，保证该锚点 0 子项受损、转正后内容 100% 完整。
                oversized_anchors = _find_oversized_atomic_anchors(
                    index,
                    folder_ids,
                    max_atomic_nodes=MAX_ATOMIC_ANCHOR_NODES,
                )
                if oversized_anchors:
                    return {
                        "ok": False,
                        "deleted": False,
                        "error_code": "draft_anchor_exceeds_atomic_limit",
                        "http_status": 409,
                        "oversized_anchor_ids": [str(a["id"]) for a in oversized_anchors],
                        "oversized_anchors": oversized_anchors,
                        "reason": (
                            "草稿区中存在内嵌子文档超过单次原子清理上限的文档，为防止并发转正时丢失子文档，"
                            "已立即中止自动清理且未删除该文档的任何子项；请先在文档目录中移出该文档或手动清理后再重试。"
                        ),
                        "deleted_folder_ids": sorted(deleted_folder_ids),
                        "partial_deleted_ids": deleted_all_ids,
                    }

                chunk_ids, req_ancestor_id, req_ancestor_parent_id, exp_parents = _plan_bottom_up_delete_chunk(
                    index,
                    folder_ids,
                    max_batch_items=cur_max_batch_items,
                    max_chunk_nodes=cur_max_chunk_nodes,
                    max_atomic_anchor_nodes=MAX_ATOMIC_ANCHOR_NODES,
                )
                try:
                    res = await batch_delete_items(
                        base_url,
                        auth_header,
                        chunk_ids,
                        required_ancestor_id=req_ancestor_id,
                        required_ancestor_parent_id=req_ancestor_parent_id,
                        expected_parents=exp_parents,
                    )
                except FlowDocBatchDeleteError as exc:
                    if exc.status_code == 413:
                        # 若单批仅含 1 个非文件夹锚点仍触发 FlowDoc 413（如深层隐藏未挂树子文档或超 8MiB），
                        # FlowDoc 已在 EXEC 前拒绝（0 写入）；绝不可拆分子文档，立即 fail-closed 中止。
                        if len(chunk_ids) == 1:
                            sole_id = chunk_ids[0]
                            sole_node = index.by_id.get(sole_id)
                            sole_is_folder = (
                                isinstance(sole_node, dict)
                                and str(sole_node.get("type") or "").strip() == "folder"
                            )
                            if not sole_is_folder or (cur_max_chunk_nodes <= 1 and cur_max_batch_items <= 1):
                                return {
                                    "ok": False,
                                    "deleted": False,
                                    "error_code": "draft_anchor_exceeds_atomic_limit",
                                    "http_status": 409,
                                    "oversized_anchor_ids": [sole_id],
                                    "reason": (
                                        "草稿区中单个文档及其内嵌子文档超过 FlowDoc 单次原子删除上限（HTTP 413），"
                                        "为防止并发转正时丢失子文档已立即中止清理且未删除任何子项；"
                                        "请先在文档目录中移出该文档或手动清理后再重试。"
                                    ),
                                    "deleted_folder_ids": sorted(deleted_folder_ids),
                                    "partial_deleted_ids": deleted_all_ids,
                                }
                        if cur_max_chunk_nodes > 1 or cur_max_batch_items > 1:
                            next_nodes = max(1, cur_max_chunk_nodes // 2)
                            if len(chunk_ids) == 1:
                                _cm_fb, _un_fb, _sz_fb = _build_draft_tree_weights(index)
                                next_nodes = max(1, min(next_nodes, _sz_fb(chunk_ids[0]) - 1))
                            cur_max_chunk_nodes = next_nodes
                            cur_max_batch_items = max(1, cur_max_batch_items // 2)
                            continue
                    if exc.status_code in (404, 409) and consecutive_conflicts < conflict_limit:
                        consecutive_conflicts += 1
                        await asyncio.sleep(0.05 * consecutive_conflicts)
                        continue
                    return {
                        "ok": False,
                        "deleted": False,
                        "error_code": exc.error_code or (
                            "batch_delete_conflict" if exc.status_code == 409 else "batch_delete_failed"
                        ),
                        "http_status": exc.status_code,
                        "reason": str(exc),
                        "deleted_folder_ids": sorted(deleted_folder_ids),
                        "partial_deleted_ids": deleted_all_ids,
                    }
                except Exception as exc:
                    return {
                        "ok": False,
                        "deleted": False,
                        "error_code": "flowdoc_delete_failed",
                        "http_status": 503,
                        "reason": str(exc),
                        "deleted_folder_ids": sorted(deleted_folder_ids),
                        "partial_deleted_ids": deleted_all_ids,
                    }

                consecutive_conflicts = 0
                chunks_executed += 1
                batch_deleted = cast(List[str], res.get("deleted_ids") or chunk_ids)
                deleted_all_ids.extend(batch_deleted)
                for fid in folder_ids:
                    if fid in chunk_ids or fid in batch_deleted:
                        deleted_folder_ids.add(fid)

            return {
                "ok": False,
                "deleted": False,
                "error_code": "cleanup_rounds_exceeded",
                "http_status": 503,
                "reason": "Draft folder deletion exceeded max chunk rounds; retry to continue",
                "deleted_folder_ids": sorted(deleted_folder_ids),
                "partial_deleted_ids": deleted_all_ids,
            }
        finally:
            await _release_distributed_lock(dist_handle)


# ── 工具定义与处理器：当前对话稳定入口 ──────────────────────────────────────────

TOOL_DOC_GET_DRAFT_AREA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "doc_get_draft_area",
        "description": (
            "获取当前对话专属的 FlowDoc「Flops草稿区」稳定入口（逻辑路径 `/tmp/session-drafts-<sessionid>/`，别名 `@drafts`）。"
            "**适用边界**：仅用于真正临时、过程性、用户通常无需关心的中间资料（如超长网页原文自动留存）或用户明确要求放入「Flops草稿区」/ 草稿时；"
            "用户明确要求创建的正式交付文档/artifact 应放入正式目录，不要默认写入 `@drafts`。"
            "明文与加密对话均可使用（沿用 FlowDoc 明文存储）。"
            "默认 `create=false` 仅检查草稿区是否已存在（按需创建，不空建目录）；传 `create=true` 时幂等创建并返回 `folder_id`。"
            "需写入草稿区时，也可直接在 `doc_create_from_md` / `doc_create_folder` / `doc_move` / `doc_get_tree` / `doc_search` / "
            "`doc_transcription_create` / `doc_paper_import_from_pdf_url` / `doc_paper_import_from_arxiv` / `flowbase_base_create` 中显式将 `parent_id` 或 `root_id` 设为 `\"@drafts\"`。"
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
    uid = (user_id or "").strip()
    sid = _normalize_session_id(conversation_id)
    if not uid or not sid:
        return {"success": False, "error_code": "invalid_session_id", "error": "缺少有效的 conversation_id"}

    if conversation_encryption_status(uid, sid) == "missing":
        return {"success": False, "error_code": "invalid_session_id", "error": "对话不存在或不属于当前用户"}

    logical_path = session_draft_logical_path(sid)
    if create:
        try:
            info = await ensure_session_draft_folder(
                base_url=base_url,
                auth_header=auth_header,
                user_id=uid,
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
                f"当前对话的「{DRAFT_ROOT_DISPLAY_NAME}」已就绪（逻辑路径 {logical_path}，"
                f"folder_id={info['folder_id']}，也可直接使用 parent_id=\"{DRAFT_ALIAS}\"）。"
            ),
        }

    try:
        folder_id, index = await find_session_draft_folder(
            base_url=base_url,
            auth_header=auth_header,
            user_id=uid,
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
                f"当前对话的「{DRAFT_ROOT_DISPLAY_NAME}」尚未创建（按需创建，逻辑路径 {logical_path}）。"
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
            f"当前对话的「{DRAFT_ROOT_DISPLAY_NAME}」（逻辑路径 {logical_path}，"
            f"folder_id={folder_id}，含 {len(direct_children)} 个直接子项）。"
        ),
    }
