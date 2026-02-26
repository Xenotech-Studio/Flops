"""
多引擎网页搜索（Playwright）

从搜索词打开指定搜索引擎页面，用 page.content() 取回 HTML，在 Python 端解析并压缩为树，
不向页面注入任何脚本，避免被站点拦截。
支持：google, baidu, bilibili。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
import urllib.parse
from collections import defaultdict
from typing import Any

from tools.proxy_config import get_playwright_proxy, get_proxy_url

logger = logging.getLogger(__name__)

# 千问抽取：模型 ID 与 OpenRouter API Key（环境变量 LITELLM_OPENROUTER_API_KEY 可覆盖 Key）
SEARCH_EXTRACT_LLM_MODEL = "openrouter/qwen/qwen-plus"
# SEARCH_EXTRACT_LLM_MODEL = "openrouter/deepseek/deepseek-v3.2"
_SEARCH_EXTRACT_OPENROUTER_API_KEY = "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"
_SEARCH_EXTRACT_MAX_HTML_CHARS = 120000  # 超长 HTML 截断，避免超上下文

# 持久化浏览器配置目录：Cookie/会话保留，验证一次后后续运行可复用（减少人机校验）
_BROWSER_USER_DATA_DIR = os.path.expanduser(os.getenv("FLOPS_SEARCH_BROWSER_PROFILE", "~/.cache/flops-google-search"))

# 各引擎站点 origin，用于将相对/协议相对 URL 补全为绝对 URL
_ENGINE_ORIGINS: dict[str, str] = {
    "google": "https://www.google.com",
    "baidu": "https://www.baidu.com",
    "bilibili": "https://www.bilibili.com",
}

# 搜索引擎：base URL（不含查询）、查询参数名、分页方式（pageno 从 1 起）
# 分页：start = (p-1)*10 | first = (p-1)*10+1 | pn = (p-1)*10 | page = p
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
    proxy = get_proxy_url()
    try:
        r = httpx.get(
            url,
            timeout=_HTTP_SEARCH_TIMEOUT_SEC,
            follow_redirects=True,
            headers={"User-Agent": _HTTP_SEARCH_USER_AGENT},
            proxy=proxy,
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
    raw = await asyncio.gather(
        *[
            asyncio.to_thread(_fetch_search_page_http, e, q, p)
            for _qi, p, q, e in slot_tasks
        ],
        return_exceptions=True,
    )
    out: list[tuple[int, int, str, str, str]] = []
    for i, (qi, pageno, query, eng) in enumerate(slot_tasks):
        url = _build_search_url(eng, query, pageno)
        if isinstance(raw[i], BaseException):
            out.append((qi, pageno, query, "", url))
        else:
            html, final_url = raw[i]
            out.append((qi, pageno, query, html or "", final_url or url))
    return out


def _launch_non_persistent(p, headless: bool):
    """无持久化目录时的启动方式（每次全新会话）。返回 (browser, context) 便于 finally 里关闭。"""
    try:
        browser = p.chromium.launch(headless=headless, channel="chrome")
    except Exception:
        browser = p.chromium.launch(headless=headless)
    proxy = get_playwright_proxy()
    ctx = browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 720},
        locale="en-US",
        proxy=proxy,
    )
    return browser, ctx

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


def _filter_and_dedupe_nodes(nodes: list[dict]) -> list[dict]:
    """去掉噪音节点、按 href/重复文案去重，并截断到 _MAX_NODES。同一 href 多条时优先保留「像标题」的文案（如 B 站保留标题链接、丢弃「稍后再看」链接）。"""
    out: list[dict] = []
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


def _parse_and_walk_html(html: str) -> list[dict]:
    """
    在 Python 端解析 HTML，得到扁平节点列表 [{d, tag, text, href?}, ...]。
    不注入任何脚本。统一用简易流式解析，保证链接与正文都能抓到；BS4 易受 DOM 结构影响导致漏抓。
    """
    return _parse_and_walk_fallback(html)


def _parse_and_walk_fallback(html: str) -> list[dict]:
    """无 bs4 时的简易 fallback：只抽 a 与可见文案，结构较平。"""
    from html.parser import HTMLParser

    nodes: list[dict] = []
    depth = [0]
    stack: list[str] = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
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

        def handle_endtag(self, tag):
            if stack and stack[-1] == tag.lower():
                stack.pop()
            depth[0] = max(0, depth[0] - 1)

        def handle_data(self, data):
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


def _nodes_to_simple_html(nodes: list[dict]) -> str:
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


def _flat_to_tree_lines(nodes: list[dict]) -> list[str]:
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


def _parse_first_json_array(raw_text: str) -> list | None:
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
    api_key: str | None = None,
    model: str | None = None,
) -> list[dict[str, Any]]:
    """
    使用 LLM 阅读简化 HTML，抽取与搜索目标相关的搜索引擎结果列表，返回结构化 JSON。
    每项包含 title、url、desc。api_key/model 不传时使用环境变量与模块默认（本地/脚本）；云端由调用方传入用户配置。

    Args:
        max_results: 最多抽取几条结果（关联度从高到低），默认 10。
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
    system_prompt = f"""你是一个搜索引擎结果解析器。你会收到一段来自搜索引擎结果页的、经过爬取并简单删减后的 HTML（无脚本、无样式，仅保留链接和文本结构）。

要求：
1. 数量：从 HTML 中筛选出与「搜索目标」关联度最高的 {n} 条搜索结果，只输出这 {n} 条，按关联度从高到低排列。不足 {n} 条则全部输出。
2. 准确：每条结果的 title、url、desc 必须与该条在页面中的真实内容严格对应。url 必须来自该条对应的 <a href="...">，且必须是完整的绝对地址（以 https:// 或 http:// 开头）。若 HTML 里是相对路径（以 / 或 // 开头），请根据当前搜索引擎站点补全为完整 URL（例如 //www.bilibili.com/video/xxx 应输出 https://www.bilibili.com/video/xxx）。不要编造、不要合并不同条目。title 为该条标题或主文案，desc 为摘要/副文案（无则填空字符串）。

需忽略的内容（不要放入结果）：
- 站内导航（首页、新闻、视频、贴吧、文库等入口）
- 相关搜索/大家还在搜/推荐词
- 分页链接（上一页、下一页、页码）
- 广告、热门推荐、热搜榜、民生榜等与本次搜索无关的区块
- 帮助、举报、设置、登录等页脚链接

请仅输出一个 JSON 数组，不要任何其他解释或 markdown。数组中每个元素必须且仅包含三个字符串字段：title、url、desc。"""

    # 各平台特殊提示：百度强调忽略无关信息，B 站强调视频标题/UP/时间
    _engine_hints: dict[str, str] = {
        "baidu": """
【百度】重点：严格忽略与搜索无关的内容——站内导航（新闻、hao123、地图、视频、贴吧、学术、图片）、热搜榜/民生榜/财经榜、相关搜索/大家还在搜、热门游戏推荐、分页、帮助/举报/企业推广等。只保留真正的搜索结果条目（标题+链接+摘要）。""",
        "bilibili": """
【哔哩哔哩】结果多为视频。每条：title 填视频标题；url 填该视频页的完整链接；desc 可填 UP 主名、发布时间等副信息（如「UP：xxx 2024-01-15」）。""",
    }
    engine_hint = _engine_hints.get(engine.strip().lower(), "")
    if engine_hint:
        system_prompt = system_prompt.rstrip() + "\n" + engine_hint.strip() + "\n"

    user_prompt = f"""搜索目标（用户输入的查询）：{query}
搜索引擎：{engine}

以下为简化后的结果页 HTML。请从中找出与上述搜索目标关联度最高的 {n} 条搜索结果，按关联度从高到低输出 JSON 数组，每项含 title、url、desc（不足 {n} 条则全部输出）。

HTML：
{html_for_llm}"""

    try:
        import litellm
        response = litellm.completion(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0,
            api_key=api_key,
        )
    except Exception as e:
        logger.warning("LLM 抽取搜索结果失败: %s", e)
        return []

    if not getattr(response, "choices", None) or not response.choices:
        return []
    content = getattr(response.choices[0].message, "content", None) or ""
    arr = _parse_first_json_array(content)
    if not isinstance(arr, list):
        return []

    out: list[dict[str, Any]] = []
    for i, item in enumerate(arr):
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        url = item.get("url")
        desc = item.get("desc")
        if title is None and url is None:
            continue
        url_str = str(url).strip() if url is not None else ""
        url_str = _normalize_result_url(url_str, engine)
        out.append({
            "title": str(title).strip() if title is not None else "",
            "url": url_str,
            "desc": str(desc).strip() if desc is not None else "",
        })
    return out[:n]


