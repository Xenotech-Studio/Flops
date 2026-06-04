"""
搜索引擎与有目标阅读的 handler，均属 /tools/web_search 工具包（注册路径；实现代码仍在 tools/search_engine/）。
API Key 与模型由 server 按 llm_system.auxiliary_model（web_read）注入，与主对话同供应商的小模型。
无显示器/显卡的 Linux 服务器上请传 headless=True（或依赖自动检测：无 DISPLAY 时默认 headless）。
部署时需安装：pip install playwright && playwright install chromium；部分 Linux 需先执行 playwright install-deps。
"""
import asyncio
import os
import sys
import time
from collections.abc import Callable
from typing import Any

from .engine_crawler import web_search, pick_top_n_results_via_llm_mask
from .tencent_search import tencent_web_search
from .serpapi_search import serpapi_web_search
from tools.flowdoc.tools import doc_create_from_md_handler
from tools.web_reading.goal_reading import (
    _PLAIN_FULL_ABSOLUTE_MAX_CHARS,
    _PLAIN_HEAD_TAIL_DEFAULT_HEAD,
    _PLAIN_HEAD_TAIL_DEFAULT_TAIL,
    _READER_MAX_TEXT_CHARS,
    _emit_plain_page,
    fetch_pages_plain_text_parallel,
    read_pages_with_goal_parallel,
)

# 百度临时链接解析：并行将 baidu.com/link?url=... 解析为最终 URL
_RESOLVE_TIMEOUT = 8
_RESOLVE_BAIDU_LINK_MARKER = "baidu.com/link"


def _get_proxy_url(engine: str | None = None) -> str | None:
    try:
        from common.proxy_config import get_proxy_url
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
        async with httpx.AsyncClient(follow_redirects=True, proxy=proxy, trust_env=False) as client:
            r = await client.head(url, timeout=timeout, headers=headers)
            return str(r.url)
    except Exception:
        try:
            async with httpx.AsyncClient(follow_redirects=True, proxy=proxy, trust_env=False) as client:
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


# 对模型暴露的搜索模式（仅 API，无硬爬）
SEARCH_MODE_TENCENT_API = "tencent-api"
# SerpAPI 按引擎拆分为独立选项（需配置 SERPAPI_API_KEY）；Google 质量最佳
SEARCH_MODE_GOOGLE_SERPAPI = "google_serp_api"
SEARCH_MODE_BING_SERPAPI = "bing_serp_api"
SEARCH_MODE_DDG_SERPAPI = "ddg_serp_api"
SEARCH_MODE_SERPAPI = "serpapi"  # 兼容旧调用，等价于 google_serp_api

# SerpAPI 模式 -> SerpAPI 引擎名（用于请求参数 engine=）
_SERPAPI_MODE_ENGINE: dict[str, str] = {
    SEARCH_MODE_GOOGLE_SERPAPI: "google",
    SEARCH_MODE_BING_SERPAPI: "bing",
    SEARCH_MODE_DDG_SERPAPI: "duckduckgo",
    SEARCH_MODE_SERPAPI: "google",
}

# Agent 常误传 search_engine（如 "google"）而非 search_mode（如 "google_serp_api"），此处做兼容
_SEARCH_ENGINE_TO_MODE: dict[str, str] = {
    "google": SEARCH_MODE_GOOGLE_SERPAPI,
    "bing": SEARCH_MODE_BING_SERPAPI,
    "duckduckgo": SEARCH_MODE_DDG_SERPAPI,
    "ddg": SEARCH_MODE_DDG_SERPAPI,
}

# 百度等引擎每页约 10 条，用于由「每条 query 要的结果数」推算请求页数
RESULTS_PER_PAGE = 10


