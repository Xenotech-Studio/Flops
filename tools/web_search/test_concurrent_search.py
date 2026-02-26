#!/usr/bin/env python3
"""
固定脚本：测试 agent 并发多查询搜索 + 有目标阅读。

与 AI 调用的 web_search 一致，仅在两种搜索方式间切换：
- baidu-playwright-headless：百度 + 无头浏览器（国内直连、无搜索 API 费用）
- tencent-api：腾讯云联网搜索 API（需配置 TENCENT_SECRET_ID/SECRET_KEY）

流程：
1. 并行执行多条搜索（按 --search-mode 二选一）
2. 所有查询、所有页合并为一份文档，交给一次 LLM 选出 top_n 条最可靠来源
3. 对每条选中结果做「有目标阅读」：抓取正文、阅读向瘦身、LLM 产出概括与 takeaway

运行：在项目根目录执行
  python -m tools.web_search.test_concurrent_search
  python -m tools.web_search.test_concurrent_search --search-mode tencent-api
  python -m tools.web_search.test_concurrent_search --search-mode baidu-playwright-headless --pages 2 --top 5
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# 项目根
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.web_search.tools import (
    multi_web_search_handler,
    SEARCH_MODE_BAIDU_PLAYWRIGHT,
    SEARCH_MODE_TENCENT_API,
)
from tools.web_reading import read_pages_with_goal_parallel

# 固定测试：多条查询并行，每条可多页
QUERIES = [
    "大模型 Skills",
    "Agent Skills 技术协议",
    "Cursor Agent Skills 教程",
]
READING_GOAL = "为用户讲解清楚大模型 Skills、Agent Skills 技术协议与使用方式"


async def main() -> None:
    parser = argparse.ArgumentParser(description="测试并发多查询搜索 + 有目标阅读（与 AI 工具一致：仅 baidu-playwright-headless / tencent-api）")
    parser.add_argument(
        "--search-mode",
        default=SEARCH_MODE_BAIDU_PLAYWRIGHT,
        choices=(SEARCH_MODE_BAIDU_PLAYWRIGHT, SEARCH_MODE_TENCENT_API),
        help="搜索方式，与 AI 调用的 web_search 一致。默认 baidu-playwright-headless",
    )
    parser.add_argument("--pages", type=int, default=1, help="每条查询抓取页数（仅 baidu 模式生效）")
    parser.add_argument("--top", type=int, default=5, help="合并后保留条数")
    parser.add_argument("--no-headless", action="store_true", help="仅 baidu 模式：使用有窗浏览器（默认无头）")
    args = parser.parse_args()

    search_mode = args.search_mode
    print(f"1. 并行执行多条搜索（search_mode={search_mode}）…", file=sys.stderr)
    res = await multi_web_search_handler(
        queries=QUERIES,
        search_mode=search_mode,
        num_pages=args.pages,
        top_n=args.top,
        headless=False if args.no_headless else True,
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
    use_browser = search_mode == SEARCH_MODE_BAIDU_PLAYWRIGHT
    headless = not args.no_headless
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
