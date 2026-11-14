"""
多引擎爬虫式搜索（任意搜索引擎结果页抓取）

从搜索词打开指定搜索引擎结果页，用 Playwright 或 HTTP 取回 HTML，在 Python 端解析并压缩，
不向页面注入任何脚本，避免被站点拦截。支持：google, baidu, bilibili, duckduckgo。
"""

from __future__ import annotations

from agent.llm_system.auxiliary_model import auxiliary_completion, temperature_kwargs

import asyncio
import json
import logging
import os
import re
import sys
import time
import urllib.parse
from typing import TYPE_CHECKING, Any, Dict, cast

from typing_extensions import override

from agent.llm_system.proxy_config import (
    get_playwright_proxy,  # pyright: ignore[reportUnknownVariableType] —— proxy_config.py 返回裸 dict，跨目录不在本次改动范围
    get_proxy_url,
    llm_proxy_env_for_model,
)

if TYPE_CHECKING:
    from litellm import Choices, CustomStreamWrapper, ModelResponse
from agent.usage_system.metering import parse_usage_from_chunk_or_response, report_llm_usage, stream_extra_kwargs_for_usage

# 进程外浏览器服务：搜索结果页改由独立 worker 子进程渲染，不再在本（多线程）进程内启动
# Playwright（避免 fork 多线程进程导致的死锁）。详见 backend/tools/browser_service。
try:
    from agent.tools.browser_service.client import get_client as _get_browser_client
except Exception:
    _get_browser_client = None

logger = logging.getLogger(__name__)

# 扁平 DOM 节点：{"d": depth, "tag": str, "text": str, "href"?: str}
_Node = dict[str, Any]


def _log_stage(name: str, sec: float) -> None:
    """各阶段耗时：打印到 stderr 并写 logger，便于追踪。"""
    msg = "[搜索耗时] %s: %.2f s" % (name, sec)
    logger.info(msg)
    print(msg, file=sys.stderr)


# 千问抽取：模型 ID 与 OpenRouter API Key（读环境变量 LITELLM_OPENROUTER_API_KEY，由 config.py 在启动时注入）
# 实测同条件下 LLM 阶段耗时：Gemini Flash 17s < qwen-plus 27s < gpt-4o-mini 39s < Claude Haiku 59s
SEARCH_EXTRACT_LLM_MODEL = "openrouter/google/gemini-2.0-flash-001"
# SEARCH_EXTRACT_LLM_MODEL = "openrouter/qwen/qwen-plus"
# SEARCH_EXTRACT_LLM_MODEL = "openrouter/openai/gpt-4o-mini"
_SEARCH_EXTRACT_OPENROUTER_API_KEY = ""
_SEARCH_EXTRACT_MAX_HTML_CHARS = 120000  # 超长 HTML 截断，避免超上下文

# 持久化浏览器配置目录：Cookie/会话保留，验证一次后后续运行可复用（减少人机校验）
_BROWSER_USER_DATA_DIR = os.path.expanduser(os.getenv("FLOPS_SEARCH_BROWSER_PROFILE", "~/.cache/flops-google-search"))

# 各引擎站点 origin，用于将相对/协议相对 URL 补全为绝对 URL
_ENGINE_ORIGINS: dict[str, str] = {
    "google": "https://www.google.com",
    "baidu": "https://www.baidu.com",
    "bilibili": "https://www.bilibili.com",
    "duckduckgo": "https://html.duckduckgo.com",
}

# 搜索引擎：base URL（不含查询）、查询参数名、分页方式（pageno 从 1 起）
# 分页：start = (p-1)*10 | first = (p-1)*10+1 | pn = (p-1)*10 | page = p | ddg: s=(p-1)*30, dc=(p-1)*30+1
_SEARCH_ENGINES: dict[str, dict[str, Any]] = {
    "google": {
        "base": "https://www.google.com/search",
        "query_param": "q",
        "pagination": "start",  # start=0,10,20,...
    },
    "baidu": {
        "base": "https://www.baidu.com/s",
        "query_param": "wd",
        "pagination": "pn",  # pn=0,10,20,...
    },
    "bilibili": {
        "base": "https://search.bilibili.com/all",
        "query_param": "keyword",
        "pagination": "page",  # page=1,2,3,...
    },
    "duckduckgo": {
        "base": "https://html.duckduckgo.com/html",
        "query_param": "q",
        "pagination": "ddg",  # s=(p-1)*30, dc=(p-1)*30+1，第 1 页可不带
    },
}


def _build_search_url(engine: str, query: str, pageno: int) -> str:
    """根据引擎与页码构建搜索 URL。pageno 从 1 起。"""
    cfg = _SEARCH_ENGINES.get(engine) or _SEARCH_ENGINES["google"]
    base = cfg["base"]
    qparam = cfg["query_param"]
    encoded = urllib.parse.quote_plus(query)
    parts = [f"{base}?{qparam}={encoded}"]
    if cfg.get("extra_params"):
        parts.append(cfg["extra_params"])
    pag = cfg.get("pagination", "start")
    if pageno > 1:
        if pag == "start":
            parts.append(f"start={(pageno - 1) * 10}")
        elif pag == "first":
            parts.append(f"first={(pageno - 1) * 10 + 1}")
        elif pag == "pn":
            parts.append(f"pn={(pageno - 1) * 10}")
        elif pag == "page":
            parts.append(f"page={pageno}")
        elif pag == "ddg":
            parts.append(f"s={(pageno - 1) * 30}")
            parts.append(f"dc={(pageno - 1) * 30 + 1}")
    return "&".join(parts)


# HTTP 抓取搜索页（不依赖浏览器）：百度/部分引擎可走此路
_HTTP_SEARCH_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_HTTP_SEARCH_TIMEOUT_SEC = 20


def _fetch_search_page_http(engine: str, query: str, pageno: int) -> tuple[str, str]:
    """用 httpx 拉取搜索页 HTML（不依赖 Playwright）。返回 (html, url)。失败返回 ("", url)。"""
    url = _build_search_url(engine, query, pageno)
    try:
        import httpx
    except ImportError:
        logger.warning("未安装 httpx，无法使用 HTTP 搜索路径")
        return "", url
    proxy = get_proxy_url(engine=engine)
    try:
        r = httpx.get(
            url,
            timeout=_HTTP_SEARCH_TIMEOUT_SEC,
            follow_redirects=True,
            headers={"User-Agent": _HTTP_SEARCH_USER_AGENT},
            proxy=proxy,
            trust_env=False,  # 只认按 engine 决定的显式 proxy；百度/B站 proxy=None 即强制直连，不被泄漏 env 误代理
        )
        r.raise_for_status()
        return r.text, url
    except Exception as e:
        logger.warning("HTTP 抓取搜索页失败 %s: %s", url[:80], e)
        return "", url


async def _fetch_multi_queries_http_async(
    queries: list[str],
    num_pages: int,
    engine: str,
) -> list[tuple[int, int, str, str, str]]:
    """并行 HTTP 抓取多查询多页，返回与 _fetch_multi_queries_single_browser_async 相同结构。"""
    slot_tasks: list[tuple[int, int, str, str]] = []
    for qi in range(len(queries)):
        for pageno in range(1, num_pages + 1):
            slot_tasks.append((qi, pageno, queries[qi], engine))
    raw: list[tuple[str, str] | BaseException] = await asyncio.gather(
        *[
            asyncio.to_thread(_fetch_search_page_http, e, q, p)
            for _qi, p, q, e in slot_tasks
        ],
        return_exceptions=True,
    )
    out: list[tuple[int, int, str, str, str]] = []
    for i, (qi, pageno, query, eng) in enumerate(slot_tasks):
        url = _build_search_url(eng, query, pageno)
        item = raw[i]
        if isinstance(item, BaseException):
            out.append((qi, pageno, query, "", url))
        else:
            html, final_url = item
            out.append((qi, pageno, query, html or "", final_url or url))
    return out


# 压缩参数（仅在 Python 端使用）
_MAX_DEPTH = 10
_MAX_NODES = 280
_MAX_TEXT_LEN = 200
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "path", "head"})

