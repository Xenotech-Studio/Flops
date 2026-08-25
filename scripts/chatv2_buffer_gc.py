#!/usr/bin/env python3
"""chat_v2 replay buffer 体检 + 孤儿回收。**默认 dry-run，--apply 才真删。**

孤儿是什么：``chatv2:run:{rid}:buffer`` 还在、``chatv2:run:{rid}:meta`` 已经没了、
且 rid 不在 ``chatv2:active_runs`` 里。这种 key **没有任何客户端能合法回放**
（run_id 只从 meta / latest 指针流向前端，meta 没了就再没人问得出它），却因为
``ttl=-1`` 永不过期 —— 只增不减地占着 Redis。

怎么产生的（观测推断，非定论）：``mark_finished`` 给 meta 与 buffer 都设了 30min
TTL；若之后还有迟到的 ``RPUSH`` 打进已过期的 buffer key，Redis 会**重建一个不带
TTL 的新 key**，而 meta 那边照常过期 —— 于是 buffer 单独活了下来。写入侧的护栏见
``ChatV2RunStore.append_chunks``（RPUSH 后补 TTL）；本脚本只管清扫存量。

**为什么只删孤儿、不做全量 compaction**：压缩 buffer 会移动元素下标，而
``replay_from`` 就是这个 LIST 的绝对下标 —— 30 分钟回放窗口内持有旧游标的客户端会
直接错位。孤儿没有这个顾虑（没人能引用它）。至于「同一工具窗口上千份冗余快照」那个
O(n²)，已由写入侧的原地覆写（``Run`` 的槽位机制）根治，存量 done buffer 交给 30min
TTL 自然过期即可，不需要在这里冒险改写。

用法：
  python scripts/chatv2_buffer_gc.py                    # dry-run：体检报告 + 孤儿清单
  python scripts/chatv2_buffer_gc.py --verbose          # 附全部 buffer 明细
  python scripts/chatv2_buffer_gc.py --apply            # 真删孤儿（需二次确认）
  python scripts/chatv2_buffer_gc.py --apply --yes      # 真删，跳过确认（自动化用）
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List, Optional

import redis

_KEY_PREFIX = "chatv2"
_BUFFER_SUFFIX = ":buffer"
_META_SUFFIX = ":meta"


def _decode(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    return str(v)


def _parse_sse_json(chunk: str) -> Optional[Dict[str, Any]]:
    s = chunk.strip()
    if not s.startswith("data:"):
        return None
    raw = s[5:].strip()
    if not raw:
        return None
    try:
        j = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return j if isinstance(j, dict) else None


def _is_full_snapshot_trc(d: Optional[Dict[str, Any]]) -> bool:
    """整份替换式 tool_result_chunk 快照（``set`` 为全量累计态）。

    带 patches / stdout_append 的是增量、带 attachment_transfer 的走非合并路径 ——
    都不是快照。判据与 ``server`` 侧一致，这里只用于统计冗余度。
    """
    if not isinstance(d, dict) or d.get("type") != "tool_result_chunk":
        return False
    s = d.get("set")
    if not isinstance(s, dict):
        return False
    if d.get("patches") is not None or d.get("stdout_append") is not None:
        return False
    return "attachment_transfer" not in s


def _scan_run_ids(r: redis.Redis) -> List[str]:
    out: List[str] = []
    pattern = f"{_KEY_PREFIX}:run:*{_BUFFER_SUFFIX}"
    for k in r.scan_iter(match=pattern, count=500):
        ks = _decode(k)
        out.append(ks[len(f"{_KEY_PREFIX}:run:"):-len(_BUFFER_SUFFIX)])
    return out


def _inspect(r: redis.Redis, rid: str) -> Dict[str, Any]:
    bkey = f"{_KEY_PREFIX}:run:{rid}{_BUFFER_SUFFIX}"
    mkey = f"{_KEY_PREFIX}:run:{rid}{_META_SUFFIX}"
    chunks = [_decode(c) for c in (r.lrange(bkey, 0, -1) or [])]
    exact_bytes = sum(len(c.encode("utf-8")) for c in chunks)
    has_meta = bool(r.exists(mkey))
    status = _decode(r.hget(mkey, "status")) if has_meta else ""
    # 冗余度统计：相邻同 index 的整份快照 —— 前一条被后一条完全覆盖。纯报告用途。
    parsed = [_parse_sse_json(c) for c in chunks]
    redundant = 0
    redundant_bytes = 0
    for i in range(len(chunks) - 1):
        if (
            _is_full_snapshot_trc(parsed[i])
            and _is_full_snapshot_trc(parsed[i + 1])
            and parsed[i + 1].get("index") == parsed[i].get("index")  # type: ignore[union-attr]
        ):
            redundant += 1
            redundant_bytes += len(chunks[i].encode("utf-8"))
    return {
        "run_id": rid,
        "buffer_key": bkey,
        "chunks": len(chunks),
        "bytes": exact_bytes,
        "ttl": r.ttl(bkey),
        "has_meta": has_meta,
        "status": status,
        "active_member": bool(r.sismember(f"{_KEY_PREFIX}:active_runs", rid)),
        "redundant_chunks": redundant,
        "redundant_bytes": redundant_bytes,
    }


def _is_orphan(info: Dict[str, Any]) -> bool:
    """三条同时成立才算孤儿 —— 任何一条不满足都可能有人正当引用着它，不碰。"""
    return (not info["has_meta"]) and (not info["active_member"]) and info["ttl"] == -1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--redis-url", default="redis://localhost:6379/7")
    ap.add_argument("--apply", action="store_true", help="真正删除孤儿（默认只报告）")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认（配合 --apply）")
    ap.add_argument("--verbose", action="store_true", help="列出全部 buffer 明细，而非只列孤儿")
    args = ap.parse_args()

    r = redis.from_url(args.redis_url)
    rids = _scan_run_ids(r)
    infos = [_inspect(r, rid) for rid in rids]
    infos.sort(key=lambda x: -x["bytes"])

    total_bytes = sum(x["bytes"] for x in infos)
    total_chunks = sum(x["chunks"] for x in infos)
    redundant_bytes = sum(x["redundant_bytes"] for x in infos)
    orphans = [x for x in infos if _is_orphan(x)]
    orphan_bytes = sum(x["bytes"] for x in orphans)

    print(f"# redis={args.redis_url}  apply={args.apply}")
    print(f"# buffers={len(infos)}  chunks={total_chunks}  bytes={total_bytes / 1e6:.2f} MB")
    print(
        f"# 冗余快照（相邻同 index，仅统计不清理）: {redundant_bytes / 1e6:.2f} MB "
        f"（{100.0 * redundant_bytes / total_bytes if total_bytes else 0:.1f}%）"
    )
    print()

    if args.verbose:
        print("# 全部 buffer")
        print(f"{'run_id':14} {'status':12} {'meta':5} {'active':7} {'chunks':>7} {'MB':>8} {'ttl':>8}  orphan")
        for x in infos:
            print(
                f"{x['run_id'][:12]:14} {(x['status'] or '-'):12} {str(x['has_meta']):5} "
                f"{str(x['active_member']):7} {x['chunks']:7d} {x['bytes'] / 1e6:8.2f} "
                f"{str(x['ttl']):>8}  {'YES' if _is_orphan(x) else ''}"
            )
        print()

    print(f"# 孤儿（meta 已不存在 + 不在 active_runs + 无 TTL）: {len(orphans)} 个 / {orphan_bytes / 1e6:.2f} MB")
    if not orphans:
        print("#   （无）")
        return 0
    print(f"{'run_id':38} {'chunks':>8} {'MB':>8}")
    for x in orphans:
        print(f"{x['run_id']:38} {x['chunks']:8d} {x['bytes'] / 1e6:8.2f}")

    if not args.apply:
        print()
        print("# dry-run only. 确认清单无误后加 --apply 执行删除。")
        return 0

    if not args.yes:
        print()
        ans = input(f"确认删除以上 {len(orphans)} 个孤儿 buffer？输入 yes 继续: ").strip()
        if ans != "yes":
            print("# 已取消，未做任何修改。")
            return 1

    deleted = 0
    for x in orphans:
        # 删之前再核一次孤儿判据：dry-run 到 apply 之间可能有 run 被续起（meta 重建 /
        # 重回 active_runs）。这一步很便宜，但能挡住「列表打完、状态变了」的竞态。
        fresh = _inspect(r, x["run_id"])
        if not _is_orphan(fresh):
            print(f"#   skip {x['run_id'][:12]}: 复查已不是孤儿（meta/active 复活）")
            continue
        r.delete(x["buffer_key"])
        deleted += 1
    print()
    print(f"# 已删除 {deleted} 个孤儿 buffer，回收约 {orphan_bytes / 1e6:.2f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
