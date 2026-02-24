# 信息检索工具包：网络搜索 + 有目标阅读
from .google_search import web_search, web_search_google, extract_search_results_via_llm
from .tools import web_search_handler, multi_web_search_handler, goal_reading_handler

__all__ = [
    "web_search",
    "web_search_google",
    "web_search_handler",
    "multi_web_search_handler",
    "goal_reading_handler",
    "extract_search_results_via_llm",
]