async def _fetch_pages_parallel_async(
    *,
    engine: str,
    query: str,
    num_pages: int,
    timeout_ms: int,
    sorry_wait_timeout_sec: int,
    headless: bool,
    profile_dir: str | None,
) -> tuple[str, list[tuple[int, str]]]:
    """
    多标签页并行加载：同时打开 num_pages 个标签页并 goto，再并行取 content。
    返回 (final_url, [(pageno, html), ...])，按 pageno 有序。
    """
    from playwright.async_api import async_playwright

    urls = [_build_search_url(engine, query, p) for p in range(1, num_pages + 1)]
    user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
    viewport = {"width": 1280, "height": 720}
    proxy = get_playwright_proxy()

    async with async_playwright() as p:
        browser = None
        if profile_dir and engine == "google":
            try:
                context = await p.chromium.launch_persistent_context(
                    profile_dir,
                    headless=headless,
                    channel="chrome",
                    viewport=viewport,
                    locale="en-US",
                    user_agent=user_agent,
                    accept_downloads=False,
                    proxy=proxy,
                )
            except Exception:
                try:
                    browser = await p.chromium.launch(headless=headless, channel="chrome")
                except Exception:
                    browser = await p.chromium.launch(headless=headless)
                context = await browser.new_context(
                    user_agent=user_agent, viewport=viewport, locale="en-US", proxy=proxy
                )
        else:
            try:
                browser = await p.chromium.launch(headless=headless, channel="chrome")
            except Exception:
                browser = await p.chromium.launch(headless=headless)
            context = await browser.new_context(
                user_agent=user_agent, viewport=viewport, locale="en-US", proxy=proxy
            )

        try:
            existing = context.pages
            if existing:
                pages = [existing[0]] + [await context.new_page() for _ in range(num_pages - 1)]
            else:
                pages = [await context.new_page() for _ in range(num_pages)]

            async def load_one(i: int) -> None:
                page = pages[i]
                await page.goto(urls[i], wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    await page.wait_for_load_state("load", timeout=timeout_ms)
                except Exception:
                    pass

            # 多标签页并行：同时 goto 所有页，再并行取 content
            await asyncio.gather(*[load_one(i) for i in range(num_pages)])

            # 仅第一页：Google /sorry 等待与 cookie 接受
            if engine == "google" and pages:
                wait_until = time.time() + max(30, sorry_wait_timeout_sec)
                sorry_prompt_shown = False
                while time.time() < wait_until:
                    current_url = pages[0].url or ""
                    if "/sorry" not in current_url and "google.com/sorry" not in current_url:
                        break
                    if not sorry_prompt_shown:
                        sorry_prompt_shown = True
                        print("\n[搜索] 检测到 Google 验证页（/sorry），请在浏览器中完成验证，程序将自动继续…\n")
                    await asyncio.sleep(2)
                try:
                    accept_btn = pages[0].locator(
                        'button:has-text("Accept all"), button:has-text("I agree"), [aria-label*="Accept"]'
                    ).first
                    if await accept_btn.is_visible(timeout=2000):
                        await accept_btn.click()
                        await asyncio.sleep(0.5)
                except Exception:
                    pass

            await asyncio.sleep(0.5)  # 给 DOM 一点稳定时间，避免过长等待
            contents = await asyncio.gather(*[page.content() for page in pages])
            final_url = pages[0].url or urls[0]
            return (final_url, [(i + 1, contents[i]) for i in range(num_pages)])
        finally:
            # 关闭会阻塞直到 Chrome 进程退出，常需 1～3+ 秒，是「关浏览器后感觉卡一下」的主因
            await context.close()
            if browser:
                await browser.close()


async def _fetch_multi_queries_single_browser_async(
    *,
    queries: list[str],
    num_pages: int,
    engine: str,
    timeout_ms: int,
    sorry_wait_timeout_sec: int,
    headless: bool,
    profile_dir: str | None,
) -> list[tuple[int, int, str, str, str]]:
    """
    单窗口多标签页：同一浏览器下开 (n_queries * num_pages) 个 tab，每条查询的每一页一个 tab，并行 goto 后并行取 content。
    返回 [(query_idx, pageno, query, html, url), ...]，便于按 query_idx 合并多页。
    """
    from playwright.async_api import async_playwright

    n = len(queries)
    if n == 0:
        return []
    num_pages = max(1, min(5, int(num_pages)))
    # 展平：(query_idx, pageno) -> url；共 n * num_pages 个 tab
    slot_urls: list[tuple[int, int, str]] = []
    for qi in range(n):
        for pageno in range(1, num_pages + 1):
            url = _build_search_url(engine, queries[qi], pageno)
            slot_urls.append((qi, pageno, url))
    urls_flat = [u for _qi, _p, u in slot_urls]
    n_tabs = len(urls_flat)
    user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
    viewport = {"width": 1280, "height": 720}
    proxy = get_playwright_proxy()

    async with async_playwright() as p:
        browser = None
        if profile_dir and engine == "google":
            try:
                context = await p.chromium.launch_persistent_context(
                    profile_dir,
                    headless=headless,
                    channel="chrome",
                    viewport=viewport,
                    locale="en-US",
                    user_agent=user_agent,
                    accept_downloads=False,
                    proxy=proxy,
                )
            except Exception:
                try:
                    browser = await p.chromium.launch(headless=headless, channel="chrome")
                except Exception:
                    browser = await p.chromium.launch(headless=headless)
                context = await browser.new_context(
                    user_agent=user_agent, viewport=viewport, locale="en-US", proxy=proxy
                )
        else:
            try:
                browser = await p.chromium.launch(headless=headless, channel="chrome")
            except Exception:
                browser = await p.chromium.launch(headless=headless)
            context = await browser.new_context(
                user_agent=user_agent, viewport=viewport, locale="en-US", proxy=proxy
            )

        try:
            pages = [await context.new_page() for _ in range(n_tabs)]

            # 多标签页并行：n_tabs 个 tab 同时 goto，再并行取 content
            async def load_one(i: int) -> None:
                await pages[i].goto(urls_flat[i], wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    await pages[i].wait_for_load_state("load", timeout=timeout_ms)
                except Exception:
                    pass

            await asyncio.gather(*[load_one(i) for i in range(n_tabs)])

            if engine == "google" and pages:
                wait_until = time.time() + max(30, sorry_wait_timeout_sec)
                sorry_prompt_shown = False
                while time.time() < wait_until:
                    current_url = pages[0].url or ""
                    if "/sorry" not in current_url and "google.com/sorry" not in current_url:
                        break
                    if not sorry_prompt_shown:
                        sorry_prompt_shown = True
                        print("\n[搜索] 检测到 Google 验证页（/sorry），请在浏览器中完成验证，程序将自动继续…\n")
                    await asyncio.sleep(2)
                try:
                    accept_btn = pages[0].locator(
                        'button:has-text("Accept all"), button:has-text("I agree"), [aria-label*="Accept"]'
                    ).first
                    if await accept_btn.is_visible(timeout=2000):
                        await accept_btn.click()
                        await asyncio.sleep(0.5)
                except Exception:
                    pass

            await asyncio.sleep(0.5)  # 给 DOM 一点稳定时间，避免过长等待
            contents = await asyncio.gather(*[page.content() for page in pages])
            return [
                (slot_urls[i][0], slot_urls[i][1], queries[slot_urls[i][0]], contents[i], pages[i].url or urls_flat[i])
                for i in range(n_tabs)
            ]
        finally:
            await context.close()
            if browser:
                await browser.close()


def web_search_multi_queries(
    queries: list[str],
    *,
    engine: str = "google",
    num_pages: int = 1,
    headless: bool = False,
    use_browser: bool = True,
    timeout_ms: int = 25000,
    sorry_wait_timeout_sec: int = _SORRY_PAGE_WAIT_TIMEOUT_SEC,
    top_n: int = 10,
    api_key: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """
    并行多查询：use_browser=True 时单窗口多标签页 Playwright；use_browser=False 时用 HTTP 抓取（不依赖本地浏览器，适合百度等）。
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
    num_pages = max(1, min(5, int(num_pages)))
    top_n = max(1, min(50, int(top_n)))

    try:
        if use_browser:
            profile_dir = _BROWSER_USER_DATA_DIR
            try:
                os.makedirs(profile_dir, exist_ok=True)
            except OSError:
                profile_dir = None
            raw_tuples = asyncio.run(
                _fetch_multi_queries_single_browser_async(
                    queries=q_list,
                    num_pages=num_pages,
                    engine=engine,
                    timeout_ms=timeout_ms,
                    sorry_wait_timeout_sec=sorry_wait_timeout_sec,
                    headless=headless,
                    profile_dir=profile_dir,
                )
            )
        else:
            raw_tuples = asyncio.run(
                _fetch_multi_queries_http_async(
                    queries=q_list,
                    num_pages=num_pages,
                    engine=engine,
                )
            )
    except Exception as e:
        logger.exception("多查询抓取失败")
        return {"success": False, "error": str(e)}

    # 全部汇总：按 (query_idx, pageno) 排序后合并为一份大文档，再交给一次 LLM 选出最终结果
    raw_tuples.sort(key=lambda x: (x[0], x[1]))
    all_raw: list[dict] = []
    final_url = ""
    last_qi = -1
    last_pageno = 0
    for query_idx, pageno, query, html, url in raw_tuples:
        if url:
            final_url = url
        if query_idx != last_qi:
            all_raw.append({
                "d": 0, "tag": "span",
                "text": f"--- 查询: {query} ---",
                "href": "",
            })
            last_qi = query_idx
            last_pageno = 0
        if pageno > 1 and pageno != last_pageno:
            all_raw.append({
                "d": 0, "tag": "span",
                "text": f"--- Page {pageno} ---",
                "href": "",
            })
            last_pageno = pageno
        page_nodes = _parse_and_walk_html(html) if html else []
        page_nodes = _filter_and_dedupe_nodes(page_nodes)
        all_raw.extend(page_nodes)

    if not all_raw:
        return {
            "success": True,
            "results": [],
            "results_per_query": [{
                "query": " | ".join(q_list),
                "success": False,
                "results": [],
                "tree": "",
                "url": final_url,
                "error": "未解析到任何内容",
            }],
        }

    tree = _nodes_to_simple_html(all_raw)
    combined_instruction = (
        "综合以下多话题、多页搜索结果，请选出综合价值最高的若干条（去重，同一来源只保留一条）。"
        "筛选时综合考虑：① 与各话题的关联度；② 对可能话题的有益程度（是否有助于回答或拓展用户可能关心的问题、是否对理解/实践有实质帮助）；"
        "③ 权威性与时效性。按综合价值从高到低排列输出。"
    )
    try:
        results = extract_search_results_via_llm(
            combined_instruction, tree, engine=engine, max_results=top_n,
            api_key=api_key, model=model,
        )
    except Exception as e:
        logger.warning("多查询汇总 LLM 抽取失败: %s", e)
        results = []
    return {
        "success": True,
        "results": results,
        "results_per_query": [{
            "query": " | ".join(q_list),
            "success": True,
            "results": results,
            "tree": tree,
            "url": final_url,
            "error": "",
        }],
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
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.error("Playwright 未安装，请执行: pip install playwright && playwright install chromium")
        return {"success": False, "error": "Playwright 未安装"}

    engine = (engine or "google").strip().lower()
    if engine not in _SEARCH_ENGINES:
        return {"success": False, "error": f"不支持的搜索引擎: {engine}，可选: {', '.join(_SEARCH_ENGINES)}"}

    all_raw: list[dict] = []
    final_url = ""
    num_pages = max(1, min(5, int(num_pages)))  # 1..5

    profile_dir = _BROWSER_USER_DATA_DIR
    try:
        os.makedirs(profile_dir, exist_ok=True)
    except OSError:
        profile_dir = None

    if num_pages > 1:
        try:
            final_url, page_htmls = asyncio.run(
                _fetch_pages_parallel_async(
                    engine=engine,
                    query=query,
                    num_pages=num_pages,
                    timeout_ms=timeout_ms,
                    sorry_wait_timeout_sec=sorry_wait_timeout_sec,
                    headless=headless,
                    profile_dir=profile_dir,
                )
            )
        except Exception as e:
            logger.exception("多页并行抓取失败")
            return {"success": False, "error": str(e), "engine": engine}
        for pageno, html in page_htmls:
            page_nodes = _parse_and_walk_html(html) if html else []
            page_nodes = _filter_and_dedupe_nodes(page_nodes)
            if pageno > 1:
                all_raw.append({"d": 0, "tag": "span", "text": f"--- Page {pageno} ---", "href": ""})
            all_raw.extend(page_nodes)
    else:
        proxy = get_playwright_proxy()
        with sync_playwright() as p:
            browser = None
            if profile_dir and engine == "google":
                try:
                    context = p.chromium.launch_persistent_context(
                        profile_dir,
                        headless=headless,
                        channel="chrome",
                        viewport={"width": 1280, "height": 720},
                        locale="en-US",
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                        ),
                        accept_downloads=False,
                        proxy=proxy,
                    )
                except Exception:
                    browser, context = _launch_non_persistent(p, headless)
            else:
                browser, context = _launch_non_persistent(p, headless)

            try:
                page = context.pages[0] if context.pages else context.new_page()
                page_url = _build_search_url(engine, query, 1)
                page.goto(page_url, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.wait_for_load_state("load", timeout=timeout_ms)
                except Exception:
                    pass

                if engine == "google":
                    wait_until = time.time() + max(30, sorry_wait_timeout_sec)
                    sorry_prompt_shown = False
                    while time.time() < wait_until:
                        current_url = page.url or ""
                        if "/sorry" not in current_url and "google.com/sorry" not in current_url:
                            break
                        if not sorry_prompt_shown:
                            sorry_prompt_shown = True
                            print("\n[搜索] 检测到 Google 验证页（/sorry），请在浏览器中完成验证，程序将自动继续…\n")
                        page.wait_for_timeout(2000)
                    try:
                        accept_btn = page.locator('button:has-text("Accept all"), button:has-text("I agree"), [aria-label*="Accept"]').first
                        if accept_btn.is_visible(timeout=2000):
                            accept_btn.click()
                            page.wait_for_timeout(500)
                    except Exception:
                        pass

                page.wait_for_timeout(2000)
                final_url = page.url or page_url
                try:
                    html = page.content()
                except Exception as e:
                    if "navigating" in str(e).lower() or "changing" in str(e).lower():
                        page.wait_for_timeout(1500)
                        html = page.content()
                    else:
                        raise
                page_nodes = _parse_and_walk_html(html) if html else []
                page_nodes = _filter_and_dedupe_nodes(page_nodes)
                all_raw.extend(page_nodes)
            finally:
                # 关闭会阻塞直到 Chrome 进程退出，常需 1～3+ 秒，是「关浏览器后感觉卡一下」的主因
                context.close()
                if browser:
                    browser.close()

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
            query, html_for_extract, engine=engine, max_results=max_extract_results
        )
    return out


def web_search_google(query: str, **kwargs: Any) -> dict[str, Any]:
    """兼容旧调用：固定使用 Google 的 web_search。"""
    return web_search(query, engine="google", **kwargs)
