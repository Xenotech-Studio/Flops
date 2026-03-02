#!/usr/bin/env python3
"""
调试 DuckDuckGo Playwright 搜索：打开 FLOPS_SEARCH_DEBUG 跑一次并打印/保存中间结果。

用法（在项目根目录）:
  FLOPS_SEARCH_DEBUG=1 python -m tools.search_engine.debug_ddg_search
  FLOPS_SEARCH_DEBUG=1 FLOPS_SEARCH_DEBUG_SAVE_HTML=1 python -m tools.search_engine.debug_ddg_search "你的搜索词"

环境变量:
  FLOPS_SEARCH_DEBUG=1        在 stderr 打印：首页 HTML 长度/片段、解析节点数、空结果时 LLM 返回内容
  FLOPS_SEARCH_DEBUG_SAVE_HTML=1  额外保存：~/flops_ddg_debug_raw.html（首页原始 HTML）、
                                ~/flops_ddg_debug_empty_page.html（若解析为空）、
                                ~/flops_ddg_debug_tree.html（发给 LLM 的简化 HTML）
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.search_engine.tools import multi_web_search_handler, SEARCH_MODE_DUCKDUCKGO_PLAYWRIGHT


async def main():
    query = (sys.argv[1] if len(sys.argv) > 1 else "共绪算力API文档").strip()
    os.environ["FLOPS_SEARCH_DEBUG"] = "1"
    if "FLOPS_SEARCH_DEBUG_SAVE_HTML" not in os.environ:
        os.environ["FLOPS_SEARCH_DEBUG_SAVE_HTML"] = "1"  # 调试时默认保存 HTML

    print("查询: %s | 模式: duckduckgo-playwright | 调试已开启，请看 stderr 与 ~/flops_ddg_debug_*.html\n" % query, file=sys.stderr)
    res = await multi_web_search_handler(
        queries=[query],
        results_per_query=10,
        search_mode=SEARCH_MODE_DUCKDUCKGO_PLAYWRIGHT,
        top_n=0,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res.get("success") and res.get("results"):
        print("\n结果数: %d" % len(res["results"]), file=sys.stderr)
    else:
        print("\n失败或结果为空，请根据上方 [DDG调试] 和 ~/flops_ddg_debug_*.html 排查。", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
