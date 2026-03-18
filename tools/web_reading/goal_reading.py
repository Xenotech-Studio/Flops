"""
有目标阅读：针对「阅读与学习」的网页阅读任务。

- 抓取 URL：默认使用无头浏览器（Playwright），走代理；可选 use_browser=False 改用 HTTP 爬虫（httpx）。
- 阅读向瘦身（提炼正文，与「找链接」的搜索瘦身不同）→ 一次 LLM 产出：
  - 简单概括：有没有用、是什么来源、如何介绍内容、是否可靠
  - 与目标相关的 takeaway：可用来回答的要点、有用原文引用
- 并行：页面内链接抽取（同搜索的瘦身+小 agent 结构化），结果放入 readings[].links。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any
from urllib.parse import urljoin

logger = logging.getLogger(__name__)

# 网络代理（与搜索工具一致，读页也默认走代理）
try:
    from tools.proxy_config import get_playwright_proxy, get_proxy_url as _get_proxy_url
except Exception:
    _get_proxy_url = lambda: None
    get_playwright_proxy = lambda: None

# 与搜索抽取共用同一模型与 Key 配置
try:
    from tools.search_engine.engine_crawler import (
        SEARCH_EXTRACT_LLM_MODEL as _READER_LLM_MODEL,
        _SEARCH_EXTRACT_OPENROUTER_API_KEY as _READER_API_KEY_DEFAULT,
    )
except ImportError:
    _READER_LLM_MODEL = "openrouter/qwen/qwen-plus"
    _READER_API_KEY_DEFAULT = ""

_READER_MAX_TEXT_CHARS = 32000  # 瘦身后正文给 LLM 的最大长度，超则截断
_LINK_EXTRACT_MAX_HTML_CHARS = 100000  # 链接抽取时发给 LLM 的简化 HTML 最大长度
_FETCH_TIMEOUT_SEC = 20
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _summarizer_label(summarizer_model_id: str | None, model: str | None) -> str:
    return ((summarizer_model_id or model or "unknown") or "unknown").strip()


def _read_err_prefix(summarizer_model_id: str | None, model: str | None) -> str:
    return f"[页面总结模型: {_summarizer_label(summarizer_model_id, model)}] "


def _fetch_page(url: str) -> tuple[str, str | None]:
    """HTTP 抓取 URL，返回 (html, error)。失败时 html 为空、error 为原因。"""
    try:
        import httpx
    except ImportError:
        return "", "未安装 httpx，请 pip install httpx"
    proxy = _get_proxy_url()
    try:
        r = httpx.get(
            url,
            timeout=_FETCH_TIMEOUT_SEC,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
            proxy=proxy,
        )
        r.raise_for_status()
        return r.text, None
    except httpx.TimeoutException:
        return "", "请求超时"
    except httpx.HTTPStatusError as e:
        return "", f"HTTP {e.response.status_code}"
    except Exception as e:
        return "", str(e)


def _fetch_page_via_browser(url: str, headless: bool = True) -> tuple[str, str | None]:
    """用 Playwright 打开浏览器单页抓取 URL，返回 (html, error)。headless=True 时无需显示器，适合 Linux 服务器。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "", "未安装 playwright，请 pip install playwright && playwright install chromium"
    try:
        proxy = get_playwright_proxy()
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=headless, channel="chrome")
            except Exception:
                browser = p.chromium.launch(headless=headless)
            try:
                context = browser.new_context(
                    user_agent=_USER_AGENT,
                    viewport={"width": 1280, "height": 720},
                    locale="zh-CN",
                    proxy=proxy,
                )
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=_FETCH_TIMEOUT_SEC * 1000)
                try:
                    page.wait_for_load_state("load", timeout=_FETCH_TIMEOUT_SEC * 1000)
                except Exception:
                    pass
                html = page.content()
                return html, None
            finally:
                browser.close()
    except Exception as e:
        return "", str(e)


