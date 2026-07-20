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

# ── 工具 schema 常量（本模块 handler 的 function schema；从 tools/__init__.py 迁入）──
TOOL_SEARCH_ENGINE = {
    "type": "function",
    "function": {
        "name": "search_engine",
        "description": "使用搜索引擎获取与查询相关的一系列链接。支持并行多查询：queries 为数组，可传多条搜索句（如 [\"A\", \"B\", \"C\"]），一次调用并行执行后合并去重。top_n 和 search_goal 均为可选、默认不传；**默认不做 AI 精选、直接返回全部去重结果（推荐）**，由你自己在后续读页时挑选链接。仅当去重结果过多、且确需 AI 按目标压缩为少数几条时，才传 top_n（正整数）并附带 search_goal。仅产出链接列表，不获取页面正文；须再调用读页工具：read_page_subagent（有目标概括、产出摘要要点）与 read_page_raw（瘦身后原文）为不同工具，按任务选择或混用；结果中的 title、desc 不能作为事实依据。选择搜索引擎时：参数名必须为 search_mode（不要用 search_engine）；选 Google 时值必须为 google_serp_api（不要写 google）。不传 search_mode 时默认 tencent-api。",
        "parameters": {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "参数名必须为 queries（复数）。搜索句数组：单条传 [\"搜索词\"]，多条传 [\"词1\", \"词2\", ...] 会并行执行，每条取 results_per_query 条后合并去重。多角度查证时优先传多条。",
                },
                "results_per_query": {"type": "integer", "description": "每条 query 要的结果数（1～50），默认 10。腾讯 API / SerpAPI 每条请求取前 N 条后合并。"},
                "top_n": {"type": "integer", "description": "可选高级参数，一般不要传。默认（不传或 0）不做 AI 精选、返回全部去重结果，由你在后续读页时自行挑选。仅当去重结果过多、且确需 AI 按 search_goal 压缩为少数几条时，才传正整数，并同时传 search_goal。"},
                "search_goal": {"type": "string", "description": "可选，仅配合 top_n 使用时的筛选目标/意图（例如：对比 A 与 B、综述某主题、为写报告收集材料）；不传 top_n 时无需提供。"},
                "search_mode": {
                    "type": "string",
                    "enum": ["tencent-api", "google_serp_api", "bing_serp_api", "ddg_serp_api"],
                    "description": "搜索引擎。参数名必须为 search_mode，取值必须为下列之一（不能写 google/bing 等简称）：tencent-api（默认，腾讯云）；google_serp_api（Google，质量最佳，需 SERPAPI_API_KEY）；bing_serp_api、ddg_serp_api（Bing/DuckDuckGo）。按话题选择：开发/技术/学术/关键实时用 google_serp_api，日常琐事用 tencent-api；tencent 结果不足时可改用 google_serp_api 再搜。不传时默认 tencent-api。",
                },
            },
            "required": ["queries"],
        },
    },
}

TOOL_READ_PAGE_SUBAGENT = {
    "type": "function",
    "function": {
        "name": "read_page_subagent",
        "description": "有目标阅读（概括 / 侧路子 Agent）：对每个 URL 抓取后由**概括模型**生成结构化摘要、与 goal 相关的要点等；**不是**返回页面全文原文。需要瘦身后**原文**、长段引用或措辞核对请用 **read_page_raw**。**输出参数 JSON 时请按字段顺序：先 goal（阅读目标），再 items（URL 列表）**，便于流式展示。与 search_engine 区别：本工具会抓取并**消化**正文后产出二手摘要。goal 说明要重点查找什么；不传则概括该页要点。返回 readings 为对象：键为 URL（同一批重复 URL 时为 url::__下标），值为该页结果；无 URL 的项键为 __no_url__:下标。每页含 .links（与目标相关的 [{title, url, desc}]），可继续作为 items 调用 read_page_subagent。若某条含 error 或无法得到有效正文，常见原因为反爬、验证墙、超时等工具侧限制，**不代表该 URL 虚假**；搜索引擎已返回的链接通常仍表示页面存在，勿将抓取失败当作「假新闻」依据。",
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": "阅读目标：需要阅读工具重点查找什么（如用户问题的要点）；建议放在 JSON 第一位。不传则概括该页主要内容。",
                },
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string", "description": "网页 URL"},
                            "title": {"type": "string", "description": "可选，标题"},
                        },
                    },
                    "description": "待读 URL 列表（建议放在 goal 之后）。每项含 url（必填）、可选 title；单页时 items: [{\"url\": \"https://...\"}]。延伸阅读：从上一轮 readings[某URL].links 取项作为本轮 items。",
                },
            },
            "required": ["items"],
        },
    },
}

TOOL_READ_PAGE_RAW = {
    "type": "function",
    "function": {
        "name": "read_page_raw",
        "description": "批量并行抓取网页「原文」纯文本：与 read_page_subagent 使用相同的无头浏览器/HTTP 抓取与阅读向瘦身（slim），但不调用概括模型；瘦身后再用纯代码去掉残留 HTML 标签。返回 pages：每页含 original_char_count（瘦身后正文字符数）、text_plain（按 oversize_policy 处理后的可见正文）、truncated、policy_applied 等。超长策略 oversize_policy 默认 flowdoc：超长时上下文内仅首尾摘要，完整原文写入 FlowDoc（返回 flowdoc_doc_id，可用 doc_read 慢慢读；用后请 doc_delete 或整理）；head_tail=仅保留开头+结尾、不写 FlowDoc；full=不截断直至单次硬上限。若只需快速了解大意请用 read_page_subagent。",
        "parameters": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string", "description": "网页 URL"},
                            "title": {"type": "string", "description": "可选，标题"},
                        },
                    },
                    "description": "待抓取 URL 列表（多 URL 同一调用内并行）；每项含 url（必填）、可选 title。",
                },
                "oversize_policy": {
                    "type": "string",
                    "enum": ["head_tail", "flowdoc", "full"],
                    "default": "flowdoc",
                    "description": "瘦身后正文超过 max_text_chars 阈值时的处理方式；默认 flowdoc（上下文内首尾摘要 + 全文写入 FlowDoc 供 doc_read 慢读）。head_tail：仅保留开头 head_keep_chars + 结尾 tail_keep_chars（中间省略），不写 FlowDoc；flowdoc：同上展示首尾，全文写入 FlowDoc（需已配置文档服务；返回 doc_id）；full：尽量不截断，直至 max_full_chars 硬上限。未超阈值时一般直接返回全文于 text_plain。",
                },
                "max_text_chars": {
                    "type": "integer",
                    "description": "判定「超长」的阈值（字符数）：超过才对 head_tail/flowdoc 做首尾折叠或对 flowdoc 写入全文。默认约 32000，上限 500000。",
                },
                "head_keep_chars": {
                    "type": "integer",
                    "description": "oversize_policy 为 head_tail 或 flowdoc 且超长时，保留开头的字符数（默认约 3000，避免预览占用过多上下文）。",
                },
                "tail_keep_chars": {
                    "type": "integer",
                    "description": "同上，保留结尾的字符数（默认约 3000）。",
                },
                "max_full_chars": {
                    "type": "integer",
                    "description": "oversize_policy=full 时单次返回的硬上限（默认约 200 万，上限同）。",
                },
                "flowdoc_parent_id": {
                    "type": "string",
                    "description": "oversize_policy=flowdoc 且需新建文档时，文档父节点 id（空字符串表示根下，与 doc_create_from_md 一致）。",
                },
            },
            "required": ["items"],
        },
    },
}
