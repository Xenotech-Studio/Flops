"""
搜索引擎、裸 HTTP 取回与渲染读页的 handler，均属 /tools/web_search 工具包（注册路径；实现代码仍在 tools/search_engine/）。
三个工具的分工：search_engine 出链接；fetch_url_rendered 读信息（浏览器渲染，可选概括）；fetch_url 取原始字节/JSON/状态码/网上的图。
server 注入 web_read 逻辑模型：同渠道明确轻量映射或主模型；仅实际筛选/概括时解析凭据。
无显示器/显卡的 Linux 服务器上请传 headless=True（或依赖自动检测：无 DISPLAY 时默认 headless）。
部署时需安装：pip install playwright && playwright install chromium；部分 Linux 需先执行 playwright install-deps。
"""
import asyncio
import os
import re
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Coroutine, Dict, Optional, cast
from urllib.parse import unquote, urlsplit

from .engine_crawler import web_search, pick_top_n_results_via_llm_mask
from .tencent_search import tencent_web_search
from .serpapi_search import serpapi_web_search
from agent.tools.flowdoc.tools import doc_create_from_md_handler  # pyright: ignore[reportUnknownVariableType] —— flowdoc/tools.py 返回裸 dict，跨目录不在本次改动范围
from agent.tools.flowdoc.draft_area import (
    guard_attachment_urls,
    is_draft_alias,
    resolve_parent_id_for_write,
)
from agent.tools.web_reading.goal_reading import (
    _PLAIN_FULL_ABSOLUTE_MAX_CHARS,  # pyright: ignore[reportPrivateUsage]
    _PLAIN_HEAD_TAIL_DEFAULT_HEAD,  # pyright: ignore[reportPrivateUsage]
    _PLAIN_HEAD_TAIL_DEFAULT_TAIL,  # pyright: ignore[reportPrivateUsage]
    _READER_MAX_TEXT_CHARS,  # pyright: ignore[reportPrivateUsage]
    _emit_plain_page,  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
    _head_tail_text,  # pyright: ignore[reportPrivateUsage]
    fetch_pages_plain_text_parallel,  # pyright: ignore[reportUnknownVariableType]
    read_pages_with_goal_parallel,  # pyright: ignore[reportUnknownVariableType]
)

# 百度临时链接解析：并行将 baidu.com/link?url=... 解析为最终 URL
_RESOLVE_TIMEOUT = 8
_RESOLVE_BAIDU_LINK_MARKER = "baidu.com/link"


def _get_proxy_url(engine: str | None = None) -> str | None:
    try:
        from agent.llm_system.proxy_config import get_proxy_url
        return get_proxy_url(engine=engine)
    except Exception:
        return None


def _resolve_proxy_for_url(url: str, *, use_proxy: bool | None = None) -> str | None:
    """按目标 URL 解析 proxy：默认自动（内网与常见国内站直连），use_proxy 显式时强制覆盖。"""
    try:
        from agent.llm_system.proxy_config import resolve_proxy_url_for_url
        return resolve_proxy_url_for_url(url, use_proxy=use_proxy)
    except Exception:
        return None


