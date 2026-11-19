#!/usr/bin/env python3
"""visual 孤儿回收：删掉长期没被用到的图卡记录。

    # 先看会删什么（默认就是 dry-run，安全）
    python3 scripts/gc_visuals.py
    python3 scripts/gc_visuals.py --days 60 --limit 200

    # 确认无误再真删
    python3 scripts/gc_visuals.py --days 90 --apply

    # 挂 crontab（每周一次足矣）
    0 4 * * 0  cd /home/ubuntu/flowseries/Flops/backend && python3 scripts/gc_visuals.py --apply >> logs/gc_visuals.log 2>&1

## 为什么可以用"多久没用过"这种粗启发式

删一条 visual 记录**不会破坏任何文档**。FlowDoc 的 visual 节点是自包含的——源码和 png URL
都存在 Slate 节点里，渲染、导出、飞书同步全都不查这张表。删记录只影响两件 agent 便利功能：

  1. get_visual(id) 读回源码做增量修改
  2. ```flowdoc-visual id=vis_x 简写插入（省 token 引用已有的图）

都不是数据。误删的代价是"想改这张老图时得重新画一张"，不是内容丢失。

反过来说，要做**精确**的孤儿判定（扫描所有 FlowDoc 文档、解码 Yjs 二进制正文、收集所有被
引用的 visual_id）既昂贵又跨服务（文档在 flowdoc-server，本表在 Flops），为一个删了也不会
坏事的清理任务上那套机制不划算。

## last_used_at 的写入点
create / update（show_visual）、get（get_visual）。将来实现 md 简写物化（id → code）时
**务必也在那里 touch**——那是最强的"正在被用"信号（它正要进一篇文档）。

## COS 上的 PNG 对象怎么办

**本脚本不碰 COS。** 镜像键 DOC_VISUALS/<id>/<rev>.png 是内容寻址的不可变对象，
一张图改 5 次就留 5 个对象。但要不要给它配生命周期规则，需要先想清楚一件事：

  ⚠️ 按"对象创建时间"删是**不安全的直觉**——一篇文档可能引用着 200 天前生成、此后从没变过
     的那一版 PNG。按年龄删会删掉正在被引用的活对象。

好在后果是可恢复的，不是数据丢失：
  · FlowDoc 阅读态 <img> 404 → onError 自动回落到沙箱 live 渲染（源码在节点里）
  · 飞书那边的图早已 upload_media 成飞书自己的素材，不受影响
  · md 导出的 png= 失效，但完整形态里源码本来就在，导出兜底会重新渲染补上

所以删 PNG 的代价是**重新渲染的开销**，不是内容损坏。

**当前建议：先不配生命周期规则。** 一张图表 PNG 约 20~80KB，10 万个 visual × 5 版 ≈ 25GB，
先观测真实增长再决定要不要自动化——这属于"测量之后再优化"，不值得提前上规则。
真要配，horizon 给长一点（180 天以上），并接受它会带来一波重渲染。
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agent.tools.general import data as visual_data  # noqa: E402


def _fmt_ts(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, OSError, OverflowError):
        return "?"


def main() -> int:
    ap = argparse.ArgumentParser(description="回收长期未使用的 visual 记录")
    ap.add_argument("--days", type=float, default=90,
                    help="多少天没被用到算过期（默认 90，保守；误删代价小但不为零）")
    ap.add_argument("--limit", type=int, default=500,
                    help="单次最多处理多少条（默认 500，避免一次删太多不好回溯）")
    ap.add_argument("--apply", action="store_true",
                    help="真正执行删除；不给这个参数就是 dry-run（默认）")
    ap.add_argument("--quiet", action="store_true", help="只输出汇总，不逐条列出")
    args = ap.parse_args()

    total = visual_data.count_visuals()
    stale = visual_data.find_stale_visuals(args.days, args.limit)

    print(f"visual 总数: {total}")
    print(f"超过 {args.days:g} 天未使用: {len(stale)}（本次上限 {args.limit}）")

    if not stale:
        print("没有需要回收的记录。")
        return 0

    if not args.quiet:
        print()
        print(f"{'id':<24} {'最近使用':<12} {'mode':<5} {'源码字节':>9}  标题")
        print("-" * 78)
        for v in stale:
            print(f"{v['id']:<24} {_fmt_ts(v['last_used_at']):<12} {v['mode']:<5} "
                  f"{v['code_len']:>9}  {(v['title'] or '')[:28]}")
        print()

    freed = sum(v["code_len"] for v in stale)
    print(f"将释放源码字节数约: {freed:,}")

    if not args.apply:
        print()
        print("== DRY RUN ==（没有删除任何东西）确认无误后加 --apply 执行。")
        return 0

    result = visual_data.gc_stale_visuals(args.days, args.limit, dry_run=False)
    print()
    print(f"已删除 {result['deleted']} / {result['matched']} 条（历史版本经 FK CASCADE 一并删除）。")
    print("提示：COS 上的 PNG 对象未被触碰——它们可能仍被文档引用，见本文件顶部说明。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