# 明显噪音：脚本/CSS 特征或顶部/底部导航文案，整段匹配或开头匹配即丢弃
_NOISE_PATTERNS = (
    "(function()",
    "}).call(this)",
    "var ",
    "const ",
    "document.",
    "window.",
    "display:none",
    "position:",
    "transition:",
    "z-index:",
    "@keyframes",
    "cursor:",
    "html {",
    ".os-s {",
    "Skip to main content",
    "Accessibility",
    "Press",
    "to jump to the search box",
    "Quick Settings",
    "Sign in",
    "Filters and Topics",
    "Page Navigation",
    "Footer Links",
    "Google apps",
    "Please click",
    "if you are not redirected",
    "Choose what you're giving feedback",
    "Delete",
    "See more",
    "Report inappropriate",
    "Update location",
    "Can't update your location",
    "Updating location",
    "Search Results",
    "Ctrl+Shift+X to select",
    " - Google Search",
    "Enhance your search experience",
    "quick verification",
    "The photos you provided may be used to improve Bing",
    "Try Visual Search",
    "Drag one or more images here",
    "Drop images here to start your search",
    "To use Visual Search, enable the camera",
    "Open links in new tab",
    "Content was generated with AI",
    "Skip to content",
    "百度一下",
    "按图片搜索",
    "文心助手",
    "尝试使用快捷输入",
    "去AI搜索",
    "相关搜索",
    "换一换",
    "热搜榜",
    "民生榜",
    "财经榜",
    "百度为您找到以下结果",
    "站点内检索",
    "大家还在搜",
    "播报暂停",
    "热门游戏推荐",
    "更多产品",
    "点我去文心助手",
    "复杂问题文心助手回答更优",
)
# 短文案若完全等于其一则丢弃（避免页码、符号、筛选等占行）
_NOISE_EXACT = frozenset({
    "/", "·", "—", "-", "Next", "Go", "From", "To", "All results", "Verbatim",
    "Advanced Search", "Tools", "Any time", "View all", "Feedback", "More",
    "Past hour", "Past 24 hours", "Past week", "Past month", "Past year",
    "Custom range...", "Custom date range", "Translate this page", "Read more",
    "here", "Help", "Send feedback", "Privacy", "Terms", "Learn more",
    "AI Mode", "All", "Images", "Videos", "Shopping", "News", "Short videos",
    "Forums", "Books", "Web", "Maps", "Previous",
    "Los Angeles, California", "From your IP address",
    "Verify", "Rewards",
    "网页", "图片", "资讯", "笔记", "文库", "登录", "设置", "更多>",
    "时间不限",
})

# 链接 href 含以下任一则整条丢弃（同站导航/登录/页脚/分页）
_NOISE_HREF_SUBSTRINGS = (
    "enablejs",
    "webhp",
    "google.com/sorry",
    "servicelogin",
    "support.google.com",
    "policies.google.com",
    "intl/en/about",
    "intl/en/about/products",
    "maps.google.com/maps",
    "output=search",
    "passport.baidu",
    "voice.baidu",
    "top.baidu.com",
    "chat.baidu.com",
    "gaoji/preferences",
    "baidu.com/more",
    "right_fyb_pchot",
    "news.baidu.com",
    "hao123.com",
    "map.baidu.com",
    "v.baidu.com",
    "tieba.baidu.com",
    "xueshu.baidu.com",
    "image.baidu.com",
)


def _is_noise_href(href: str) -> bool:
    if not href or not href.strip():
        return False
    norm = href.lower().strip()
    if norm == "#" or (norm.startswith("#") and "?" not in norm and len(norm) < 15):
        return True
    for s in _NOISE_HREF_SUBSTRINGS:
        if s in norm:
            return True
    # 同站搜索链接一律丢弃：tab、时间筛选、分页、People also search for（均带 sca_esv）
    if ("google.com/search" in norm or "/search?" in norm) and "sca_esv=" in norm:
        return True
    if "google.com/search" in norm or "/search?" in norm:
        if "udm=" in norm or "tbm=" in norm or "source=lnms" in norm or "source=lnt" in norm:
            return True
        if "ei=" in norm and "start=" in norm and "sa=n" in norm:
            return True
    return False


def _is_noise_text(text: str) -> bool:
    if not text or not text.strip():
        return True
    t = text.strip()
    if len(t) <= 1:
        return True
    if t in _NOISE_EXACT:
        return True
    if len(t) <= 5 and t.isdigit():
        return True
    lower = t.lower()
    for p in _NOISE_PATTERNS:
        if p in lower or lower.startswith(p.lower()):
            return True
    # 像一整段 JS/CSS
    if ("{" in t and "}" in t) or ("function" in lower and "(" in t):
        return True
    return False


def _is_watch_later_text(text: str) -> bool:
    """B 站等：链接文案是否为「稍后再看」+ 时长/播放量，而非视频标题。"""
    if not text or len(text) > 80:
        return False
    t = text.strip()
    if not t.startswith("稍后再看"):
        return False
    # "稍后再看 02:35" 或 "稍后再看 3.6万 01:49" 等
    rest = t[4:].strip()
    return len(rest) <= 30 and (not rest or rest[0].isdigit() or "万" in rest or ":" in rest)


def _filter_and_dedupe_nodes(nodes: list[_Node]) -> list[_Node]:
    """去掉噪音节点、按 href/重复文案去重，并截断到 _MAX_NODES。同一 href 多条时优先保留「像标题」的文案（如 B 站保留标题链接、丢弃「稍后再看」链接）。"""
    out: list[_Node] = []
    href_to_index: dict[str, int] = {}  # href -> index in out
    seen_text_norm: set[str] = set()
    for n in nodes:
        if len(out) >= _MAX_NODES:
            break
        text = (n.get("text") or "").strip()
        href = (n.get("href") or "").strip()
        tag = n.get("tag", "")
        if tag == "#text" and _is_noise_text(text):
            continue
        if text and _is_noise_text(text):
            continue
        if href and _is_noise_href(href):
            continue
        if href and href in href_to_index:
            # 同一 href 已存在：若已存的是「稍后再看」类文案而当前是标题类，则替换
            idx = href_to_index[href]
            existing = out[idx]
            existing_text = (existing.get("text") or "").strip()
            if _is_watch_later_text(existing_text) and not _is_watch_later_text(text) and text:
                out[idx] = n
            continue
        if href:
            href_to_index[href] = len(out)
        if text:
            norm = text[:80].strip()
            if norm in seen_text_norm and not href:
                continue
            seen_text_norm.add(norm)
        out.append(n)
    return out


def _parse_and_walk_html(html: str) -> list[_Node]:
    """
    在 Python 端解析 HTML，得到扁平节点列表 [{d, tag, text, href?}, ...]。
    不注入任何脚本。统一用简易流式解析，保证链接与正文都能抓到；BS4 易受 DOM 结构影响导致漏抓。
    """
    return _parse_and_walk_fallback(html)


def _parse_and_walk_fallback(html: str) -> list[_Node]:
    """无 bs4 时的简易 fallback：只抽 a 与可见文案，结构较平。"""
    from html.parser import HTMLParser

    nodes: list[_Node] = []
    depth = [0]
    stack: list[str] = []

    class Parser(HTMLParser):
        @override
        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            tag = tag.lower()
            if tag in _SKIP_TAGS:
                return
            attrs_dict = dict(attrs)
            if tag == "a":
                href = attrs_dict.get("href") or ""
                if href and len(href) < 500:
                    nodes.append({"d": depth[0], "tag": "a", "text": "", "href": href})
            stack.append(tag)
            depth[0] += 1

        @override
        def handle_endtag(self, tag: str) -> None:
            if stack and stack[-1] == tag.lower():
                stack.pop()
            depth[0] = max(0, depth[0] - 1)

        @override
        def handle_data(self, data: str) -> None:
            t = data.strip()
            if not t or len(t) > _MAX_TEXT_LEN:
                return
            if _is_noise_text(t):
                return
            if len(nodes) >= _MAX_NODES:
                return
            # 若当前在某个 <a> 内，把文案合并到该 <a> 节点，这样按 href 丢弃时文案会一并去掉
            if stack and "a" in stack:
                for i in range(len(nodes) - 1, -1, -1):
                    if nodes[i].get("tag") == "a":
                        old = (nodes[i].get("text") or "").strip()
                        new = (old + " " + t).strip()[:_MAX_TEXT_LEN]
                        nodes[i]["text"] = new
                        return
            nodes.append({"d": depth[0], "tag": "#text", "text": t[:_MAX_TEXT_LEN], "href": ""})

    try:
        p = Parser()
        p.feed(html)
    except Exception:
        pass
    return nodes[:_MAX_NODES]