async def _fetch_pages_via_browser_async(urls: list[str], headless: bool = True) -> list[tuple[str, str | None]]:
    """单窗口多 tab 并行用 Playwright 抓取多个 URL。headless=True 时无需显示器，适合 Linux 服务器。"""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return [("", "未安装 playwright")] * len(urls)
    if not urls:
        return []
    n = len(urls)
    proxy = get_playwright_proxy()
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=headless, channel="chrome")
        except Exception:
            browser = await p.chromium.launch(headless=headless)
        context = await browser.new_context(
            user_agent=_USER_AGENT,
            viewport={"width": 1280, "height": 720},
            locale="zh-CN",
            proxy=proxy,
        )
        try:
            pages = [await context.new_page() for _ in range(n)]

            async def load_one(i: int) -> tuple[str, str | None]:
                try:
                    await pages[i].goto(urls[i], wait_until="domcontentloaded", timeout=_FETCH_TIMEOUT_SEC * 1000)
                    try:
                        await pages[i].wait_for_load_state("load", timeout=_FETCH_TIMEOUT_SEC * 1000)
                    except Exception:
                        pass
                    content = await pages[i].content()
                    return (content, None)
                except Exception as e:
                    return ("", str(e))

            return list(await asyncio.gather(*[load_one(i) for i in range(n)]))
        finally:
            await context.close()
            await browser.close()


def slim_page_for_reading(html: str, url: str = "") -> dict[str, Any]:
    """
    阅读向瘦身：从整页 HTML 中提炼可读正文（与「找链接」的搜索瘦身不同，目标是保留文章主体便于理解与概括）。

    优先用 trafilatura 抽取正文；若无则用 BeautifulSoup 做简单剥离（script/style 去掉，取 body 文本）。
    返回 {"title": str, "main_text": str, "slimmed_with": "trafilatura"|"bs4"}。
    """
    title = ""
    main_text = ""
    slimmed_with = "none"

    # 1) trafilatura：专门做正文抽取，适合文章/博客/新闻
    try:
        import trafilatura
        doc = trafilatura.extract(html, include_comments=False, include_tables=True, output_format="txt")
        if doc and doc.strip():
            main_text = doc.strip()
            slimmed_with = "trafilatura"
        meta = trafilatura.extract_metadata(html)
        if meta and getattr(meta, "title", None):
            title = (meta.title or "").strip()
    except ImportError:
        pass
    except Exception as e:
        logger.debug("trafilatura 抽取失败: %s", e)

    # 2) 若 trafilatura 未抽到正文，用 BeautifulSoup 兜底
    if not main_text and html:
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup.find_all(["script", "style", "nav", "footer", "aside", "form"]):
                tag.decompose()
            t = soup.find("title")
            if t and t.get_text():
                title = t.get_text().strip()
            body = soup.find("body") or soup
            if body:
                main_text = body.get_text(separator="\n", strip=True)
            if main_text:
                slimmed_with = "bs4"
        except Exception as e:
            logger.debug("bs4 兜底失败: %s", e)

    if not title and url:
        try:
            from urllib.parse import urlparse
            p = urlparse(url)
            title = p.netloc or url[:50]
        except Exception:
            pass

    return {"title": title or "(无标题)", "main_text": main_text, "slimmed_with": slimmed_with}


def _parse_reading_result_json(raw: str) -> dict[str, Any]:
    """从 LLM 返回中解析出概括与 takeaway 的 JSON 对象。"""
    raw = (raw or "").strip()
    if not raw:
        return {}
    # 尝试直接解析
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    # 尝试从 ```json ... ``` 中取出
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    # 找第一个 { 到最后一个 }
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            pass
    return {}


