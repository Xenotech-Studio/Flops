"""
SerpAPI 封装：多引擎（Google、Bing、DuckDuckGo 等）SERP 数据。
与 multi_web_search_handler 返回格式一致：{"success": True, "results": [{"title", "url", "desc"}, ...]}。
API Key 来源：传入参数 → config.SERPAPI_API_KEY → 环境变量 SERPAPI_API_KEY。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, cast

from common.proxy_config import get_proxy_url

logger = logging.getLogger(__name__)

# 摘要截断
_DESC_MAX = 200


def _truncate_desc(s: str, max_len: int = _DESC_MAX) -> str:
    s = (s or "").strip()
    if len(s) <= max_len:
        return s
    return s[:max_len] + "…"


def serpapi_web_search(
    queries: list[str],
    *,
    results_per_query: int = 10,
    engine: str = "google",
    api_key: str | None = None,
) -> dict[str, Any]:
    """
    调用 SerpAPI，多查询依次请求，合并去重。
    engine: google | bing | duckduckgo 等（SerpAPI 支持的引擎）。
    返回与 multi_web_search_handler 一致：{"success": True, "results": [{"title", "url", "desc"}, ...]} 或 {"success": False, "error": "..."}。
    """
    key = (api_key or "").strip()
    if not key:
        try:
            import config as _config  # type: ignore
            key = (getattr(_config, "SERPAPI_API_KEY", "") or "").strip()
        except Exception:
            pass
    if not key:
        import os
        key = (os.environ.get("SERPAPI_API_KEY") or "").strip()
    if not key:
        return {"success": False, "error": "未配置 SerpAPI Key（config.SERPAPI_API_KEY 或环境变量 SERPAPI_API_KEY）"}

    q_list = [str(q).strip() for q in (queries or []) if str(q).strip()]
    if not q_list:
        return {"success": False, "error": "queries 不能为空"}

    results_per_query = max(1, min(50, int(results_per_query)))
    engine = (engine or "google").strip().lower()

    try:
        import httpx
    except ImportError:
        return {"success": False, "error": "未安装 httpx，请执行: pip install httpx"}

    base = "https://serpapi.com/search"
    all_results: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    results_by_query: dict[str, list[dict[str, Any]]] = {}

    for query in q_list:
        params = {
            "engine": engine,
            "q": query,
            "api_key": key,
            "num": min(results_per_query, 100),
        }
        try:
            # 强制走代理，且不读 env（确定行为，不靠泄漏的 env 碰运气）
            r = httpx.get(base, params=params, timeout=30, proxy=get_proxy_url(), trust_env=False)
            r.raise_for_status()
            data: Dict[str, Any] = r.json()
        except httpx.HTTPStatusError as e:
            logger.warning("SerpAPI HTTP 错误 query=%s: %s", query[:50], e)
            results_by_query[query] = []
            continue
        except Exception as e:
            logger.warning("SerpAPI 请求失败 query=%s: %s", query[:50], e)
            results_by_query[query] = []
            continue

        err = data.get("error")
        if err:
            return {"success": False, "error": "SerpAPI: %s" % (err if isinstance(err, str) else str(data))}

        organic: List[Any] = data.get("organic_results") or []
        direct: list[dict[str, Any]] = []
        for item in organic:
            if not isinstance(item, dict):
                continue
            item = cast(Dict[str, Any], item)
            url = (item.get("link") or item.get("url") or "").strip()
            if not url:
                continue
            title = (item.get("title") or "").strip()
            snippet = (item.get("snippet") or item.get("description") or "").strip()
            row = {"title": title or "(无标题)", "url": url, "desc": _truncate_desc(snippet)}
            direct.append(row)
            if url not in seen_urls:
                seen_urls.add(url)
                all_results.append(row)
            if len(direct) >= results_per_query:
                break
        results_by_query[query] = direct
        if len(all_results) >= len(q_list) * results_per_query * 2:
            break

    return {"success": True, "results": all_results, "results_by_query": results_by_query}
