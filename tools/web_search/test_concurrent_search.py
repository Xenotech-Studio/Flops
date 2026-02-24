#!/usr/bin/env python3
"""
固定脚本：测试 agent 并发多查询搜索 + 有目标阅读。

流程：
1. 并行执行多条搜索（可选浏览器或 HTTP 爬虫）
2. 所有查询、所有页合并为一份文档，交给一次 LLM 选出 top_n 条最可靠来源
3. 对每条选中结果做「有目标阅读」：抓取正文、阅读向瘦身、LLM 产出概括与 takeaway

运行：在项目根目录执行
  python -m tools.web_search.test_concurrent_search --headless --engine baidu   # 无头浏览器+百度，适合 Linux 无显卡服务器
  python -m tools.web_search.test_concurrent_search --no-browser --engine baidu # 纯 HTTP 爬虫（不依赖浏览器）
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# 项目根
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.web_search.tools import multi_web_search_handler
from tools.web_reading import read_pages_with_goal_parallel

# 固定测试：多条查询并行，每条可多页
QUERIES = [
    "大模型 Skills",
    "Agent Skills 技术协议",
    "Cursor Agent Skills 教程",
]
READING_GOAL = "为用户讲解清楚大模型 Skills、Agent Skills 技术协议与使用方式"


async def main() -> None:
    parser = argparse.ArgumentParser(description="测试并发多查询搜索 + 有目标阅读")
    parser.add_argument("--no-browser", action="store_true", help="不依赖浏览器：搜索与阅读均走 HTTP 爬虫")
    parser.add_argument("--headless", action="store_true", help="使用浏览器时无头模式（无需显示器，适合 Linux 服务器）")
    parser.add_argument("--engine", default="baidu", choices=("google", "baidu", "bilibili"), help="搜索引擎，默认 baidu")
    parser.add_argument("--pages", type=int, default=1, help="每条查询抓取页数")
    parser.add_argument("--top", type=int, default=5, help="合并后保留条数")
    args = parser.parse_args()

    use_browser = not args.no_browser
    headless = args.headless
    if args.no_browser:
        mode = "HTTP 爬虫（不依赖浏览器）"
    else:
        mode = "浏览器（无头）" if headless else "浏览器（有窗）"
    print(f"1. 并行执行多条搜索（{mode}，引擎 {args.engine}）…", file=sys.stderr)
    res = await multi_web_search_handler(
        queries=QUERIES,
        search_engine=args.engine,
        num_pages=args.pages,
        top_n=args.top,
        use_browser=use_browser,
        headless=headless if use_browser else None,
    )
    if not res.get("success"):
        print("多查询搜索失败:", res.get("error"), file=sys.stderr)
        return
    results = res.get("results") or []
    print(f"2. 一次 LLM 从多话题多页中选出 {len(results)} 条。\n", file=sys.stderr)

    print("--- 最终选出的来源 ---")
    print(json.dumps(results, ensure_ascii=False, indent=2))

    if not results:
        return
    print("\n3. 有目标阅读（两阶段并行，use_browser=%s, headless=%s）…" % (use_browser, headless if use_browser else "N/A"), file=sys.stderr)
    readings = await read_pages_with_goal_parallel(
        results, READING_GOAL, use_browser=use_browser,
        headless=headless if use_browser else True,
    )
    print(f"   共 {len(readings)} 篇完成。\n", file=sys.stderr)

    print("--- 有目标阅读结果（概括 + takeaway） ---")
    for r in readings:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        print()


if __name__ == "__main__":
    asyncio.run(main())
