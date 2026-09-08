#!/usr/bin/env python3
"""
对 20 组 (queries, goal) 分别用 tencent-api 与 duckduckgo-playwright 搜索，top_n=5，
将结果整理到 flowseries/Flops/tools/search_engine/SEARCH_COMPARE_README.md。
在项目根目录执行: python -m tools.search_engine.run_20_search_compare
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from agent.tool_system.search_engine.tools import (
    multi_web_search_handler,
    SEARCH_MODE_TENCENT_API,
    SEARCH_MODE_DDG_SERPAPI,
)

# 20 组 (queries, search_goal)，每组 queries 为 list[str]
GROUPS: list[tuple[list[str], str]] = [
    (["Python asyncio 教程", "asyncio 最佳实践"], "找 asyncio 入门与最佳实践资料"),
    (["Rust 所有权", "Rust 生命周期"], "理解 Rust 所有权与生命周期"),
    (["上海 周末 遛娃", "上海 亲子 游玩"], "找上海适合周末带娃的地方"),
    (["减脂 饮食 计划", "科学减脂 食谱"], "科学减脂饮食方案"),
    (["Next.js 14 App Router", "Next.js 服务端组件"], "Next.js 14 服务端与路由"),
    (["咖啡 手冲 参数", "手冲 研磨度 水温"], "手冲咖啡研磨度与水温"),
    (["房贷 提前还款 计算器", "提前还贷 是否划算"], "提前还贷是否划算、如何计算"),
    (["Claude API 用法", "Anthropic API 开发"], "用 Claude API 开发应用"),
    (["露营 装备 清单", "新手 露营 必备"], "新手露营必备装备清单"),
    (["机器学习 特征工程", "特征工程 方法"], "特征工程方法与案例"),
    (["日本 自由行 签证", "日本 个人旅游 签证"], "日本个人旅游签证流程与材料"),
    (["跑步 配速 心率", "跑步 心率区间"], "跑步心率区间与配速"),
    (["Kubernetes Pod 调度", "K8s 资源限制"], "K8s 调度与资源限制"),
    (["烤箱 烘焙 温度 时间", "烘焙 温度 时间表"], "常见烘焙温度时间参考"),
    (["保险 重疾险 对比", "重疾险 怎么选"], "重疾险产品对比与选择"),
    (["书法 入门 毛笔", "毛笔 书法 教程"], "毛笔书法入门教程"),
    (["区块链 智能合约 入门", "智能合约 开发"], "智能合约开发入门"),
    (["猫 挑食 纠正", "猫咪 挑食 怎么办"], "猫咪挑食怎么办"),
    (["雅思 写作 模板", "雅思 写作 结构"], "雅思写作结构与范文"),
    (["露营 帐篷 选购", "帐篷 怎么选"], "如何选露营帐篷"),
]


def _results_to_md(results: List[Dict[str, Any]], engine: str) -> str:
    lines = [f"**{engine} (top 5):**"]
    if not results:
        lines.append("- （无结果）")
    else:
        for i, r in enumerate(results[:5], 1):
            title = (r.get("title") or "").strip() or "(无标题)"
            url = (r.get("url") or "").strip()
            desc = (r.get("desc") or "").strip()
            lines.append(f"{i}. [{title}]({url})")
            if desc:
                lines.append(f"   - {desc[:80]}{'…' if len(desc) > 80 else ''}")
    return "\n".join(lines)


async def run_one_group(
    group_id: int,
    queries: list[str],
    goal: str,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "group_id": group_id,
        "queries": queries,
        "goal": goal,
        "tencent": [],
        "ddg": [],
        "tencent_error": None,
        "ddg_error": None,
    }
    # Tencent API
    try:
        res = await multi_web_search_handler(
            queries=queries,
            search_mode=SEARCH_MODE_TENCENT_API,
            results_per_query=10,
            top_n=5,
            search_goal=goal,
        )
        if res.get("success"):
            out["tencent"] = res.get("results") or []
        else:
            out["tencent_error"] = res.get("error") or "unknown"
    except Exception as e:
        out["tencent_error"] = str(e)
    # DuckDuckGo HTTP
    try:
        res = await multi_web_search_handler(
            queries=queries,
            search_mode=SEARCH_MODE_DDG_SERPAPI,
            results_per_query=10,
            top_n=5,
            search_goal=goal,
        )
        if res.get("success"):
            out["ddg"] = res.get("results") or []
        else:
            out["ddg_error"] = res.get("error") or "unknown"
    except Exception as e:
        out["ddg_error"] = str(e)
    return out


async def main() -> None:
    readme_path = Path(__file__).resolve().parent / "SEARCH_COMPARE_README.md"
    print(f"将运行 20 组 × 2 引擎，结果写入 {readme_path}", file=sys.stderr)
    all_results: List[Dict[str, Any]] = []
    for i, (queries, goal) in enumerate(GROUPS, 1):
        print(f"[{i}/20] queries={queries[:2]}... goal={goal[:30]}...", file=sys.stderr)
        row = await run_one_group(i, queries, goal)
        all_results.append(row)
    # Build README
    md_lines = [
        "# 20 组 Queries + Goal 搜索对比（Tencent API vs DuckDuckGo HTTP）",
        "",
        "每组使用 **top_n=5** 各取 5 条结果。",
        "",
        "---",
        "",
    ]
    for r in all_results:
        gid = r["group_id"]
        queries = r["queries"]
        goal = r["goal"]
        md_lines.append(f"## 第 {gid} 组")
        md_lines.append("")
        md_lines.append("- **Queries:** " + " | ".join(queries))
        md_lines.append("- **Goal:** " + goal)
        md_lines.append("")
        # Tencent
        if r["tencent_error"]:
            md_lines.append("**Tencent API (top 5):**")
            md_lines.append(f"- 错误: {r['tencent_error']}")
        else:
            md_lines.append(_results_to_md(r["tencent"], "Tencent API"))
        md_lines.append("")
        # DDG
        if r["ddg_error"]:
            md_lines.append("**DuckDuckGo HTTP (top 5):**")
            md_lines.append(f"- 错误: {r['ddg_error']}")
        else:
            md_lines.append(_results_to_md(r["ddg"], "DuckDuckGo HTTP"))
        md_lines.append("")
        md_lines.append("---")
        md_lines.append("")
    readme_path.write_text("\n".join(md_lines), encoding="utf-8")
    print(f"已写入 {readme_path}", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
