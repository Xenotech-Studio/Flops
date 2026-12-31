"""Cobrowser 浏览器窗口状态的服务端持久化（对话 ↔ 窗口 双向索引）。

## 为什么需要它

内建浏览器的窗口注册表原先只活在**各台执行端 Electron 主进程的内存**里
（``FlopsDesktop/main/browserView.js`` 的 ``windows`` / ``convs`` 两个 Map），零落盘、零同步。
后果有二：

1. **跨设备不可见**：Mac 与 XENO-PC 同一对话，各自只看得到自己那台机器的窗口。
2. **重启即失忆**：主进程一退，某对话开过哪些窗口就无从得知。

本模块把窗口记录搬到 Redis，作为**跨设备可见 + 可恢复**的那一份状态。

## 存储模型

窗口记录的权威副本存在 ``win`` 键上；``conv`` / ``exec`` 键是纯索引（Set of window_id），
避免同一条记录在多个对话下重复落地、进而不一致：

- ``cobrowser:win:{uid}:{wid}``   → JSON 窗口记录（权威）
- ``cobrowser:conv:{uid}:{cid}``  → Set[window_id]：该对话 owner + shared 的窗口（对话 → 窗口）
- ``cobrowser:exec:{uid}:{eid}``  → Set[window_id]：该执行端上的普通窗口
- ``cobrowser:newtabs:{uid}``    → Set[window_id]：无设备默认页，所有执行端的副本均可保留

默认页记录为 ``special=newtab``、``executor_id=""``、``newtab-<16hex>`` ID；只有 UI/显式标签
操作可以写它，执行端副本的常规同步不能改写或复活它。关闭共同 meta 后，各执行端对账回收副本。

``window_id`` 由执行端侧命名空间化为 ``{executor_id}:{本机 win-N}``——主进程内的序号是 per-process
的，两台机器都会产出 ``win-1``，不做前缀就会在服务端互相踩踏。

## 生命周期

记录带 30 天 TTL，每次写入刷新。窗口关闭 / 对话删除时显式删除；执行端重启时用
:func:`replace_executor_windows` 全量对账，把该执行端上已不存在的窗口一次性清掉
（避免主进程被 kill 时来不及上报造成的悬挂记录）。

## meta 先行（标签的开/关由 UI 直接写这里）

标签条是**这份 meta 的即时投影**，不是某台执行端内存的投影：用户点「＋」/点「×」由 UI 直连
:func:`open_window` / :func:`close_window` 落笔，**与执行端在不在线无关**，立刻生效、立刻反映在
所有设备的标签条上。实体（执行端的 WebContentsView）反过来向 meta 看齐——多退（meta 里没有的
实体静默销毁）、少补（开标签时在线就立刻建，错过推送就降级成影子标签点一下恢复）。

由此确立的权威边界：**标签成员关系（这个对话有哪些标签）以本模块为准**；视图态
（哪个标签在前台、是否跟随 agent）仍是执行端本机权威；实体存活是执行端权威，但由 meta 驱动对账
（见 browserView.js 的 reconcileEntities，用 :func:`list_executor_window_ids` 拉取）。

## 与 per-conversation 分区的关系（重要，别误解）

窗口按 owner 对话落在 ``persist:flopsbrowser:{convId}`` 分区，那是**执行端本机磁盘**上的
cookie/localStorage。本模块同步的只是"这个对话开过哪些窗口（URL/标题/归属）"这层**元数据**，
**不是登录态**。因此：同机重启恢复窗口 → 分区还在 → 登录态保留；换一台设备看到同一条记录并在
那台机器上打开 → 那是另一份分区，需要重新登录。
"""
from __future__ import annotations

import json
import hashlib
import logging
import re
import secrets
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple, cast

logger = logging.getLogger(__name__)


class CobrowserStorageError(RuntimeError):
    """Raised when Redis storage is unavailable, unreadable, or contains corrupt cobrowser data."""


# 记录 TTL：窗口是易失资源，30 天没有任何更新即可认为不再有意义。每次写入刷新。
TTL_SECONDS = 30 * 24 * 3600

# 单对话窗口数上限：防御异常执行端把注册表刷爆（正常用法远低于此）。
MAX_WINDOWS_PER_CONV = 200
# restore-authority 单次 Lua 原子快照的每索引集合条目上限：防御异常客户端把 sharedconv/conv
# 刷到数千上万条导致单线程 Redis Lua 长时间阻塞；正常对话远低于此。超出时 fail-closed 返回 503。
MAX_RESTORE_AUTHORITY_ENTRIES = 2000
NEW_TAB_URL = "flops://newtab"

# v2 deliberately separates the durable, cross-device tab identity from an
# Electron/WebContentsView replica.  Keep this namespace alongside the v1
# window store during the client migration; old clients still read/write v1.
SHARED_TAB_PREFIX = "cobrowser:sharedtab"
SHARED_CONV_PREFIX = "cobrowser:sharedconv"
SHARED_DEVICE_PREFIX = "cobrowser:shareddev"
SHARED_TOMBSTONE_PREFIX = "cobrowser:sharedtomb"
SHARED_LEGACY_ALIAS_PREFIX = "cobrowser:sharedlegacy"
SHARED_ACTIVE_PREFIX = "cobrowser:sharedactive"
SHARED_CREATE_PREFIX = "cobrowser:sharedcreate"
SHARED_ORDER_PREFIX = "cobrowser:sharedorder"


def is_newtab_url(url: str) -> bool:
    return _s(url).rstrip("/") == NEW_TAB_URL


def _newtab_key(user_id: str) -> str:
    return f"cobrowser:newtabs:{user_id}"


def _shared_tab_key(user_id: str, tab_id: str) -> str:
    return f"{SHARED_TAB_PREFIX}:{user_id}:{tab_id}"


def _shared_conv_key(user_id: str, conversation_id: str) -> str:
    return f"{SHARED_CONV_PREFIX}:{user_id}:{conversation_id}"


def _shared_device_key(user_id: str, device_id: str) -> str:
    return f"{SHARED_DEVICE_PREFIX}:{user_id}:{device_id}"


def _shared_tombstone_key(user_id: str, tab_id: str) -> str:
    return f"{SHARED_TOMBSTONE_PREFIX}:{user_id}:{tab_id}"


def _shared_legacy_alias_key(user_id: str, window_id: str) -> str:
    """Permanent v1->v2 fence, not a cache."""
    return f"{SHARED_LEGACY_ALIAS_PREFIX}:{user_id}:{window_id}"


def _shared_active_key(user_id: str, conversation_id: str) -> str:
    return f"{SHARED_ACTIVE_PREFIX}:{user_id}:{conversation_id}"


def _shared_create_key(user_id: str, conversation_id: str, mutation_id: str) -> str:
    return f"{SHARED_CREATE_PREFIX}:{user_id}:{conversation_id}:{mutation_id}"


def _shared_order_key(user_id: str, conversation_id: str) -> str:
    return f"{SHARED_ORDER_PREFIX}:{user_id}:{conversation_id}"


def is_newtab_id(window_id: str) -> bool:
    return _s(window_id).rsplit(":", 1)[-1].startswith("newtab-")

_ALLOWED_FIELDS = (
    "window_id",
    "executor_id",
    "owner_conversation_id",
    "shared_with",
    "url",
    "title",
    "passive",
    "created_at",
    "updated_at",
    "sort_key",
    "special",
)


def _win_key(user_id: str, window_id: str) -> str:
    return f"cobrowser:win:{user_id}:{window_id}"


def _conv_key(user_id: str, conversation_id: str) -> str:
    return f"cobrowser:conv:{user_id}:{conversation_id}"


def _exec_key(user_id: str, executor_id: str) -> str:
    return f"cobrowser:exec:{user_id}:{executor_id}"


def _s(v: Any) -> str:
    """规整成字符串。

    **必须处理 bytes**：``redis_client_user`` 是 ``decode_responses=False``
    （见 backend/subsystems/user_system/user_apis.py），``smembers`` 拿回来的是 ``set[bytes]``。
    直接 ``str(b"win-1")`` 会得到字面量 ``"b'win-1'"``，索引从此对不上。
    """
    if isinstance(v, (bytes, bytearray)):
        try:
            v = v.decode("utf-8")
        except Exception:  # noqa: BLE001
            return ""
    return str(v or "").strip()


def _conv_ids_of(rec: Dict[str, Any]) -> List[str]:
    """记录涉及的全部对话 id（owner + sharedWith），用于维护 conv 索引。"""
    out: List[str] = []
    owner = _s(rec.get("owner_conversation_id"))
    if owner:
        out.append(owner)
    for c in cast("list[Any]", rec.get("shared_with") or []):
        cid = _s(c)
        if cid and cid not in out:
            out.append(cid)
    return out


