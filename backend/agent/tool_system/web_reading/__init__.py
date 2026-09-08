# 有目标阅读：抓取网页、阅读向瘦身、按目标产出概括与 takeaway；另有纯文本抓取供 Agent 阅读原文
from .goal_reading import (
    fetch_pages_plain_text_parallel,
    read_page_with_goal,
    read_pages_with_goal_parallel,
    slim_page_for_reading,
    strip_residual_html_to_plain_text,
)

__all__ = [
    "read_page_with_goal",
    "read_pages_with_goal_parallel",
    "slim_page_for_reading",
    "fetch_pages_plain_text_parallel",
    "strip_residual_html_to_plain_text",
]
