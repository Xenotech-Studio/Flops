"""一次性清理：删掉 cobrowser 里 **legacy 格式** 的窗口记录。

跑完即弃 —— 代码里**没有**任何常驻的 legacy 清理机制，这个脚本是唯一的清理入口。
留在 scripts/ 下只是备用（比如某台一直没上线的旧设备后来又冒出记录时再跑一次）。

## 背景

早期 window_id 用 Electron 主进程内的自增序号（``win-1``、``win-27``…），进程一重启就归零，
等于把 session 的 ID 当成了 tab-object 的身份，造成两类静默损坏：新窗口拿到同名 ID 覆盖掉上个
进程的记录（两个无关页面被合并）、恢复影子标签时另分配 ID（同一页面出现重复）。
现在的 ID 是一次分配、永不改变的随机串 ``win-<16 位十六进制>``，旧记录已无法与任何活 session
对应，只会当僵尸影子挂在标签条上。

## 用法

    # 预览（默认，不写任何数据）
    python3 backend/scripts/purge_legacy_cobrowser.py

    # 真正删除
    python3 backend/scripts/purge_legacy_cobrowser.py --apply

    # 指定库（默认取 user_apis 的 FLOWSYS_REDIS_* / 127.0.0.1:6379 db=7）
    python3 backend/scripts/purge_legacy_cobrowser.py --db 15 --apply

**默认是 dry-run**：这是个全局删除脚本，误跑的代价不对称，所以要显式加 ``--apply`` 才动手。

## 安全边界

- 只删 objectId 段匹配 ``^win-\\d+$`` 的记录。新格式（``win-<16 位十六进制>``）永不匹配。
- 用 ``SCAN`` 游标遍历，不用 ``KEYS``（后者会阻塞 Redis）。
- 三处都清干净：``cobrowser:win:`` 记录键本身、``cobrowser:conv:`` 对话索引、
  ``cobrowser:exec:`` 执行端索引里的引用。只删记录不摘索引的话，影子会以
  「索引在、记录没了」的形式继续存在。
- 索引里的悬挂 legacy 成员（记录键已 TTL 过期、索引还留着）也一并扫掉。
- 不碰任何非 ``cobrowser:`` 前缀的键。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Dict, Iterator, List, Tuple, cast

import redis

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from common.redis_types import SyncRedisLike  # noqa: E402

# legacy 判据：window_id 形如 {executor_id}:{objectId}，只看最后一段。
LEGACY_RE = re.compile(r"^win-\d+$")

WIN_PREFIX = "cobrowser:win:"
CONV_PREFIX = "cobrowser:conv:"
EXEC_PREFIX = "cobrowser:exec:"


def _s(v: Any) -> str:
    if isinstance(v, (bytes, bytearray)):
        try:
            return v.decode("utf-8")
        except Exception:  # noqa: BLE001
            return ""
    return str(v or "")


def _is_legacy(window_id: str) -> bool:
    return bool(LEGACY_RE.match(_s(window_id).rsplit(":", 1)[-1]))


def _scan(r: SyncRedisLike, match: str) -> Iterator[str]:
    cursor = 0
    while True:
        cursor, keys = r.scan(cursor=cursor, match=match, count=500)
        for k in keys:
            yield _s(k)
        if cursor == 0:
            return


def main() -> int:
    ap = argparse.ArgumentParser(description="一次性清理 cobrowser 的 legacy 窗口记录")
    ap.add_argument("--apply", action="store_true", help="真正删除（不加则只预览）")
    ap.add_argument("--host", default=os.getenv("FLOWSYS_REDIS_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.getenv("FLOWSYS_REDIS_PORT", "6379")))
    ap.add_argument("--db", type=int, default=int(os.getenv("FLOWSYS_REDIS_DB", "7")))
    args = ap.parse_args()

    r = cast(
        SyncRedisLike,
        redis.Redis(host=args.host, port=args.port, db=args.db, decode_responses=False),
    )
    try:
        r.ping()
    except Exception as e:  # noqa: BLE001
        print(f"连不上 Redis {args.host}:{args.port}/{args.db}: {e}")
        return 2

    mode = "APPLY（真删）" if args.apply else "DRY-RUN（仅预览，加 --apply 才真删）"
    print(f"Redis {args.host}:{args.port}/db{args.db}  模式: {mode}\n")

    # ── 第一遍：记录键 ────────────────────────────────────────────────────────
    # key = cobrowser:win:{uid}:{window_id}；window_id 由记录内容给出，据此反推 uid，
    # 避免 uid 含冒号时切错（不靠猜分隔位置）。
    victims: List[Tuple[str, str, str, Any]] = []  # (key, uid, window_id, record)
    total_win = 0
    for key in _scan(r, f"{WIN_PREFIX}*"):
        total_win += 1
        rest = key[len(WIN_PREFIX):]
        rec: Any
        try:
            raw = r.get(key)
            rec = json.loads(raw) if raw else None
        except Exception:  # noqa: BLE001
            rec = None
        wid = _s(cast(Dict[str, Any], rec or {}).get("window_id"))
        if not wid:
            # 记录损坏/无 window_id：退回按最后一段判断，uid 无法可靠反推则只删键。
            if _is_legacy(rest):
                victims.append((key, "", rest, None))
            continue
        if not _is_legacy(wid):
            continue
        uid = rest[: -(len(wid) + 1)] if rest.endswith(f":{wid}") else ""
        victims.append((key, uid, wid, rec))

    print(f"扫描记录键 {total_win} 个，命中 legacy {len(victims)} 个")
    for key, uid, wid, rec in victims[:20]:
        url = _s(cast(Dict[str, Any], rec or {}).get("url"))[:70]
        print(f"  - {key}   url={url or '(无)'}")
    if len(victims) > 20:
        print(f"  … 另有 {len(victims) - 20} 个")

    # ── 第二遍：索引里的 legacy 成员（含记录键已过期的悬挂引用）────────────────
    index_hits: List[Tuple[str, List[str]]] = []  # (index_key, [members])
    total_idx = 0
    for prefix in (CONV_PREFIX, EXEC_PREFIX):
        for key in _scan(r, f"{prefix}*"):
            total_idx += 1
            try:
                members = [_s(m) for m in (r.smembers(key) or [])]
            except Exception:  # noqa: BLE001
                continue
            bad = [m for m in members if m and _is_legacy(m)]
            if bad:
                index_hits.append((key, bad))

    idx_member_count = sum(len(v) for _, v in index_hits)
    print(f"\n扫描索引键 {total_idx} 个，其中 {len(index_hits)} 个含 legacy 成员，共 {idx_member_count} 条引用")
    for key, bad in index_hits[:20]:
        print(f"  - {key}   {len(bad)} 条: {', '.join(bad[:3])}{' …' if len(bad) > 3 else ''}")
    if len(index_hits) > 20:
        print(f"  … 另有 {len(index_hits) - 20} 个索引键")

    if not victims and not index_hits:
        print("\n没有 legacy 记录，无需清理。")
        return 0

    if not args.apply:
        print(f"\n[DRY-RUN] 将删除 {len(victims)} 个记录键、摘除 {idx_member_count} 条索引引用。")
        print("确认无误后加 --apply 执行。")
        return 0

    # ── 执行 ─────────────────────────────────────────────────────────────────
    deleted_keys = 0
    for key, _uid, _wid, _rec in victims:
        try:
            deleted_keys += int(r.delete(key) or 0)
        except Exception as e:  # noqa: BLE001
            print(f"  删除失败 {key}: {e}")

    removed_refs = 0
    for key, bad in index_hits:
        try:
            removed_refs += int(r.srem(key, *bad) or 0)
        except Exception as e:  # noqa: BLE001
            print(f"  摘除失败 {key}: {e}")

    # 不需要额外删空索引键：Redis 的集合摘光成员后键本身就自动消失了。
    print(f"\n完成：删除记录键 {deleted_keys} 个，摘除索引引用 {removed_refs} 条。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