async def multi_web_search_handler(
    queries: list[str],
    results_per_query: int = 10,
    search_mode: str = SEARCH_MODE_TENCENT_API,
    api_key: str | None = None,
    model: str | None = None,
    *,
    top_n: int = 0,
    search_goal: str | None = None,
    search_engine: str | None = None,
    use_browser: bool | None = None,
    headless: bool | None = None,
    litellm_api_base: str | None = None,
    summarizer_model_id: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    并行多查询搜索。默认使用腾讯云 API；最优质为 Google SerpAPI（需配置 SERPAPI_API_KEY），其余为备选。
    数量控制：results_per_query 为每条 query 要的结果数（默认 10）；
    top_n：合并去重后若结果数大于 top_n（且 top_n>0），则用 LLM 筛出 top_n 条；search_goal 为批量搜索的总目标。
    """
    if not isinstance(queries, list):
        queries = [queries] if queries is not None else []
    q_list = [str(q).strip() for q in queries if str(q).strip()]
    mode = (search_mode or SEARCH_MODE_TENCENT_API).strip().lower()
    # 兼容：Agent 传了 search_engine（如 "google"）未传 search_mode 时，按 search_engine 解析
    if (not search_mode or mode == SEARCH_MODE_TENCENT_API) and search_engine:
        eng = (search_engine or "").strip().lower()
        if eng in _SEARCH_ENGINE_TO_MODE:
            mode = _SEARCH_ENGINE_TO_MODE[eng]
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
                pick_top_n_results_via_llm_mask,
                results,
                q_list,
                top_n_val,
                search_goal=search_goal,
                api_key=api_key,
                model=model,
                api_base=litellm_api_base,
                logical_model_id=summarizer_model_id,
            )
            t_tn1 = time.perf_counter()
            print("[搜索耗时] 6.top_n筛选: %.2f s" % (t_tn1 - t_tn0), file=sys.stderr)
        out = {
            "success": True,
            "results": results,
            "search_mode_used": SEARCH_MODE_TENCENT_API,
            **({"web_read_model": summarizer_model_id} if summarizer_model_id else {}),
        }
        if "results_by_query" in result:
            out["results_by_query"] = result["results_by_query"]
        return out

    if mode in _SERPAPI_MODE_ENGINE:
        serpapi_engine = _SERPAPI_MODE_ENGINE[mode]
        serpapi_key = kwargs.get("serpapi_api_key") or os.environ.get("SERPAPI_API_KEY")
        try:
            import config as _config
            serpapi_key = serpapi_key or getattr(_config, "SERPAPI_API_KEY", None)
        except Exception:
            pass
        result = await asyncio.to_thread(
            serpapi_web_search,
            q_list,
            results_per_query=results_per_query,
            engine=serpapi_engine,
            api_key=serpapi_key,
        )
        if not result.get("success"):
            return {"success": False, "error": result.get("error") or "SerpAPI 失败", "search_mode_used": mode}
        results = result.get("results") or []
        top_n_val = max(0, int(top_n)) if top_n is not None else 0
        if top_n_val > 0 and len(results) > top_n_val:
            t_tn0 = time.perf_counter()
            results = await asyncio.to_thread(
                pick_top_n_results_via_llm_mask,
                results,
                q_list,
                top_n_val,
                search_goal=search_goal,
                api_key=api_key,
                model=model,
                api_base=litellm_api_base,
                logical_model_id=summarizer_model_id,
            )
            t_tn1 = time.perf_counter()
            print("[搜索耗时] 6.top_n筛选: %.2f s" % (t_tn1 - t_tn0), file=sys.stderr)
        out = {
            "success": True,
            "results": results,
            "search_mode_used": mode,
            **({"web_read_model": summarizer_model_id} if summarizer_model_id else {}),
        }
        if "results_by_query" in result:
            out["results_by_query"] = result["results_by_query"]
        return out

    return {
        "success": False,
        "error": f"不支持的 search_mode: {mode}，可选: tencent-api（默认）、google_serp_api（最优质，需 SERPAPI_API_KEY）、bing_serp_api、ddg_serp_api",
        "search_mode_used": mode,
    }


async def read_page_subagent_handler(
    goal: str = "",
    items: list[dict[str, Any]] | None = None,
    api_key: str | None = None,
    model: str | None = None,
    *,
    use_browser: bool | None = None,
    headless: bool | None = None,
    litellm_api_base: str | None = None,
    summarizer_model_id: str | None = None,
    stream_sink: Callable[[dict], None] | None = None,
) -> dict[str, Any]:
    """
    并行有目标阅读：默认无头浏览器（Playwright）抓取，走代理；不传 use_browser 时即用浏览器。
    参数顺序与 schema 一致：goal 在前，items 在后（调用时均为关键字传参即可）。
    """
    if items is None or not isinstance(items, list):
        return {"success": False, "error": "items 不能为空，且需为列表"}
    if not items:
        return {"success": False, "error": "items 不能为空，且需为列表"}
    goal = (goal and str(goal).strip()) or "概括该页主要内容与要点"
    # 对模型隐藏：默认 Playwright、headless；测试/内部可传参覆盖
    use_browser_val = use_browser if use_browser is not None else True
    headless_val = headless if headless is not None else True
    try:
        readings = await read_pages_with_goal_parallel(
            items,
            goal,
            use_browser=use_browser_val,
            headless=headless_val,
            api_key=api_key,
            model=model,
            litellm_api_base=litellm_api_base,
            summarizer_model_id=summarizer_model_id,
            stream_sink=stream_sink,
        )
        return {"success": True, "readings": readings}
    except Exception as e:
        return {"success": False, "error": str(e)}


_READER_PLAIN_MAX_CHARS = 500_000


async def _fetch_pages_write_flowdoc_for_page(
    page: dict[str, Any],
    *,
    result_key: str,
    parent_id: str,
    base_url: str,
    auth_header: str,
    stream_sink: Callable[[dict], None] | None = None,
) -> None:
    """将 page 中待写入的 text_full 导入 FlowDoc，并写入 doc_id / 错误信息。"""
    text_full = page.pop("text_full", None)
    page.pop("pending_flowdoc", None)
    if not text_full:
        page["loading"] = False
        page["phase"] = "done"
        _emit_plain_page(stream_sink, result_key, page)
        return
    url = page.get("url") or result_key
    title_doc = f"[网页原文] {(page.get('title') or url)[:100]}"
    md = f"<!-- source: {url} -->\n\n{text_full}"
    try:
        doc_res = await doc_create_from_md_handler(
            parent_id=parent_id,
            title=title_doc,
            initial_content_from_md=md,
            base_url=base_url,
            auth_header=auth_header,
        )
        if doc_res.get("success"):
            page["flowdoc_doc_id"] = doc_res.get("doc_id")
            page["flowdoc_message"] = doc_res.get("message", "")
            page["flowdoc_hint"] = (
                "全文已写入 FlowDoc，可用 doc_read(doc_id) 按块阅读。用完后请 doc_delete 删除或 doc_move 整理到文件夹，避免长期堆积。"
            )
        else:
            page["flowdoc_error"] = doc_res.get("error") or "创建 FlowDoc 失败"
            if doc_res.get("doc_id"):
                page["flowdoc_doc_id"] = doc_res.get("doc_id")
    except Exception as e:
        page["flowdoc_error"] = str(e)
    page["loading"] = False
    page["phase"] = "done"
    _emit_plain_page(stream_sink, result_key, page)


async def read_page_raw_handler(
    items: list[dict[str, Any]] | None = None,
    *,
    use_browser: bool | None = None,
    headless: bool | None = None,
    max_text_chars: int | None = None,
    oversize_policy: str | None = None,
    head_keep_chars: int | None = None,
    tail_keep_chars: int | None = None,
    max_full_chars: int | None = None,
    flowdoc_parent_id: str | None = None,
    _flowdoc_base_url: str | None = None,
    _flowdoc_auth_header: str | None = None,
    stream_sink: Callable[[dict], None] | None = None,
) -> dict[str, Any]:
    """
    批量并行抓取页面「原文」：与 read_page_subagent 相同的 Playwright/HTTP 抓取与 slim_page_for_reading 瘦身，
    但不调用概括 LLM；瘦身后用纯代码去残留 HTML 标签得到 text_plain。
    oversize_policy：默认 **flowdoc**（超长时首尾进上下文、全文写入 FlowDoc 供慢慢读）；可选 head_tail 仅首尾、full 尽量全文（有硬上限）。
    """
    if items is None or not isinstance(items, list):
        return {"success": False, "error": "items 不能为空，且需为列表"}
    if not items:
        return {"success": False, "error": "items 不能为空，且需为列表"}
    use_browser_val = use_browser if use_browser is not None else True
    headless_val = headless if headless is not None else True
    max_c = _READER_MAX_TEXT_CHARS
    if max_text_chars is not None:
        try:
            max_c = int(max_text_chars)
        except (TypeError, ValueError):
            max_c = _READER_MAX_TEXT_CHARS
    max_c = max(1000, min(max_c, _READER_PLAIN_MAX_CHARS))
    pol = (oversize_policy or "flowdoc").strip().lower()
    hk = _PLAIN_HEAD_TAIL_DEFAULT_HEAD
    tk = _PLAIN_HEAD_TAIL_DEFAULT_TAIL
    if head_keep_chars is not None:
        try:
            hk = int(head_keep_chars)
        except (TypeError, ValueError):
            hk = _PLAIN_HEAD_TAIL_DEFAULT_HEAD
    if tail_keep_chars is not None:
        try:
            tk = int(tail_keep_chars)
        except (TypeError, ValueError):
            tk = _PLAIN_HEAD_TAIL_DEFAULT_TAIL
    fam = _PLAIN_FULL_ABSOLUTE_MAX_CHARS
    if max_full_chars is not None:
        try:
            fam = int(max_full_chars)
        except (TypeError, ValueError):
            fam = _PLAIN_FULL_ABSOLUTE_MAX_CHARS
    fam = max(10_000, min(fam, _PLAIN_FULL_ABSOLUTE_MAX_CHARS))
    parent = (flowdoc_parent_id or "").strip() if flowdoc_parent_id else ""

    try:
        result = await fetch_pages_plain_text_parallel(
            items,
            use_browser=use_browser_val,
            headless=headless_val,
            max_text_chars=max_c,
            oversize_policy=pol,
            head_keep_chars=hk,
            tail_keep_chars=tk,
            max_full_chars=fam,
            stream_sink=stream_sink,
        )
    except Exception as e:
        return {"success": False, "error": str(e)}

    result["oversize_policy"] = pol
    result["max_text_chars_threshold"] = max_c
    result["head_keep_chars_used"] = hk
    result["tail_keep_chars_used"] = tk
    result["max_full_chars_used"] = fam

    base_url = (_flowdoc_base_url or "").strip()
    auth_header = (_flowdoc_auth_header or "").strip()
    pages = result.get("pages")
    if isinstance(pages, dict) and pol == "flowdoc":
        pending = [(k, p) for k, p in pages.items() if isinstance(p, dict) and p.get("pending_flowdoc")]
        if pending:
            if not base_url or not auth_header:
                for k, p in pending:
                    p.pop("text_full", None)
                    p.pop("pending_flowdoc", None)
                    p["flowdoc_error"] = (
                        "未配置 FlowDoc（FLOWDOC_API_BASE_URL / 会话 flowdoc_auth_header）或当前无认证，无法写入全文；"
                        "已仅返回首尾摘要。若需全文请打开 FlowDoc 工具包并确保会话已绑定文档账号，或改用 oversize_policy=head_tail / full。"
                    )
                    p["loading"] = False
                    p["phase"] = "done"
                    _emit_plain_page(stream_sink, k, p)
            else:
                await asyncio.gather(
                    *[
                        _fetch_pages_write_flowdoc_for_page(
                            p,
                            result_key=k,
                            parent_id=parent,
                            base_url=base_url,
                            auth_header=auth_header,
                            stream_sink=stream_sink,
                        )
                        for k, p in pending
                    ]
                )
    elif isinstance(pages, dict):
        for p in pages.values():
            if isinstance(p, dict) and p.get("text_full") is not None:
                p.pop("text_full", None)
            if isinstance(p, dict):
                p.pop("pending_flowdoc", None)

    return result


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
