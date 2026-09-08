#!/usr/bin/env python3
"""
独立运行：从搜索词打开指定搜索引擎，将页面压缩为 DOM 树输出。
用法: python -m tools.search_engine.run_search "你的搜索词"
      python -m tools.search_engine.run_search "你的搜索词" --engine baidu
      python -m tools.search_engine.run_search "你的搜索词" --headless --pages 2
      python -m tools.search_engine.run_search "你的搜索词" --extract   # 用千问抽结构化 JSON（需 LITELLM_OPENROUTER_API_KEY）
      python -m tools.search_engine.run_search "你的搜索词" --pages 2 --top 5 --extract
      FLOPS_SEARCH_HEADLESS=1 python -m tools.search_engine.run_search "你的搜索词"
引擎: --engine google | baidu | bilibili（默认 google）
可调: --pages N 抓取页数（默认 3）；--top N 抽取条数（仅 --extract 时有效，默认 10）
"""
import os
import sys
import json
from typing import List

# 允许在项目根目录执行
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[3]))

from agent.tool_system.search_engine.engine_crawler import web_search

_VALID_ENGINES = ("google", "baidu", "bilibili")


def main():
    # 命令行：--tree 树文本；--pages N；--top N；--engine ENGINE；--headless；--extract
    use_html = "--tree" not in sys.argv
    extract_results = "--extract" in sys.argv
    headless = (
        "--headless" in sys.argv
        or os.environ.get("FLOPS_SEARCH_HEADLESS", "").strip().lower() in ("1", "true", "yes")
    )
    args: List[str] = []
    expect = None  # "pages" | "engine" | "top"
    num_pages = 3
    top_n = 10
    engine = "google"
    for a in sys.argv[1:]:
        if expect == "pages":
            try:
                num_pages = max(1, min(5, int(a)))
            except (ValueError, TypeError):
                pass
            expect = None
            continue
        if expect == "top":
            try:
                top_n = max(1, min(50, int(a)))
            except (ValueError, TypeError):
                pass
            expect = None
            continue
        if expect == "engine":
            engine = a if a in _VALID_ENGINES else engine
            expect = None
            continue
        if a == "--tree" or a == "--headless" or a == "--extract":
            continue
        if a == "--pages":
            expect = "pages"
            continue
        if a == "--top":
            expect = "top"
            continue
        if a == "--engine":
            expect = "engine"
            continue
        args.append(a)
    query = " ".join(args) if args else "Playwright headless browser"
    print(f"Query: {query}  Engine: {engine}  Pages: {num_pages}  Top: {top_n}  Headless: {headless}\n", file=sys.stderr)
    result = web_search(
        query,
        engine=engine,
        headless=headless,
        output_format="html" if use_html else "tree",
        num_pages=num_pages,
        extract_results=extract_results,
        max_extract_results=top_n,
    )
    if result.get("success"):
        print("url:", result.get("url", ""), file=sys.stderr)
        if extract_results and result.get("results") is not None:
            print("--- 千问抽取的结构化结果（JSON） ---", file=sys.stderr)
            print(json.dumps(result["results"], ensure_ascii=False, indent=2))
        else:
            if use_html:
                print("--- 简化 HTML 源码（可重定向到 .html 文件） ---\n", file=sys.stderr)
            print(result.get("tree", ""))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print("\n失败:", result.get("error", ""))


if __name__ == "__main__":
    main()
