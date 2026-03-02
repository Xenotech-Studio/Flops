"""
搜索引擎与有目标阅读的 handler，均属 /tools/search_engine 工具包。
API Key 与模型由云端 execute_tool 注入用户配置，不写死在工具内。
无显示器/显卡的 Linux 服务器上请传 headless=True（或依赖自动检测：无 DISPLAY 时默认 headless）。
部署时需安装：pip install playwright && playwright install chromium；部分 Linux 需先执行 playwright install-deps。
"""
import asyncio
import os
import sys
import time
from typing import Any

from .engine_crawler import web_search, web_search_multi_queries, pick_top_n_results_via_llm_mask
from .tencent_search import tencent_web_search
from tools.web_reading import read_pages_with_goal_parallel

# 百度临时链接解析：并行将 baidu.com/link?url=... 解析为最终 URL
_RESOLVE_TIMEOUT = 8
_RESOLVE_BAIDU_LINK_MARKER = "baidu.com/link"


def _get_proxy_url(engine: str | None = None) -> str | None:
    try:
        from tools.proxy_config import get_proxy_url
        return get_proxy_url(engine=engine)
    except Exception:
        return None


async def _resolve_redirect(url: str, timeout: float = _RESOLVE_TIMEOUT, engine: str | None = None) -> str:
    """对单条 URL 跟随重定向，返回最终 URL；失败则返回原 URL。engine=baidu 等国内引擎时不走代理。"""
    try:
        import httpx
    except ImportError:
        return url
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0"}
    proxy = _get_proxy_url(engine=engine)
    try:
        async with httpx.AsyncClient(follow_redirects=True, proxy=proxy) as client:
            r = await client.head(url, timeout=timeout, headers=headers)
            return str(r.url)
    except Exception:
        try:
            async with httpx.AsyncClient(follow_redirects=True, proxy=proxy) as client:
                r = await client.get(url, timeout=timeout, headers=headers)
                return str(r.url)
        except Exception:
            return url


async def _resolve_baidu_result_urls(results: list[dict[str, Any]], engine: str) -> list[dict[str, Any]]:
    """仅当 engine 为 baidu 时，并行将结果中的临时链接解析为实际 URL；否则原样返回。"""
    if (engine or "").strip().lower() != "baidu" or not results:
        return results
    out = []
    tasks = []
    for r in results:
        u = (r.get("url") or "").strip()
        if _RESOLVE_BAIDU_LINK_MARKER in u:
            tasks.append((len(out), _resolve_redirect(u, engine=engine)))
        out.append(dict(r))
    if not tasks:
        return out
    indices = [t[0] for t in tasks]
    resolved = await asyncio.gather(*[t[1] for t in tasks], return_exceptions=True)
    for i, res in zip(indices, resolved):
        if isinstance(res, str):
            out[i]["url"] = res
    return out


def _default_headless() -> bool:
    """无 DISPLAY 时默认 True，便于 Linux 无显卡服务器直接跑浏览器路径。"""
    return (os.environ.get("DISPLAY") or "").strip() == ""


# 对模型暴露的搜索模式（合并引擎+抓取方式）
SEARCH_MODE_BAIDU_PLAYWRIGHT = "baidu-playwright-headless"
SEARCH_MODE_TENCENT_API = "tencent-api"
SEARCH_MODE_DUCKDUCKGO_PLAYWRIGHT = "duckduckgo-playwright"
# 兼容旧调用，与 duckduckgo-playwright 行为一致（均用 Playwright）
SEARCH_MODE_DUCKDUCKGO_HTTP = "duckduckgo-http"

# 百度等引擎每页约 10 条，用于由「每条 query 要的结果数」推算请求页数
RESULTS_PER_PAGE = 10


