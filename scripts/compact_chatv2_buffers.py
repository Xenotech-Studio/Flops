#!/usr/bin/env python3
"""一次性维护脚本：压掉 chat_v2 run replay buffer 里冗余的整份 tool_result_chunk 快照。

背景：coalescer 长跑工具期间每 2s 往 buffer 落一份「累计快照」（set 为全量 _trc_merged），供中途
重连者重放看到进度。但这些快照从不清理，重新订阅时被逐条重放 —— 一个长跑装环境命令能攒出上千份、
上 GB 的重复命令行日志（O(n²)）。server.py 的 _collapse_replay_chunks 已在回放读时折叠；本脚本把历史
buffer 里的冗余快照物理删除以回收 Redis 内存。

折叠规则（与 server 端一致、无损）：同一 index 且在 buffer 里相邻的两条整份快照，前一条被后一条完全
覆盖（相邻 = 同一累计窗口的连续快照，后者是超集），丢弃前一条。带 patches/stdout_append/
attachment_transfer 的不算整份快照，一律保留。

默认 dry-run 只报告。--apply 才改写。默认跳过 status=running 的活跃 run（改写会移动下标，可能扰动
正在重放的在线客户端）；--include-active 可强行处理。

用法：
  python scripts/compact_chatv2_buffers.py                 # dry-run，全量扫描报告
  python scripts/compact_chatv2_buffers.py --run <run_id>  # 只看单个 run
  python scripts/compact_chatv2_buffers.py --apply         # 真正改写（含确认）
"""
import argparse
import json
import os
import sys

import redis

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
from llm_system.stream_coalescer import _parse_data_json  # noqa: E402

BUFFER_PREFIX = "chatv2:run:"
BUFFER_SUFFIX = ":buffer"
META_SUFFIX = ":meta"


def _is_full_snapshot_trc(d):
    if not isinstance(d, dict):
        return False
    if d.get("type") != "tool_result_chunk":
        return False
    s = d.get("set")
    if not isinstance(s, dict):
        return False
    if d.get("patches") is not None or d.get("stdout_append") is not None:
        return False
    if "attachment_transfer" in s:
        return False
    return True


def collapse(chunks):
    """返回 (kept_chunks, dropped_count, dropped_bytes)。与 server 端 _collapse_replay_chunks 同规则，
    但不注入 _replay_from（物理存储不需要；回放读时 server 会再注入绝对下标）。"""
    n = len(chunks)
    parsed = [_parse_data_json(c) for c in chunks]
    out = []
    dropped = 0
    dropped_bytes = 0
    for i in range(n):
        d = parsed[i]
        if (
            _is_full_snapshot_trc(d)
            and i + 1 < n
            and _is_full_snapshot_trc(parsed[i + 1])
            and parsed[i + 1].get("index") == d.get("index")
        ):
            dropped += 1
            dropped_bytes += len(chunks[i])
            continue
        out.append(chunks[i])
    return out, dropped, dropped_bytes


def run_ids_from_keys(r):
    out = []
    for k in r.scan_iter(match=f"{BUFFER_PREFIX}*{BUFFER_SUFFIX}", count=200):
        ks = k.decode() if isinstance(k, bytes) else k
        rid = ks[len(BUFFER_PREFIX):-len(BUFFER_SUFFIX)]
        out.append(rid)
    return out


def meta_status(r, rid):
    raw = r.hget(f"{BUFFER_PREFIX}{rid}{META_SUFFIX}", "status")
    if raw is None:
        return None
    return raw.decode() if isinstance(raw, bytes) else raw


def process_run(r, rid, apply, include_active):
    bkey = f"{BUFFER_PREFIX}{rid}{BUFFER_SUFFIX}"
    chunks = r.lrange(bkey, 0, -1)
    if not chunks:
        return None
    chunks = [c.decode("utf-8", "replace") for c in chunks]
    total_bytes = sum(len(c) for c in chunks)
    kept, dropped, dropped_bytes = collapse(chunks)
    status = meta_status(r, rid)
    info = {
        "run_id": rid,
        "status": status,
        "chunks": len(chunks),
        "dropped": dropped,
        "total_mb": round(total_bytes / 1e6, 2),
        "reclaim_mb": round(dropped_bytes / 1e6, 2),
        "applied": False,
        "skipped": None,
    }
    if dropped == 0:
        return info
    if apply:
        if status == "running" and not include_active:
            info["skipped"] = "active(running); use --include-active"
            return info
        # 原子替换：写临时 key 再 RENAME，避免中途被读到半截。分批 RPUSH 防单命令过大。
        tmp = f"{bkey}.compact.tmp"
        r.delete(tmp)
        B = 500
        for i in range(0, len(kept), B):
            r.rpush(tmp, *kept[i:i + B])
        r.persist(tmp)  # 与 create_run 一致：buffer key 不设 TTL
        r.rename(tmp, bkey)
        r.persist(bkey)
        info["applied"] = True
    return info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--redis-url", default="redis://localhost:6379/7")
    ap.add_argument("--run", default=None, help="只处理单个 run_id")
    ap.add_argument("--apply", action="store_true", help="真正改写（默认只 dry-run）")
    ap.add_argument("--include-active", action="store_true", help="连 status=running 的也改写")
    args = ap.parse_args()

    r = redis.from_url(args.redis_url)
    rids = [args.run] if args.run else run_ids_from_keys(r)
    print(f"# scanning {len(rids)} run buffer(s) on {args.redis_url}  apply={args.apply}")

    total_reclaim = 0.0
    total_dropped = 0
    rows = []
    for rid in rids:
        info = process_run(r, rid, args.apply, args.include_active)
        if info is None or info["dropped"] == 0:
            continue
        rows.append(info)
        total_reclaim += info["reclaim_mb"]
        total_dropped += info["dropped"]

    rows.sort(key=lambda x: -x["reclaim_mb"])
    for info in rows[:50]:
        tag = "APPLIED" if info["applied"] else (info["skipped"] or "dry-run")
        print(
            f"  {info['run_id'][:12]}  status={info['status']!s:22} "
            f"chunks={info['chunks']:6d} drop={info['dropped']:6d} "
            f"total={info['total_mb']:8.2f}MB reclaim={info['reclaim_mb']:8.2f}MB  [{tag}]"
        )
    print(
        f"# runs_with_bloat={len(rows)} total_dropped_chunks={total_dropped} "
        f"total_reclaim={round(total_reclaim, 1)}MB"
    )
    if not args.apply and rows:
        print("# dry-run only. re-run with --apply to rewrite.")


if __name__ == "__main__":
    main()
