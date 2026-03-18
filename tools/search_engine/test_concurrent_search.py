#!/usr/bin/env python3
"""
固定脚本：测试 agent 并发多查询搜索 + 有目标阅读。

与 AI 调用的 search_engine 工具一致，支持多种搜索方式（--search-mode）：
- tencent-api：腾讯云联网搜索 API（需 TENCENT_SECRET_ID/SECRET_KEY）
- google_serp_api / bing_serp_api / ddg_serp_api：SerpAPI 的 Google、Bing、DuckDuckGo（需 SERPAPI_API_KEY）
- duckduckgo-playwright：DuckDuckGo HTML 版（可能被验证页拦截）
- baidu-playwright-headless：百度 + 无头浏览器（国内直连）

流程：
1. 并行执行多条搜索（按 --search-mode 选择引擎），每条 query 取 results_per_query 条（默认 10）
2. 合并去重后返回
3. 可选：加 --reading 时对结果做「有目标阅读」；默认不触发

运行：在项目根目录执行
  python -m tools.search_engine.test_concurrent_search
  python -m tools.search_engine.test_concurrent_search --search-mode tencent-api
  python -m tools.search_engine.test_concurrent_search --results-per-query 15 --reading
  自定义词条与目标（命令行）:
  python -m tools.search_engine.test_concurrent_search --queries "词1" --queries "词2" --search-goal "本次要达成的目标" --reading-goal "阅读时重点找什么"
  python -m tools.search_engine.test_concurrent_search --queries "A|B|C" --search-goal "目标"
  环境变量覆盖（未传对应参数时生效）:
  FLOPS_TEST_QUERIES="词1|词2" FLOPS_TEST_SEARCH_GOAL="目标" python -m tools.search_engine.test_concurrent_search
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

# 项目根
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.search_engine.tools import (
    multi_web_search_handler,
    SEARCH_MODE_BAIDU_PLAYWRIGHT,
    SEARCH_MODE_TENCENT_API,
    SEARCH_MODE_GOOGLE_SERPAPI,
    SEARCH_MODE_BING_SERPAPI,
    SEARCH_MODE_DDG_SERPAPI,
    SEARCH_MODE_DUCKDUCKGO_PLAYWRIGHT,
)
from tools.web_reading import read_pages_with_goal_parallel

# 默认测试：多条查询并行，每条可多页（可用 --queries / FLOPS_TEST_QUERIES 覆盖）
DEFAULT_QUERIES = [
    "大模型 Skills",
    "Agent Skills 技术协议",
    "Cursor Agent Skills 教程",
]
# 本次批量搜索的总目标（与 top_n 搭配时传给 LLM 用于筛选）；可用 --search-goal / FLOPS_TEST_SEARCH_GOAL 覆盖
DEFAULT_SEARCH_GOAL = "了解并讲解大模型 Skills、Agent Skills 技术协议与 Cursor 使用方式"
# 有目标阅读时的 goal；可用 --reading-goal / FLOPS_TEST_READING_GOAL 覆盖
DEFAULT_READING_GOAL = "为用户讲解清楚大模型 Skills、Agent Skills 技术协议与使用方式"


def _parse_queries(s: str | None) -> list[str]:
    """从 'A|B|C' 或 'A,B,C' 解析为列表，空/空白返回 []。"""
    if not s or not str(s).strip():
        return []
    raw = str(s).strip()
    for sep in ("|", ","):
        if sep in raw:
            return [q.strip() for q in raw.split(sep) if q.strip()]
    return [raw]


async def main() -> None:
    parser = argparse.ArgumentParser(description="测试并发多查询搜索 + 有目标阅读（与 AI 工具一致：tencent-api / serpapi / duckduckgo-playwright / baidu-playwright-headless）")
    parser.add_argument(
        "--search-mode",
        default=SEARCH_MODE_TENCENT_API,
        choices=(SEARCH_MODE_BAIDU_PLAYWRIGHT, SEARCH_MODE_TENCENT_API, SEARCH_MODE_GOOGLE_SERPAPI, SEARCH_MODE_BING_SERPAPI, SEARCH_MODE_DDG_SERPAPI, SEARCH_MODE_DUCKDUCKGO_PLAYWRIGHT),
        help="搜索方式，与 AI 调用的 search_engine 一致。默认 tencent-api",
    )
    parser.add_argument("--results-per-query", type=int, default=10, help="每条 query 要的结果数（1～50），默认 10；百度约 1 页")
    parser.add_argument("--model", type=str, default=None, help="搜索抽取用的 LLM 模型 ID（默认用模块内 SEARCH_EXTRACT_LLM_MODEL）")
    parser.add_argument("--top-n", type=int, default=0, dest="top_n", help="合并去重后用 LLM 再筛出 top_n 条（0 表示不筛、返回全部）")
    parser.add_argument("--reading", action="store_true", help="对搜索结果再做有目标阅读（默认不做）")
    parser.add_argument("--no-headless", action="store_true", help="仅 baidu 模式：使用有窗浏览器（默认无头）")
    # 覆盖搜索词条与目标：命令行优先，其次环境变量，最后脚本默认
    parser.add_argument(
        "--queries",
        type=str,
        action="append",
        default=None,
        dest="queries_list",
        help="搜索词条，可多次传入，或用单次字符串以 | 或逗号分隔，如 --queries 'A|B|C'。也可用环境变量 FLOPS_TEST_QUERIES",
    )
    parser.add_argument(
        "--search-goal",
        type=str,
        default=None,
        help="本次批量搜索的总目标（供 top_n 筛选等）。未传时用 FLOPS_TEST_SEARCH_GOAL，再否则用脚本默认",
    )
    parser.add_argument(
        "--reading-goal",
        type=str,
        default=None,
        help="有目标阅读时的 goal。未传时用 FLOPS_TEST_READING_GOAL，再否则用脚本默认",
    )
    args = parser.parse_args()

    # 解析 queries：命令行 --queries 多次 或 单次 "A|B" → 否则环境变量 → 否则默认
    if args.queries_list:
        queries = []
        for part in args.queries_list:
            queries.extend(_parse_queries(part))
    else:
        queries = _parse_queries(os.environ.get("FLOPS_TEST_QUERIES", ""))
    if not queries:
        queries = list(DEFAULT_QUERIES)

    search_goal = (
        (args.search_goal and args.search_goal.strip())
        or (os.environ.get("FLOPS_TEST_SEARCH_GOAL") or "").strip()
        or DEFAULT_SEARCH_GOAL
    )
    reading_goal = (
        (args.reading_goal and args.reading_goal.strip())
        or (os.environ.get("FLOPS_TEST_READING_GOAL") or "").strip()
        or DEFAULT_READING_GOAL
    )

    search_mode = args.search_mode
    print(f"1. 并行执行多条搜索（queries={queries!r}, search_mode={search_mode}, results_per_query={args.results_per_query}, top_n={args.top_n}, model={args.model or 'default'}）…", file=sys.stderr)
    res = await multi_web_search_handler(
        queries=queries,
        search_mode=search_mode,
        results_per_query=args.results_per_query,
        top_n=args.top_n,
        search_goal=search_goal,
        headless=False if args.no_headless else True,
        model=args.model,
    )
    if not res.get("success"):
        print("多查询搜索失败:", res.get("error"), file=sys.stderr)
        return
    results = res.get("results") or []
    print(f"2. 合并后共 {len(results)} 条来源。\n", file=sys.stderr)

    print("--- 最终选出的来源 ---")
    print(json.dumps(results, ensure_ascii=False, indent=2))

    if not args.reading or not results:
        return
    use_browser = search_mode == SEARCH_MODE_BAIDU_PLAYWRIGHT
    headless = not args.no_headless
    print("\n3. 有目标阅读（两阶段并行，use_browser=%s, headless=%s）…" % (use_browser, headless if use_browser else "N/A"), file=sys.stderr)
    readings = await read_pages_with_goal_parallel(
        results, reading_goal, use_browser=use_browser,
        headless=headless if use_browser else True,
    )
    print(f"   共 {len(readings)} 篇完成。\n", file=sys.stderr)

    print("--- 有目标阅读结果（readings 以 URL 为键） ---")
    for _k, r in readings.items():
        print(json.dumps(r, ensure_ascii=False, indent=2))
        print()


if __name__ == "__main__":
    asyncio.run(main())