def normalize_record(raw: Dict[str, Any], *, executor_id: str) -> Optional[Dict[str, Any]]:
    """把执行端上报的原始条目规整成存储记录；window_id/owner 缺失则丢弃。

    ``window_id`` 必须已由执行端命名空间化（``{executor_id}:{win-N}``）；这里再兜一层，
    没有前缀的补上，避免不同机器的 ``win-1`` 互相覆盖。
    """
    if not isinstance(raw, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— raw 是执行端上报的原始条目（JSON 解码后形状未经校验），保留防御性校验
        return None
    wid = _s(raw.get("window_id"))
    owner = _s(raw.get("owner_conversation_id"))
    if not wid or not owner or is_newtab_id(wid) or raw.get("special") == "newtab":
        # Shared default-page meta is UI-owned; executor replicas must never upsert/revive it.
        return None
    eid = _s(raw.get("executor_id")) or _s(executor_id)
    if eid and not wid.startswith(f"{eid}:"):
        wid = f"{eid}:{wid}"
    shared: List[str] = []
    for c in cast("list[Any]", raw.get("shared_with") or []):
        cid = _s(c)
        if cid and cid != owner and cid not in shared:
            shared.append(cid)
    return {
        "window_id": wid,
        "executor_id": eid,
        "owner_conversation_id": owner,
        "shared_with": shared,
        "url": _s(raw.get("url"))[:2048],
        "title": _s(raw.get("title"))[:512],
        "passive": bool(raw.get("passive")),
        "created_at": int(raw.get("created_at") or 0),
        "updated_at": int(raw.get("updated_at") or 0),
        # 用户排定的标签顺序。**执行端从不上报它**（顺序是对话级的人为编排，跨执行端，
        # 单台机器无从知晓全貌），只由 UI 经 reorder_windows 写入。None = 尚未排过序。
        "sort_key": _opt_int(raw.get("sort_key")),
    }


def _opt_int(v: Any) -> Optional[int]:
    """可空整数：区分「没排过序」(None) 与「排在第 0 位」(0)——用 `int(v or 0)` 会把两者混为一谈。"""
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _decode_strict_str(raw: Any, *, field: str) -> str:
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CobrowserStorageError(f"invalid UTF-8 in {field}") from exc
    elif isinstance(raw, str):
        text = raw
    else:
        raise CobrowserStorageError(f"invalid type in {field}")
    return text.strip()


def _read_smembers(redis_client: Any, key: str, *, strict: bool) -> List[str]:
    if not redis_client:
        if strict:
            raise CobrowserStorageError("redis client unavailable")
        return []
    try:
        raw_members: Any = redis_client.smembers(key)
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise CobrowserStorageError(f"failed to read index set {key}") from exc
        return []
    if raw_members is None:
        if strict:
            raise CobrowserStorageError(f"unexpected None smembers response for {key}")
        return []
    if not isinstance(raw_members, (set, frozenset, list, tuple)):
        if strict:
            raise CobrowserStorageError(f"invalid smembers response for {key}")
        return []
    out: List[str] = []
    for item in cast("Iterable[Any]", raw_members):
        if strict:
            member = _decode_strict_str(item, field=f"set member of {key}")
            if not member:
                raise CobrowserStorageError(f"empty member id in {key}")
            out.append(member)
        else:
            member = _s(item)
            if member:
                out.append(member)
    return out


def _parse_json_dict(raw: Any, *, key: str) -> Tuple[str, Optional[Dict[str, Any]], Optional[Exception]]:
    if raw is None:
        return "missing", None, None
    try:
        text = _decode_strict_str(raw, field=key)
    except CobrowserStorageError as exc:
        return "corrupt", None, exc
    if not text:
        return "corrupt", None, CobrowserStorageError(f"empty payload at {key}")
    try:
        parsed: Any = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        return "corrupt", None, CobrowserStorageError(f"corrupt JSON at {key}")
    if not isinstance(parsed, dict):
        return "corrupt", None, CobrowserStorageError(f"non-object JSON at {key}")
    return "ok", cast("Dict[str, Any]", parsed), None


def _read_json_dict(redis_client: Any, key: str) -> Tuple[str, Optional[Dict[str, Any]], Optional[Exception]]:
    if not redis_client:
        return "read_error", None, CobrowserStorageError("redis client unavailable")
    try:
        raw: Any = redis_client.get(key)
    except Exception as exc:  # noqa: BLE001
        return "read_error", None, exc
    return _parse_json_dict(raw, key=key)


def _check_int_field(value: Any, *, field: str, default: int = 0) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise CobrowserStorageError(f"invalid boolean in {field}")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise CobrowserStorageError(f"invalid integer in {field}") from exc


def _validate_window_record(
    rec: Dict[str, Any],
    *,
    expected_wid: str = "",
    expected_cid: str = "",
) -> Dict[str, Any]:
    raw_wid: Any = rec.get("window_id")
    if not isinstance(raw_wid, str) or not raw_wid.strip():
        raise CobrowserStorageError("window record missing window_id")
    wid = raw_wid.strip()
    if expected_wid and wid != expected_wid:
        raise CobrowserStorageError(f"window_id mismatch: expected {expected_wid}, got {wid}")
    raw_owner: Any = rec.get("owner_conversation_id")
    if not isinstance(raw_owner, str) or not raw_owner.strip():
        raise CobrowserStorageError(f"window record {wid} missing owner_conversation_id")
    raw_shared: Any = rec.get("shared_with")
    if raw_shared is not None:
        if not isinstance(raw_shared, list):
            raise CobrowserStorageError(f"window record {wid} has invalid shared_with")
        for item in cast("List[Any]", raw_shared):
            if not isinstance(item, str):
                raise CobrowserStorageError(f"window record {wid} has non-string shared_with entry")
    if expected_cid and expected_cid not in _conv_ids_of(rec):
        raise CobrowserStorageError(f"window record {wid} does not belong to conversation {expected_cid}")
    _check_int_field(rec.get("created_at"), field=f"window {wid} created_at")
    _check_int_field(rec.get("updated_at"), field=f"window {wid} updated_at")
    raw_sk: Any = rec.get("sort_key")
    if raw_sk is not None and raw_sk != "":
        _check_int_field(raw_sk, field=f"window {wid} sort_key")
    return rec


def _validate_shared_tombstone_record(tomb: Dict[str, Any], *, expected_tab_id: str) -> None:
    raw_tid: Any = tomb.get("shared_tab_id")
    if not isinstance(raw_tid, str) or raw_tid.strip() != expected_tab_id:
        raise CobrowserStorageError(f"corrupt shared tombstone for {expected_tab_id}")


def _validate_shared_tab_record(
    tab: Dict[str, Any],
    *,
    expected_tab_id: str = "",
    expected_cid: str = "",
) -> Dict[str, Any]:
    raw_tid: Any = tab.get("shared_tab_id")
    if not isinstance(raw_tid, str) or not raw_tid.strip():
        raise CobrowserStorageError("shared tab record missing shared_tab_id")
    tid = raw_tid.strip()
    if expected_tab_id and tid != expected_tab_id:
        raise CobrowserStorageError(f"shared_tab_id mismatch: expected {expected_tab_id}, got {tid}")
    raw_cid: Any = tab.get("conversation_id")
    if not isinstance(raw_cid, str) or not raw_cid.strip():
        raise CobrowserStorageError(f"shared tab {tid} missing conversation_id")
    cid = raw_cid.strip()
    if expected_cid and cid != expected_cid:
        raise CobrowserStorageError(f"shared tab {tid} conversation_id mismatch")
    raw_instances: Any = tab.get("instances")
    if raw_instances is not None:
        if not isinstance(raw_instances, list):
            raise CobrowserStorageError(f"shared tab {tid} has invalid instances")
        for row in cast("List[Any]", raw_instances):
            if not isinstance(row, dict):
                raise CobrowserStorageError(f"shared tab {tid} has non-object instance")
    _check_int_field(tab.get("canonical_revision"), field=f"shared tab {tid} canonical_revision")
    _check_int_field(tab.get("generation"), field=f"shared tab {tid} generation", default=1)
    _check_int_field(tab.get("created_at"), field=f"shared tab {tid} created_at")
    _check_int_field(tab.get("updated_at"), field=f"shared tab {tid} updated_at")
    return _shared_public(tab)


def _load_record(redis_client: Any, user_id: str, window_id: str, *, strict: bool = False) -> Optional[Dict[str, Any]]:
    status, rec, err = _read_json_dict(redis_client, _win_key(user_id, window_id))
    if status == "ok":
        return rec
    if status == "missing":
        return None
    if strict:
        if isinstance(err, CobrowserStorageError):
            raise err
        raise CobrowserStorageError(f"failed to load window {window_id}: {status}") from err
    return None


def _migration_key(user_id: str, window_id: str) -> str:
    return f"cobrowser:newtab-migrated:{user_id}:{window_id}"


def _migrate_legacy_newtab_state(
    redis_client: Any,
    user_id: str,
    window_id: str,
) -> Tuple[str, Optional[Dict[str, Any]], Optional[Exception], str]:
    """CAS migration: preserve membership/order, retire the device-bound identity permanently.

    Returns explicit ``(status, record, error, expected_wid)`` so Redis/JSON failures never mimic missing keys.
    The alias is also a sync tombstone. Refreshing it on rejected sync prevents a still-running
    legacy session from resurrecting the old record, including after the neutral tab is closed.
    WATCH covers navigation/sync racing the migration; never convert a newly navigated webpage.
    """
    from redis.exceptions import WatchError

    key = _win_key(user_id, window_id)
    alias = _migration_key(user_id, window_id)
    for _attempt in range(5):
        pipe: Any = None
        try:
            pipe = redis_client.pipeline()
            pipe.watch(key, alias)
            raw_alias: Any = pipe.get(alias)
            if raw_alias is not None:
                try:
                    migrated = _decode_strict_str(raw_alias, field=alias)
                except CobrowserStorageError as exc:
                    return "corrupt", None, exc, window_id
                if not migrated:
                    return "corrupt", None, CobrowserStorageError(f"empty migration alias at {alias}"), window_id
                st, rec, err = _read_json_dict(redis_client, _win_key(user_id, migrated))
                return st, rec, err, migrated
            raw: Any = pipe.get(key)
            status, rec, err = _parse_json_dict(raw, key=key)
            if status != "ok" or rec is None:
                return status, None, err, window_id
            if rec.get("special") == "newtab" or not is_newtab_url(_s(rec.get("url"))):
                return "ok", rec, None, window_id
            new_id = "newtab-" + hashlib.sha256(window_id.encode()).hexdigest()[:16]
            old_eid = _s(rec.get("executor_id"))
            rec.update(window_id=new_id, executor_id="", special="newtab", url=NEW_TAB_URL)
            pipe.multi()
            pipe.set(alias, new_id, ex=TTL_SECONDS)
            pipe.set(_win_key(user_id, new_id), json.dumps(rec, ensure_ascii=False), ex=TTL_SECONDS)
            pipe.delete(key)
            for cid in _conv_ids_of(rec):
                pipe.srem(_conv_key(user_id, cid), window_id)
                pipe.sadd(_conv_key(user_id, cid), new_id)
                pipe.expire(_conv_key(user_id, cid), TTL_SECONDS)
            if old_eid:
                pipe.srem(_exec_key(user_id, old_eid), window_id)
            pipe.sadd(_newtab_key(user_id), new_id)
            pipe.expire(_newtab_key(user_id), TTL_SECONDS)
            pipe.execute()
            return "ok", rec, None, new_id
        except WatchError:
            continue
        except Exception as exc:  # noqa: BLE001
            return "read_error", None, exc, window_id
        finally:
            if pipe is not None:
                try:
                    pipe.reset()
                except Exception:  # noqa: BLE001
                    pass
    return (
        "read_error",
        None,
        CobrowserStorageError("Default-page migration raced repeated updates; retry the read"),
        window_id,
    )


def _insertion_updates(redis_client: Any, pipe: Any, user_id: str, rec: Dict[str, Any],
                       after: str = "", before: str = "") -> List[Dict[str, Any]]:
    """Creation-only ordering, committed atomically with the new record.

    Watch membership and records so concurrent insert/drag cannot overwrite a
    newer order. Anchors outside this conversation are deliberately ignored.
    """
    anchor = _s(before or after)
    if not anchor:
        return []
    cid = rec["owner_conversation_id"]
    conv_key = _conv_key(user_id, cid)
    pipe.watch(conv_key)
    ids = [_s(w) for w in cast("set[Any]", redis_client.smembers(conv_key) or set())]
    if anchor not in ids:
        return []
    pipe.watch(*[_win_key(user_id, wid) for wid in ids])
    rows = [r for wid in ids if (r := _load_record(pipe, user_id, wid, strict=True))]
    rows.sort(key=_order_key)
    index = next((i for i, r in enumerate(rows) if r["window_id"] == anchor), -1)
    if index < 0:
        return []
    rows.insert(index + (0 if before else 1), rec)
    for index, row in enumerate(rows):
        row["sort_key"] = index
    return [r for r in rows if r is not rec]


def upsert_windows(
    redis_client: Any,
    user_id: str,
    executor_id: str,
    records: Iterable[Dict[str, Any]],
    _attempt: int = 0,
) -> int:
    """写入/更新窗口记录，并同步维护 conv / exec 两个索引。

    索引维护的关键点：一条记录的对话集合（owner + sharedWith）**会变**（share/unshare）。
    因此每次写入都要拿旧记录的对话集合与新集合做差，从不再引用它的对话索引里摘掉——
    否则 unshare 之后那个对话仍会查出这个窗口。
    """
    if not redis_client or not _s(user_id):
        return 0
    n = 0
    for raw in records or []:
        rec = normalize_record(raw, executor_id=executor_id)
        if not rec:
            continue
        wid = rec["window_id"]
        pipe = redis_client.pipeline()
        try:
            alias = _migration_key(user_id, wid)
            shared_alias = _shared_legacy_alias_key(user_id, wid)
            pipe.watch(_win_key(user_id, wid), alias, shared_alias)
            if pipe.get(alias) or pipe.get(shared_alias):
                pipe.reset()
                # The v2 alias intentionally never expires: an offline old
                # client may keep reporting the old in-memory window forever.
                if redis_client.get(alias):
                    redis_client.expire(alias, TTL_SECONDS)
                continue
            old = _load_record(pipe, user_id, wid, strict=True)
            old_convs: set[str] = set(_conv_ids_of(old)) if old else set()
            new_convs = set(_conv_ids_of(rec))
            if old:
                # **created_at 一经写入即不可变**。执行端上报的是「这个 WebContentsView 什么时候建的」，
                # 而恢复一个休眠标签会重新 createWindow、拿到 nowMs()——于是每恢复一次，这条记录的
                # created_at 就往后跳一次，标签条按它排序就会整排重洗。用户看到的「排序很不固定」正是
                # 这么来的。创建时间是 tab-object 的属性，不是 session 的属性，服务端这份才是权威。
                rec["created_at"] = int(old.get("created_at") or 0) or int(rec.get("created_at") or 0)
                # sort_key 同理：执行端不上报（normalize 出来恒为 None），不能让例行 sync 把它抹掉。
                if rec.get("sort_key") is None:
                    rec["sort_key"] = _opt_int(old.get("sort_key"))
            ordered = [] if old else _insertion_updates(redis_client, pipe, user_id, rec,
                                                         _s(raw.get("insert_after")), _s(raw.get("insert_before")))
            pipe.multi()
            for row in ordered:
                pipe.set(_win_key(user_id, row["window_id"]), json.dumps(row, ensure_ascii=False), ex=TTL_SECONDS)
            pipe.set(_win_key(user_id, wid), json.dumps(rec, ensure_ascii=False), ex=TTL_SECONDS)
            for cid in new_convs - old_convs:
                pipe.sadd(_conv_key(user_id, cid), wid)
                pipe.expire(_conv_key(user_id, cid), TTL_SECONDS)
            for cid in old_convs - new_convs:
                pipe.srem(_conv_key(user_id, cid), wid)
            for cid in new_convs & old_convs:
                pipe.expire(_conv_key(user_id, cid), TTL_SECONDS)
            eid = rec.get("executor_id") or ""
            if eid:
                pipe.sadd(_exec_key(user_id, eid), wid)
                pipe.expire(_exec_key(user_id, eid), TTL_SECONDS)
            pipe.execute()
            n += 1
        except Exception as error:  # noqa: BLE001
            from redis.exceptions import WatchError
            if isinstance(error, WatchError) and _attempt < 4:
                pipe.reset()
                n += upsert_windows(redis_client, user_id, executor_id, [raw], _attempt + 1)
                continue
            logger.exception("cobrowser upsert window %s failed", wid)
        finally:
            pipe.reset()
    return n


def open_window(
    redis_client: Any,
    user_id: str,
    executor_id: str,
    conversation_id: str,
    url: str = "",
    window_id: str = "",
    insert_after: str = "",
) -> Optional[Dict[str, Any]]:
    """UI 显式开标签：写下权威记录，返回这条记录本身。

    原生默认页可预分配 ``window_id`` 先在本机呈现，再异步发布；同用户同归属的重试幂等，
    不允许借指定 ID 覆盖其他对话。未指定 ID 的旧客户端仍由服务端分配。

    **为什么由服务端分配 id 而不是执行端**：这条路径的前提就是「执行端可能不在线」——标签是
    对话的属性，开一个新标签不该被某台机器的在线状态拦住。id 用 ``win-<16hex>``（64 位随机），
    与执行端 ``newWindowObjectId`` 同一形制，因此执行端拿到推送后可以用 ``ensureSession`` 直接
    按这个 id 绑一个 session 出来，不需要任何 id 转译或事后认领。

    ``flops://newtab`` 是无设备特例，写独立索引而不写任一执行端索引。
    ``url`` 空则落 ``about:blank``：**不能留空串**。执行端的 ``fetchConvRecords`` 会把 url 为空的
    记录过滤掉（那是「没导航过的记录」的旧语义），于是一条空 url 的记录既恢复不了、也点不开，
    变成一个只能看不能用的死标签。

    返回 None = 拒绝（参数缺失 / 该对话标签数已达 MAX_WINDOWS_PER_CONV / 写入失败）。
    """
    # Native '+' may materialize before the HTTP round trip. Its stable identity
    # is accepted only for device-neutral home pages, never ordinary executor tabs.
    requested_id = _s(window_id)
    special = is_newtab_url(url)
    if requested_id and (not special or not re.fullmatch(r"newtab-[a-f0-9]{16}", requested_id)):
        return None
    eid = "" if special else _s(executor_id)
    cid = _s(conversation_id)
    if not redis_client or not _s(user_id) or (not eid and not special) or not cid:
        return None
    if special and not requested_id:
        return open_window(redis_client, user_id, executor_id, conversation_id, url,
                           f"newtab-{secrets.token_hex(8)}", insert_after)
    if requested_id:
        for _ in range(3):
            pipe = redis_client.pipeline()
            try:
                key = _win_key(user_id, requested_id)
                pipe.watch(key, _conv_key(user_id, cid))
                old = _load_record(pipe, user_id, requested_id, strict=True)
                if old:
                    return old if old.get("special") == "newtab" and old.get("owner_conversation_id") == cid else None
                if int(redis_client.scard(_conv_key(user_id, cid)) or 0) >= MAX_WINDOWS_PER_CONV:
                    return None
                now = int(time.time() * 1000)
                rec = {"window_id": requested_id, "executor_id": "", "special": "newtab",
                       "owner_conversation_id": cid, "shared_with": [], "url": NEW_TAB_URL,
                       "title": "新标签页", "passive": False, "created_at": now, "updated_at": now, "sort_key": None}
                ordered = _insertion_updates(redis_client, pipe, user_id, rec, insert_after)
                pipe.multi()
                for row in ordered:
                    pipe.set(_win_key(user_id, row["window_id"]), json.dumps(row, ensure_ascii=False), ex=TTL_SECONDS)
                pipe.set(key, json.dumps(rec, ensure_ascii=False), ex=TTL_SECONDS)
                pipe.sadd(_conv_key(user_id, cid), requested_id)
                pipe.expire(_conv_key(user_id, cid), TTL_SECONDS)
                pipe.sadd(_newtab_key(user_id), requested_id)
                pipe.expire(_newtab_key(user_id), TTL_SECONDS)
                pipe.execute()
                return rec
            except Exception:  # noqa: BLE001 — retry an optimistic transaction conflict
                logger.exception("cobrowser publish newtab failed")
            finally:
                pipe.reset()
        return None
    try:
        if int(redis_client.scard(_conv_key(user_id, cid)) or 0) >= MAX_WINDOWS_PER_CONV:
            return None
    except Exception:  # noqa: BLE001
        return None
    now = int(time.time() * 1000)
    rec: Dict[str, Any] = {
        "window_id": f"newtab-{secrets.token_hex(8)}" if special else f"{eid}:win-{secrets.token_hex(8)}",
        "executor_id": eid,
        "owner_conversation_id": cid,
        "shared_with": [],
        "url": _s(url)[:2048] or "about:blank",
        "title": "",
        "passive": False,
        "created_at": now,
        "updated_at": now,
        # sort_key=None：新标签落到队尾（见 _order_key），不插进用户排好的序列中间。
        "sort_key": None,
    }
    if special:
        rec.update(special="newtab", url=NEW_TAB_URL, title="新标签页")
        try:
            pipe = redis_client.pipeline()
            pipe.set(_win_key(user_id, rec["window_id"]), json.dumps(rec, ensure_ascii=False), ex=TTL_SECONDS)
            pipe.sadd(_conv_key(user_id, cid), rec["window_id"])
            pipe.expire(_conv_key(user_id, cid), TTL_SECONDS)
            pipe.sadd(_newtab_key(user_id), rec["window_id"])
            pipe.expire(_newtab_key(user_id), TTL_SECONDS)
            pipe.execute()
        except Exception:  # noqa: BLE001
            logger.exception("cobrowser open newtab failed")
            return None
    elif not upsert_windows(redis_client, user_id, eid, [{**rec, "insert_after": insert_after}]):
        return None
    return _load_record(redis_client, user_id, rec["window_id"])


def close_window(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    window_id: str,
) -> Dict[str, Any]:
    """UI 直接关标签（meta 先行）：把该窗口从这个对话摘除，**并在此判定实体的生死**。

    「关闭」还是「取消共享」这个判断从执行端（原 ``detachWindowFromConv``）搬到了这里，理由是
    判据本身在服务端：一个窗口被哪些对话引用，只有 meta 知道全貌——执行端内存里的 ``sharedWith``
    是它自己那份缓存，跨设备时根本不完整。判完把结论回给 UI，UI 再据此决定要不要给执行端补一条
    best-effort 的实体回收（``window.reap``）；执行端不在线也没关系，它的 60s 对账会兜底。

    返回 ``{"ok", "action", "window_id", "executor_id"}``：
      - ``removed``  最后一个引用没了 → 记录已删，实体该销毁；
      - ``unshared`` 还有别的对话引用它 → 只摘了本对话这条引用，实体必须**留着**；
      - ``missing``  记录本就不在（重复点 × / 已被别处关掉）→ 幂等成功，无事可做。
    """
    cid = _s(conversation_id)
    wid = _s(window_id)
    out = {"ok": False, "action": "missing", "window_id": wid, "executor_id": ""}
    if not redis_client or not _s(user_id) or not cid or not wid:
        return out
    try:
        migrated = _s(redis_client.get(_migration_key(user_id, wid)))
    except Exception:  # noqa: BLE001
        logger.exception("cobrowser close window alias lookup %s failed", wid)
        return out
    wid = migrated or wid
    out["window_id"] = wid
    status, rec, err = _read_json_dict(redis_client, _win_key(user_id, wid))
    if status == "missing":
        # 记录已经没了（确认 Redis nil）：索引里可能还挂着一条悬挂引用，顺手摘掉，然后当成功返回（幂等）。
        try:
            redis_client.srem(_conv_key(user_id, cid), wid)
        except Exception:  # noqa: BLE001
            pass
        out["ok"] = True
        return out
    if status != "ok" or rec is None:
        # 读取异常或数据损坏绝不能当成 key 缺失而执行 SREM。
        logger.warning(
            "cobrowser close window %s aborted due to %s",
            wid,
            status,
            exc_info=err if status == "read_error" else None,
        )
        return out
    out["executor_id"] = _s(rec.get("executor_id"))
    if cid not in _conv_ids_of(rec):
        # 这个对话根本没引用它：不是本对话的标签，不给关（避免 UI 传错 id 误伤别人的窗口）。
        out["action"] = "not_in_conversation"
        return out
    try:
        out["action"] = _detach_window_from_conv(redis_client, user_id, cid, wid, rec)
        out["ok"] = True
    except Exception:  # noqa: BLE001
        logger.exception("cobrowser close window %s from conv %s failed", wid, cid)
    return out


def _detach_window_from_conv(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    window_id: str,
    rec: Dict[str, Any],
) -> str:
    """把一条窗口记录从某对话摘除，并按「还有没有别的对话引用它」分岔。**归属判定的单一实现。**

    没有别的引用 → 整条删除（``"removed"``）；还有 → owner 顺位移交给其余对话里的第一个、
    或只从 shared_with 里摘掉本对话（``"unshared"``）。owner 必须移交而不是留着指向一个已经
    不再引用它的对话：那会让记录的 owner 指向空，重启恢复时按 owner 找分区就找错了地方。

    调用方：:func:`close_window`（UI 关单个标签）与 :func:`clear_conversation`（删整个对话）。
    """
    cid = _s(conversation_id)
    wid = _s(window_id)
    others = [c for c in _conv_ids_of(rec) if c != cid]
    if not others:
        remove_windows(redis_client, user_id, [wid])
        return "removed"
    if _s(rec.get("owner_conversation_id")) == cid:
        rec["owner_conversation_id"] = others[0]
        rec["shared_with"] = list(others[1:])
    else:
        rec["shared_with"] = [c for c in cast("list[Any]", rec.get("shared_with") or []) if _s(c) != cid]
    pipe = redis_client.pipeline()
    pipe.set(_win_key(user_id, wid), json.dumps(rec, ensure_ascii=False), ex=TTL_SECONDS)
    pipe.srem(_conv_key(user_id, cid), wid)
    pipe.execute()
    return "unshared"


def remove_windows(redis_client: Any, user_id: str, window_ids: Iterable[str]) -> int:
    """删除窗口记录并从所有索引里摘除（窗口关闭 / 执行端对账）。"""
    if not redis_client or not _s(user_id):
        return 0
    n = 0
    for raw_wid in window_ids or []:
        wid = _s(raw_wid)
        if not wid:
            continue
        rec = _load_record(redis_client, user_id, wid)
        try:
            pipe = redis_client.pipeline()
            pipe.delete(_win_key(user_id, wid))
            for cid in _conv_ids_of(rec) if rec else []:
                pipe.srem(_conv_key(user_id, cid), wid)
            eid = _s((rec or {}).get("executor_id"))
            if eid:
                pipe.srem(_exec_key(user_id, eid), wid)
            if is_newtab_id(wid):
                pipe.srem(_newtab_key(user_id), wid)
            pipe.execute()
            n += 1
        except Exception:  # noqa: BLE001
            logger.exception("cobrowser remove window %s failed", wid)
    return n


def _read_window_readonly_state(
    redis_client: Any,
    user_id: str,
    window_id: str,
    *,
    strict: bool,
    expected_cid: str = "",
) -> Tuple[str, Optional[Dict[str, Any]], Optional[Exception], str]:
    """Pure read-only window load (no migration, no EXPIRE, no SREM).

    Reads the window key first; if confirmed nil, checks both the legacy newtab
    migration alias (``cobrowser:newtab-migrated:*``) and the permanent v1->v2
    shared-tab migration fence (``cobrowser:sharedlegacy:*``) without any writes.
    Returns ``(status, record, error, migrated_shared_tab_id)``.
    """
    status, rec, err = _read_json_dict(redis_client, _win_key(user_id, window_id))
    if status == "ok" and rec is not None:
        try:
            _validate_window_record(
                rec,
                expected_wid=window_id if strict else "",
                expected_cid=expected_cid,
            )
        except CobrowserStorageError as exc:
            return "corrupt", None, exc, ""
        return "ok", rec, None, ""
    if status != "missing":
        return status, None, err, ""

    alias = _migration_key(user_id, window_id)
    try:
        raw_alias: Any = redis_client.get(alias)
    except Exception as exc:  # noqa: BLE001
        return "read_error", None, exc, ""
    if raw_alias is not None:
        try:
            target_wid = _decode_strict_str(raw_alias, field=alias)
        except CobrowserStorageError as exc:
            return "corrupt", None, exc, ""
        if not target_wid:
            return "corrupt", None, CobrowserStorageError(f"empty migration alias at {alias}"), ""
        status, rec, err = _read_json_dict(redis_client, _win_key(user_id, target_wid))
        if status == "ok" and rec is not None:
            try:
                _validate_window_record(
                    rec,
                    expected_wid=target_wid if strict else "",
                    expected_cid=expected_cid,
                )
            except CobrowserStorageError as exc:
                return "corrupt", None, exc, ""
            return "ok", rec, None, ""
        if status == "missing":
            return (
                "missing_migrated",
                None,
                CobrowserStorageError(f"migrated newtab {target_wid} (from {window_id}) missing from storage"),
                "",
            )
        return status, rec, err, ""

    shared_alias = _shared_legacy_alias_key(user_id, window_id)
    try:
        raw_shared_alias: Any = redis_client.get(shared_alias)
    except Exception as exc:  # noqa: BLE001
        return "read_error", None, exc, ""
    if raw_shared_alias is not None:
        try:
            migrated_tid = _decode_strict_str(raw_shared_alias, field=shared_alias)
        except CobrowserStorageError as exc:
            return "corrupt", None, exc, ""
        if not migrated_tid:
            return "corrupt", None, CobrowserStorageError(f"empty shared legacy alias at {shared_alias}"), ""
        return "migrated_to_shared", None, None, migrated_tid

    return "missing", None, None, ""


def _list_conversation_windows_internal(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    *,
    strict: bool = False,
    read_only: bool = False,
    allow_missing_entries: bool = True,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    uid, cid = _s(user_id), _s(conversation_id)
    if not uid or not cid:
        return [], []
    if not redis_client:
        if strict:
            raise CobrowserStorageError("redis client unavailable")
        return [], []
    ckey = _conv_key(uid, cid)
    wids = _read_smembers(redis_client, ckey, strict=strict)
    if not strict:
        wids = wids[:MAX_WINDOWS_PER_CONV]
    out: List[Dict[str, Any]] = []
    seen_wids: set[str] = set()
    migrated_shared_ids: List[str] = []
    stale: List[str] = []
    for wid in wids:
        if read_only:
            status, rec, err, migrated_tid = _read_window_readonly_state(
                redis_client, uid, wid, strict=strict, expected_cid=cid
            )
        else:
            migrated_tid = ""
            status, rec, err, expected_wid = _migrate_legacy_newtab_state(redis_client, uid, wid)
            if status == "ok" and rec is not None:
                try:
                    _validate_window_record(rec, expected_wid=expected_wid, expected_cid=cid)
                except CobrowserStorageError as exc:
                    status, rec, err = "corrupt", None, exc
        if status == "ok" and rec is not None:
            resolved_wid = _s(rec.get("window_id"))
            if not resolved_wid:
                if strict:
                    raise CobrowserStorageError(f"window record {wid} missing window_id")
                continue
            if resolved_wid not in seen_wids:
                seen_wids.add(resolved_wid)
                out.append(rec)
            if not read_only and rec.get("special") == "newtab":
                try:
                    redis_client.expire(_win_key(uid, resolved_wid), TTL_SECONDS)
                    redis_client.expire(_newtab_key(uid), TTL_SECONDS)
                    redis_client.expire(ckey, TTL_SECONDS)
                except Exception as exc:  # noqa: BLE001
                    if strict:
                        raise CobrowserStorageError(f"failed to refresh newtab TTL for {resolved_wid}") from exc
                    logger.warning("cobrowser newtab expire failed for %s", resolved_wid, exc_info=True)
        elif status == "migrated_to_shared":
            if migrated_tid and migrated_tid not in migrated_shared_ids:
                migrated_shared_ids.append(migrated_tid)
        elif status == "missing":
            if not allow_missing_entries:
                raise CobrowserStorageError(f"window {wid} listed in conversation index but missing from storage")
            # 只有确认 Redis nil 的 win 键才算悬挂索引（read_only 模式绝不写）。
            if not read_only:
                stale.append(wid)
        elif status == "missing_migrated":
            if not allow_missing_entries or strict:
                if isinstance(err, CobrowserStorageError):
                    raise err
                raise CobrowserStorageError(f"migrated window {wid} missing from storage") from err
        else:
            if strict:
                if isinstance(err, CobrowserStorageError):
                    raise err
                raise CobrowserStorageError(f"failed to load window {wid}: {status}") from err
            logger.warning(
                "cobrowser window %s %s; preserving index",
                wid,
                status,
                exc_info=err if status == "read_error" else None,
            )
    if stale and not read_only:
        try:
            redis_client.srem(ckey, *stale)
        except Exception:  # noqa: BLE001
            pass
    out.sort(key=_order_key)
    return out, migrated_shared_ids


def list_conversation_windows(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    *,
    strict: bool = False,
    read_only: bool = False,
) -> List[Dict[str, Any]]:
    """对话 → 窗口。返回按「用户排序 → 创建时间 → id」升序的记录列表。

    - ``read_only=True``：纯只读，不执行 legacy newtab 迁移、EXPIRE 或 SREM。
    - ``strict=True``：Redis 不可用、SMEMBERS/单项 GET 失败或响应损坏时抛出
      :class:`CobrowserStorageError`，不返回假空或部分列表。
    - 无论是否 strict，GET 失败或损坏 JSON 都绝不加入 ``stale``、绝不执行 SREM；
      只有确认返回 Redis ``nil`` 时（且 ``read_only=False``）才会清理悬挂索引。

    排序口径与前端标签条一致（见 CobrowserPane 的 allTabs）：排过序的按 sort_key 走，
    没排过的排在其后按创建时间，最后用 window_id 兜底保证**全序**——少了这一层，
    created_at 相同的几条记录顺序就取决于 Redis Set 的返回次序，每次刷新都可能不同。
    """
    windows, _migrated = _list_conversation_windows_internal(
        redis_client,
        user_id,
        conversation_id,
        strict=strict,
        read_only=read_only,
        allow_missing_entries=True,
    )
    return windows


def list_executor_window_ids(redis_client: Any, user_id: str, executor_id: str) -> List[str]:
    """执行端 → 它名下窗口 id 的全集（**跨对话**）。执行端 60s 实体对账拉的就是这一份。

    与 :func:`list_conversation_windows` 的区别不只是索引不同：那个按对话查、要返回完整记录供
    标签条渲染；这个是执行端「我该留着哪些实体」的判据，只需要 id，而且必须**跨对话**——一台
    机器上的实体分散在多个对话里，按单个对话查只能得到局部集合，拿它去对账会把别的对话的窗口
    全判成多余、当场全杀。

    win 键已 TTL 过期而索引还挂着的顺手摘掉：那种记录 UI 已经查不到了，实体也该跟着回收，
    留在返回集合里只会让它永远活着。读取失败或数据损坏绝不误删，也不返回假空集合。
    """
    uid, eid = _s(user_id), _s(executor_id)
    if not uid or not eid:
        return []
    if not redis_client:
        raise CobrowserStorageError("redis client unavailable")
    ekey = _exec_key(uid, eid)
    # A failed read is not an empty authoritative set: let the endpoint fail so replicas survive.
    wids = _read_smembers(redis_client, ekey, strict=True)
    wids.extend(_read_smembers(redis_client, _newtab_key(uid), strict=True))
    out: List[str] = []
    stale: List[str] = []
    for wid in wids:
        status, rec, err = _read_json_dict(redis_client, _win_key(uid, wid))
        if status == "ok" and rec is not None:
            _validate_window_record(rec, expected_wid=wid)
            out.append(wid)
        elif status == "missing":
            stale.append(wid)
        else:
            if isinstance(err, CobrowserStorageError):
                raise err
            raise CobrowserStorageError(f"failed to load executor window {wid}: {status}") from err
    if stale:
        try:
            redis_client.srem(ekey, *stale)
            stale_newtabs = [wid for wid in stale if is_newtab_id(wid)]
            if stale_newtabs:
                redis_client.srem(_newtab_key(uid), *stale_newtabs)
        except Exception:  # noqa: BLE001
            pass
    return out


def _order_key(rec: Dict[str, Any]):
    """(是否排过序, 序内次序, window_id) —— 全序，且不因 Redis Set 返回次序而抖动。"""
    sk = _opt_int(rec.get("sort_key"))
    # 未排序的一律排在已排序的之后：新开的标签落到队尾，不会插进用户精心排好的序列中间。
    bucket = 0 if sk is not None else 1
    within = sk if sk is not None else int(rec.get("created_at") or 0)
    return (bucket, within, _s(rec.get("window_id")))


def reorder_windows(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    order: Iterable[str],
) -> int:
    """按 UI 给出的顺序给该对话的窗口打 sort_key。**整表重排**，不是只动列出的那几条。

    为什么这条路不走执行端：顺序是**对话级**的人为编排，标签条里混着多台执行端上的窗口，
    单台机器既看不到全貌、也无权决定别人家窗口的位次。所以由 UI 直接对服务端记录下笔——
    这也是唯一一处 UI 绕过执行端写窗口记录的地方，写的又恰好是执行端从不上报的字段，
    与例行 sync 不会互相覆盖（见 upsert_windows 里对 sort_key 的保留）。

    **必须整表重排**：若只给列出的那几条编号、其余保持旧 sort_key，就会出现两条记录同为 0
    的局面，顺序退化成由 window_id 兜底决定——用户拖了一下，没被列出的那条却窜到了前面。
    因此列出的取 0..n-1，其余按它们当前的排序口径顺延到后面，保证全表键值唯一且连续。

    只认属于该对话的 window_id；不在索引里的（别的对话 / 已过期）静默忽略。
    """
    if not redis_client or not _s(user_id) or not _s(conversation_id):
        return 0
    list_conversation_windows(redis_client, user_id, conversation_id)  # migrate before taking the order snapshot
    requested = list(order or [])[:MAX_WINDOWS_PER_CONV]
    for _attempt in range(5):
        pipe = redis_client.pipeline()
        try:
            ck = _conv_key(user_id, conversation_id)
            pipe.watch(ck)
            member = {_s(w) for w in cast("set[Any]", redis_client.smembers(ck) or set())} - {""}
            if not member:
                return 0
            pipe.watch(*[_win_key(user_id, wid) for wid in member])
            rows = {wid: rec for wid in member if (rec := _load_record(pipe, user_id, wid, strict=True))}
            seq: List[str] = []
            for raw_wid in requested:
                wid = _s(raw_wid)
                wid = _s(redis_client.get(_migration_key(user_id, wid))) or wid
                if wid in rows and wid not in seq:
                    seq.append(wid)
            rest = sorted((r for wid, r in rows.items() if wid not in seq), key=_order_key)
            seq.extend(r["window_id"] for r in rest)
            pipe.multi()
            n = 0
            for idx, wid in enumerate(seq):
                rec = rows[wid]
                if _opt_int(rec.get("sort_key")) == idx:
                    continue
                rec["sort_key"] = idx
                pipe.set(_win_key(user_id, wid), json.dumps(rec, ensure_ascii=False), ex=TTL_SECONDS)
                n += 1
            pipe.execute()
            return n
        except Exception:  # noqa: BLE001
            logger.exception("cobrowser reorder conflict/failed")
        finally:
            pipe.reset()
    return 0


def get_window(redis_client: Any, user_id: str, window_id: str) -> Optional[Dict[str, Any]]:
    """窗口 → 对话（反查）：返回记录本身，含 owner_conversation_id / shared_with。"""
    if not redis_client or not _s(user_id) or not _s(window_id):
        return None
    return _load_record(redis_client, user_id, _s(window_id))


# ---------------------------------------------------------------------------
# Shared-tab v2
# ---------------------------------------------------------------------------

def _load_shared_tab(redis_client: Any, user_id: str, tab_id: str, *, strict: bool = False) -> Optional[Dict[str, Any]]:
    status, parsed, err = _read_json_dict(redis_client, _shared_tab_key(user_id, tab_id))
    if status == "ok":
        return parsed
    if status == "missing":
        return None
    if strict:
        if isinstance(err, CobrowserStorageError):
            raise err
        raise CobrowserStorageError(f"failed to load shared tab {tab_id}: {status}") from err
    return None


def _shared_instances(tab: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = tab.get("instances")
    if not isinstance(rows, list):
        return []
    return [cast("Dict[str, Any]", r) for r in cast("List[Any]", rows) if isinstance(r, dict)]


def _shared_public(tab: Dict[str, Any]) -> Dict[str, Any]:
    """Return only server metadata; browser/session state never belongs here."""
    return {
        "shared_tab_id": _s(tab.get("shared_tab_id")),
        "conversation_id": _s(tab.get("conversation_id")),
        "canonical_url": _s(tab.get("canonical_url")),
        "canonical_revision": int(tab.get("canonical_revision") or 0),
        "title": _s(tab.get("title")),
        "generation": int(tab.get("generation") or 1),
        "created_at": int(tab.get("created_at") or 0),
        "updated_at": int(tab.get("updated_at") or 0),
        "instances": [dict(row) for row in _shared_instances(tab)],
    }


def _store_shared_tab(pipe: Any, user_id: str, tab: Dict[str, Any]) -> None:
    """Write record and rebuild its small per-device indexes in the same txn."""
    tab_id = _s(tab["shared_tab_id"])
    cid = _s(tab["conversation_id"])
    pipe.set(_shared_tab_key(user_id, tab_id), json.dumps(tab, ensure_ascii=False))
    pipe.sadd(_shared_conv_key(user_id, cid), tab_id)
    # Each instance is indexed by the host which may need to reap it on delete.
    for row in _shared_instances(tab):
        did = _s(row.get("device_id"))
        if did:
            pipe.sadd(_shared_device_key(user_id, did), tab_id)


def open_shared_tab(redis_client: Any, user_id: str, conversation_id: str, device_id: str, url: str, mutation_id: str = "") -> Optional[Dict[str, Any]]:
    """Return the shared tab for callers that only need the record."""
    tab, _ = create_shared_tab(redis_client, user_id, conversation_id, device_id, url, mutation_id)
    return tab


def get_shared_tab_for_reload(redis_client: Any, user_id: str, conversation_id: str, tab_id: str, generation: int, canonical_revision: int) -> Optional[Dict[str, Any]]:
    """Authenticated, conversation-scoped reload fence; returns no URL-bearing payload."""
    tab = _load_shared_tab(redis_client, user_id, _s(tab_id))
    if not tab or _s(tab.get("conversation_id")) != _s(conversation_id): return None
    if int(tab.get("generation") or 0) != int(generation): return None
    if int(tab.get("canonical_revision") or 0) != int(canonical_revision): return None
    return _shared_public(tab)


def create_shared_tab(
    redis_client: Any, user_id: str, conversation_id: str, device_id: str, url: str, mutation_id: str,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Return the shared tab and whether this request committed its creation."""
    from redis.exceptions import WatchError

    cid, did, clean_url = _s(conversation_id), _s(device_id), _s(url)[:2048]
    if not redis_client or not _s(user_id) or not cid or not did or not clean_url:
        return None, False
    mutation_id = _s(mutation_id) or secrets.token_hex(16)
    if len(mutation_id) > 128:
        return None, False
    request_key = _shared_create_key(user_id, cid, mutation_id)
    now = int(time.time() * 1000)
    tab_id = f"stab-{secrets.token_hex(12)}"
    instance_id = f"{tab_id}:inst-{secrets.token_hex(8)}"
    tab: Dict[str, Any] = {
        "shared_tab_id": tab_id,
        "conversation_id": cid,
        "canonical_url": clean_url,
        "canonical_revision": 1,
        "generation": 1,
        "title": "",
        "created_at": now,
        "updated_at": now,
        # The bookmark/newtab document is shared presentation, not a browser
        # entity on the creating device. Real website navigation materializes
        # an instance later on the device that leaves this page.
        "instances": [] if is_newtab_url(clean_url) else [{
            "instance_id": instance_id, "device_id": did, "state": "requested",
            "last_known_url": clean_url, "last_known_title": "", "last_seen_at": now,
        }],
    }
    for _ in range(5):
        pipe: Any = None
        try:
            pipe = redis_client.pipeline()
            pipe.watch(request_key)
            previous = _s(pipe.get(request_key))
            if previous:
                existing = _load_shared_tab(pipe, user_id, previous, strict=True)
                if existing and _s(existing.get("conversation_id")) == cid:
                    return _shared_public(existing), False
                # Keep a spent mutation ID reserved after deletion.
                return None, False
            pipe.multi()
            _store_shared_tab(pipe, user_id, tab)
            pipe.set(request_key, tab_id)
            pipe.execute()
            return _shared_public(tab), True
        except WatchError:
            continue
        except Exception:  # noqa: BLE001
            logger.exception("create shared tab failed")
            return None, False
        finally:
            if pipe is not None:
                pipe.reset()
    return None, False


def migrate_legacy_window_to_shared(
    redis_client: Any, user_id: str, conversation_id: str, window_id: str, device_id: str,
) -> Dict[str, Any]:
    """CAS one eligible v1 entity into one v2 tab without URL deduplication.

    Equal URLs cannot prove equal browser sessions. Therefore this deliberately
    never merges records; multi-conversation v1 records remain untouched.
    """
    cid, wid, did = _s(conversation_id), _s(window_id), _s(device_id)
    if not redis_client or not _s(user_id) or not cid or not wid or not did:
        return {"ok": False, "error": "invalid_request"}
    key, alias = _win_key(user_id, wid), _shared_legacy_alias_key(user_id, wid)
    pipe: Any = None
    try:
        pipe = redis_client.pipeline()
        pipe.watch(key, alias)
        existing_id = _s(pipe.get(alias))
        if existing_id:
            loaded_tab = _load_shared_tab(pipe, user_id, existing_id, strict=True)
            if loaded_tab is None:
                return {"ok": False, "error": "retired"}
            return {"ok": True, "already_migrated": True, "shared_tab": _shared_public(loaded_tab)}
        rec = _load_record(pipe, user_id, wid, strict=True)
        if not rec:
            return {"ok": False, "error": "missing"}
        if rec.get("special") == "newtab" or is_newtab_url(_s(rec.get("url"))):
            return {"ok": False, "error": "default_page_not_migratable"}
        if _s(rec.get("owner_conversation_id")) != cid or _s(rec.get("executor_id")) != did:
            return {"ok": False, "error": "not_source_instance"}
        if [_s(x) for x in cast("List[Any]", rec.get("shared_with") or []) if _s(x)]:
            return {"ok": False, "error": "multi_conversation_requires_explicit_migration"}
        now = int(time.time() * 1000)
        tab_id = f"stab-legacy-{hashlib.sha256(wid.encode()).hexdigest()[:24]}"
        tab: Dict[str, Any] = {
            "shared_tab_id": tab_id, "conversation_id": cid, "canonical_url": _s(rec.get("url")),
            "canonical_revision": 1, "generation": 1, "title": _s(rec.get("title")),
            "created_at": int(rec.get("created_at") or now), "updated_at": now,
            "instances": [{"instance_id": f"{tab_id}:inst-{secrets.token_hex(8)}", "device_id": did,
                           "state": "requested", "last_known_url": _s(rec.get("url")),
                           "last_known_title": _s(rec.get("title")), "last_seen_at": now}],
        }
        pipe.multi()
        pipe.set(alias, tab_id)  # permanent anti-resurrection fence
        _store_shared_tab(pipe, user_id, tab)
        pipe.delete(key)
        pipe.srem(_conv_key(user_id, cid), wid)
        pipe.srem(_exec_key(user_id, did), wid)
        pipe.execute()
        return {"ok": True, "shared_tab": _shared_public(tab)}
    except Exception:  # noqa: BLE001
        logger.exception("migrate legacy cobrowser window failed")
        return {"ok": False, "error": "storage_failed"}
    finally:
        try:
            if pipe is not None:
                pipe.reset()
        except Exception:  # noqa: BLE001
            pass


def _sort_shared_tabs(rows: Iterable[Dict[str, Any]], order_list: List[str]) -> List[Dict[str, Any]]:
    positions = {str(tab_id): index for index, tab_id in enumerate(order_list)}
    return sorted(rows, key=lambda row: (
        0 if str(row.get("shared_tab_id") or "") in positions else 1,
        positions.get(str(row.get("shared_tab_id") or ""), int(row.get("created_at") or 0)),
        int(row.get("created_at") or 0), str(row.get("shared_tab_id") or ""),
    ))


def _parse_shared_order_raw(raw: Any, *, key: str, strict: bool) -> Dict[str, Any]:
    status, parsed, err = _parse_json_dict(raw, key=key)
    if status == "missing":
        return {"order": [], "revision": 0}
    if status != "ok" or parsed is None:
        if strict:
            if isinstance(err, CobrowserStorageError):
                raise err
            raise CobrowserStorageError(f"failed to load shared order: {status}") from err
        return {"order": [], "revision": 0}
    order_raw: Any = parsed.get("order")
    if order_raw is not None and not isinstance(order_raw, list):
        if strict:
            raise CobrowserStorageError("corrupt shared order list")
        return {"order": [], "revision": 0}
    order_list = cast("List[Any]", order_raw) if isinstance(order_raw, list) else []
    cleaned: List[str] = []
    for item in order_list:
        if strict:
            s_item = _decode_strict_str(item, field="shared_order item")
            if not s_item:
                raise CobrowserStorageError("empty shared order item")
            cleaned.append(s_item)
        else:
            s_item = _s(item)
            if s_item:
                cleaned.append(s_item)
    try:
        revision = _check_int_field(parsed.get("revision"), field="shared_order revision")
    except CobrowserStorageError:
        if strict:
            raise
        return {"order": [], "revision": 0}
    return {"order": cleaned, "revision": revision}


def list_shared_tabs_with_order(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    *,
    strict: bool = False,
    read_only: bool = False,
    require_tombstone_on_missing: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    uid, cid = _s(user_id), _s(conversation_id)
    if not uid or not cid:
        return [], {"order": [], "revision": 0}
    if not redis_client:
        if strict:
            raise CobrowserStorageError("redis client unavailable")
        return [], {"order": [], "revision": 0}
    conv_key = _shared_conv_key(uid, cid)
    ids = _read_smembers(redis_client, conv_key, strict=strict)
    rows: List[Dict[str, Any]] = []
    stale: List[str] = []
    for tab_id in ids:
        status, tab, err = _read_json_dict(redis_client, _shared_tab_key(uid, tab_id))
        if status == "ok" and tab is not None:
            try:
                pub = _validate_shared_tab_record(tab, expected_tab_id=tab_id, expected_cid=cid)
            except CobrowserStorageError:
                if strict:
                    raise
                logger.warning("cobrowser shared tab %s has invalid structure; preserving index", tab_id)
                continue
            rows.append(pub)
        elif status == "missing":
            if require_tombstone_on_missing:
                t_status, tomb, t_err = _read_json_dict(redis_client, _shared_tombstone_key(uid, tab_id))
                if t_status == "ok" and tomb is not None:
                    _validate_shared_tombstone_record(tomb, expected_tab_id=tab_id)
                    continue
                if t_status == "missing":
                    raise CobrowserStorageError(
                        f"shared tab {tab_id} listed in index but missing from storage without tombstone"
                    )
                if isinstance(t_err, CobrowserStorageError):
                    raise t_err
                raise CobrowserStorageError(
                    f"failed to verify tombstone for missing shared tab {tab_id}: {t_status}"
                ) from t_err
            # Only a confirmed Redis nil response qualifies as missing; read_only never writes.
            if not read_only:
                stale.append(tab_id)
        else:
            # GET exceptions and corrupt payloads must NEVER be treated as missing or SREM'd.
            if strict:
                if isinstance(err, CobrowserStorageError):
                    raise err
                raise CobrowserStorageError(f"failed to load shared tab {tab_id}: {status}") from err
            logger.warning(
                "cobrowser shared tab %s %s; preserving index",
                tab_id,
                status,
                exc_info=err if status == "read_error" else None,
            )
    if stale and not read_only:
        try:
            redis_client.srem(conv_key, *stale)
        except Exception:  # noqa: BLE001
            pass
    order_info = get_shared_order(redis_client, uid, cid, strict=strict)
    raw_order = order_info.get("order")
    order_list = [str(x) for x in cast("List[Any]", raw_order)] if isinstance(raw_order, list) else []
    return _sort_shared_tabs(rows, order_list), order_info


def list_shared_tabs(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    *,
    strict: bool = False,
    read_only: bool = False,
) -> List[Dict[str, Any]]:
    rows, _order = list_shared_tabs_with_order(
        redis_client,
        user_id,
        conversation_id,
        strict=strict,
        read_only=read_only,
    )
    return rows


# Single-execution read-only Redis Lua snapshot for restore-authority.
# Calls ONLY SCARD, SMEMBERS, and GET (zero writes), so concurrent v1->v2
# migrations, legacy newtab migrations, reorders, and deletes cannot interleave.
#
# Deployment & ACL requirements:
# - Requires Redis ACL permissions `+eval` plus `+scard`, `+smembers`, `+get`
#   (covered by `+@read`) on key pattern `~cobrowser:*` (plus `+exists` on
#   `~conversation:*` and auth token reads on `~access_token*`).
# - Requires single-node primary Redis (current Flops deployment). Incompatible
#   with Redis Cluster (CROSSSLOT on undeclared dynamic ARGV-derived keys) and
#   Redis 6 read-only replicas (no EVAL_RO before Redis 7.0).
# - Checks SCARD in O(1) BEFORE SMEMBERS and aborts immediately if either index
#   set exceeds ARGV[6] (MAX_RESTORE_AUTHORITY_ENTRIES), avoiding O(N) SMEMBERS
#   table allocation and per-item GET loops on runaway sets.
_READ_RESTORE_AUTHORITY_LUA = """
local shared_conv_key = KEYS[1]
local shared_order_key = KEYS[2]
local conv_key = KEYS[3]
local shared_tab_prefix = ARGV[1]
local shared_tomb_prefix = ARGV[2]
local win_prefix = ARGV[3]
local newtab_alias_prefix = ARGV[4]
local shared_legacy_prefix = ARGV[5]
local max_entries = tonumber(ARGV[6]) or 2000

local shared_count = redis.call('SCARD', shared_conv_key)
local win_count = redis.call('SCARD', conv_key)
if shared_count > max_entries or win_count > max_entries then
  return {false, 'too_many_entries', shared_count, win_count}
end

local shared_ids = redis.call('SMEMBERS', shared_conv_key)
local win_ids = redis.call('SMEMBERS', conv_key)

local shared_entries = {}
for i = 1, #shared_ids do
  local tid = shared_ids[i]
  local raw_tab = redis.call('GET', shared_tab_prefix .. tid)
  local raw_tomb = false
  if not raw_tab then
    raw_tomb = redis.call('GET', shared_tomb_prefix .. tid)
  end
  shared_entries[i] = {tid, raw_tab, raw_tomb}
end

local raw_order = redis.call('GET', shared_order_key)

local win_entries = {}
for i = 1, #win_ids do
  local wid = win_ids[i]
  local raw_win = redis.call('GET', win_prefix .. wid)
  local raw_nt_alias = false
  local raw_nt_target = false
  local raw_sh_alias = false
  local raw_sh_tab = false
  local raw_sh_tomb = false
  if not raw_win then
    raw_nt_alias = redis.call('GET', newtab_alias_prefix .. wid)
    if raw_nt_alias then
      raw_nt_target = redis.call('GET', win_prefix .. raw_nt_alias)
    else
      raw_sh_alias = redis.call('GET', shared_legacy_prefix .. wid)
      if raw_sh_alias then
        raw_sh_tab = redis.call('GET', shared_tab_prefix .. raw_sh_alias)
        if not raw_sh_tab then
          raw_sh_tomb = redis.call('GET', shared_tomb_prefix .. raw_sh_alias)
        end
      end
    end
  end
  win_entries[i] = {wid, raw_win, raw_nt_alias, raw_nt_target, raw_sh_alias, raw_sh_tab, raw_sh_tomb}
end

return {shared_entries, raw_order, win_entries}
"""


def _read_restore_authority_lua(
    redis_client: Any,
    uid: str,
    cid: str,
) -> Dict[str, Any]:
    shared_conv_key = _shared_conv_key(uid, cid)
    shared_order_key = _shared_order_key(uid, cid)
    conv_key = _conv_key(uid, cid)
    try:
        raw_result: Any = redis_client.eval(
            _READ_RESTORE_AUTHORITY_LUA,
            3,
            shared_conv_key,
            shared_order_key,
            conv_key,
            f"{SHARED_TAB_PREFIX}:{uid}:",
            f"{SHARED_TOMBSTONE_PREFIX}:{uid}:",
            f"cobrowser:win:{uid}:",
            f"cobrowser:newtab-migrated:{uid}:",
            f"{SHARED_LEGACY_ALIAS_PREFIX}:{uid}:",
            str(MAX_RESTORE_AUTHORITY_ENTRIES),
        )
    except Exception as exc:  # noqa: BLE001
        raise CobrowserStorageError(f"restore-authority atomic snapshot failed: {exc}") from exc

    if isinstance(raw_result, (list, tuple)):
        sentinel = cast("List[Any]", raw_result)
        if len(sentinel) == 4 and sentinel[0] is None and _s(sentinel[1]) == "too_many_entries":
            raise CobrowserStorageError(
                f"restore-authority entry count exceeds cap {MAX_RESTORE_AUTHORITY_ENTRIES} "
                f"(shared={sentinel[2]}, windows={sentinel[3]})"
            )
    if not isinstance(raw_result, (list, tuple)) or len(cast("List[Any]", raw_result)) != 3:
        raise CobrowserStorageError("invalid restore-authority Lua snapshot response")
    parts = cast("List[Any]", raw_result)
    raw_shared_entries, raw_order, raw_win_entries = parts[0], parts[1], parts[2]
    if not isinstance(raw_shared_entries, (list, tuple)) or not isinstance(raw_win_entries, (list, tuple)):
        raise CobrowserStorageError("invalid restore-authority snapshot collections")

    shared_by_id: Dict[str, Dict[str, Any]] = {}
    for entry in cast("List[Any]", raw_shared_entries):
        if not isinstance(entry, (list, tuple)) or len(cast("List[Any]", entry)) != 3:
            raise CobrowserStorageError("invalid shared tab snapshot entry")
        e = cast("List[Any]", entry)
        tid = _decode_strict_str(e[0], field=f"set member of {shared_conv_key}")
        if not tid:
            raise CobrowserStorageError(f"empty member id in {shared_conv_key}")
        status, tab, err = _parse_json_dict(e[1], key=_shared_tab_key(uid, tid))
        if status == "ok" and tab is not None:
            shared_by_id[tid] = _validate_shared_tab_record(tab, expected_tab_id=tid, expected_cid=cid)
        elif status == "missing":
            t_status, tomb, t_err = _parse_json_dict(e[2], key=_shared_tombstone_key(uid, tid))
            if t_status == "ok" and tomb is not None:
                _validate_shared_tombstone_record(tomb, expected_tab_id=tid)
                continue
            if t_status == "missing":
                raise CobrowserStorageError(
                    f"shared tab {tid} listed in index but missing from storage without tombstone"
                )
            if isinstance(t_err, CobrowserStorageError):
                raise t_err
            raise CobrowserStorageError(f"corrupt tombstone for shared tab {tid}") from t_err
        else:
            if isinstance(err, CobrowserStorageError):
                raise err
            raise CobrowserStorageError(f"failed to parse shared tab {tid}: {status}") from err

    order_info = _parse_shared_order_raw(raw_order, key=shared_order_key, strict=True)
    order_list = [str(x) for x in cast("List[Any]", order_info.get("order") or [])]

    windows_by_id: Dict[str, Dict[str, Any]] = {}
    for entry in cast("List[Any]", raw_win_entries):
        if not isinstance(entry, (list, tuple)) or len(cast("List[Any]", entry)) != 7:
            raise CobrowserStorageError("invalid window snapshot entry")
        e = cast("List[Any]", entry)
        wid = _decode_strict_str(e[0], field=f"set member of {conv_key}")
        if not wid:
            raise CobrowserStorageError(f"empty member id in {conv_key}")
        w_status, rec, w_err = _parse_json_dict(e[1], key=_win_key(uid, wid))
        if w_status == "ok" and rec is not None:
            _validate_window_record(rec, expected_wid=wid, expected_cid=cid)
            windows_by_id[wid] = rec
            continue
        if w_status != "missing":
            if isinstance(w_err, CobrowserStorageError):
                raise w_err
            raise CobrowserStorageError(f"failed to parse window {wid}: {w_status}") from w_err

        raw_nt_alias, raw_nt_target, raw_sh_alias, raw_sh_tab, raw_sh_tomb = e[2], e[3], e[4], e[5], e[6]
        if raw_nt_alias is not None:
            nt_wid = _decode_strict_str(raw_nt_alias, field=_migration_key(uid, wid))
            if not nt_wid:
                raise CobrowserStorageError(f"empty migration alias at {_migration_key(uid, wid)}")
            t_status, nt_rec, t_err = _parse_json_dict(raw_nt_target, key=_win_key(uid, nt_wid))
            if t_status == "ok" and nt_rec is not None:
                _validate_window_record(nt_rec, expected_wid=nt_wid, expected_cid=cid)
                windows_by_id[nt_wid] = nt_rec
                continue
            if t_status == "missing":
                raise CobrowserStorageError(
                    f"v1_index_missing_entry: migrated newtab {nt_wid} (from {wid}) missing from storage"
                )
            if isinstance(t_err, CobrowserStorageError):
                raise t_err
            raise CobrowserStorageError(f"failed to parse migrated newtab {nt_wid}: {t_status}") from t_err

        if raw_sh_alias is not None:
            migrated_tid = _decode_strict_str(raw_sh_alias, field=_shared_legacy_alias_key(uid, wid))
            if not migrated_tid:
                raise CobrowserStorageError(f"empty shared legacy alias at {_shared_legacy_alias_key(uid, wid)}")
            st_status, st_rec, st_err = _parse_json_dict(raw_sh_tab, key=_shared_tab_key(uid, migrated_tid))
            if st_status == "ok" and st_rec is not None:
                shared_by_id[migrated_tid] = _validate_shared_tab_record(
                    st_rec, expected_tab_id=migrated_tid, expected_cid=cid
                )
                continue
            if st_status == "missing":
                tb_status, tomb, tb_err = _parse_json_dict(
                    raw_sh_tomb, key=_shared_tombstone_key(uid, migrated_tid)
                )
                if tb_status == "ok" and tomb is not None:
                    _validate_shared_tombstone_record(tomb, expected_tab_id=migrated_tid)
                    continue
                if tb_status == "missing":
                    raise CobrowserStorageError(
                        f"migrated shared tab {migrated_tid} (from {wid}) missing from storage without tombstone"
                    )
                if isinstance(tb_err, CobrowserStorageError):
                    raise tb_err
                raise CobrowserStorageError(f"corrupt tombstone for migrated shared tab {migrated_tid}") from tb_err
            if isinstance(st_err, CobrowserStorageError):
                raise st_err
            raise CobrowserStorageError(
                f"failed to parse migrated shared tab {migrated_tid}: {st_status}"
            ) from st_err

        raise CobrowserStorageError(
            f"v1_index_missing_entry: window {wid} listed in conversation index but missing from storage"
        )

    shared_tabs = _sort_shared_tabs(shared_by_id.values(), order_list)
    windows = sorted(windows_by_id.values(), key=_order_key)
    return {
        "ok": True,
        "storage_verified": True,
        "shared_tabs": shared_tabs,
        "windows": windows,
    }


def _read_restore_authority_fallback(
    redis_client: Any,
    uid: str,
    cid: str,
) -> Dict[str, Any]:
    """Explicit opt-in non-Lua fallback for minimal test clients without ``eval``.

    Never activated automatically in production (``read_restore_authority`` fails
    closed with :class:`CobrowserStorageError` if ``eval`` is missing unless
    ``allow_non_atomic_fallback=True``). Checks SCARD before SMEMBERS, reads v1
    windows BEFORE v2 shared_tabs, and follows ``cobrowser:sharedlegacy:*`` aliases.
    """
    scard_fn = getattr(redis_client, "scard", None)
    if callable(scard_fn):
        try:
            win_count = _check_int_field(scard_fn(_conv_key(uid, cid)), field="conv scard")
            shared_count = _check_int_field(scard_fn(_shared_conv_key(uid, cid)), field="sharedconv scard")
        except CobrowserStorageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CobrowserStorageError(f"failed to check index cardinality: {exc}") from exc
        if shared_count > MAX_RESTORE_AUTHORITY_ENTRIES or win_count > MAX_RESTORE_AUTHORITY_ENTRIES:
            raise CobrowserStorageError(
                f"restore-authority entry count exceeds cap {MAX_RESTORE_AUTHORITY_ENTRIES} "
                f"(shared={shared_count}, windows={win_count})"
            )
    windows, migrated_shared_ids = _list_conversation_windows_internal(
        redis_client,
        uid,
        cid,
        strict=True,
        read_only=True,
        allow_missing_entries=False,
    )
    if len(windows) > MAX_RESTORE_AUTHORITY_ENTRIES:
        raise CobrowserStorageError(
            f"restore-authority window count exceeds cap {MAX_RESTORE_AUTHORITY_ENTRIES}"
        )
    shared_rows, order_info = list_shared_tabs_with_order(
        redis_client,
        uid,
        cid,
        strict=True,
        read_only=True,
        require_tombstone_on_missing=True,
    )
    if len(shared_rows) > MAX_RESTORE_AUTHORITY_ENTRIES:
        raise CobrowserStorageError(
            f"restore-authority shared tab count exceeds cap {MAX_RESTORE_AUTHORITY_ENTRIES}"
        )
    shared_by_id: Dict[str, Dict[str, Any]] = {
        str(row["shared_tab_id"]): row for row in shared_rows
    }
    for migrated_tid in migrated_shared_ids:
        if migrated_tid in shared_by_id:
            continue
        status, tab, err = _read_json_dict(redis_client, _shared_tab_key(uid, migrated_tid))
        if status == "ok" and tab is not None:
            shared_by_id[migrated_tid] = _validate_shared_tab_record(
                tab, expected_tab_id=migrated_tid, expected_cid=cid
            )
        elif status == "missing":
            t_status, tomb, t_err = _read_json_dict(redis_client, _shared_tombstone_key(uid, migrated_tid))
            if t_status == "ok" and tomb is not None:
                _validate_shared_tombstone_record(tomb, expected_tab_id=migrated_tid)
                continue
            if t_status == "missing":
                raise CobrowserStorageError(
                    f"migrated shared tab {migrated_tid} missing from storage without tombstone"
                )
            if isinstance(t_err, CobrowserStorageError):
                raise t_err
            raise CobrowserStorageError(
                f"failed to verify tombstone for migrated shared tab {migrated_tid}: {t_status}"
            ) from t_err
        else:
            if isinstance(err, CobrowserStorageError):
                raise err
            raise CobrowserStorageError(
                f"failed to load migrated shared tab {migrated_tid}: {status}"
            ) from err

    order_list = [str(x) for x in cast("List[Any]", order_info.get("order") or [])]
    return {
        "ok": True,
        "storage_verified": True,
        "shared_tabs": _sort_shared_tabs(shared_by_id.values(), order_list),
        "windows": windows,
    }


def read_restore_authority(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    *,
    allow_non_atomic_fallback: bool = False,
) -> Dict[str, Any]:
    """Strict, side-effect-free read of v2 shared_tabs and v1 windows for restart recovery.

    Executes a single atomic read-only Redis Lua script (``EVAL``) across
    ``sharedconv``, ``sharedtab``, ``sharedtomb``, ``sharedorder``, ``conv``,
    ``win``, ``newtab-migrated``, and ``sharedlegacy`` so concurrent v1->v2
    migrations and deletes cannot split across reads. Performs zero Redis writes
    (no SREM, no migration, no EXPIRE).

    Deployment / ACL requirements (see ``docs/devdoc/COBROWSER-RESTORE-AUTHORITY.md``):
    - Named Redis ACL users must grant ``+eval``, ``+scard``, ``+smembers``,
      ``+get`` (or ``+@read`` + ``+eval``), ``+exists``, ``+select`` on
      ``~cobrowser:*``, ``~conversation:*``, and ``~access_token*``.
    - Requires single-node primary Redis; incompatible with Redis Cluster
      (``CROSSSLOT``) and Redis 6 read-only replicas (no ``EVAL_RO``).
    - If ``redis_client`` does not expose callable ``eval``, fails closed with
      :class:`CobrowserStorageError` unless ``allow_non_atomic_fallback=True``
      is explicitly passed by tests.

    Known boundaries:
    - Redis cannot distinguish a flushed/evicted database (both indexes empty)
      from a genuinely empty conversation.
    - A 30-day TTL-expired v1 window still referenced in ``conv`` triggers
      fail-closed ``CobrowserStorageError`` (503) because v1 has no tombstone;
      legacy ``GET /api/cobrowser/windows`` safely cleans confirmed-nil entries.
    - Conversation ownership lives in SQLite + legacy Redis root key; callers
      must verify ownership separately and fail closed on store uncertainty.
    """
    uid, cid = _s(user_id), _s(conversation_id)
    if not uid or not cid:
        raise ValueError("user_id and conversation_id are required")
    if not redis_client:
        raise CobrowserStorageError("redis client unavailable")
    if callable(getattr(redis_client, "eval", None)):
        return _read_restore_authority_lua(redis_client, uid, cid)
    if not allow_non_atomic_fallback:
        raise CobrowserStorageError("redis client does not support atomic eval snapshot")
    logger.warning("cobrowser restore-authority using explicit non-atomic fallback conv=%s", cid)
    return _read_restore_authority_fallback(redis_client, uid, cid)


def get_shared_order(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    *,
    strict: bool = False,
) -> Dict[str, Any]:
    uid, cid = _s(user_id), _s(conversation_id)
    if not uid or not cid:
        return {"order": [], "revision": 0}
    if not redis_client:
        if strict:
            raise CobrowserStorageError("redis client unavailable")
        return {"order": [], "revision": 0}
    key = _shared_order_key(uid, cid)
    try:
        raw: Any = redis_client.get(key)
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise CobrowserStorageError(f"failed to load shared order: read_error") from exc
        return {"order": [], "revision": 0}
    return _parse_shared_order_raw(raw, key=key, strict=strict)


def reorder_shared_tabs(redis_client: Any, user_id: str, conversation_id: str,
                        order: List[str], base_revision: int) -> Dict[str, Any]:
    """CAS the complete shared-identity order for one conversation."""
    cid = _s(conversation_id)
    requested = [_s(item) for item in order if _s(item)]
    if not redis_client or not _s(user_id) or not cid or len(requested) != len(set(requested)):
        return {"ok": False, "error": "invalid_request"}
    key = _shared_order_key(user_id, cid)
    pipe: Any = None
    try:
        pipe = redis_client.pipeline()
        pipe.watch(key, _shared_conv_key(user_id, cid))
        current = get_shared_order(pipe, user_id, cid, strict=True)
        if int(current.get("revision") or 0) != int(base_revision):
            return {"ok": False, "error": "order_conflict", "shared_order": current}
        existing = {_s(item) for item in cast("set[Any]", redis_client.smembers(_shared_conv_key(user_id, cid)) or set())}
        if set(requested) != existing:
            return {"ok": False, "error": "membership_conflict", "shared_order": current}
        updated = {"order": requested, "revision": int(base_revision) + 1}
        pipe.multi()
        pipe.set(key, json.dumps(updated, ensure_ascii=False))
        pipe.execute()
        return {"ok": True, "shared_order": updated}
    except Exception:  # noqa: BLE001
        logger.exception("reorder shared tabs failed")
        return {"ok": False, "error": "storage_failed"}
    finally:
        try:
            if pipe is not None:
                pipe.reset()
        except Exception:  # noqa: BLE001
            pass


def update_shared_title(redis_client: Any, user_id: str, shared_tab_id: str, generation: int,
                        canonical_revision: int, url: str, title: str) -> Dict[str, Any]:
    """Publish a title only for the current canonical document revision."""
    tab_id, clean_url, clean_title = _s(shared_tab_id), _s(url)[:2048], _s(title).strip()[:512]
    if not clean_title:
        return {"ok": False, "error": "empty_title"}
    pipe: Any = None
    try:
        pipe = redis_client.pipeline()
        pipe.watch(_shared_tab_key(user_id, tab_id), _shared_tombstone_key(user_id, tab_id))
        if pipe.get(_shared_tombstone_key(user_id, tab_id)):
            return {"ok": False, "error": "deleted"}
        tab = _load_shared_tab(pipe, user_id, tab_id, strict=True)
        if not tab or int(tab.get("generation") or 0) != int(generation):
            return {"ok": False, "error": "stale_generation"}
        if int(tab.get("canonical_revision") or 0) != int(canonical_revision) or _s(tab.get("canonical_url")) != clean_url:
            return {"ok": False, "error": "stale_document", "shared_tab": _shared_public(tab)}
        if _s(tab.get("title")) == clean_title:
            return {"ok": True, "shared_tab": _shared_public(tab), "changed": False}
        tab["title"] = clean_title
        tab["updated_at"] = int(time.time() * 1000)
        pipe.multi()
        _store_shared_tab(pipe, user_id, tab)
        pipe.execute()
        return {"ok": True, "shared_tab": _shared_public(tab), "changed": True}
    except Exception:  # noqa: BLE001
        logger.exception("update shared tab title failed")
        return {"ok": False, "error": "storage_failed"}
    finally:
        try:
            if pipe is not None:
                pipe.reset()
        except Exception:  # noqa: BLE001
            pass


def get_shared_selection(
    redis_client: Any,
    user_id: str,
    conversation_id: str,
    *,
    strict: bool = False,
) -> Dict[str, Any]:
    """Conversation-level selected shared identity, never a device instance."""
    uid, cid = _s(user_id), _s(conversation_id)
    if not uid or not cid:
        return {"shared_tab_id": "", "revision": 0}
    if not redis_client:
        if strict:
            raise CobrowserStorageError("redis client unavailable")
        return {"shared_tab_id": "", "revision": 0}
    status, value, err = _read_json_dict(redis_client, _shared_active_key(uid, cid))
    if status == "missing":
        return {"shared_tab_id": "", "revision": 0}
    if status != "ok" or value is None:
        if strict:
            if isinstance(err, CobrowserStorageError):
                raise err
            raise CobrowserStorageError(f"failed to load shared selection: {status}") from err
        return {"shared_tab_id": "", "revision": 0}
    try:
        revision = _check_int_field(value.get("revision"), field="shared_selection revision")
    except CobrowserStorageError:
        if strict:
            raise
        return {"shared_tab_id": "", "revision": 0}
    raw_tab_id: Any = value.get("shared_tab_id")
    if raw_tab_id is not None and not isinstance(raw_tab_id, (str, bytes, bytearray)):
        if strict:
            raise CobrowserStorageError("corrupt shared_selection.shared_tab_id")
        return {"shared_tab_id": "", "revision": revision}
    tab_id = (
        _decode_strict_str(raw_tab_id, field="shared_selection.shared_tab_id")
        if (strict and raw_tab_id is not None)
        else _s(raw_tab_id)
    )
    if tab_id:
        tab_status, tab, tab_err = _read_json_dict(redis_client, _shared_tab_key(uid, tab_id))
        if tab_status == "missing":
            return {"shared_tab_id": "", "revision": revision}
        if tab_status != "ok" or tab is None:
            if strict:
                if isinstance(tab_err, CobrowserStorageError):
                    raise tab_err
                raise CobrowserStorageError(
                    f"failed to verify selected shared tab {tab_id}: {tab_status}"
                ) from tab_err
            return {"shared_tab_id": "", "revision": revision}
        if strict:
            _validate_shared_tab_record(tab, expected_tab_id=tab_id, expected_cid=cid)
    return {"shared_tab_id": tab_id, "revision": revision}


def select_shared_tab(redis_client: Any, user_id: str, conversation_id: str, shared_tab_id: str, base_revision: int) -> Dict[str, Any]:
    """CAS selection so delayed polls/events cannot overwrite a newer click."""
    cid, tab_id = _s(conversation_id), _s(shared_tab_id)
    if not redis_client or not _s(user_id) or not cid:
        return {"ok": False, "error": "invalid_request"}
    key = _shared_active_key(user_id, cid)
    pipe: Any = None
    try:
        pipe = redis_client.pipeline()
        pipe.watch(key)
        current = get_shared_selection(pipe, user_id, cid, strict=True)
        current_revision = int(current.get("revision") or 0)
        if int(base_revision) != current_revision:
            return {"ok": False, "error": "selection_conflict", "selection": current}
        if tab_id:
            tab = _load_shared_tab(pipe, user_id, tab_id, strict=True)
            if not tab or _s(tab.get("conversation_id")) != cid:
                return {"ok": False, "error": "missing"}
        selection = {"shared_tab_id": tab_id, "revision": current_revision + 1}
        pipe.multi()
        pipe.set(key, json.dumps(selection, ensure_ascii=False))
        pipe.execute()
        return {"ok": True, "selection": selection}
    except Exception:  # noqa: BLE001
        logger.exception("select shared tab failed")
        return {"ok": False, "error": "storage_failed"}
    finally:
        try:
            if pipe is not None:
                pipe.reset()
        except Exception:  # noqa: BLE001
            pass


def select_unselected_shared_tab(redis_client: Any, user_id: str, conversation_id: str, shared_tab_id: str) -> Dict[str, Any]:
    """Give an unselected workspace the identity a device is already presenting.

    Never replaces a selection: an explicit click (or any other writer) that
    lands first moves the revision and this CAS loses without retrying.
    """
    current = get_shared_selection(redis_client, user_id, conversation_id)
    if _s(current.get("shared_tab_id")):
        return {"ok": False, "error": "already_selected", "selection": current}
    return select_shared_tab(redis_client, user_id, conversation_id, shared_tab_id, int(current.get("revision") or 0))


def _shared_close_fallback(redis_client: Any, user_id: str, conversation_id: str, tab_id: str, closing: set[str]) -> str:
    """Left neighbour first, then right, in the order clients render the rail."""
    ids = [
        _s(row.get("shared_tab_id"))
        for row in list_shared_tabs(redis_client, user_id, conversation_id, strict=True, read_only=True)
    ]
    if tab_id not in ids:
        return ""
    index = ids.index(tab_id)
    usable = [x for x in reversed(ids[:index]) if x not in closing] + [x for x in ids[index + 1:] if x not in closing]
    return usable[0] if usable else ""


def open_shared_instance(redis_client: Any, user_id: str, shared_tab_id: str, generation: int, device_id: str) -> Optional[Dict[str, Any]]:
    """Add an instance only after an explicit local-open action."""
    tab_id, did = _s(shared_tab_id), _s(device_id)
    if not tab_id or not did or not redis_client:
        return None
    pipe: Any = None
    try:
        pipe = redis_client.pipeline()
        pipe.watch(_shared_tab_key(user_id, tab_id), _shared_tombstone_key(user_id, tab_id))
        if pipe.get(_shared_tombstone_key(user_id, tab_id)):
            return None
        tab = _load_shared_tab(pipe, user_id, tab_id, strict=True)
        if not tab or int(tab.get("generation") or 0) != int(generation):
            return None
        for row in _shared_instances(tab):
            if _s(row.get("device_id")) == did:
                return _shared_public(tab)
        now = int(time.time() * 1000)
        tab["instances"] = _shared_instances(tab) + [{
            "instance_id": f"{tab_id}:inst-{secrets.token_hex(8)}", "device_id": did,
            "state": "requested", "last_known_url": _s(tab.get("canonical_url")),
            "last_known_title": "", "last_seen_at": now,
        }]
        tab["updated_at"] = now
        pipe.multi()
        _store_shared_tab(pipe, user_id, tab)
        pipe.execute()
        return _shared_public(tab)
    except Exception:  # noqa: BLE001
        logger.exception("open shared tab instance failed")
        return None
    finally:
        try:
            if pipe is not None:
                pipe.reset()
        except Exception:  # noqa: BLE001
            pass


def navigate_shared_tab(redis_client: Any, user_id: str, shared_tab_id: str, generation: int, base_revision: int, url: str, source: str) -> Dict[str, Any]:
    """CAS publish for explicit navigation only; redirects cannot pollute canonical URL."""
    tab_id, clean_url = _s(shared_tab_id), _s(url)[:2048]
    if source != "explicit":
        return {"ok": False, "error": "automatic_navigation_is_instance_local"}
    pipe: Any = None
    try:
        pipe = redis_client.pipeline()
        pipe.watch(_shared_tab_key(user_id, tab_id), _shared_tombstone_key(user_id, tab_id))
        if pipe.get(_shared_tombstone_key(user_id, tab_id)):
            return {"ok": False, "error": "deleted"}
        tab = _load_shared_tab(pipe, user_id, tab_id, strict=True)
        if not tab or int(tab.get("generation") or 0) != int(generation):
            return {"ok": False, "error": "stale_generation"}
        if int(tab.get("canonical_revision") or 0) != int(base_revision):
            return {"ok": False, "error": "revision_conflict", "shared_tab": _shared_public(tab)}
        tab["canonical_url"] = clean_url
        tab["canonical_revision"] = int(base_revision) + 1
        # A title describes one canonical document revision, not the durable
        # tab identity. Never carry the previous page's name onto a new URL.
        tab["title"] = ""
        tab["updated_at"] = int(time.time() * 1000)
        pipe.multi()
        _store_shared_tab(pipe, user_id, tab)
        pipe.execute()
        return {"ok": True, "shared_tab": _shared_public(tab)}
    except Exception:  # noqa: BLE001
        logger.exception("navigate shared tab failed")
        return {"ok": False, "error": "storage_failed"}
    finally:
        try:
            if pipe is not None:
                pipe.reset()
        except Exception:  # noqa: BLE001
            pass


def close_shared_instance(redis_client: Any, user_id: str, shared_tab_id: str, generation: int, device_id: str) -> Dict[str, Any]:
    """Remove one replica without causing an automatic re-open."""
    tab_id, did = _s(shared_tab_id), _s(device_id)
    status, tab, _err = _read_json_dict(redis_client, _shared_tab_key(user_id, tab_id))
    if status == "missing":
        return {"ok": False, "error": "missing"}
    if status != "ok" or tab is None:
        return {"ok": False, "error": "storage_failed"}
    if int(tab.get("generation") or 0) != int(generation):
        return {"ok": False, "error": "stale_generation"}
    old = _shared_instances(tab)
    tab["instances"] = [row for row in old if _s(row.get("device_id")) != did]
    tab["updated_at"] = int(time.time() * 1000)
    try:
        pipe = redis_client.pipeline()
        pipe.multi()
        _store_shared_tab(pipe, user_id, tab)
        pipe.srem(_shared_device_key(user_id, did), tab_id)
        pipe.execute()
        return {"ok": True, "shared_tab": _shared_public(tab), "removed": len(old) != len(tab["instances"])}
    except Exception:  # noqa: BLE001
        logger.exception("close shared instance failed")
        return {"ok": False, "error": "storage_failed"}


def delete_shared_tab(
    redis_client: Any, user_id: str, shared_tab_id: str, generation: int, closing: Optional[set[str]] = None,
) -> Dict[str, Any]:
    """Delete all replicas and leave a non-expiring tombstone for offline clients.

    ``closing`` lists the rest of a batch so the fallback never lands on a tab
    that is about to disappear too.
    """
    from redis.exceptions import WatchError

    tab_id = _s(shared_tab_id)
    status, tab, _err = _read_json_dict(redis_client, _shared_tab_key(user_id, tab_id))
    if status == "missing":
        try:
            return {"ok": bool(redis_client.get(_shared_tombstone_key(user_id, tab_id))), "deleted": True}
        except Exception:  # noqa: BLE001
            logger.exception("delete shared tab tombstone check failed")
            return {"ok": False, "error": "storage_failed"}
    if status != "ok" or tab is None:
        return {"ok": False, "error": "storage_failed"}
    if int(tab.get("generation") or 0) != int(generation):
        return {"ok": False, "error": "stale_generation"}
    cid = _s(tab.get("conversation_id"))
    tombstone = {"shared_tab_id": tab_id, "generation": int(generation), "deleted_at": int(time.time() * 1000)}
    for _ in range(5):
        pipe: Any = None
        try:
            pipe = redis_client.pipeline()
            active_key = _shared_active_key(user_id, cid)
            # The rail is watched too: the fallback must still exist at commit.
            pipe.watch(active_key, _shared_conv_key(user_id, cid))
            active = get_shared_selection(pipe, user_id, cid, strict=True)
            selection: Optional[Dict[str, Any]] = None
            if _s(active.get("shared_tab_id")) == tab_id:
                # A deletion is a workspace-wide selection change. Advance the
                # revision so a delayed pre-delete inbox event cannot re-select
                # the tombstoned identity on another device.  Whoever deletes
                # (user ×, Agent, another device) moves the selection to the
                # same neighbour every client's close fallback would pick.
                fallback = _shared_close_fallback(redis_client, user_id, cid, tab_id, closing or set())
                selection = {"shared_tab_id": fallback, "revision": int(active.get("revision") or 0) + 1}
            pipe.multi()
            pipe.set(_shared_tombstone_key(user_id, tab_id), json.dumps(tombstone, ensure_ascii=False))
            pipe.delete(_shared_tab_key(user_id, tab_id))
            pipe.srem(_shared_conv_key(user_id, cid), tab_id)
            if selection is not None:
                pipe.set(active_key, json.dumps(selection, ensure_ascii=False))
            for row in _shared_instances(tab):
                pipe.srem(_shared_device_key(user_id, _s(row.get("device_id"))), tab_id)
            pipe.execute()
            return {"ok": True, "deleted": True, "instances": _shared_instances(tab), "shared_selection": selection,
                    "conversation_id": cid}
        except WatchError:
            continue
        except Exception:  # noqa: BLE001
            logger.exception("delete shared tab failed")
            return {"ok": False, "error": "storage_failed"}
        finally:
            if pipe is not None:
                pipe.reset()
    return {"ok": False, "error": "storage_failed"}


def delete_shared_tabs_batch(
    redis_client: Any, user_id: str, conversation_id: str, targets: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Bounded, snapshot-based delete for one workspace's shared identities.

    Validate the whole request before changing anything so a stale or foreign
    identity cannot turn a contextual batch action into a cross-conversation
    partial delete.  Individual tombstones remain the authoritative fence.
    """
    cid = _s(conversation_id)
    if not redis_client or not _s(user_id) or not cid:
        return {"ok": False, "error": "invalid_request"}
    unique: List[Tuple[str, int]] = []
    seen: set[str] = set()
    for row in targets:
        tab_id = _s(row.get("shared_tab_id"))
        if not tab_id or tab_id in seen:
            continue
        seen.add(tab_id)
        unique.append((tab_id, int(row.get("generation") or 0)))
    if not unique or len(unique) > 100:
        return {"ok": False, "error": "invalid_batch_size"}
    for tab_id, generation in unique:
        status, tab, _err = _read_json_dict(redis_client, _shared_tab_key(user_id, tab_id))
        if status == "missing":
            try:
                has_tombstone = bool(redis_client.get(_shared_tombstone_key(user_id, tab_id)))
            except Exception:  # noqa: BLE001
                logger.exception("delete shared tabs batch tombstone check failed")
                return {"ok": False, "error": "storage_failed"}
            if not has_tombstone:
                return {"ok": False, "error": "missing"}
            continue
        if status != "ok" or tab is None:
            return {"ok": False, "error": "storage_failed"}
        if _s(tab.get("conversation_id")) != cid:
            return {"ok": False, "error": "wrong_conversation"}
        if int(tab.get("generation") or 0) != generation:
            return {"ok": False, "error": "stale_generation"}
    instances: List[Dict[str, Any]] = []
    selection: Optional[Dict[str, Any]] = None
    deleted = 0
    closing = {tab_id for tab_id, _ in unique}
    for tab_id, generation in unique:
        result = delete_shared_tab(redis_client, user_id, tab_id, generation, closing)
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error") or "delete_rejected"}
        if result.get("deleted"):
            deleted += 1
        rows = result.get("instances")
        if isinstance(rows, list):
            instance_rows = cast("List[Dict[str, Any]]", rows)
            instances.extend({**row, "shared_tab_id": tab_id, "generation": generation} for row in instance_rows)
        if isinstance(result.get("shared_selection"), dict):
            selection = cast("Dict[str, Any]", result["shared_selection"])
    return {"ok": True, "deleted_count": deleted, "instances": instances, "shared_selection": selection,
            "conversation_id": cid}


def clear_conversation(redis_client: Any, user_id: str, conversation_id: str) -> int:
    """对话永久删除：把**只属于该对话**的窗口记录删掉；被其它对话共享的只摘引用。"""
    if not redis_client or not _s(user_id) or not _s(conversation_id):
        return 0
    cid = _s(conversation_id)
    ckey = _conv_key(user_id, cid)
    try:
        wids = [_s(w) for w in cast("set[Any]", redis_client.smembers(ckey) or []) if _s(w)]
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for wid in wids:
        rec = _load_record(redis_client, user_id, wid)
        if not rec:
            continue
        # 判据与 UI 关单个标签完全一致（删 vs 只摘引用），共用 _detach_window_from_conv。
        try:
            _detach_window_from_conv(redis_client, user_id, cid, wid, rec)
            n += 1
        except Exception:  # noqa: BLE001
            logger.exception("cobrowser clear conv %s window %s failed", cid, wid)
    try:
        redis_client.delete(ckey)
    except Exception:  # noqa: BLE001
        pass
    return n


def replace_executor_windows(
    redis_client: Any,
    user_id: str,
    executor_id: str,
    records: Iterable[Dict[str, Any]],
) -> Dict[str, int]:
    """执行端启动/重连时的全量对账：上报当前真实存活的窗口，服务端把该执行端名下多余的记录清掉。

    解决"主进程被 kill 来不及上报关闭"留下的悬挂记录。注意只影响**该 executor** 名下的窗口，
    其它设备的记录不受影响。
    """
    eid = _s(executor_id)
    if not redis_client or not _s(user_id) or not eid:
        return {"upserted": 0, "removed": 0}
    normalized = [r for r in (normalize_record(x, executor_id=eid) for x in (records or [])) if r]
    alive = {r["window_id"] for r in normalized}
    try:
        known: set[str] = {_s(w) for w in cast("set[Any]", redis_client.smembers(_exec_key(user_id, eid)) or []) if _s(w)}
    except Exception:  # noqa: BLE001
        known = set()
    upserted = upsert_windows(redis_client, user_id, eid, normalized)
    removed = remove_windows(redis_client, user_id, list(known - alive))
    return {"upserted": upserted, "removed": removed}


__all__ = [
    "CobrowserStorageError",
    "TTL_SECONDS",
    "MAX_WINDOWS_PER_CONV",
    "MAX_RESTORE_AUTHORITY_ENTRIES",
    "NEW_TAB_URL",
    "is_newtab_url",
    "is_newtab_id",
    "normalize_record",
    "upsert_windows",
    "open_window",
    "migrate_legacy_window_to_shared",
    "delete_shared_tabs_batch",
    "get_shared_selection",
    "select_shared_tab",
    "select_unselected_shared_tab",
    "close_window",
    "remove_windows",
    "list_shared_tabs",
    "list_shared_tabs_with_order",
    "read_restore_authority",
    "list_conversation_windows",
    "list_executor_window_ids",
    "get_window",
    "clear_conversation",
    "replace_executor_windows",
]