def _coerce_use_proxy(value: Any) -> bool | None:
    """把模型传来的 use_proxy 归一成 True / False / None（不填即自动）。"""
    try:
        from agent.llm_system.proxy_config import coerce_use_proxy  # pyright: ignore[reportUnknownVariableType] —— proxy_config.py 参数无标注，跨目录不在本次改动范围
        return coerce_use_proxy(value)
    except Exception:
        return value if isinstance(value, bool) else None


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
    out: list[dict[str, Any]] = []
    tasks: list[tuple[int, Coroutine[Any, Any, str]]] = []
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
    if not isinstance(queries, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 工具由 Agent 按 JSON 调用，实参形状不受静态类型约束，需容错单条字符串误传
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
        results: list[dict[str, Any]] = result.get("results") or []
        top_n_val = max(0, int(top_n)) if top_n is not None else 0  # pyright: ignore[reportUnnecessaryComparison] —— 工具由 Agent 按 JSON 调用，实参可能显式传 null，绕开签名默认值
        web_read_error = ""
        if top_n_val > 0 and len(results) > top_n_val:
            t_tn0 = time.perf_counter()
            try:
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
            except ValueError as exc:
                web_read_error = str(exc)
                results = results[:top_n_val]
            t_tn1 = time.perf_counter()
            print("[搜索耗时] 6.top_n筛选: %.2f s" % (t_tn1 - t_tn0), file=sys.stderr)
        out = {
            "success": True,
            "results": results,
            "search_mode_used": SEARCH_MODE_TENCENT_API,
            **({"web_read_model": summarizer_model_id} if summarizer_model_id is not None else {}),
            **({"web_read_error": web_read_error} if web_read_error else {}),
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
        results: list[dict[str, Any]] = result.get("results") or []
        top_n_val = max(0, int(top_n)) if top_n is not None else 0  # pyright: ignore[reportUnnecessaryComparison] —— 工具由 Agent 按 JSON 调用，实参可能显式传 null，绕开签名默认值
        web_read_error = ""
        if top_n_val > 0 and len(results) > top_n_val:
            t_tn0 = time.perf_counter()
            try:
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
            except ValueError as exc:
                web_read_error = str(exc)
                results = results[:top_n_val]
            t_tn1 = time.perf_counter()
            print("[搜索耗时] 6.top_n筛选: %.2f s" % (t_tn1 - t_tn0), file=sys.stderr)
        out = {
            "success": True,
            "results": results,
            "search_mode_used": mode,
            **({"web_read_model": summarizer_model_id} if summarizer_model_id is not None else {}),
            **({"web_read_error": web_read_error} if web_read_error else {}),
        }
        if "results_by_query" in result:
            out["results_by_query"] = result["results_by_query"]
        return out

    return {
        "success": False,
        "error": f"不支持的 search_mode: {mode}，可选: tencent-api（默认）、google_serp_api（最优质，需 SERPAPI_API_KEY）、bing_serp_api、ddg_serp_api",
        "search_mode_used": mode,
    }


async def _fetch_url_rendered_summarized(
    goal: str = "",
    items: list[dict[str, Any]] | None = None,
    api_key: str | None = None,
    model: str | None = None,
    *,
    use_browser: bool | None = None,
    headless: bool | None = None,
    litellm_api_base: str | None = None,
    summarizer_model_id: str | None = None,
    use_proxy: bool | None = None,
    _flowdoc_base_url: str | None = None,
    _flowdoc_auth_header: str | None = None,
    _user_id: str | None = None,
    _conversation_id: str | None = None,
    stream_sink: Callable[[Dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """
    fetch_url_rendered(summarize=true) 的实现：并行有目标阅读，抓取后交概括模型产出摘要/要点。
    默认无头浏览器（Playwright）抓取、走代理；不传 use_browser 时即用浏览器。
    """
    if items is None or not isinstance(items, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 工具由 Agent 按 JSON 调用，实参形状不受静态类型约束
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
            use_proxy=use_proxy,
            stream_sink=stream_sink,
        )
        if _user_id is not None or _flowdoc_base_url:
            for rk, rv in list(readings.items()):
                if not isinstance(rv, dict):
                    continue
                rvd = cast(Dict[str, Any], rv)
                cand_urls = [
                    str(rvd.get(k) or "").strip()
                    for k in ("final_url", "url")
                    if str(rvd.get(k) or "").strip()
                ]
                if cand_urls:
                    att_err = await guard_attachment_urls(
                        cand_urls,
                        user_id=str(_user_id or ""),
                        conversation_id=str(_conversation_id or ""),
                        base_url=str(_flowdoc_base_url or ""),
                        auth_header=str(_flowdoc_auth_header or ""),
                    )
                    if att_err is not None:
                        readings[rk] = {
                            "url": rvd.get("url") or rk,
                            "error": att_err.get("error") or "blocked",
                            "error_code": att_err.get("error_code") or "draft_attachment_denied",
                        }
        return {"success": True, "summarize": True, "goal": goal, "readings": readings}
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
    in_draft_area: bool = False,
    stream_sink: Callable[[Dict[str, Any]], None] | None = None,
) -> None:
    """将 page 中待写入的 text_full 导入 FlowDoc，并写入 doc_id / 错误信息。"""
    text_full = page.pop("text_full", None)
    page.pop("pending_flowdoc", None)
    if not text_full:
        page["loading"] = False
        page["phase"] = "done"
        _emit_plain_page(stream_sink, result_key, page)
        return
    pid = str(parent_id or "").strip()
    if not pid:
        page["flowdoc_error"] = "缺少有效的 FlowDoc 目标目录 ID，已拒绝回退写入用户根目录。"
        page["loading"] = False
        page["phase"] = "done"
        _emit_plain_page(stream_sink, result_key, page)
        return
    url = page.get("url") or result_key
    title_doc = f"[网页原文] {(page.get('title') or url)[:100]}"
    md = f"<!-- source: {url} -->\n\n{text_full}"
    try:
        doc_res = await doc_create_from_md_handler(
            parent_id=pid,
            title=title_doc,
            initial_content_from_md=md,
            base_url=base_url,
            auth_header=auth_header,
        )
        if doc_res.get("success"):
            page["flowdoc_doc_id"] = doc_res.get("doc_id")
            page["flowdoc_parent_id"] = pid
            page["flowdoc_in_draft_area"] = bool(in_draft_area)
            page["flowdoc_message"] = doc_res.get("message", "")
            page["flowdoc_hint"] = (
                "全文已自动存入当前对话的「Flops草稿区」（@drafts），可用 doc_read(doc_id) 按块阅读原始全文；如需长期保留可用 doc_move 移入正式目录。"
                if in_draft_area
                else "全文已写入指定 FlowDoc 目录，可用 doc_read(doc_id) 按块阅读。用完后可 doc_delete 删除或 doc_move 整理。"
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


async def _fetch_url_rendered_plain(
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
    use_proxy: bool | None = None,
    _flowdoc_base_url: str | None = None,
    _flowdoc_auth_header: str | None = None,
    _user_id: str | None = None,
    _conversation_id: str | None = None,
    stream_sink: Callable[[Dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """
    fetch_url_rendered(summarize=false，默认) 的实现：批量并行抓取页面「原文」。
    与 summarize 分支相同的 Playwright 抓取与 slim_page_for_reading 瘦身，但不调用概括 LLM；
    瘦身后用纯代码去残留 HTML 标签得到 text_plain。
    oversize_policy：默认 **flowdoc**（超长时首尾进上下文、全文写入 FlowDoc 供慢慢读）；可选 head_tail 仅首尾、full 尽量全文（有硬上限）。
    """
    if items is None or not isinstance(items, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 工具由 Agent 按 JSON 调用，实参形状不受静态类型约束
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
            use_proxy=use_proxy,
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
    # 浏览器重定向落地复检：防止经外站 302 跳转到受保护 DOC_ATTACHMENTS/<draft_doc>/
    if isinstance(pages, dict) and (_user_id is not None or base_url):
        pages_chk = cast(Dict[str, Any], pages)
        for pk, pv in list(pages_chk.items()):
            if not isinstance(pv, dict):
                continue
            pvd = cast(Dict[str, Any], pv)
            cand_urls = [
                str(pvd.get(k) or "").strip()
                for k in ("final_url", "url")
                if str(pvd.get(k) or "").strip()
            ]
            if not cand_urls:
                continue
            att_err = await guard_attachment_urls(
                cand_urls,
                user_id=str(_user_id or ""),
                conversation_id=str(_conversation_id or ""),
                base_url=base_url,
                auth_header=auth_header,
            )
            if att_err is not None:
                pages_chk[pk] = {
                    "url": pvd.get("url") or pk,
                    "error": att_err.get("error") or "blocked",
                    "error_code": att_err.get("error_code") or "draft_attachment_denied",
                    "loading": False,
                    "phase": "done",
                }
                _emit_plain_page(stream_sink, pk, pages_chk[pk])
    if isinstance(pages, dict) and pol == "flowdoc":
        pages = cast(Dict[str, Any], pages)
        pending: list[tuple[str, Dict[str, Any]]] = []
        for k, p in pages.items():
            if not isinstance(p, dict):
                continue
            p = cast(Dict[str, Any], p)
            if p.get("pending_flowdoc"):
                pending.append((k, p))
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
                # 超长网页未指定目的地（或显式传 @drafts）时自动归入当前对话临时草稿区（明文与加密对话均支持）；
                # 明确指定目的地时尊重用户选择并始终校验草稿权限（含空 conversation_id / test_tool）；
                # 任一步解析/创建/权限校验失败一律 fail-closed，绝不回退用户根目录。
                target_parent = parent
                resolve_err: str | None = None
                uid_s = (_user_id or "").strip()
                cid_s = (_conversation_id or "").strip()
                used_draft_area = (not parent) or is_draft_alias(parent, cid_s)
                resolved_pid, err_dict = await resolve_parent_id_for_write(
                    parent,
                    user_id=uid_s,
                    conversation_id=cid_s,
                    base_url=base_url,
                    auth_header=auth_header,
                    default_to_drafts=True,
                )
                if err_dict is not None or not resolved_pid:
                    resolve_err = str(
                        (err_dict or {}).get("error")
                        or "无法确定目标草稿目录，已拒绝回退写入用户根目录"
                    )
                else:
                    target_parent = resolved_pid

                if resolve_err is not None:
                    for k, p in pending:
                        p.pop("text_full", None)
                        p.pop("pending_flowdoc", None)
                        p["flowdoc_error"] = resolve_err
                        p["loading"] = False
                        p["phase"] = "done"
                        _emit_plain_page(stream_sink, k, p)
                else:
                    await asyncio.gather(
                        *[
                            _fetch_pages_write_flowdoc_for_page(
                                p,
                                result_key=k,
                                parent_id=target_parent,
                                base_url=base_url,
                                auth_header=auth_header,
                                in_draft_area=used_draft_area,
                                stream_sink=stream_sink,
                            )
                            for k, p in pending
                        ]
                    )
    elif isinstance(pages, dict):
        pages = cast(Dict[str, Any], pages)
        for pv in pages.values():
            if isinstance(pv, dict):
                pv = cast(Dict[str, Any], pv)
                if pv.get("text_full") is not None:
                    pv.pop("text_full", None)
                pv.pop("pending_flowdoc", None)

    result["summarize"] = False
    return result


async def fetch_url_rendered_handler(
    items: list[dict[str, Any]] | None = None,
    *,
    summarize: bool | None = None,
    goal: str = "",
    use_browser: bool | None = None,
    headless: bool | None = None,
    max_text_chars: int | None = None,
    oversize_policy: str | None = None,
    head_keep_chars: int | None = None,
    tail_keep_chars: int | None = None,
    max_full_chars: int | None = None,
    flowdoc_parent_id: str | None = None,
    use_proxy: bool | None = None,
    api_key: str | None = None,
    model: str | None = None,
    litellm_api_base: str | None = None,
    summarizer_model_id: str | None = None,
    _flowdoc_base_url: str | None = None,
    _flowdoc_auth_header: str | None = None,
    _user_id: str | None = None,
    _conversation_id: str | None = None,
    stream_sink: Callable[[Dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """
    读网页的主力工具：**永远经无头浏览器渲染**后取正文（不做「先 HTTP 再升级浏览器」的判断，
    静态页也照渲染——判断失误的代价远大于浏览器那点开销）。

    summarize=false（默认）：返回瘦身后的原文纯文本（pages），超长按 oversize_policy 处理。
    summarize=true：抓取后交概括模型消化，返回结构化摘要与要点（readings）；此时 goal 生效。

    只要原始字节 / JSON / HTTP 状态码 / 看网上的图，用 fetch_url（裸 HTTP，不过浏览器）。

    use_proxy 三态：不填=自动（内网与常见国内站直连，其余走代理）、true=强制代理、false=强制直连；
    浏览器路径按 URL 逐条注入 Playwright proxy，HTTP 降级路径同口径。
    """
    up = _coerce_use_proxy(use_proxy)
    if bool(summarize):
        return await _fetch_url_rendered_summarized(
            goal=goal,
            items=items,
            api_key=api_key,
            model=model,
            use_browser=use_browser,
            headless=headless,
            litellm_api_base=litellm_api_base,
            summarizer_model_id=summarizer_model_id,
            use_proxy=up,
            _flowdoc_base_url=_flowdoc_base_url,
            _flowdoc_auth_header=_flowdoc_auth_header,
            _user_id=_user_id,
            _conversation_id=_conversation_id,
            stream_sink=stream_sink,
        )
    return await _fetch_url_rendered_plain(
        items,
        use_browser=use_browser,
        headless=headless,
        max_text_chars=max_text_chars,
        oversize_policy=oversize_policy,
        head_keep_chars=head_keep_chars,
        tail_keep_chars=tail_keep_chars,
        max_full_chars=max_full_chars,
        flowdoc_parent_id=flowdoc_parent_id,
        use_proxy=up,
        _flowdoc_base_url=_flowdoc_base_url,
        _flowdoc_auth_header=_flowdoc_auth_header,
        _user_id=_user_id,
        _conversation_id=_conversation_id,
        stream_sink=stream_sink,
    )


# ── fetch_url：裸 HTTP 原语（无浏览器、无 LLM）────────────────────────────────
# 刻意不开放 method / headers / body：保持原子与可预期（只读 GET），也避免变成任意 HTTP 客户端。
_FETCH_URL_TIMEOUT = 25.0
_FETCH_URL_MAX_BYTES = 32 * 1024 * 1024  # 单条响应最多收这么多字节，超出即停止读取
# body_text 超长时的首尾折叠（复用 read_page_raw 的 head_tail 口径，只是阈值固定、不开参数）
_FETCH_URL_MAX_BODY_CHARS = 100_000
_FETCH_URL_HEAD_KEEP_CHARS = 70_000
_FETCH_URL_TAIL_KEEP_CHARS = 20_000
_FETCH_URL_IMAGE_MAX_LONG_EDGE = 1568
_FETCH_URL_IMAGE_JPEG_QUALITY = 85
_FETCH_URL_COS_FOLDER = "CHAT_FILES"

# 文本形态的 content-type：text/*、常见 application/* 结构化格式、以及 +json / +xml / +yaml 后缀族。
# image/svg+xml 是 XML 文本而非位图（PIL 打不开），故归文本。
_FETCH_URL_TEXTY_EXACT = {
    "application/json",
    "application/ld+json",
    "application/xml",
    "application/xhtml+xml",
    "application/javascript",
    "application/x-javascript",
    "application/ecmascript",
    "application/rss+xml",
    "application/atom+xml",
    "application/yaml",
    "application/x-yaml",
    "application/x-ndjson",
    "application/graphql",
    "image/svg+xml",
}
_FETCH_URL_TEXTY_SUFFIXES = ("+json", "+xml", "+yaml")


def _fetch_url_mime(content_type: str) -> str:
    """从 Content-Type 头取出裸 MIME（去掉 charset 等参数），小写。"""
    return (content_type or "").split(";", 1)[0].strip().lower()


def _fetch_url_looks_texty(data: bytes) -> bool:
    """无 / 含糊 content-type 时的兜底判定：能按 UTF-8 解出且不含 NUL 即视为文本。"""
    if b"\x00" in data[:4096]:
        return False
    try:
        data[:8192].decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def _fetch_url_kind(mime: str, data: bytes) -> str:
    """返回 "text" / "image" / "binary"。"""
    if mime in _FETCH_URL_TEXTY_EXACT:
        return "text"
    if mime.startswith("text/"):
        return "text"
    if mime.endswith(_FETCH_URL_TEXTY_SUFFIXES):
        return "text"
    if mime.startswith("image/"):
        return "image"
    if not mime or mime == "application/octet-stream":
        return "text" if _fetch_url_looks_texty(data) else "binary"
    return "binary"


def _fetch_url_filename(url: str, *, default_ext: str = "") -> str:
    """从 URL 路径末段猜个可读文件名（去查询串、URL 解码、过滤危险字符）。"""
    path = urlsplit(url).path
    base = unquote(path.rsplit("/", 1)[-1]).strip()
    base = re.sub(r"[^\w.\-]+", "_", base).strip("._") or "download"
    if default_ext and not base.lower().endswith(default_ext):
        base = f"{base.rsplit('.', 1)[0] or 'image'}{default_ext}"
    return base[:80]


async def _fetch_url_upload_image(data: bytes, *, url: str, user_id: str) -> dict[str, Any]:
    """图片字节 → 降采样 → 上传 COS，返回 kind=image 的结果行字段（不含 status_code 等 HTTP 元信息）。"""
    from agent.llm_system.image_prep import downscale_image_bytes
    # 与 paper 导入 / tts / 视频预览同一条上传路径（flow_upload 是新的规范入口）
    from infra.flow_upload import bytes_to_cos_url

    prepared = await asyncio.to_thread(
        downscale_image_bytes,
        data,
        max_long_edge=_FETCH_URL_IMAGE_MAX_LONG_EDGE,
        jpeg_quality=_FETCH_URL_IMAGE_JPEG_QUALITY,
    )
    body = prepared["body"]
    ext = ".png" if prepared["mime_type"] == "image/png" else ".jpg"
    filename = _fetch_url_filename(url, default_ext=ext)
    folder = f"{_FETCH_URL_COS_FOLDER}/{user_id}/fetched-images" if user_id else f"{_FETCH_URL_COS_FOLDER}/fetched-images"
    cos_url = await asyncio.to_thread(
        bytes_to_cos_url,
        body,
        folder_name=folder,
        object_name=f"{uuid.uuid4().hex[:12]}-{filename}",
        content_type=prepared["mime_type"],
    )
    return {
        "kind": "image",
        "url": cos_url,
        "filename": filename,
        "mime_type": prepared["mime_type"],
        "width": prepared["width"],
        "height": prepared["height"],
        "displayed_bytes": len(body),
        "resized": prepared["resized"],
        "original_width": prepared["original_width"],
        "original_height": prepared["original_height"],
    }


_FETCH_URL_MAX_REDIRECTS = 10


async def _fetch_url_one(
    url: str,
    *,
    timeout: float,
    user_id: str,
    use_proxy: bool | None = None,
    url_guard: Callable[[str], Awaitable[Optional[Dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    """取回单条 URL，返回结果行。网络层失败才写 error；4xx/5xx 与二进制都是「成功取到」的终态。

    采用显式重定向循环（`follow_redirects=False`），每跳 `Location` 在发起请求前执行
    `url_guard`，防止经 301/302 跳转绕过 `DOC_ATTACHMENTS` 草稿附件检查。
    """
    import httpx

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0"}
    if url_guard is not None:
        blk_init = await url_guard(url)
        if blk_init is not None:
            return {
                "url": url,
                "error_code": blk_init.get("error_code") or "draft_attachment_denied",
                "error": blk_init.get("error") or "blocked",
            }
    data = b""
    content_type = ""
    charset: Optional[str] = None
    byte_capped = False
    row: dict[str, Any] = {}
    try:
        cur_url = url
        for _ in range(_FETCH_URL_MAX_REDIRECTS + 1):
            proxy = _resolve_proxy_for_url(cur_url, use_proxy=use_proxy)
            async with httpx.AsyncClient(follow_redirects=False, proxy=proxy, trust_env=False) as client:
                async with client.stream("GET", cur_url, timeout=timeout, headers=headers) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        loc = (r.headers.get("location") or "").strip()
                        if loc:
                            next_url = str(httpx.URL(cur_url).join(loc))
                            if url_guard is not None:
                                blk_hop = await url_guard(next_url)
                                if blk_hop is not None:
                                    return {
                                        "url": url,
                                        "final_url": next_url,
                                        "error_code": blk_hop.get("error_code") or "draft_attachment_denied",
                                        "error": blk_hop.get("error") or "blocked",
                                    }
                            cur_url = next_url
                            continue
                    chunks: list[bytes] = []
                    total = 0
                    byte_capped = False
                    async for chunk in r.aiter_bytes():
                        if total + len(chunk) > _FETCH_URL_MAX_BYTES:
                            chunks.append(chunk[: _FETCH_URL_MAX_BYTES - total])
                            total = _FETCH_URL_MAX_BYTES
                            byte_capped = True
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                    data = b"".join(chunks)
                    content_type = r.headers.get("content-type") or ""
                    charset = r.charset_encoding
                    row: dict[str, Any] = {
                        "url": url,
                        "final_url": str(r.url),
                        "status_code": r.status_code,
                        "content_type": content_type,
                        "byte_len": total,
                    }
                    if r.status_code >= 400:
                        # 状态码原样透传，不伪装成成功也不伪装成工具故障：404 就是 404。
                        row["http_error"] = True
                    break
        else:
            return {"url": url, "error": f"重定向次数超过上限（{_FETCH_URL_MAX_REDIRECTS}）"}
    except httpx.TimeoutException:
        return {"url": url, "error": f"请求超时（{timeout:.0f}s）"}
    except Exception as e:
        return {"url": url, "error": str(e)}

    mime = _fetch_url_mime(content_type)
    kind = _fetch_url_kind(mime, data)

    if kind == "image":
        if byte_capped:
            return {
                **row,
                "kind": "binary",
                "unsupported_for_inline": True,
                "note": f"图片超过 {_FETCH_URL_MAX_BYTES // (1024 * 1024)}MB 上限，未下载完整内容（终态，重试无用）。",
            }
        try:
            # url 被 COS 直链覆盖（视觉注入按 result["url"] 取图），原地址留在 source_url
            img = await _fetch_url_upload_image(data, url=url, user_id=user_id)
            return {**row, "source_url": url, **img}
        except Exception as e:
            return {
                **row,
                "kind": "binary",
                "unsupported_for_inline": True,
                "note": f"图片已取回但转存失败，无法送入视觉通道（终态，重试无用）：{e}",
            }

    if kind == "binary":
        return {
            **row,
            "kind": "binary",
            "unsupported_for_inline": True,
            "note": (
                "二进制内容，既非文本也非图片，无法内联展示（终态，重试无用）。"
                "需要落盘请用 local_url_to_workspace_file 等下载类工具。"
            ),
        }

    enc = charset or "utf-8"
    try:
        text = data.decode(enc, errors="replace")
    except LookupError:
        text = data.decode("utf-8", errors="replace")
    row["kind"] = "text"
    if len(text) > _FETCH_URL_MAX_BODY_CHARS:
        body_text, omitted = _head_tail_text(text, _FETCH_URL_HEAD_KEEP_CHARS, _FETCH_URL_TAIL_KEEP_CHARS)
        row["body_text"] = body_text
        row["truncated"] = True
        row["omitted_middle_chars"] = omitted
        row["original_char_count"] = len(text)
    else:
        row["body_text"] = text
        row["truncated"] = bool(byte_capped)
        row["original_char_count"] = len(text)
    if byte_capped:
        row["byte_capped"] = True
    return row


async def fetch_url_handler(
    url: str | None = None,
    urls: list[str] | str | None = None,
    *,
    timeout: float | None = None,
    use_proxy: bool | None = None,
    _user_id: str | None = None,
    _conversation_id: str | None = None,
    _flowdoc_base_url: str | None = None,
    _flowdoc_auth_header: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    裸 HTTP GET 原语：不过浏览器、不过 LLM，把 URL 的真实响应原样带回来。

    - 文本 / JSON / HTML / XML：返回 status_code、final_url、content_type、body_text（超长首尾折叠）、byte_len；
    - image/*：服务端降采样后转存 COS，返回 kind="image" + url，下一轮由视觉通道直接看图；
    - 其他二进制：返回 unsupported_for_inline=true 的终态，不伪装成失败也不诱导重试；
    - 4xx/5xx：状态码透传（附 http_error=true），不当成工具故障。

    单条（只传 url）时结果字段平铺在顶层；传 urls 批量时结果在 results（键为 URL，重复 URL 加 ::__下标）。

    use_proxy 三态：不填=自动（内网与常见国内站直连，其余走代理）、true=强制代理、false=强制直连。
    """
    targets: list[str] = []
    if isinstance(urls, str):
        urls = [urls]
    if isinstance(urls, list):
        targets.extend([str(u).strip() for u in urls if str(u or "").strip()])
    batch = bool(targets)
    if url is not None and str(url).strip():
        targets.append(str(url).strip())
    if not targets:
        return {"success": False, "error": "url 不能为空（单条传 url，批量传 urls 数组）"}

    try:
        t_out = float(timeout) if timeout is not None else _FETCH_URL_TIMEOUT
    except (TypeError, ValueError):
        t_out = _FETCH_URL_TIMEOUT
    t_out = max(1.0, min(t_out, 120.0))
    uid = str(_user_id or "").strip()
    cid = str(_conversation_id or "").strip()
    fd_base = str(_flowdoc_base_url or "").strip()
    fd_auth = str(_flowdoc_auth_header or "").strip()
    up = _coerce_use_proxy(use_proxy)

    url_guard: Callable[[str], Awaitable[Optional[Dict[str, Any]]]] | None = None
    if _user_id is not None or fd_base or fd_auth:
        async def _guard_one(u_check: str) -> Optional[Dict[str, Any]]:
            return await guard_attachment_urls(
                [u_check],
                user_id=uid,
                conversation_id=cid,
                base_url=fd_base,
                auth_header=fd_auth,
            )

        url_guard = _guard_one
        pre_err = await guard_attachment_urls(
            targets,
            user_id=uid,
            conversation_id=cid,
            base_url=fd_base,
            auth_header=fd_auth,
        )
        if pre_err is not None:
            return pre_err

    try:
        import httpx  # noqa: F401  # pyright: ignore[reportUnusedImport] —— 仅用于提前探测未安装 httpx；实际请求在 _fetch_url_one 内部各自 import
    except ImportError:
        return {"success": False, "error": "未安装 httpx，请 pip install httpx"}

    rows = await asyncio.gather(
        *[_fetch_url_one(u, timeout=t_out, user_id=uid, use_proxy=up, url_guard=url_guard) for u in targets],
        return_exceptions=True,
    )
    out_rows: list[dict[str, Any]] = [
        r if isinstance(r, dict) else {"url": targets[i], "error": str(r)}
        for i, r in enumerate(rows)
    ]

    if not batch and len(out_rows) == 1:
        row = out_rows[0]
        return {"success": not row.get("error"), **row}

    results: dict[str, Any] = {}
    for i, (u, row) in enumerate(zip(targets, out_rows)):
        key = u if u not in results else f"{u}::__{i}"
        results[key] = row
    return {"success": True, "results": results}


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
        results: list[dict[str, Any]] = result.get("results") or []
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
# use_proxy 两个抓取工具共用同一份描述，避免两处文案漂移
_USE_PROXY_PARAM_DESC = (
    "可选，代理策略。**不填 = 自动**（本机/内网，以及腾讯云 COS、阿里云、百度、B 站、知乎、CSDN、"
    "小红书、抖音、今日头条、微博、QQ/163 邮箱系、自家 xenotech.studio / kiri-engine.com 等常见国内站直连，"
    "其余走代理）。true = 强制走代理，即使命中直连清单；false = 强制直连。"
    "一般不要传——自动策略已覆盖绝大多数情况；只有在自动策略下取回失败、且你判断是「代理走反了」时，"
    "才显式指定一个方向重试一次。"
)

TOOL_SEARCH_ENGINE = {
    "type": "function",
    "function": {
        "name": "search_engine",
        "description": "使用搜索引擎获取与查询相关的一系列链接。支持并行多查询：queries 为数组，可传多条搜索句（如 [\"A\", \"B\", \"C\"]），一次调用并行执行后合并去重。top_n 和 search_goal 均为可选、默认不传；**默认不做 AI 精选、直接返回全部去重结果（推荐）**，由你自己在后续读页时挑选链接。仅当去重结果过多、且确需 AI 按目标压缩为少数几条时，才传 top_n（正整数）并附带 search_goal。**本工具只出链接、不出正文**，拿到链接后必须再读：**读信息首选 fetch_url_rendered**（浏览器渲染取正文；要摘要传 summarize=true）；只要原始字节 / JSON / HTTP 状态码 / 看网上的图片时用 fetch_url。结果中的 title、desc 不能作为事实依据。选择搜索引擎时：参数名必须为 search_mode（不要用 search_engine）；选 Google 时值必须为 google_serp_api（不要写 google）。不传 search_mode 时默认 tencent-api。",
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

TOOL_FETCH_URL_RENDERED = {
    "type": "function",
    "function": {
        "name": "fetch_url_rendered",
        "description": "**读网页信息的首选工具**：经无头浏览器完整渲染后取正文（静态页也照渲染，不做「先 HTTP 试试」的取巧），因此能拿到 JS 渲染出来的内容。两种产出由 summarize 决定：summarize=false（默认）返回瘦身后的**原文纯文本** pages（每页含 original_char_count、text_plain、truncated、policy_applied 等），适合引用原话、核对措辞、通读；summarize=true 交**概括模型**消化后返回 readings（结构化摘要、与 goal 相关的要点、可延伸阅读的 .links），是二手信息、**不含全文**。超长策略 oversize_policy 默认 flowdoc（上下文内仅首尾摘要，完整原文默认写入当前对话的「Flops草稿区」 `@drafts`，明确传 `flowdoc_parent_id` 时写入指定目录；返回 flowdoc_doc_id 可用 doc_read 慢慢读，如需正式保存可 doc_move 移入正式目录或用后 doc_delete）；head_tail=仅首尾不写 FlowDoc；full=不截断直至硬上限。若只要原始字节 / JSON / HTTP 状态码，或要**看网上的一张图**，改用 fetch_url（裸 HTTP，不过浏览器）。若某条含 error 或读不到有效正文，常见原因是反爬、人机验证、登录墙、超时等**工具侧限制**，**不代表该 URL 虚假**；搜索引擎能返回的链接通常表示页面真实存在，勿把抓取失败当作「假新闻」依据。",
        "parameters": {
            "type": "object",
            "properties": {
                "summarize": {
                    "type": "boolean",
                    "default": False,
                    "description": "false（默认）= 返回瘦身后原文纯文本；true = 交概括模型产出摘要与要点（此时 goal 生效，返回 readings 而非 pages，且**没有全文**）。需要引用原话、核对细节时别开。",
                },
                "goal": {
                    "type": "string",
                    "description": "仅在 summarize=true 时生效：要概括模型重点查找什么（如用户问题的要点）。不传则概括该页主要内容。**开 summarize 时请把 summarize、goal 写在 items 之前**，便于流式展示。",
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
                    "description": "待读 URL 列表（多 URL 同一调用内并行）；每项含 url（必填）、可选 title；单页时 items: [{\"url\": \"https://...\"}]。延伸阅读：从上一轮 readings[某URL].links 取项作为本轮 items。",
                },
                "oversize_policy": {
                    "type": "string",
                    "enum": ["head_tail", "flowdoc", "full"],
                    "default": "flowdoc",
                    "description": "summarize=false 时生效：瘦身后正文超过 max_text_chars 阈值的处理方式；默认 flowdoc（上下文内首尾摘要 + 全文写入 FlowDoc 供 doc_read 慢读）。head_tail：仅保留开头 head_keep_chars + 结尾 tail_keep_chars（中间省略），不写 FlowDoc；full：尽量不截断，直至 max_full_chars 硬上限。未超阈值时直接返回全文于 text_plain。",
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
                    "description": "oversize_policy=flowdoc 且需新建文档时，文档父节点 id；省略或空字符串或 \"@drafts\" 时自动归入当前对话的「Flops草稿区」（/tmp/session-drafts-<sessionid>/），绝不静默回退到用户根目录；明确传入其他文件夹/文档 id 时尊重指定目的地。",
                },
                "use_proxy": {
                    "type": "boolean",
                    "description": _USE_PROXY_PARAM_DESC,
                },
            },
            "required": ["items"],
        },
    },
}

TOOL_FETCH_URL = {
    "type": "function",
    "function": {
        "name": "fetch_url",
        "description": "裸 HTTP GET 原语：**不过浏览器、不过概括模型**，把 URL 的真实响应原样带回来。适用场景：读 JSON / API / RSS / robots.txt / raw.githubusercontent 之类的原始文本；只想确认 HTTP 状态码或最终重定向地址；**看网上的一张图片**——image/* 会由服务端降采样后转存，图像内容直接进入你下一轮的视觉输入，你就能真的「看见」它。返回：文本类给 status_code / final_url / content_type / body_text（超长自动首尾折叠并置 truncated）/ byte_len；图片给 kind=\"image\" 与图片元信息；其他二进制给 unsupported_for_inline=true 的**终态**（不是失败、重试无用，需落盘请用 local_url_to_workspace_file 等下载类工具）；4xx/5xx 原样透传（附 http_error=true），404 就是 404，不必反复重试。**要读网页里的信息、想看渲染后的正文，请用 fetch_url_rendered**——本工具拿到的是未经 JS 渲染的原始响应，现代网页常常只有一个空壳。本工具只做 GET，不支持自定义 method / 请求头 / 请求体。",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "要取回的 URL（单条）。结果字段平铺在返回值顶层。"},
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选，批量并行取回多条 URL。传了 urls 时结果在 results（键为 URL），不再平铺。",
                },
                "timeout": {"type": "number", "description": "可选，单条请求超时秒数（默认 25，上限 120）。"},
                "use_proxy": {
                    "type": "boolean",
                    "description": _USE_PROXY_PARAM_DESC,
                },
            },
        },
    },
}