# 检测到 /sorry 验证页时，等待用户手动完成的超时（秒）
_SORRY_PAGE_WAIT_TIMEOUT_SEC = 120

def _escape_html(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _nodes_to_simple_html(nodes: list[_Node]) -> str:
    """
    将扁平节点列表（含 d=depth）转成仅含 DOM 结构的简化 HTML 源码。
    只保留标签、href（若有）和文本内容，无 style/script，便于在命令行查看或存为 .html。
    """
    if not nodes:
        return "<body></body>"
    out: list[str] = []
    stack: list[tuple[int, str]] = []  # (depth, tag) 未闭合的标签

    for i, n in enumerate(nodes):
        d = n.get("d", 0)
        tag = (n.get("tag") or "?").lower()
        if tag == "#text":
            text = (n.get("text") or "").strip()
            if text and stack:
                out.append(_escape_html(text))
            continue
        if tag not in ("a", "div", "span", "p", "h1", "h2", "h3", "ul", "li", "section", "article", "nav", "header", "footer", "main"):
            tag = "span"

        while stack and stack[-1][0] >= d:
            out.append(f"</{stack.pop()[1]}>")

        attrs = ""
        if tag == "a":
            href = (n.get("href") or "").strip()
            if href and len(href) < 600:
                attrs = f' href="{_escape_html(href)}"'
        text = (n.get("text") or "").strip()
        text_esc = _escape_html(text) if text else ""

        next_d = nodes[i + 1].get("d", 0) if i + 1 < len(nodes) else -1
        if next_d > d:
            out.append(f"<{tag}{attrs}>{text_esc}")
            stack.append((d, tag))
        else:
            out.append(f"<{tag}{attrs}>{text_esc}</{tag}>")

    while stack:
        out.append(f"</{stack.pop()[1]}>")

    return "<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\"/><title>Search result</title></head><body>\n" + "".join(out) + "\n</body></html>"


def _flat_to_tree_lines(nodes: list[_Node]) -> list[str]:
    """
    将扁平节点列表（含 d=depth）压缩为树形文本行。
    - 合并「父节点文案与子节点重复或包含」的冗余层；
    - 每行：缩进 + tag [+ href] + 文案（若有）。
    """
    if not nodes:
        return []
    lines: list[str] = []
    last_text = ""
    for n in nodes:
        d = n.get("d", 0)
        tag = n.get("tag", "?")
        text = (n.get("text") or "").strip()
        href = n.get("href") or ""
        indent = "  " * d
        if href and len(href) > 80:
            href = href[:77] + "…"
        part = f"{indent}{tag}"
        if href:
            part += f" href={href}"
        if text and text != last_text:
            part += f"  {text}"
            last_text = text
        lines.append(part)
    return lines


def _normalize_result_url(url: str, engine: str) -> str:
    """将协议相对(//)或相对(/)URL 补全为 https 绝对 URL。"""
    u = (url or "").strip()
    if not u:
        return u
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        origin = _ENGINE_ORIGINS.get(engine, "https://www.google.com")
        return origin.rstrip("/") + u
    return u


def _truncate_title(s: str, max_len: int = 20) -> str:
    """标题截断到 max_len 字以内；超长时保留前几字与末尾（中间用…省略），便于保留末尾关键信息。"""
    s = (s or "").strip()
    if len(s) <= max_len:
        return s
    head = 4
    tail = max_len - 1 - head  # 4 + "…" + tail = max_len
    if tail <= 0:
        return s[:max_len]
    return s[:head] + "…" + s[-tail:]


def _ensure_litellm_aiohttp_trust_env() -> None:
    """让 litellm 的 aiohttp handler 读取进程 proxy env（HTTP(S)_PROXY）。
    注意：本函数【不再】写 os.environ —— 代理 env 的设置/还原改由 llm_proxy_env_for_model
    context manager 在每次 litellm 调用（或并行批次）外层 scoped 管理：用完即还原，
    既不再永久泄漏污染同进程其它客户端，又会按 LLM_DIRECT_PREFIXES 让国内模型正确直连。"""
    try:
        import litellm as _lm
        _lm.aiohttp_trust_env = True
    except Exception:
        pass


def _parse_first_json_array(raw_text: str) -> list[Any] | None:
    """从模型返回文本中解析第一个 JSON 数组。支持被 ```json 包裹或裸数组。"""
    text = (raw_text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    code_match = re.search(r"```(?:json)?\s*(\[\s*\{.*?\}\s*\])\s*```", text, flags=re.DOTALL)
    if code_match:
        try:
            return json.loads(code_match.group(1))
        except json.JSONDecodeError:
            pass
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            pass
    return None


def extract_search_results_via_llm(
    query: str,
    simplified_html: str,
    *,
    engine: str = "google",
    max_results: int = 10,
    list_all: bool = False,
    return_timing: bool = False,
    api_key: str | None = None,
    model: str | None = None,
    logical_model_id: str | None = None,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], float, float]:
    """
    使用 LLM 阅读简化 HTML，抽取与搜索目标相关的搜索引擎结果列表，返回结构化 JSON。
    每项包含 title、url、desc。api_key/model 不传时使用环境变量与模块默认（本地/脚本）；云端由调用方传入用户配置。

    Args:
        max_results: 最多抽取几条结果（list_all=False 时按关联度取前 N）；list_all=True 时仅作安全上限。
        list_all: True 时要求 LLM 列出能识别出的全部条目、不要求条数，避免为凑数编造。
        return_timing: True 时使用流式调用并返回 (results, time_to_first_s, time_to_complete_s)。
        api_key: 可选，OpenRouter API Key；不传则读 LITELLM_OPENROUTER_API_KEY 或模块默认。
        model: 可选，模型 ID；不传则用 SEARCH_EXTRACT_LLM_MODEL。
    """
    api_key = (api_key or os.getenv("LITELLM_OPENROUTER_API_KEY") or _SEARCH_EXTRACT_OPENROUTER_API_KEY or "").strip()
    model = (model or SEARCH_EXTRACT_LLM_MODEL or "").strip()
    if not api_key:
        logger.warning("OpenRouter API Key 未设置，跳过 LLM 抽取")
        return []

    html_for_llm = simplified_html
    if len(html_for_llm) > _SEARCH_EXTRACT_MAX_HTML_CHARS:
        html_for_llm = html_for_llm[:_SEARCH_EXTRACT_MAX_HTML_CHARS] + "\n...(已截断)"

    # 仅调试时打印（大量 stderr 会拖慢流程）
    if os.environ.get("FLOPS_SEARCH_DEBUG_HTML", "").strip().lower() in ("1", "true", "yes"):
        _debug_print_len = 25000
        print(f"\n--- 发给千问的简化 HTML（共 {len(html_for_llm)} 字符） ---", file=sys.stderr)
        print(html_for_llm[:_debug_print_len], file=sys.stderr)
        if len(html_for_llm) > _debug_print_len:
            print(f"\n... (后续省略 {len(html_for_llm) - _debug_print_len} 字符) ---\n", file=sys.stderr)
        else:
            print("---\n", file=sys.stderr)

    n = max(1, min(50, int(max_results)))
    if list_all:
        system_prompt = """你是一个搜索引擎结果解析器。你会收到一段来自搜索引擎结果页的、经过爬取并简单删减后的 HTML（无脚本、无样式，仅保留链接和文本结构）。

要求：
1. 数量：请把你能从 HTML 中识别出的**所有**搜索结果条目都列出来，有多少列多少，按出现顺序或与搜索目标关联度排列。不要凑数、不要编造；识别不出或不确定的条目不要输出。
2. 准确：每条结果的 title、url、desc 必须与该条在页面中的真实内容严格对应。url 必须来自该条对应的 <a href="...">，且必须是完整的绝对地址（以 https:// 或 http:// 开头）。若 HTML 里是相对路径（以 / 或 // 开头），请根据当前搜索引擎站点补全为完整 URL。不要编造、不要合并不同条目。title 限20字以内，若末尾有关键信息则省略中间部分（用…表示）；desc 为摘要/副文案的**20字以内**有效信息，无则填空字符串。

需忽略的内容（不要放入结果）：
- 站内导航（首页、新闻、视频、贴吧、文库等入口）
- 相关搜索/大家还在搜/推荐词
- 分页链接（上一页、下一页、页码）
- 广告、热门推荐、热搜榜、民生榜等与本次搜索无关的区块
- 帮助、举报、设置、登录等页脚链接

请仅输出一个 JSON 数组，不要任何其他解释或 markdown。数组中每个元素必须且仅包含三个字符串字段：title、url、desc。"""
        user_prompt = f"""搜索目标（用户输入的查询）：{query}
搜索引擎：{engine}

以下为简化后的结果页 HTML。请列出其中你能识别出的**全部**搜索结果条目，输出 JSON 数组，每项含 title（限20字以内，末尾关键信息可保留、中间省略）、url、desc（限20字以内）。有多少列多少，不要编造。

HTML：
{html_for_llm}"""
    else:
        system_prompt = f"""你是一个搜索引擎结果解析器。你会收到一段来自搜索引擎结果页的、经过爬取并简单删减后的 HTML（无脚本、无样式，仅保留链接和文本结构）。

要求：
1. 数量：从 HTML 中筛选出与「搜索目标」关联度最高的 {n} 条搜索结果，只输出这 {n} 条，按关联度从高到低排列。不足 {n} 条则全部输出。
2. 准确：每条结果的 title、url、desc 必须与该条在页面中的真实内容严格对应。url 必须来自该条对应的 <a href="...">，且必须是完整的绝对地址（以 https:// 或 http:// 开头）。若 HTML 里是相对路径（以 / 或 // 开头），请根据当前搜索引擎站点补全为完整 URL（例如 //www.bilibili.com/video/xxx 应输出 https://www.bilibili.com/video/xxx）。不要编造、不要合并不同条目。title 限20字以内，若末尾有关键信息则省略中间部分（用…表示）；desc 为摘要/副文案的**20字以内**有效信息，无则填空字符串。

需忽略的内容（不要放入结果）：
- 站内导航（首页、新闻、视频、贴吧、文库等入口）
- 相关搜索/大家还在搜/推荐词
- 分页链接（上一页、下一页、页码）
- 广告、热门推荐、热搜榜、民生榜等与本次搜索无关的区块
- 帮助、举报、设置、登录等页脚链接

请仅输出一个 JSON 数组，不要任何其他解释或 markdown。数组中每个元素必须且仅包含三个字符串字段：title、url、desc。"""

        user_prompt = f"""搜索目标（用户输入的查询）：{query}
搜索引擎：{engine}

以下为简化后的结果页 HTML。请从中找出与上述搜索目标关联度最高的 {n} 条搜索结果，按关联度从高到低输出 JSON 数组，每项含 title（限20字以内，末尾关键可保留、中间省略）、url、desc（限20字以内，不足 {n} 条则全部输出）。

HTML：
{html_for_llm}"""

    # 各平台特殊提示：百度强调忽略无关信息，B 站强调视频标题/UP/时间
    _engine_hints: dict[str, str] = {
        "baidu": """
【百度】重点：严格忽略与搜索无关的内容——站内导航（新闻、hao123、地图、视频、贴吧、学术、图片）、热搜榜/民生榜/财经榜、相关搜索/大家还在搜、热门游戏推荐、分页、帮助/举报/企业推广等。只保留真正的搜索结果条目（标题+链接+摘要）。""",
        "bilibili": """
【哔哩哔哩】结果多为视频。每条：title 限20字以内（可省略中间保留末尾）；url 填该视频页的完整链接；desc 限20字以内，可填 UP 主名、发布时间等（如「UP：xxx 2024-01-15」）。""",
        "duckduckgo": """
【DuckDuckGo】结果页为 HTML 版，每条通常含标题、链接、摘要；忽略 Next/Previous 分页、侧边栏等非结果条目。""",
    }
    engine_hint = _engine_hints.get(engine.strip().lower(), "")
    if engine_hint:
        system_prompt = system_prompt.rstrip() + "\n" + engine_hint.strip() + "\n"

    t_start = time.perf_counter()
    content = ""
    t_first: float | None = None
    t_end: float | None = None

    _ensure_litellm_aiohttp_trust_env()
    _lid = (logical_model_id or model or "").strip()
    try:
        with llm_proxy_env_for_model(_lid):  # scoped 设/还原 proxy env，按模型决定走不走代理
            import litellm
            if return_timing:
                _stream_ex = stream_extra_kwargs_for_usage(_lid)
                stream = cast(
                    "CustomStreamWrapper",
                    litellm.completion(  # pyright: ignore[reportUnknownMemberType]
                        model=model,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        **temperature_kwargs(model, 0),
                        api_key=api_key,
                        stream=True,
                        **_stream_ex,
                    ),
                )
                last_u = None
                for chunk in stream:
                    _pu = parse_usage_from_chunk_or_response(chunk)
                    if _pu:
                        last_u = _pu
                    if t_first is None:
                        t_first = time.perf_counter() - t_start
                    if getattr(chunk, "choices", None) and chunk.choices:
                        delta = getattr(chunk.choices[0], "delta", None)
                        if delta and getattr(delta, "content", None):
                            content += delta.content or ""
                t_end = time.perf_counter() - t_start
                if _lid and last_u:
                    report_llm_usage(_lid, last_u)
            else:
                _stream_ex = stream_extra_kwargs_for_usage(_lid)
                response = cast(
                    "ModelResponse",
                    litellm.completion(  # pyright: ignore[reportUnknownMemberType]
                        model=model,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        **temperature_kwargs(model, 0),
                        api_key=api_key,
                        **_stream_ex,
                    ),
                )
                if _lid:
                    _u = parse_usage_from_chunk_or_response(response)
                    report_llm_usage(_lid, _u)
                if getattr(response, "choices", None) and response.choices:
                    ch0 = cast("Choices", response.choices[0])
                    content = getattr(ch0.message, "content", None) or ""
    except Exception as e:
        logger.warning("LLM 抽取搜索结果失败: %s", e)
        return [] if not return_timing else ([], 0.0, 0.0)

    arr = _parse_first_json_array(content)
    if not isinstance(arr, list):
        return [] if not return_timing else ([], t_first or 0.0, t_end or 0.0)

    out: list[dict[str, Any]] = []
    for item in arr:
        if not isinstance(item, dict):
            continue
        item = cast(Dict[str, Any], item)
        title = item.get("title")
        url = item.get("url")
        desc = item.get("desc")
        if title is None and url is None:
            continue
        title_str = (str(title).strip() if title is not None else "").strip()
        url_str = str(url).strip() if url is not None else ""
        url_str = _normalize_result_url(url_str, engine)
        if list_all and (not url_str or not title_str):
            continue
        out.append({
            "title": _truncate_title(title_str),
            "url": url_str,
            "desc": str(desc).strip() if desc is not None else "",
        })
    if list_all:
        out = out[: max(1, min(100, int(max_results)))]
    else:
        out = out[:n]
    if return_timing:
        return (out, t_first or 0.0, t_end or 0.0)
    return out


async def _extract_one_topic_streaming_async(
    query_idx: int,
    query: str,
    tree: str,
    engine: str,
    n_per_topic: int,
    api_key: str,
    model: str,
    logical_model_id: str | None = None,
) -> tuple[int, str, str, list[dict[str, Any]], float, float]:
    """
    单话题异步流式 LLM 抽取：与 extract_search_results_via_llm(list_all=False) 同逻辑，
    使用 litellm.acompletion(stream=True) 避免多线程下 fd 冲突。返回 (query_idx, query, tree, results, t_first, t_complete)。
    """
    n = max(1, min(50, int(n_per_topic)))
    html_for_llm = tree
    if len(html_for_llm) > _SEARCH_EXTRACT_MAX_HTML_CHARS:
        html_for_llm = html_for_llm[:_SEARCH_EXTRACT_MAX_HTML_CHARS] + "\n...(已截断)"

    system_prompt = f"""你是一个搜索引擎结果解析器。你会收到一段来自搜索引擎结果页的、经过爬取并简单删减后的 HTML（无脚本、无样式，仅保留链接和文本结构）。

要求：
1. 数量：从 HTML 中筛选出与「搜索目标」关联度最高的 {n} 条搜索结果，只输出这 {n} 条，按关联度从高到低排列。不足 {n} 条则全部输出。
2. 准确：每条结果的 title、url、desc 必须与该条在页面中的真实内容严格对应。url 必须来自该条对应的 <a href="...">，且必须是完整的绝对地址（以 https:// 或 http:// 开头）。若 HTML 里是相对路径（以 / 或 // 开头），请根据当前搜索引擎站点补全为完整 URL（例如 //www.bilibili.com/video/xxx 应输出 https://www.bilibili.com/video/xxx）。不要编造、不要合并不同条目。title 限20字以内，若末尾有关键信息则省略中间部分（用…表示）；desc 为摘要/副文案的**20字以内**有效信息，无则填空字符串。

需忽略的内容（不要放入结果）：
- 站内导航（首页、新闻、视频、贴吧、文库等入口）
- 相关搜索/大家还在搜/推荐词
- 分页链接（上一页、下一页、页码）
- 广告、热门推荐、热搜榜、民生榜等与本次搜索无关的区块
- 帮助、举报、设置、登录等页脚链接

请仅输出一个 JSON 数组，不要任何其他解释或 markdown。数组中每个元素必须且仅包含三个字符串字段：title、url、desc。"""

    user_prompt = f"""搜索目标（用户输入的查询）：{query}
搜索引擎：{engine}

以下为简化后的结果页 HTML。请从中找出与上述搜索目标关联度最高的 {n} 条搜索结果，按关联度从高到低输出 JSON 数组，每项含 title（限20字以内，末尾关键可保留、中间省略）、url、desc（限20字以内，不足 {n} 条则全部输出）。

HTML：
{html_for_llm}"""

    _engine_hints: dict[str, str] = {
        "baidu": """
【百度】重点：严格忽略与搜索无关的内容——站内导航（新闻、hao123、地图、视频、贴吧、学术、图片）、热搜榜/民生榜/财经榜、相关搜索/大家还在搜、热门游戏推荐、分页、帮助/举报/企业推广等。只保留真正的搜索结果条目（标题+链接+摘要）。""",
        "bilibili": """
【哔哩哔哩】结果多为视频。每条：title 限20字以内（可省略中间保留末尾）；url 填该视频页的完整链接；desc 限20字以内，可填 UP 主名、发布时间等（如「UP：xxx 2024-01-15」）。""",
        "duckduckgo": """
【DuckDuckGo】结果页为 HTML 版，每条通常含标题、链接、摘要；忽略 Next/Previous 分页、侧边栏等非结果条目。""",
    }
    engine_hint = _engine_hints.get(engine.strip().lower(), "")
    if engine_hint:
        system_prompt = system_prompt.rstrip() + "\n" + engine_hint.strip() + "\n"

    t_start = time.perf_counter()
    content = ""
    t_first: float | None = None

    _lid = (logical_model_id or model or "").strip()
    last_u = None
    # 代理 env 由外层 _run_all_topics_async 的 llm_proxy_env_for_model 批次统一管理：
    # 并行任务都用同一 model，若各自 set/restore 会抢 os.environ，故此处不再单独处理。
    try:
        import litellm
        _kw = dict(stream_extra_kwargs_for_usage(_lid))
        stream = cast(
            "CustomStreamWrapper",
            await litellm.acompletion(  # pyright: ignore[reportUnknownMemberType] —— litellm 桩把 acompletion 标成 Union 返回，stream=True 时运行时恒为 CustomStreamWrapper
                model=model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                **temperature_kwargs(model, 0),
                api_key=api_key,
                stream=True,
                **_kw,
            ),
        )
        async for chunk in stream:
            _pu = parse_usage_from_chunk_or_response(chunk)
            if _pu:
                last_u = _pu
            if t_first is None:
                t_first = time.perf_counter() - t_start
            if getattr(chunk, "choices", None) and chunk.choices:
                delta = getattr(chunk.choices[0], "delta", None)
                if delta and getattr(delta, "content", None):
                    content += delta.content or ""
    except Exception as e:
        logger.warning("多查询单话题 LLM 抽取失败 query_idx=%s: %s", query_idx, e)
        return (query_idx, query, tree, [], 0.0, 0.0)

    if _lid and last_u:
        report_llm_usage(_lid, last_u)

    t_end = time.perf_counter() - t_start
    arr = _parse_first_json_array(content)
    if not isinstance(arr, list):
        if engine == "duckduckgo" and os.environ.get("FLOPS_SEARCH_DEBUG", "").strip().lower() in ("1", "true", "yes"):
            print("[DDG调试] LLM 返回非 JSON 数组，content 前 800 字: %s" % (content[:800] if content else "(空)"), file=sys.stderr)
            if os.environ.get("FLOPS_SEARCH_DEBUG_SAVE_HTML", "").strip().lower() in ("1", "true", "yes") and tree:
                _path = os.path.expanduser("~/flops_ddg_debug_tree.html")
                try:
                    with open(_path, "w", encoding="utf-8") as f:
                        f.write(tree)
                    print("[DDG调试] 已保存发给 LLM 的 tree 到 %s" % _path, file=sys.stderr)
                except Exception as e:
                    print("[DDG调试] 保存 tree 失败: %s" % e, file=sys.stderr)
        return (query_idx, query, tree, [], t_first or 0.0, t_end)

    out: list[dict[str, Any]] = []
    for item in arr:
        if not isinstance(item, dict):
            continue
        item = cast(Dict[str, Any], item)
        title = item.get("title")
        url = item.get("url")
        desc = item.get("desc")
        if title is None and url is None:
            continue
        title_str = (str(title).strip() if title is not None else "").strip()
        url_str = str(url).strip() if url is not None else ""
        url_str = _normalize_result_url(url_str, engine)
        out.append({
            "title": _truncate_title(title_str),
            "url": url_str,
            "desc": str(desc).strip() if desc is not None else "",
        })
    out = out[:n]
    if engine == "duckduckgo" and len(out) == 0 and content and os.environ.get("FLOPS_SEARCH_DEBUG", "").strip().lower() in ("1", "true", "yes"):
        print("[DDG调试] LLM 返回数组但解析后结果为空，content 前 800 字: %s" % content[:800], file=sys.stderr)
        if os.environ.get("FLOPS_SEARCH_DEBUG_SAVE_HTML", "").strip().lower() in ("1", "true", "yes") and tree:
            _path = os.path.expanduser("~/flops_ddg_debug_tree.html")
            try:
                with open(_path, "w", encoding="utf-8") as f:
                    f.write(tree)
                print("[DDG调试] 已保存发给 LLM 的 tree 到 %s" % _path, file=sys.stderr)
            except Exception as e:
                print("[DDG调试] 保存 tree 失败: %s" % e, file=sys.stderr)
    return (query_idx, query, tree, out, t_first or 0.0, t_end)


def _dedupe_results_by_url(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 url 去重，保留首次出现的项。"""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for r in results:
        url = (r.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(dict(r))
    return out


def pick_top_n_results_via_llm(
    results: list[dict[str, Any]],
    queries: list[str],
    top_n: int,
    *,
    api_key: str | None = None,
    model: str | None = None,
    logical_model_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    从已合并的搜索结果列表中，用 LLM 选出与多查询最相关的 top_n 条。
    每项需含 title、url、desc。返回选中的子列表（顺序按相关性）。
    """
    if not results or top_n <= 0:
        return []
    if len(results) <= top_n:
        return list(results)
    api_key = (api_key or os.getenv("LITELLM_OPENROUTER_API_KEY") or _SEARCH_EXTRACT_OPENROUTER_API_KEY or "").strip()
    model = (model or SEARCH_EXTRACT_LLM_MODEL or "").strip()
    if not api_key:
        logger.warning("OpenRouter API Key 未设置，跳过 LLM 挑选，返回前 top_n 条")
        return results[:top_n]

    lines: list[str] = []
    for i, r in enumerate(results, 1):
        t = (r.get("title") or "").strip()
        u = (r.get("url") or "").strip()
        d = (r.get("desc") or "").strip()
        lines.append(f"{i}. [{t}] {u} | {d[:200]}")
    text_list = "\n".join(lines)
    n = max(1, min(top_n, len(results)))

    system_prompt = """你是一个搜索结果筛选器。你会收到一组已合并的搜索结果（每条有编号、标题、URL、摘要）。
用户进行了多话题搜索，请从中选出与这些话题综合最相关、最有价值的 """ + str(n) + """ 条，按相关性从高到低排列。
只输出选中的编号，用英文逗号分隔，例如：2,5,1,8,3。不要输出其他解释。"""

    user_prompt = f"""用户的多条搜索查询：{queries}

搜索结果列表（每行格式：编号. [标题] URL | 摘要）：
{text_list}

请选出综合最相关的 {n} 条，只输出编号（逗号分隔），如：1,4,7,2,9"""

    _ensure_litellm_aiohttp_trust_env()
    _lid = (logical_model_id or model or "").strip()
    try:
        with llm_proxy_env_for_model(_lid):  # scoped 设/还原 proxy env，按模型决定走不走代理
            import litellm
            response = cast(
                "ModelResponse",
                litellm.completion(  # pyright: ignore[reportUnknownMemberType]
                    model=model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    **temperature_kwargs(model, 0),
                    api_key=api_key,
                    **stream_extra_kwargs_for_usage(_lid),
                ),
            )
    except Exception as e:
        logger.warning("LLM 挑选 top_n 失败: %s，返回前 top_n 条", e)
        return results[:top_n]

    if _lid:
        _u = parse_usage_from_chunk_or_response(response)
        report_llm_usage(_lid, _u)

    if not getattr(response, "choices", None) or not response.choices:
        return results[:top_n]
    ch0 = cast("Choices", response.choices[0])
    content = (getattr(ch0.message, "content", None) or "").strip()
    indices: list[int] = []
    for part in content.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            idx = int(part)
            if 1 <= idx <= len(results) and idx not in indices:
                indices.append(idx)
        except ValueError:
            continue
    if len(indices) > top_n:
        indices = indices[:top_n]
    out = [results[i - 1] for i in indices if 1 <= i <= len(results)]
    return out


def pick_top_n_results_via_llm_mask(
    results: list[dict[str, Any]],
    queries: list[str],
    top_n: int,
    *,
    search_goal: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    api_base: str | None = None,
    logical_model_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    从已合并的搜索结果中，用 LLM 输出一个与列表等长的 0/1 串（1=保留该位），
    再按该串程序化筛出 top_n 条作为最终结果。search_goal 为本次批量搜索的总目标，传入后 LLM 会据此优先选出最能服务该目标的结果。
    """
    if not results or top_n <= 0:
        return []
    L = len(results)
    if L <= top_n:
        return list(results)
    n = min(top_n, L)
    if logical_model_id is not None:
        api_key, model = "", logical_model_id
    else:
        api_key = (api_key or os.getenv("LITELLM_OPENROUTER_API_KEY") or _SEARCH_EXTRACT_OPENROUTER_API_KEY or "").strip()
        model = (model or SEARCH_EXTRACT_LLM_MODEL or "").strip()
    if not api_key and logical_model_id is None:
        logger.warning("OpenRouter API Key 未设置，跳过 LLM 挑选，返回前 top_n 条")
        return results[:n]

    lines: list[str] = []
    for i, r in enumerate(results):
        t = (r.get("title") or "").strip()[:80]
        u = (r.get("url") or "").strip()
        d = (r.get("desc") or "").strip()[:60]
        lines.append(f"{i}. {t} | {u} | {d}")
    text_list = "\n".join(lines)

    goal_hint = ""
    if search_goal and str(search_goal).strip():
        goal_hint = f"用户本次批量搜索的总目标是：{search_goal.strip()}。请据此选出最能服务该目标的恰好 {n} 条。\n"
    else:
        goal_hint = "请对用户的全部几条查询做综合考量，选出最相关、最有价值的恰好 {n} 条。\n".format(n=n)
    system_prompt = f"""你是一个搜索结果筛选器。你会收到用户的多条搜索查询和一份长度为 {L} 的搜索结果列表（每条有编号、标题、URL、摘要）。
{goal_hint}你只能输出一个长度为 {L} 的字符串，由且仅由字符 0 和 1 组成：第 i 个字符（i 从 0 开始）为 1 表示保留列表中第 i+1 条，为 0 表示不保留。
字符串中必须恰好有 {n} 个 1。不要输出任何其他内容、换行或解释。"""

    user_prompt = f"""用户的搜索查询：{queries}

搜索结果列表（共 {L} 条，编号从 0 开始对应输出串的位置）：
{text_list}

请输出一个长度为 {L} 的 0/1 串，恰好包含 {n} 个 1，表示保留哪些条。"""

    _ensure_litellm_aiohttp_trust_env()
    _lid = (logical_model_id or model or "").strip()
    try:
        with llm_proxy_env_for_model(_lid):  # scoped 设/还原 proxy env，按模型决定走不走代理
            _kw: dict[str, Any] = {"api_key": api_key}
            if api_base and str(api_base).strip():
                _kw["api_base"] = str(api_base).strip()
            _kw.update(stream_extra_kwargs_for_usage(_lid))
            response = cast(
                "ModelResponse",
                auxiliary_completion(
                    logical_model_id,
                    model=model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    **temperature_kwargs(model, 0),
                    **_kw,
                ),
            )
    except Exception as e:
        if logical_model_id is not None:
            raise ValueError(f"[搜索筛选模型: {logical_model_id or 'unconfigured'}] {e}") from e
        logger.warning("LLM 挑选 top_n（掩码）失败: %s，返回前 top_n 条", e)
        return results[:n]

    if _lid:
        _u = parse_usage_from_chunk_or_response(response)
        report_llm_usage(_lid, _u)

    if not getattr(response, "choices", None) or not response.choices:
        return results[:n]
    ch0 = cast("Choices", response.choices[0])
    content = (getattr(ch0.message, "content", None) or "").strip()
    # 只保留 0/1，按顺序取前 L 个
    mask_chars = [c for c in content if c in "01"][:L]
    if len(mask_chars) < L:
        # 长度不够则前面补 0，再保证恰好 n 个 1：先取已有的 1，不足再从前部补 1
        mask_chars = mask_chars + ["0"] * (L - len(mask_chars))
    ones = sum(1 for c in mask_chars if c == "1")
    if ones != n:
        # 修正为恰好 n 个 1：多退少补
        if ones > n:
            for idx in range(L):
                if mask_chars[idx] == "1" and ones > n:
                    mask_chars[idx] = "0"
                    ones -= 1
        elif ones < n:
            for idx in range(L):
                if mask_chars[idx] == "0" and ones < n:
                    mask_chars[idx] = "1"
                    ones += 1
    out = [results[i] for i in range(L) if i < len(mask_chars) and mask_chars[i] == "1"]
    return out[:n]


def _render_search_pages_sync(
    urls: list[str],
    *,
    engine: str,
    headless: bool,
    timeout_ms: int,
    profile_dir: str | None,
) -> list[tuple[str, str, str]]:
    """经进程外浏览器服务渲染一组搜索结果页 URL，按输入顺序返回 [(html, final_url, error), ...]。

    同步接口：由 web_search / web_search_multi_queries（经 to_thread 在工作线程执行）调用，
    内部用 client.render_sync 调度到 API 主事件循环。Google 仅做普通渲染（本机不走 Google
    浏览器搜索，故不再做 /sorry 人机验证轮询与同意点击），profile_dir 仍复用其 cookie 目录。
    """
    client = _get_browser_client() if _get_browser_client else None
    if client is None:
        raise RuntimeError("browser service 不可用")
    opts: dict[str, Any] = {
        "headless": headless,
        "proxy": get_playwright_proxy(engine=engine),
        "timeout_ms": int(timeout_ms),
        "want_preview": False,
        "locale": "en-US",
        "wait_until": "domcontentloaded",
    }
    if profile_dir and engine == "google":
        opts["persistent_profile"] = profile_dir
    pages = client.render_sync(
        [{"url": u} for u in urls], opts,
        timeout=max(60.0, int(timeout_ms) / 1000 + 30),
    )
    by_slot = {p.get("slot", i): p for i, p in enumerate(pages)}
    out: list[tuple[str, str, str]] = []
    for i, u in enumerate(urls):
        p = by_slot.get(i, {})
        out.append((p.get("html") or "", p.get("final_url") or u, p.get("error") or ""))
    return out


def web_search_multi_queries(
    queries: list[str],
    *,
    engine: str = "google",
    results_per_query: int = 10,
    num_pages: int = 1,
    headless: bool = False,
    use_browser: bool = True,
    timeout_ms: int = 25000,
    sorry_wait_timeout_sec: int = _SORRY_PAGE_WAIT_TIMEOUT_SEC,
    api_key: str | None = None,
    model: str | None = None,
    logical_model_id: str | None = None,
) -> dict[str, Any]:
    """
    并行多查询：use_browser=True 时单窗口多标签页 Playwright；use_browser=False 时用 HTTP 抓取（不依赖本地浏览器，适合百度等）。
    num_pages 由调用方按「每条 query 要 results_per_query 条、每页约 10 条」推算；LLM 抽取上限为 len(queries)*results_per_query，再按 URL 去重返回。
    返回与 multi_web_search_handler 一致的形状：{"success": True, "results_per_query": [...]} 或 {"success": False, "error": str}。
    """
    if not queries:
        return {"success": False, "error": "queries 不能为空"}
    q_list = [str(q).strip() for q in queries if str(q).strip()]
    if not q_list:
        return {"success": False, "error": "没有有效的搜索词"}
    engine = (engine or "google").strip().lower()
    if engine not in _SEARCH_ENGINES:
        return {"success": False, "error": f"不支持的搜索引擎: {engine}"}
    results_per_query = max(1, min(50, int(results_per_query)))
    num_pages = max(1, min(5, int(num_pages)))

    t0 = time.perf_counter()
    try:
        if use_browser:
            profile_dir = _BROWSER_USER_DATA_DIR
            try:
                os.makedirs(profile_dir, exist_ok=True)
            except OSError:
                profile_dir = None
            try:
                slot_urls: list[tuple[int, int, str]] = []
                for qi in range(len(q_list)):
                    for pageno in range(1, num_pages + 1):
                        slot_urls.append((qi, pageno, _build_search_url(engine, q_list[qi], pageno)))
                rendered = _render_search_pages_sync(
                    [u for _qi, _pg, u in slot_urls],
                    engine=engine, headless=headless, timeout_ms=timeout_ms, profile_dir=profile_dir,
                )
                raw_tuples = [
                    (slot_urls[i][0], slot_urls[i][1], q_list[slot_urls[i][0]], rendered[i][0], rendered[i][1])
                    for i in range(len(slot_urls))
                ]
            except Exception as e:
                logger.warning("browser service 多查询抓取失败，降级 HTTP: %s", e)
                raw_tuples = asyncio.run(
                    _fetch_multi_queries_http_async(queries=q_list, num_pages=num_pages, engine=engine)
                )
        else:
            raw_tuples = asyncio.run(
                _fetch_multi_queries_http_async(queries=q_list, num_pages=num_pages, engine=engine)
            )
    except Exception as e:
        logger.exception("多查询抓取失败")
        return {"success": False, "error": str(e)}
    t1 = time.perf_counter()
    _log_stage("1.并行抓取", t1 - t0)

    _debug = os.environ.get("FLOPS_SEARCH_DEBUG", "").strip().lower() in ("1", "true", "yes")
    _debug_save = os.environ.get("FLOPS_SEARCH_DEBUG_SAVE_HTML", "").strip().lower() in ("1", "true", "yes")
    if _debug and raw_tuples:
        _qi, _p, _q, first_html, first_url = raw_tuples[0]
        _hlen = len(first_html or "")
        print("[DDG调试] 首页 HTML 长度: %d, url: %s" % (_hlen, (first_url or "")[:80]), file=sys.stderr)
        if first_html:
            _snippet = (first_html[:500] + "..." if len(first_html) > 500 else first_html).replace("\n", " ")
            print("[DDG调试] 首页内容片段: %s" % _snippet[:400], file=sys.stderr)
            if _debug_save:
                _path = os.path.expanduser("~/flops_ddg_debug_raw.html")
                try:
                    with open(_path, "w", encoding="utf-8") as f:
                        f.write(first_html)
                    print("[DDG调试] 已保存首页 HTML 到 %s" % _path, file=sys.stderr)
                except Exception as e:
                    print("[DDG调试] 保存失败: %s" % e, file=sys.stderr)

    # 多页合并、多话题不合并：按 query_idx 分组，每个话题合并该话题的多页 HTML 后单独跑一次 LLM，再合并去重
    raw_tuples.sort(key=lambda x: (x[0], x[1]))
    final_url = ""
    all_results: list[dict[str, Any]] = []
    query_results_detail: list[dict[str, Any]] = []

    # 第一阶段：并行获取 + 瘦身已完成，为每个话题生成 tree
    topics_with_trees: list[tuple[int, str, str]] = []
    for query_idx in sorted({t[0] for t in raw_tuples}):
        group = [t for t in raw_tuples if t[0] == query_idx]
        query = group[0][2] if group else ""
        if group and group[0][4]:
            final_url = group[0][4]
        topic_raw: list[_Node] = []
        last_pageno = 0
        for _qi, pageno, _q, html, _url in group:
            if pageno > 1 and pageno != last_pageno:
                topic_raw.append({
                    "d": 0, "tag": "span",
                    "text": f"--- Page {pageno} ---",
                    "href": "",
                })
            last_pageno = pageno
            page_nodes = _parse_and_walk_html(html) if html else []
            _before = 0
            if _debug and engine == "duckduckgo" and pageno == 1:
                _before = len(page_nodes)
            page_nodes = _filter_and_dedupe_nodes(page_nodes)
            if _debug and engine == "duckduckgo" and pageno == 1:
                print("[DDG调试] 话题 %d 第1页: 解析节点数 %d, 过滤后 %d" % (query_idx, _before, len(page_nodes)), file=sys.stderr)
            topic_raw.extend(page_nodes)

        if not topic_raw:
            if _debug and engine == "duckduckgo" and group:
                print("[DDG调试] 话题 %d 解析后 topic_raw 为空，可能为验证页或结构变化" % query_idx, file=sys.stderr)
                if _debug_save and group[0][3]:
                    _path = os.path.expanduser("~/flops_ddg_debug_empty_page.html")
                    try:
                        with open(_path, "w", encoding="utf-8") as f:
                            f.write(group[0][3])
                        print("[DDG调试] 已保存空结果页 HTML 到 %s" % _path, file=sys.stderr)
                    except Exception as e:
                        print("[DDG调试] 保存失败: %s" % e, file=sys.stderr)
            query_results_detail.append({
                "query": query,
                "success": False,
                "results": [],
                "tree": "",
                "url": final_url,
                "error": "未解析到任何内容",
            })
            continue

        tree = _nodes_to_simple_html(topic_raw)
        topics_with_trees.append((query_idx, query, tree))

    t2 = time.perf_counter()
    _log_stage("2.瘦身/合并", t2 - t1)
    logger.info("爬虫版：并行获取与瘦身 HTML 已结束，开始多话题并行 LLM 识别（共 %d 个话题）", len(topics_with_trees))
    print("爬虫版：并行获取与瘦身 HTML 已结束，开始多话题并行 LLM 识别（共 %d 个话题）" % len(topics_with_trees), file=sys.stderr)

    n_per_topic = max(1, min(50, results_per_query))
    _api_key = (api_key or os.getenv("LITELLM_OPENROUTER_API_KEY") or _SEARCH_EXTRACT_OPENROUTER_API_KEY or "").strip()
    _model = (model or SEARCH_EXTRACT_LLM_MODEL or "").strip()

    results_by_idx: dict[int, tuple[str, str, list[dict[str, Any]], float, float]] = {}
    if topics_with_trees:
        _saved: list[list[tuple[int, str, str, list[dict[str, Any]], float, float]]] = []  # 供 tear down 报错时取结果

        async def _run_all_topics_async() -> list[tuple[int, str, str, list[dict[str, Any]], float, float]]:
            _ensure_litellm_aiohttp_trust_env()
            loop = asyncio.get_running_loop()
            def _swallow_loop_closed(loop: asyncio.AbstractEventLoop, ctx: dict[str, Any]) -> None:
                exc = ctx.get("exception")
                if isinstance(exc, RuntimeError) and "Event loop is closed" in str(exc):
                    return
                asyncio.default_exception_handler(loop, ctx)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType] —— 预存在笔误：应为 loop.default_exception_handler(ctx)；asyncio 会在自定义 handler 抛异常时自动兜底调用 loop 的默认 handler，故此路径运行时未见异常外泄，保持原状不改逻辑
            loop.set_exception_handler(_swallow_loop_closed)
            import aiohttp
            from litellm.llms.custom_httpx.aiohttp_handler import BaseLLMAIOHTTPHandler  # pyright: ignore[reportMissingTypeStubs]
            import litellm as _litellm
            session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=120),
                connector=aiohttp.TCPConnector(limit=10, limit_per_host=5),
                trust_env=True,
            )
            _litellm.base_llm_aiohttp_handler = BaseLLMAIOHTTPHandler(client_session=session)
            # 整批并行任务用同一 model：在外层统一 scoped 设/还原 proxy env，
            # 避免各任务各自 set/restore 抢 os.environ；用完即还原，不污染同进程其它客户端。
            with llm_proxy_env_for_model((logical_model_id or _model or "").strip()):
                try:
                    tasks = [
                        _extract_one_topic_streaming_async(
                            qidx, q, t, engine, n_per_topic, _api_key, _model, logical_model_id
                        )
                        for qidx, q, t in topics_with_trees
                    ]
                    out = list(await asyncio.gather(*tasks))
                    _saved.append(out)  # 先存一份，asyncio.run() tear down 时若报 Event loop is closed 仍可用
                    return out
                finally:
                    await session.close()

        _asyncio_logger = logging.getLogger("asyncio")
        _old_level = _asyncio_logger.level

        class _SuppressLoopClosed(logging.Filter):
            @override
            def filter(self, record: logging.LogRecord) -> bool:
                try:
                    msg = record.getMessage()
                except Exception:
                    msg = str(record.msg)
                if "Event loop is closed" in msg or "Fatal error on SSL transport" in msg:
                    return False
                return True

        _filter = _SuppressLoopClosed()
        _asyncio_logger.addFilter(_filter)
        try:
            try:
                results_list = asyncio.run(_run_all_topics_async())
            except RuntimeError as e:
                if "Event loop is closed" in str(e) and _saved:
                    results_list = _saved[0]
                else:
                    raise
        finally:
            _asyncio_logger.removeFilter(_filter)
        for item in results_list:
            query_idx, query, tree, res, t_first, t_complete = item
            results_by_idx[query_idx] = (query, tree, res, t_first, t_complete)

    t3 = time.perf_counter()
    _log_stage("3.LLM识别", t3 - t2)
    for query_idx in sorted(results_by_idx.keys()):
        query, tree, res, t_first, t_complete = results_by_idx[query_idx]
        print("[搜索耗时] 话题 %d 「%s」: 首包 %.2fs, 流式完成 %.2fs" % (query_idx, query[:20] + ("…" if len(query) > 20 else ""), t_first, t_complete), file=sys.stderr)

    for query_idx in sorted(results_by_idx.keys()):
        query, tree, res, _t0, _t1 = results_by_idx[query_idx]
        query_results_detail.append({
            "query": query,
            "success": True,
            "results": res,
            "tree": tree,
            "url": final_url,
            "error": "",
        })
        all_results.extend(res)

    if all_results:
        all_results = _dedupe_results_by_url(all_results)
    t4 = time.perf_counter()
    _log_stage("4.去重", t4 - t3)
    _log_stage("总耗时", t4 - t0)

    if not query_results_detail:
        query_results_detail = [{
            "query": " | ".join(q_list),
            "success": False,
            "results": [],
            "tree": "",
            "url": final_url,
            "error": "未解析到任何内容",
        }]

    return {
        "success": True,
        "results": all_results,
        "results_per_query": query_results_detail,
    }


def web_search(
    query: str,
    *,
    engine: str = "google",
    headless: bool = False,
    timeout_ms: int = 25000,
    sorry_wait_timeout_sec: int = _SORRY_PAGE_WAIT_TIMEOUT_SEC,
    max_tree_chars: int = 0,
    output_format: str = "tree",
    num_pages: int = 1,
    extract_results: bool = False,
    max_extract_results: int = 10,
    logical_model_id: str | None = None,
) -> dict[str, Any]:
    """
    使用 Playwright 打开指定搜索引擎，将页面压缩后返回。

    Args:
        query: 搜索关键词
        engine: 搜索引擎，可选 google | baidu | bilibili
        headless: 是否无头模式（默认 False）
        timeout_ms: 导航与等待超时（毫秒）
        sorry_wait_timeout_sec: 仅 Google：若被重定向到 /sorry，等待用户手动完成的时长（秒）
        max_tree_chars: 树文本最大字符数，0 表示不截断
        output_format: "tree" = 缩进树文本（给 AI）；"html" = 简化 HTML 源码（可存为 .html）
        num_pages: 抓取页数，默认 1；2 或 3 则自动请求第 2、3 页并合并结果（1..5）
        extract_results: 是否用千问从简化 HTML 中抽取结构化结果列表（每项 title/url/desc），需配置 LITELLM_OPENROUTER_API_KEY
        max_extract_results: 抽取时最多保留几条结果（关联度从高到低），默认 10，仅 extract_results=True 时有效（1..50）

    Returns:
        {"success": True, "query": str, "url": str, "tree": str, "engine": str, "results": list}（extract_results=True 时有 results）
        或 {"success": False, "error": str}
    """
    engine = (engine or "google").strip().lower()
    if engine not in _SEARCH_ENGINES:
        return {"success": False, "error": f"不支持的搜索引擎: {engine}，可选: {', '.join(_SEARCH_ENGINES)}"}

    all_raw: list[_Node] = []
    final_url = ""
    num_pages = max(1, min(5, int(num_pages)))  # 1..5

    profile_dir = _BROWSER_USER_DATA_DIR
    try:
        os.makedirs(profile_dir, exist_ok=True)
    except OSError:
        profile_dir = None

    try:
        rendered = _render_search_pages_sync(
            [_build_search_url(engine, query, pg) for pg in range(1, num_pages + 1)],
            engine=engine, headless=headless, timeout_ms=timeout_ms, profile_dir=profile_dir,
        )
        page_htmls: list[tuple[int, str]] = [(pg + 1, rendered[pg][0]) for pg in range(num_pages)]
        final_url = rendered[0][1] if rendered else _build_search_url(engine, query, 1)
    except Exception as e:
        logger.warning("browser service 搜索抓取失败，降级 HTTP: %s", e)
        page_htmls = []
        final_url = ""
        for pageno in range(1, num_pages + 1):
            html, furl = _fetch_search_page_http(engine, query, pageno)
            page_htmls.append((pageno, html))
            if pageno == 1:
                final_url = furl or _build_search_url(engine, query, 1)
    for pageno, html in page_htmls:
        page_nodes = _parse_and_walk_html(html) if html else []
        page_nodes = _filter_and_dedupe_nodes(page_nodes)
        if pageno > 1:
            all_raw.append({"d": 0, "tag": "span", "text": f"--- Page {pageno} ---", "href": ""})
        all_raw.extend(page_nodes)

    if not all_raw:
        return {"success": False, "error": "页面未解析到内容或结构异常"}

    raw = all_raw
    if output_format == "html":
        tree = _nodes_to_simple_html(raw)
    else:
        tree_lines = _flat_to_tree_lines(raw)
        tree = "\n".join(tree_lines)
    if max_tree_chars and len(tree) > max_tree_chars:
        tree = tree[:max_tree_chars] + "\n…(已截断)"

    out: dict[str, Any] = {
        "success": True,
        "query": query,
        "url": final_url,
        "tree": tree,
        "engine": engine,
    }
    if extract_results:
        # 已是 html 时直接复用，避免再跑一遍 _nodes_to_simple_html
        html_for_extract = tree if output_format == "html" else _nodes_to_simple_html(raw)
        out["results"] = extract_search_results_via_llm(
            query,
            html_for_extract,
            engine=engine,
            max_results=max_extract_results,
            logical_model_id=logical_model_id,
        )
    return out


def web_search_google(query: str, **kwargs: Any) -> dict[str, Any]:
    """兼容旧调用：固定使用 Google 的 web_search。"""
    return web_search(query, engine="google", **kwargs)
