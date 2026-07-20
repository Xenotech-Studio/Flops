# 搜索引擎与读页面工具包：多引擎搜索 + 有目标阅读
from .engine_crawler import web_search, web_search_google, extract_search_results_via_llm
from .tools import (
    read_page_raw_handler,
    read_page_subagent_handler,
    multi_web_search_handler,
    web_search_handler,
    TOOL_SEARCH_ENGINE,
    TOOL_READ_PAGE_SUBAGENT,
    TOOL_READ_PAGE_RAW,
)

# 兼容旧 import 名
goal_reading_handler = read_page_subagent_handler
fetch_pages_plain_text_handler = read_page_raw_handler

__all__ = [
    "web_search",
    "web_search_google",
    "web_search_handler",
    "multi_web_search_handler",
    "read_page_subagent_handler",
    "read_page_raw_handler",
    "goal_reading_handler",
    "fetch_pages_plain_text_handler",
    "extract_search_results_via_llm",
    "TOOL_SEARCH_ENGINE",
    "TOOL_READ_PAGE_SUBAGENT",
    "TOOL_READ_PAGE_RAW",
]