def _parse_first_json_array(raw_text: str) -> list | None:
    """从 LLM 返回文本中解析第一个 JSON 数组。"""
    raw = (raw_text or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*(\[\s*\{.*?\}\s*\])\s*```", raw, flags=re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    start, end = raw.find("["), raw.rfind("]")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            pass
    return None


def _normalize_link_url(href: str, base_url: str) -> str:
    """将相对或协议相对 URL 转为绝对 URL。"""
    h = (href or "").strip()
    if not h:
        return ""
    if h.startswith("//"):
        return "https:" + h
    if h.startswith("http://") or h.startswith("https://"):
        return h
    try:
        return urljoin(base_url, h)
    except Exception:
        return h


def extract_links_from_html(
    html: str,
    page_url: str,
    goal: str,
    *,
    max_links: int = 30,
    max_html_chars: int = _LINK_EXTRACT_MAX_HTML_CHARS,
    api_key: str | None = None,
    model: str | None = None,
    litellm_api_base: str | None = None,
    summarizer_model_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    从页面 HTML 中瘦身（与搜索引擎同 pipeline：解析→过滤去重→简化 HTML）后，
    用 LLM 按目标抽取「与目标相关的」链接，返回 [{title, url, desc}, ...]。
    """
    try:
        from tools.search_engine.engine_crawler import (
            _parse_and_walk_html,
            _filter_and_dedupe_nodes,
            _nodes_to_simple_html,
        )
    except ImportError:
        logger.warning("无法导入 engine_crawler，跳过页面内链接抽取")
        return []

    if not html or not html.strip():
        return []
    page_url = (page_url or "").strip()
    nodes = _parse_and_walk_html(html)
    nodes = _filter_and_dedupe_nodes(nodes)
    simple_html = _nodes_to_simple_html(nodes)
    if len(simple_html) > max_html_chars:
        simple_html = simple_html[:max_html_chars] + "\n...(已截断)"

    api_key = (api_key or os.environ.get("LITELLM_OPENROUTER_API_KEY") or _READER_API_KEY_DEFAULT or "").strip()
    model = (model or _READER_LLM_MODEL or "").strip()
    if not api_key:
        return []

    n_links = max(1, min(50, max_links))
    system_prompt = """你是一个「页面内链接抽取」助手。你会收到一个目标和一段从网页中抽取并简化后的 HTML（仅保留标签、链接和文本，无样式脚本）。

请从该 HTML 中找出与「目标」相关的、有价值的链接（如进一步阅读、相关文档、参考来源等），输出一个 JSON 数组。数组中每项为对象，包含三个字符串字段：
- title：链接文案或简短标题（20 字以内）
- url：完整绝对 URL（若 HTML 中为相对路径，请根据当前页面 URL 补全为 https 绝对地址）
- desc：与该目标相关的简要说明（20 字以内，可为空字符串）

只输出 JSON 数组，不要其他解释。忽略导航、登录、页脚、广告等与目标无关的链接。最多输出 """ + str(n_links) + """ 条。"""

    user_prompt = f"""当前页面 URL：{page_url}

阅读/抽取目标：{goal}

简化后的页面 HTML：
{simple_html}

请输出与目标相关的链接的 JSON 数组，每项含 title、url、desc。"""

    try:
        import litellm
        _kw: dict[str, Any] = {"api_key": api_key}
        if litellm_api_base and str(litellm_api_base).strip():
            _kw["api_base"] = str(litellm_api_base).strip()
        response = litellm.completion(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0,
            **_kw,
        )
    except Exception as e:
        logger.warning(
            "页面内链接抽取 LLM 失败 [%s]: %s",
            _summarizer_label(summarizer_model_id, model),
            e,
        )
        return []

    content = getattr(response, "choices", None) and response.choices
    if not content:
        return []
    raw_text = getattr(content[0].message, "content", None) or ""
    arr = _parse_first_json_array(raw_text)
    if not isinstance(arr, list):
        return []

    out: list[dict[str, Any]] = []
    for item in arr:
        if not isinstance(item, dict):
            continue
        title = (item.get("title") or "").strip() or "(无标题)"
        href = (item.get("url") or "").strip()
        desc = (item.get("desc") or "").strip()
        url_abs = _normalize_link_url(href, page_url)
        if not url_abs:
            continue
        out.append({"title": title[:80], "url": url_abs, "desc": desc[:200]})
        if len(out) >= max_links:
            break
    return out


def read_page_with_goal(
    url: str,
    goal: str,
    *,
    use_browser: bool = True,
    headless: bool = True,
    max_text_chars: int = _READER_MAX_TEXT_CHARS,
    api_key: str | None = None,
    model: str | None = None,
    litellm_api_base: str | None = None,
    summarizer_model_id: str | None = None,
) -> dict[str, Any]:
    """
    有目标阅读：抓取 URL（HTTP 或浏览器）→ 阅读向瘦身 → 一次 LLM 产出概括与 takeaway。
    use_browser 且 headless=True 时无需显示器，适合 Linux 无显卡服务器。
    """
    html, err = _fetch_page_via_browser(url, headless=headless) if use_browser else _fetch_page(url)
    if err:
        return {
            "url": url,
            "title": "",
            "summary": {},
            "takeaway": {"answers": [], "quotes": []},
            "links": [],
            "error": err,
        }
    res = _read_html_with_goal(
        html,
        url,
        goal,
        max_text_chars=max_text_chars,
        api_key=api_key,
        model=model,
        litellm_api_base=litellm_api_base,
        summarizer_model_id=summarizer_model_id,
    )
    res.setdefault("links", [])
    return res


def _read_html_with_goal(
    html: str,
    url: str,
    goal: str,
    *,
    max_text_chars: int = _READER_MAX_TEXT_CHARS,
    api_key: str | None = None,
    model: str | None = None,
    litellm_api_base: str | None = None,
    summarizer_model_id: str | None = None,
) -> dict[str, Any]:
    """在已有 HTML 上做阅读向瘦身 + 一次 LLM 产出概括与 takeaway。api_key/model 不传时用环境变量与模块默认。不含 links，由上层并行抽取后合并。"""
    out: dict[str, Any] = {
        "url": url,
        "title": "",
        "summary": {},
        "takeaway": {"answers": [], "quotes": []},
        "links": [],
        "error": "",
    }
    slimmed = slim_page_for_reading(html, url)
    title = slimmed.get("title") or ""
    main_text = slimmed.get("main_text") or ""
    out["title"] = title

    if not main_text:
        out["error"] = "页面未抽取出有效正文"
        return out

    if len(main_text) > max_text_chars:
        main_text = main_text[:max_text_chars] + "\n...(已截断)"

    api_key = (api_key or os.environ.get("LITELLM_OPENROUTER_API_KEY") or _READER_API_KEY_DEFAULT or "").strip()
    model = (model or _READER_LLM_MODEL or "").strip()
    if not api_key:
        out["error"] = (
            _read_err_prefix(summarizer_model_id, model)
            + "未配置对应供应商 API Key，无法调用 LLM 做阅读概括"
        )
        out["summarizer_model"] = _summarizer_label(summarizer_model_id, model)
        return out

    system_prompt = """你是一个「有目标阅读」助手。你会收到一个阅读目标和一段从网页中抽取出的正文（已做阅读向瘦身，去除了导航、广告等）。

请基于正文完成两件事：

1) 简单概括（summary）：用 JSON 字段表达，不要 markdown 包裹。
   - useful: 布尔，该页面对本次阅读目标是否有用。
   - source_type: 字符串，来源类型，如「官方文档」「技术博客」「教程」「新闻」「论坛」等。
   - how_introduces: 字符串，简要说明该页是如何介绍相关内容的（角度、结构、侧重点）。
   - reliable: 字符串，简要说明看起来是否可靠（如权威性、时效性、是否有据可查）。
   - brief: 字符串，一两句话概括该页在讲什么。

2) 与目标相关的 takeaway（takeaway）：用 JSON 字段表达。
   - answers: 字符串数组，基于该页能直接回答目标问题的要点（每条一两句，可多条）。
   - quotes: 字符串数组，对理解目标特别有用的原文引用（摘录关键句，保留原意）。

只输出一个 JSON 对象，且必须包含 summary 与 takeaway 两个键。不要输出其他解释。"""

    user_prompt = f"""阅读目标：{goal}

页面标题：{title}
URL：{url}

正文（已瘦身）：
{main_text}

请输出上述要求的 JSON（含 summary 与 takeaway）。"""

    try:
        import litellm
        _kw: dict[str, Any] = {"api_key": api_key}
        if litellm_api_base and str(litellm_api_base).strip():
            _kw["api_base"] = str(litellm_api_base).strip()
        response = litellm.completion(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0,
            **_kw,
        )
    except Exception as e:
        logger.warning("有目标阅读 LLM 调用失败: %s", e)
        out["error"] = _read_err_prefix(summarizer_model_id, model) + str(e)
        out["summarizer_model"] = _summarizer_label(summarizer_model_id, model)
        return out

    content = getattr(response, "choices", None) and response.choices
    if not content:
        out["error"] = _read_err_prefix(summarizer_model_id, model) + "LLM 未返回内容"
        out["summarizer_model"] = _summarizer_label(summarizer_model_id, model)
        return out
    raw_text = getattr(content[0].message, "content", None) or ""
    parsed = _parse_reading_result_json(raw_text)
    if isinstance(parsed.get("summary"), dict):
        out["summary"] = parsed["summary"]
    if isinstance(parsed.get("takeaway"), dict):
        ta = parsed["takeaway"]
        if isinstance(ta.get("answers"), list):
            out["takeaway"]["answers"] = [str(x) for x in ta["answers"] if x]
        if isinstance(ta.get("quotes"), list):
            out["takeaway"]["quotes"] = [str(x) for x in ta["quotes"] if x]
    return out


async def read_pages_with_goal_parallel(
    items: list[dict[str, Any]],
    goal: str,
    *,
    use_browser: bool = True,
    headless: bool = True,
    max_text_chars: int = _READER_MAX_TEXT_CHARS,
    api_key: str | None = None,
    model: str | None = None,
    litellm_api_base: str | None = None,
    summarizer_model_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    两阶段并行：阶段一并行获取页面（浏览器时 headless=True 可无显示器）；阶段二并行 LLM 概括。
    """
    if not items or not goal:
        return []
    indexed = [(i, (it.get("url") or "").strip(), it.get("title", "")) for i, it in enumerate(items)]
    valid = [(idx, url, title) for idx, url, title in indexed if url]
    # 仅对真正无 URL 的项标「无 URL」；有 URL 的项先占位，后续会被抓取结果或 LLM 结果覆盖
    out: list[dict[str, Any]] = []
    for it in items:
        u = (it.get("url") or "").strip()
        out.append({
            "url": u,
            "title": it.get("title", ""),
            "error": "无 URL" if not u else "",
            "summary": {},
            "takeaway": {"answers": [], "quotes": []},
            "links": [],
        })
    if not valid:
        return out

    urls = [url for _idx, url, _title in valid]

    # 阶段一：并行获取所有页面
    if use_browser:
        fetch_results = await _fetch_pages_via_browser_async(urls, headless=headless)
    else:
        raw = await asyncio.gather(
            *[asyncio.to_thread(_fetch_page, url) for url in urls],
            return_exceptions=True,
        )
        fetch_results = [r if isinstance(r, tuple) else ("", str(r)) for r in raw]

    # 阶段二：并行请求 LLM 做瘦身、理解与总结
    no_err = [(idx, url, title, html) for (idx, url, title), (html, err) in zip(valid, fetch_results) if not err]
    err_only = [(idx, url, title, err) for (idx, url, title), (html, err) in zip(valid, fetch_results) if err]
    for idx, url, title, err in err_only:
        out[idx] = {"url": url, "title": title, "error": err or "抓取失败", "summary": {}, "takeaway": {"answers": [], "quotes": []}, "links": []}
    if no_err:
        # 并行：阅读概括 + 页面内链接抽取（同搜索瘦身+LLM 结构化）
        async def read_and_links(idx: int, url: str, title: str, html: str):
            read_task = asyncio.to_thread(
                _read_html_with_goal,
                html,
                url,
                goal,
                max_text_chars=max_text_chars,
                api_key=api_key,
                model=model,
                litellm_api_base=litellm_api_base,
                summarizer_model_id=summarizer_model_id,
            )
            links_task = asyncio.to_thread(
                extract_links_from_html,
                html,
                url,
                goal,
                api_key=api_key,
                model=model,
                litellm_api_base=litellm_api_base,
                summarizer_model_id=summarizer_model_id,
            )
            reading_result, links_list = await asyncio.gather(read_task, links_task)
            if isinstance(reading_result, BaseException):
                return (
                    idx,
                    url,
                    title,
                    {
                        "url": url,
                        "title": title,
                        "error": _read_err_prefix(summarizer_model_id, model) + str(reading_result),
                        "summarizer_model": _summarizer_label(summarizer_model_id, model),
                        "summary": {},
                        "takeaway": {"answers": [], "quotes": []},
                        "links": [],
                    },
                )
            if isinstance(links_list, BaseException):
                links_list = []
            elif not isinstance(links_list, list):
                links_list = []
            reading_result["links"] = links_list
            return idx, url, title, reading_result

        tasks = [read_and_links(idx, url, title, html) for idx, url, title, html in no_err]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for i, r in enumerate(results):
            if isinstance(r, BaseException):
                idx, url, title = no_err[i][0], no_err[i][1], no_err[i][2]
                out[idx] = {
                    "url": url,
                    "title": title,
                    "error": _read_err_prefix(summarizer_model_id, model) + str(r),
                    "summarizer_model": _summarizer_label(summarizer_model_id, model),
                    "summary": {},
                    "takeaway": {"answers": [], "quotes": []},
                    "links": [],
                }
            else:
                _idx, _url, _title, merged = r
                out[_idx] = merged
    return out