async def multi_web_search_handler(
    queries: list[str],
    results_per_query: int = 10,
    search_mode: str = SEARCH_MODE_DUCKDUCKGO_PLAYWRIGHT,
    api_key: str | None = None,
    model: str | None = None,
    *,
    top_n: int = 0,
    search_goal: str | None = None,
    search_engine: str | None = None,
    use_browser: bool | None = None,
    headless: bool | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    并行多查询搜索。数量控制：results_per_query 为每条 query 要的结果数（默认 10）；
    top_n：合并去重后若结果数大于 top_n（且 top_n>0），则用 LLM 输出 0/1 掩码再筛出 top_n 条；search_goal 为本次批量搜索的总目标，传入后 LLM 会据此优先选出最能服务该目标的结果，默认 0 表示不筛、全部返回。
    内部/测试可通过 search_engine、use_browser、headless 覆盖（仅对 baidu 路径生效）。
    """
    if not isinstance(queries, list):
        queries = [queries] if queries is not None else []
    q_list = [str(q).strip() for q in queries if str(q).strip()]
    mode = (search_mode or SEARCH_MODE_DUCKDUCKGO_PLAYWRIGHT).strip().lower()
    if not q_list:
        return {"success": False, "error": "queries 不能为空", "search_mode_used": mode}

    results_per_query = max(1, min(50, int(results_per_query)))

    if mode == SEARCH_MODE_TENCENT_API:
        result = await asyncio.to_thread(tencent_web_search, q_list, results_per_query=results_per_query)
        if not result.get("success"):
            return {"success": False, "error": result.get("error") or "腾讯云搜索失败", "search_mode_used": SEARCH_MODE_TENCENT_API}
        results = result.get("results") or []
        top_n_val = max(0, int(top_n)) if top_n is not None else 0
        if top_n_val > 0 and len(results) > top_n_val:
            t_tn0 = time.perf_counter()
            results = await asyncio.to_thread(
                pick_top_n_results_via_llm_mask, results, q_list, top_n_val,
                search_goal=search_goal, api_key=api_key, model=model,
            )
            t_tn1 = time.perf_counter()
            print("[搜索耗时] 6.top_n筛选: %.2f s" % (t_tn1 - t_tn0), file=sys.stderr)
        return {"success": True, "results": results, "search_mode_used": SEARCH_MODE_TENCENT_API}

    # 爬虫路径：百度或 DuckDuckGo，由 mode 决定 engine 与是否用浏览器
    if mode in (SEARCH_MODE_DUCKDUCKGO_PLAYWRIGHT, SEARCH_MODE_DUCKDUCKGO_HTTP):
        engine = "duckduckgo"
        use_browser_val = True  # DuckDuckGo 使用 Playwright 抓取（与百度一致）
    else:
        engine = (search_engine or "baidu").strip().lower() or "baidu"
        use_browser_val = use_browser if use_browser is not None else True
    num_pages = max(1, min(5, (results_per_query + RESULTS_PER_PAGE - 1) // RESULTS_PER_PAGE))
    headless_val = headless if headless is not None else True

    result = await asyncio.to_thread(
        web_search_multi_queries,
        q_list,
        engine=engine,
        results_per_query=results_per_query,
        num_pages=num_pages,
        headless=headless_val,
        use_browser=use_browser_val,
        api_key=api_key,
        model=model,
    )
    if not result.get("success"):
        return {"success": False, "error": result.get("error") or "搜索失败", "search_mode_used": mode}
    results = result.get("results") or []
    t_resolve_0 = time.perf_counter()
    results = await _resolve_baidu_result_urls(results, engine)
    t_resolve_1 = time.perf_counter()
    if t_resolve_1 - t_resolve_0 >= 0.001:
        print("[搜索耗时] 5.百度链接解析: %.2f s" % (t_resolve_1 - t_resolve_0), file=sys.stderr)
    top_n_val = max(0, int(top_n)) if top_n is not None else 0
    if top_n_val > 0 and len(results) > top_n_val:
        t_tn0 = time.perf_counter()
        results = await asyncio.to_thread(
            pick_top_n_results_via_llm_mask, results, q_list, top_n_val,
            search_goal=search_goal, api_key=api_key, model=model,
        )
        t_tn1 = time.perf_counter()
        print("[搜索耗时] 6.top_n筛选: %.2f s" % (t_tn1 - t_tn0), file=sys.stderr)
    return {"success": True, "results": results, "search_mode_used": mode}


async def goal_reading_handler(
    items: list[dict[str, Any]],
    goal: str = "",
    api_key: str | None = None,
    model: str | None = None,
    *,
    use_browser: bool | None = None,
    headless: bool | None = None,
) -> dict[str, Any]:
    """
    并行有目标阅读：默认无头浏览器（Playwright）抓取，走代理；不传 use_browser 时即用浏览器。
    """
    if not items or not isinstance(items, list):
        return {"success": False, "error": "items 不能为空，且需为列表"}
    goal = (goal and str(goal).strip()) or "概括该页主要内容与要点"
    # 对模型隐藏：默认 Playwright、headless；测试/内部可传参覆盖
    use_browser_val = use_browser if use_browser is not None else True
    headless_val = headless if headless is not None else True
    try:
        readings = await read_pages_with_goal_parallel(
            items, goal, use_browser=use_browser_val, headless=headless_val,
            api_key=api_key, model=model,
        )
        return {"success": True, "readings": readings}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def web_search_handler(
    query: str,
    num_pages: int = 1,
    top_n: int = 10,
    *,
    search_engine: str | None = None,
) -> dict[str, Any]:
    """
    单条网络搜索：与 multi_web_search 一致，固定百度 + Playwright 无头，避免无 X 服务器报错。
    """
    if not query or not str(query).strip():
        return {"success": False, "error": "搜索词不能为空"}
    engine = (search_engine or "baidu").strip().lower() or "baidu"
    num_pages = max(1, min(5, int(num_pages)))
    top_n = max(1, min(50, int(top_n)))
    try:
        result = await asyncio.to_thread(
            web_search,
            str(query).strip(),
            engine=engine,
            headless=True,
            num_pages=num_pages,
            extract_results=True,
            max_extract_results=top_n,
        )
        if not result.get("success"):
            return {"success": False, "error": result.get("error") or "搜索失败"}
        results = result.get("results") or []
        t_resolve_0 = time.perf_counter()
        results = await _resolve_baidu_result_urls(results, engine)
        t_resolve_1 = time.perf_counter()
        if t_resolve_1 - t_resolve_0 >= 0.001:
            print("[搜索耗时] 5.百度链接解析: %.2f s" % (t_resolve_1 - t_resolve_0), file=sys.stderr)
        return {
            "success": True,
            "query": result.get("query"),
            "url": result.get("url"),
            "engine": result.get("engine"),
            "results": results,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}
