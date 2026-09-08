# 搜索引擎与读页面工具包：多引擎搜索 + 裸 HTTP 取回 + 渲染读页（可选概括）
from .engine_crawler import web_search, web_search_google, extract_search_results_via_llm
from .tools import (
    fetch_url_handler,
    fetch_url_rendered_handler,
    multi_web_search_handler,
    web_search_handler,
    TOOL_SEARCH_ENGINE,
    TOOL_FETCH_URL,
    TOOL_FETCH_URL_RENDERED,
)

__all__ = [
    "web_search",
    "web_search_google",
    "web_search_handler",
    "multi_web_search_handler",
    "fetch_url_handler",
    "fetch_url_rendered_handler",
    "extract_search_results_via_llm",
    "TOOL_SEARCH_ENGINE",
    "TOOL_FETCH_URL",
    "TOOL_FETCH_URL_RENDERED",
]
