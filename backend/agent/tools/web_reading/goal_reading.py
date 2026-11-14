"""
有目标阅读：针对「阅读与学习」的网页阅读任务。

- 抓取 URL：默认使用无头浏览器（Playwright），走代理；可选 use_browser=False 改用 HTTP 爬虫（httpx）。
- 阅读向瘦身（提炼正文，与「找链接」的搜索瘦身不同）→ 一次 LLM 产出：
  - 简单概括：有没有用、是什么来源、如何介绍内容、是否可靠
  - 与目标相关的 takeaway：可用来回答的要点、有用原文引用
- 并行：页面内链接抽取（同搜索的瘦身+小 agent 结构化），结果放入 readings[url].links。

另：fetch_pages_plain_text_parallel 复用同一套抓取与 slim_page_for_reading，不经 LLM，仅输出去 HTML 后的纯文本（供 Agent 阅读原文）。
"""
from __future__ import annotations

from agent.llm_system.auxiliary_model import auxiliary_completion, temperature_kwargs

import asyncio
import base64
import copy
import json
import logging
import os
import queue
import re
import threading
import time
from collections.abc import Callable
from typing import Any, cast
from urllib.parse import urljoin

from agent.usage_system.metering import parse_usage_from_chunk_or_response, report_llm_usage, stream_extra_kwargs_for_usage

logger = logging.getLogger(__name__)


def _litellm_completion(*, summarizer_model_id: str | None = None, **kwargs: Any) -> Any:
    """产品注入 ID 走公共后端；None 保留独立工具的显式调用参数。"""
    return auxiliary_completion(summarizer_model_id, **kwargs)


# 网络代理：按目标 URL 决定直连/代理（内网与常见国内站直连），可由调用方 use_proxy 强制覆盖
try:
    from agent.llm_system.proxy_config import (
        resolve_playwright_proxy_for_url as _resolve_pw_proxy_impl,  # pyright: ignore[reportUnknownVariableType] —— 源函数返回裸 dict | None（未参数化），下方经 cast 收敛为具体类型
        resolve_proxy_url_for_url as _resolve_proxy_impl,
    )

    def _resolve_pw_proxy(url: str, *, use_proxy: bool | None = None) -> dict[str, Any] | None:
        return cast("dict[str, Any] | None", _resolve_pw_proxy_impl(url, use_proxy=use_proxy))

    def _resolve_proxy(url: str, *, use_proxy: bool | None = None) -> str | None:
        return _resolve_proxy_impl(url, use_proxy=use_proxy)
except Exception:
    def _resolve_pw_proxy(url: str, *, use_proxy: bool | None = None) -> dict[str, Any] | None:
        return None

    def _resolve_proxy(url: str, *, use_proxy: bool | None = None) -> str | None:
        return None

# 进程外浏览器服务：Playwright 不再在本（多线程）进程内启动，改由独立 worker 子进程渲染，
# 避免 fork 多线程进程导致的死锁（见 backend/tools/browser_service）。
try:
    from agent.tools.browser_service.client import get_client as _get_browser_client
except Exception:
    _get_browser_client = None

# 与搜索抽取共用同一模型与 Key 配置
try:
    from agent.tools.search_engine.engine_crawler import (
        SEARCH_EXTRACT_LLM_MODEL as _READER_LLM_MODEL,
        _SEARCH_EXTRACT_OPENROUTER_API_KEY as _READER_API_KEY_DEFAULT,  # pyright: ignore[reportPrivateUsage] —— 与搜索抽取共用同一 Key 配置，同项目内部工具模块间的既定共享
    )
except ImportError:
    _READER_LLM_MODEL = "openrouter/qwen/qwen-plus"  # pyright: ignore[reportConstantRedefinition]
    _READER_API_KEY_DEFAULT = ""  # pyright: ignore[reportConstantRedefinition]

_READER_MAX_TEXT_CHARS = 32000  # 瘦身后正文给 LLM 的最大长度，超则截断
_LINK_EXTRACT_MAX_HTML_CHARS = 100000  # 链接抽取时发给 LLM 的简化 HTML 最大长度
_FETCH_TIMEOUT_SEC = 20
# 原页预览：整段视口宽度 × 视口高度 JPEG（供前端模糊底图；不再只截左上角小块）
_PAGE_PREVIEW_JPEG_QUALITY = 50
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _reader_parameters(
    api_key: str | None, model: str | None, summarizer_model_id: str | None,
) -> tuple[str, str]:
    if summarizer_model_id is not None:
        # 包含空 ID：产品缺模型由公共调用入口报错，绝不能当作独立工具默认配置。
        return "", summarizer_model_id
    return (
        (api_key or os.environ.get("LITELLM_OPENROUTER_API_KEY") or _READER_API_KEY_DEFAULT or "").strip(),
        (model or _READER_LLM_MODEL or "").strip(),
    )


def _summarizer_label(summarizer_model_id: str | None, model: str | None) -> str:
    return (summarizer_model_id if summarizer_model_id is not None else model or "unknown").strip() or "unconfigured"


def _read_err_prefix(summarizer_model_id: str | None, model: str | None) -> str:
    return f"[页面总结模型: {_summarizer_label(summarizer_model_id, model)}] "


def _fetch_page(url: str, use_proxy: bool | None = None) -> tuple[str, str | None]:
    """HTTP 抓取 URL，返回 (html, error)。失败时 html 为空、error 为原因。

    proxy 按目标 URL 解析（内网与常见国内站直连）；use_proxy 显式 True/False 时强制覆盖。"""
    try:
        import httpx
    except ImportError:
        return "", "未安装 httpx，请 pip install httpx"
    proxy = _resolve_proxy(url, use_proxy=use_proxy)
    try:
        r = httpx.get(
            url,
            timeout=_FETCH_TIMEOUT_SEC,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
            proxy=proxy,
            trust_env=False,  # 只认显式 proxy，不叠加进程 env
        )
        r.raise_for_status()
        return r.text, None
    except httpx.TimeoutException:
        return "", "请求超时"
    except httpx.HTTPStatusError as e:
        return "", f"HTTP {e.response.status_code}"
    except Exception as e:
        return "", str(e)


def _fetch_page_via_browser(
    url: str, headless: bool = True, use_proxy: bool | None = None
) -> tuple[str, str | None]:
    """经进程外浏览器服务渲染单页，返回 (html, error)。服务不可用时降级 HTTP。

    同步接口（仅被同步的 read_page_with_goal 使用）：通过 client.render_sync 把渲染调度到
    API 主事件循环执行，因此不可在事件循环线程内调用。不再在本进程内启动 Playwright。"""
    client = _get_browser_client() if _get_browser_client else None
    if client is not None:
        try:
            pages = client.render_sync(
                [{"url": url}],
                opts={"headless": headless,
                      "proxy": _resolve_pw_proxy(url, use_proxy=use_proxy),
                      "want_preview": False, "timeout_ms": _FETCH_TIMEOUT_SEC * 1000},
            )
            page = pages[0] if pages else {}
            if page.get("error"):
                return "", page["error"]
            return page.get("html") or "", None
        except Exception as e:
            logger.warning("browser service 渲染失败（sync），降级 HTTP: %s", e)
    return _fetch_page(url, use_proxy)



def _fetch_failed_reading(url: str, title: str, err: str) -> dict[str, Any]:
    return {
        "url": url,
        "title": title,
        "error": err or "抓取失败",
        "summary": {},
        "takeaway": {"answers": [], "quotes": []},
        "links": [],
    }


async def _playwright_page_preview_jpeg_data_url(page: Any) -> str | None:  # pyright: ignore[reportUnusedFunction] —— 现由 browser_service 子进程内的等效逻辑接管，本函数暂留作为进程内 Playwright 路径的历史实现
    """整页视口宽度（与浏览器 viewport 同宽，顶到视口底）JPEG，data URL。失败返回 None。"""
    try:
        vp_raw = page.viewport_size
        vp: dict[str, Any] = cast("dict[str, Any]", vp_raw) if isinstance(vp_raw, dict) else {}
        w = int(vp.get("width") or 1280)
        h = int(vp.get("height") or 720)
        w = max(320, min(w, 2560))
        h = max(200, min(h, 1600))
        raw = await page.screenshot(
            type="jpeg",
            quality=_PAGE_PREVIEW_JPEG_QUALITY,
            clip={"x": 0, "y": 0, "width": w, "height": h},
        )
        if not raw:
            return None
        b64 = base64.standard_b64encode(raw).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"
    except Exception:
        logger.debug("page preview screenshot failed", exc_info=True)
        return None


def _reading_keys_for_items(items: list[dict[str, Any]]) -> list[str]:
    """
    每条 item 对应 readings 对象的一个键：一般为 URL；无 URL 为 __no_url__:{下标}；
    同一批内重复 URL 用 {url}::__{下标} 保证唯一。
    """
    from collections import Counter

    urls = [(it.get("url") or "").strip() for it in items]
    cnt = Counter(u for u in urls if u)
    keys: list[str] = []
    for i, u in enumerate(urls):
        if not u:
            keys.append(f"__no_url__:{i}")
        elif cnt[u] > 1:
            keys.append(f"{u}::__{i}")
        else:
            keys.append(u)
    return keys


def _emit_reading_entry(
    stream_sink: Callable[[dict[str, Any]], None] | None,
    result_key: str,
    reading: dict[str, Any],
) -> None:
    """每页完成后向工具结果注入 readings[result_key]（chunk 字段 readings_by_url）。"""
    if stream_sink is None:
        return
    try:
        stream_sink({"readings_by_url": {result_key: copy.deepcopy(reading)}})
    except Exception:
        logger.debug("read_pages stream_sink emit failed", exc_info=True)


def _sanitize_plain_page_for_stream(page: dict[str, Any]) -> dict[str, Any]:
    """流式下发给前端：绝不带上 text_full。"""
    out = copy.deepcopy(page)
    out.pop("text_full", None)
    return out


def _emit_plain_page(
    stream_sink: Callable[[dict[str, Any]], None] | None,
    result_key: str,
    page: dict[str, Any],
) -> None:
    """向工具结果注入 pages[result_key]（chunk 字段 pages_by_url）。"""
    if stream_sink is None:
        return
    try:
        stream_sink({"pages_by_url": {result_key: _sanitize_plain_page_for_stream(page)}})
    except Exception:
        logger.debug("fetch_pages_plain_text stream_sink emit failed", exc_info=True)


def _plain_row_streaming_placeholder(url: str, title: str, *, phase: str) -> dict[str, Any]:
    return {
        "url": url,
        "title": title or "",
        "loading": True,
        "phase": phase,
        "text_plain": "",
        "error": "",
    }


def _reading_with_preview(d: dict[str, Any], preview: str | None) -> dict[str, Any]:
    out = copy.deepcopy(d)
    if preview:
        out["page_preview_data_url"] = preview
    return out


def _reading_placeholder(
    url: str,
    title: str,
    *,
    phase: str = "opening",
    llm_raw: str = "",
    error: str = "",
    loading: bool = True,
) -> dict[str, Any]:
    """打开 tab / 开始请求时的占位；reading/llm 阶段带 llm_raw（可先为空串）。"""
    d: dict[str, Any] = {
        "url": url,
        "title": title or "",
        "loading": loading,
        "phase": phase,
        "summary": {},
        "takeaway": {"answers": [], "quotes": []},
        "links": [],
        "error": error,
    }
    if phase in ("reading", "llm") or llm_raw:
        d["llm_raw"] = llm_raw
    return d


_READING_SYSTEM_PROMPT = """你是一个「有目标阅读」助手。你会收到一个阅读目标和一段从网页中抽取出的正文（已做阅读向瘦身，去除了导航、广告等）。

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


def _litellm_reading_stream_worker(
    q: "queue.Queue[tuple[str, Any]]",
    *,
    model: str,
    api_key: str,
    litellm_api_base: str | None,
    user_prompt: str,
    summarizer_model_id: str | None = None,
) -> None:
    acc = ""
    try:
        _kw: dict[str, Any] = {"api_key": api_key, "stream": True}
        if litellm_api_base and str(litellm_api_base).strip():
            _kw["api_base"] = str(litellm_api_base).strip()
        _lid = (summarizer_model_id or model or "").strip()
        _kw.update(stream_extra_kwargs_for_usage(_lid))
        resp = _litellm_completion(
            summarizer_model_id=summarizer_model_id,
            model=model,
            messages=[
                {"role": "system", "content": _READING_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            **temperature_kwargs(model, 0),
            **_kw,
        )
        last_u = None
        for chunk in resp:
            _pu = parse_usage_from_chunk_or_response(chunk)
            if _pu:
                last_u = _pu
            chs: list[Any] = getattr(chunk, "choices", None) or []
            if not chs:
                continue
            delta = getattr(chs[0], "delta", None)
            piece = getattr(delta, "content", None) if delta else None
            if piece:
                acc += piece
                q.put(("delta", acc))
        if _lid and last_u:
            report_llm_usage(_lid, last_u)
        q.put(("done", acc))
    except Exception as e:
        logger.warning("有目标阅读 LLM 流式失败: %s", e)
        q.put(("err", str(e)))


def _build_reading_from_llm_text(
    raw_text: str,
    url: str,
    page_title: str,
    summarizer_model_id: str | None,
    model: str | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "url": url,
        "title": page_title,
        "summary": {},
        "takeaway": {"answers": [], "quotes": []},
        "links": [],
        "error": "",
    }
    if summarizer_model_id is not None:
        out["summarizer_model"] = summarizer_model_id
    if not (raw_text or "").strip():
        out["error"] = _read_err_prefix(summarizer_model_id, model) + "LLM 未返回内容"
        out["summarizer_model"] = _summarizer_label(summarizer_model_id, model)
        return out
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


async def _drain_reading_llm_stream(
    q: "queue.Queue[tuple[str, Any]]",
    worker: threading.Thread,
    stream_sink: Callable[[dict[str, Any]], None],
    result_key: str,
    url: str,
    display_title: str,
    *,
    page_preview_data_url: str | None = None,
    min_interval_sec: float = 0.07,
    min_chars: int = 20,
) -> tuple[str, str | None]:
    """消费流式 LLM；返回 (完整 raw, 错误信息或 None)。"""
    acc = ""
    last_emit_t = 0.0
    last_emit_len = 0

    def emit_llm_partial() -> None:
        nonlocal last_emit_t, last_emit_len
        ph = _reading_placeholder(
            url,
            display_title,
            phase="llm",
            llm_raw=acc,
            loading=True,
        )
        _emit_reading_entry(
            stream_sink,
            result_key,
            _reading_with_preview(ph, page_preview_data_url),
        )
        last_emit_t = time.monotonic()
        last_emit_len = len(acc)

    deadline = time.monotonic() + 300.0
    while time.monotonic() < deadline:
        drained = False
        try:
            while True:
                typ, data = q.get_nowait()
                drained = True
                if typ == "delta":
                    acc = str(data)
                elif typ == "done":
                    acc = str(data)
                    if acc:
                        emit_llm_partial()
                    return acc, None
                elif typ == "err":
                    return "", str(data)
        except queue.Empty:
            pass
        now = time.monotonic()
        if acc and len(acc) - last_emit_len >= min_chars:
            emit_llm_partial()
        elif acc and now - last_emit_t >= min_interval_sec * 2 and len(acc) > last_emit_len:
            emit_llm_partial()
        if not worker.is_alive() and not drained:
            try:
                typ, data = q.get_nowait()
                if typ == "done":
                    return str(data), None
                if typ == "err":
                    return "", str(data)
            except queue.Empty:
                break
        await asyncio.sleep(0.02)
    return acc or "", "LLM 流超时"


async def _async_read_and_links_merge(
    html: str,
    url: str,
    title: str,
    goal: str,
    *,
    max_text_chars: int,
    api_key: str | None,
    model: str | None,
    litellm_api_base: str | None,
    summarizer_model_id: str | None,
    stream_sink: Callable[[dict[str, Any]], None] | None = None,
    result_key: str | None = None,
    page_preview_data_url: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """
    单页：LLM 概括 + 链接抽取合并。
    若传入 stream_sink + result_key：打开后即由上层注入占位；此处 HTML 就绪后流式 LLM（llm_raw），
    再解析 JSON 写入 summary/takeaway，最后发一条 loading=false。
    返回 (merged, streamed_final) — streamed_final 为 True 表示已自行 emit 最终结果，调用方勿再推全量。
    """
    if stream_sink and result_key:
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
        slimmed = slim_page_for_reading(html, url)
        page_title = (slimmed.get("title") or "").strip() or (title or "")
        main_text = slimmed.get("main_text") or ""
        display_title = page_title or title or url

        if not main_text:
            err_out: dict[str, Any] = {
                "url": url,
                "title": display_title,
                "error": "页面未抽取出有效正文",
                "summary": {},
                "takeaway": {"answers": [], "quotes": []},
                "links": [],
                "loading": False,
                "phase": "done",
            }
            _emit_reading_entry(
                stream_sink, result_key, _reading_with_preview(err_out, page_preview_data_url)
            )
            try:
                await links_task
            except Exception:
                pass
            return err_out, True

        if len(main_text) > max_text_chars:
            main_text = main_text[:max_text_chars] + "\n...(已截断)"

        ak, md = _reader_parameters(api_key, model, summarizer_model_id)
        if not ak and summarizer_model_id is None:
            err_out: dict[str, Any] = {
                "url": url,
                "title": display_title,
                "error": (
                    _read_err_prefix(summarizer_model_id, md)
                    + "未配置对应供应商 API Key，无法调用 LLM 做阅读概括"
                ),
                "summarizer_model": _summarizer_label(summarizer_model_id, md),
                "summary": {},
                "takeaway": {"answers": [], "quotes": []},
                "links": [],
                "loading": False,
                "phase": "done",
            }
            _emit_reading_entry(
                stream_sink, result_key, _reading_with_preview(err_out, page_preview_data_url)
            )
            try:
                await links_task
            except Exception:
                pass
            return err_out, True

        _emit_reading_entry(
            stream_sink,
            result_key,
            _reading_with_preview(
                _reading_placeholder(url, display_title, phase="reading", llm_raw="", loading=True),
                page_preview_data_url,
            ),
        )

        user_prompt = f"""阅读目标：{goal}

页面标题：{page_title}
URL：{url}

正文（已瘦身）：
{main_text}

请输出上述要求的 JSON（含 summary 与 takeaway）。"""

        q: queue.Queue[tuple[str, Any]] = queue.Queue()
        worker = threading.Thread(
            target=_litellm_reading_stream_worker,
            args=(q,),
            kwargs={
                "model": md,
                "api_key": ak,
                "litellm_api_base": litellm_api_base,
                "user_prompt": user_prompt,
                "summarizer_model_id": summarizer_model_id,
            },
            daemon=True,
        )
        worker.start()
        raw_text, stream_err = await _drain_reading_llm_stream(
            q,
            worker,
            stream_sink,
            result_key,
            url,
            display_title,
            page_preview_data_url=page_preview_data_url,
        )
        worker.join(timeout=5.0)

        try:
            links_list = await asyncio.wait_for(links_task, timeout=120.0)
        except BaseException:
            links_list = []
        if not isinstance(links_list, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— extract_links_from_html 声明返回 list[dict[str, Any]]，此处仍对并发任务结果做防御性形状校验
            links_list = []

        if stream_err:
            err_out: dict[str, Any] = {
                "url": url,
                "title": display_title,
                "error": _read_err_prefix(summarizer_model_id, md) + stream_err,
                "summarizer_model": _summarizer_label(summarizer_model_id, md),
                "summary": {},
                "takeaway": {"answers": [], "quotes": []},
                "links": links_list,
                "loading": False,
                "phase": "done",
            }
            _emit_reading_entry(
                stream_sink, result_key, _reading_with_preview(err_out, page_preview_data_url)
            )
            return err_out, True

        reading_result = _build_reading_from_llm_text(
            raw_text, url, display_title, summarizer_model_id, md
        )
        reading_result["links"] = links_list
        reading_result["loading"] = False
        reading_result["phase"] = "done"
        _emit_reading_entry(
            stream_sink, result_key, _reading_with_preview(reading_result, page_preview_data_url)
        )
        return reading_result, True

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
            {
                "url": url,
                "title": title,
                "error": _read_err_prefix(summarizer_model_id, model) + str(reading_result),
                "summarizer_model": _summarizer_label(summarizer_model_id, model),
                "summary": {},
                "takeaway": {"answers": [], "quotes": []},
                "links": [],
            },
            False,
        )
    if isinstance(links_list, BaseException):
        links_list = []
    elif not isinstance(links_list, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— extract_links_from_html 声明返回 list[dict[str, Any]]，此处仍对并发任务结果做防御性形状校验
        links_list = []
    reading_result["links"] = links_list
    return reading_result, False


async def _read_pages_browser_per_tab(
    valid: list[tuple[str, str, str]],
    goal: str,
    *,
    headless: bool,
    max_text_chars: int,
    api_key: str | None,
    model: str | None,
    litellm_api_base: str | None,
    summarizer_model_id: str | None,
    stream_sink: Callable[[dict[str, Any]], None] | None = None,
    use_proxy: bool | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """
    每 URL 一条协程：经进程外浏览器服务渲染，拿到 HTML 后立刻跑该页 LLM，不等待其它 URL。
    valid 每项为 (readings 结果键, url, title)。浏览器服务不可用/异常时降级为 HTTP 抓取
    （_fetch_page），保证可用性；不再在本进程内启动 Playwright（避免 fork 死锁）。
    """
    if not valid:
        return []
    client = _get_browser_client() if _get_browser_client else None
    want_preview = stream_sink is not None

    async def tab_pipeline(slot: int) -> tuple[str, dict[str, Any]]:
        result_key, url, title = valid[slot][0], valid[slot][1], valid[slot][2]
        if stream_sink:
            _emit_reading_entry(
                stream_sink, result_key,
                _reading_placeholder(url, title, phase="opening"),
            )

        preview_holder: dict[str, Any] = {"preview": None}

        def _on_event(ev: dict[str, Any]) -> None:
            if ev.get("kind") == "preview" and ev.get("data_url"):
                preview_holder["preview"] = ev["data_url"]
                if stream_sink:
                    _emit_reading_entry(stream_sink, result_key, {
                        "url": url, "title": title,
                        "page_preview_data_url": ev["data_url"],
                        "loading": True, "phase": "page_preview",
                        "summary": {}, "takeaway": {"answers": [], "quotes": []},
                        "links": [], "error": "",
                    })

        html: str | None = None
        err: str | None = None
        if client is not None:
            try:
                pages = await client.render(
                    [{"url": url}],
                    # proxy 逐 URL 解析：同一批里国内站直连、境外站走代理互不影响
                    opts={"headless": headless,
                          "proxy": _resolve_pw_proxy(url, use_proxy=use_proxy),
                          "want_preview": want_preview,
                          "timeout_ms": _FETCH_TIMEOUT_SEC * 1000},
                    on_event=_on_event,
                )
                page = pages[0] if pages else {}
                err = page.get("error") or None
                html = page.get("html") or None
                if page.get("preview"):
                    preview_holder["preview"] = page["preview"]
            except Exception as e:
                logger.warning("browser service 渲染失败，降级 HTTP: %s", e)
                html, err = None, None  # 触发下方 HTTP 兜底
        if html is None and not err:
            raw = await asyncio.to_thread(_fetch_page, url, use_proxy)
            html, err = raw if isinstance(raw, tuple) else ("", str(raw))  # pyright: ignore[reportUnnecessaryIsInstance] —— _fetch_page 声明返回 tuple[str, str | None]，此处仍按 asyncio.to_thread 结果做防御性形状校验

        preview_data_url = preview_holder["preview"]
        if err or not html:
            failed = _fetch_failed_reading(url, title, err or "抓取失败")
            failed["loading"] = False
            failed["phase"] = "done"
            _emit_reading_entry(stream_sink, result_key, failed)
            return (result_key, failed)

        merged, _streamed = await _async_read_and_links_merge(
            html, url, title, goal,
            max_text_chars=max_text_chars, api_key=api_key, model=model,
            litellm_api_base=litellm_api_base, summarizer_model_id=summarizer_model_id,
            stream_sink=stream_sink, result_key=result_key if stream_sink else None,
            page_preview_data_url=preview_data_url,
        )
        if preview_data_url:
            merged["page_preview_data_url"] = preview_data_url
        if stream_sink:
            _emit_reading_entry(stream_sink, result_key, merged)
        return (result_key, merged)

    results = await asyncio.gather(
        *[tab_pipeline(i) for i in range(len(valid))],
        return_exceptions=True,
    )
    out_pairs: list[tuple[str, dict[str, Any]]] = []
    for i, r in enumerate(results):
        result_key, url, title = valid[i][0], valid[i][1], valid[i][2]
        if isinstance(r, BaseException):
            err_d: dict[str, Any] = {
                "url": url, "title": title,
                "error": _read_err_prefix(summarizer_model_id, model) + str(r),
                "summarizer_model": _summarizer_label(summarizer_model_id, model),
                "summary": {}, "takeaway": {"answers": [], "quotes": []},
                "links": [], "loading": False, "phase": "done",
            }
            _emit_reading_entry(stream_sink, result_key, err_d)
            out_pairs.append((result_key, err_d))
        else:
            out_pairs.append(r)
    return out_pairs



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
        import trafilatura  # pyright: ignore[reportMissingImports] —— 可选依赖，未安装时走 ImportError 分支用 bs4 兜底

        doc = cast(
            "str | None",
            trafilatura.extract(html, include_comments=False, include_tables=True, output_format="txt"),  # pyright: ignore[reportUnknownMemberType]
        )
        if doc and doc.strip():
            main_text = doc.strip()
            slimmed_with = "trafilatura"
        meta = cast(Any, trafilatura.extract_metadata(html))  # pyright: ignore[reportUnknownMemberType]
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


def strip_residual_html_to_plain_text(text: str) -> str:
    """
    在 slim_page_for_reading 已抽取正文之后，用纯代码去掉可能残留的 HTML 标签，得到可读纯文本。
    与 fetch_url_rendered(summarize=true) 中交给概括模型的正文同源；此处供 Agent 直接阅读原文场景使用。
    """
    if not (text or "").strip():
        return ""
    try:
        from bs4 import BeautifulSoup

        plain = BeautifulSoup(text, "html.parser").get_text(separator="\n", strip=True)
    except Exception:
        plain = (text or "").strip()
    plain = re.sub(r"\n{3,}", "\n\n", plain).strip()
    return plain


# 超长正文：首尾保留的默认字符量（中间丢弃或仅写入 FlowDoc 全文时仍给 Agent 看首尾）。
# 故意偏小，避免单页「预览」就占满主对话上下文的显著比例；需要更长可传 head_keep_chars / tail_keep_chars。
_PLAIN_HEAD_TAIL_DEFAULT_HEAD = 3000
_PLAIN_HEAD_TAIL_DEFAULT_TAIL = 3000
# oversize_policy=full 时的硬上限，防止单次工具结果过大
_PLAIN_FULL_ABSOLUTE_MAX_CHARS = 2_000_000


def slim_html_to_plain_text_page(
    html: str,
    url: str,
    title_hint: str,
) -> dict[str, Any]:
    """抓取得到的 HTML → 阅读向瘦身 → 去标签纯文本（不截断；不调用概括 LLM）。"""
    slim = slim_page_for_reading(html, url)
    page_title = (slim.get("title") or "").strip() or (title_hint or "").strip()
    main = slim.get("main_text") or ""
    plain = strip_residual_html_to_plain_text(main)
    if not plain.strip():
        return {
            "url": url,
            "title": page_title or "(无标题)",
            "error": "瘦身后正文为空或无法抽取",
            "text_full": "",
            "original_char_count": 0,
            "slimmed_with": slim.get("slimmed_with") or "none",
            "loading": False,
            "phase": "done",
        }
    return {
        "url": url,
        "title": page_title or "(无标题)",
        "error": "",
        "text_full": plain,
        "original_char_count": len(plain),
        "slimmed_with": slim.get("slimmed_with") or "none",
    }


def _head_tail_text(s: str, head: int, tail: int) -> tuple[str, int]:
    """返回 (带省略标记的文本, 中间省略的字符数)。"""
    n = len(s)
    if n <= head + tail:
        return s, 0
    h = max(0, head)
    t = max(0, tail)
    if h + t >= n:
        return s, 0
    omitted = n - h - t
    sep = f"\n\n...[中间已省略 {omitted} 字符]...\n\n"
    return s[:h] + sep + s[n - t :], omitted


def apply_plain_text_delivery_policy(
    page: dict[str, Any],
    *,
    oversize_policy: str,
    threshold: int,
    head_keep: int,
    tail_keep: int,
    full_abs_max: int,
) -> dict[str, Any]:
    """
    根据 oversize_policy 从 text_full 生成 text_plain，并填充 policy_applied / truncated 等。
    flowdoc 策略下若原文超过 threshold：text_plain 为首尾摘要，并置 pending_flowdoc=True 保留 text_full 供上层写入 FlowDoc。
    """
    if page.get("error"):
        out = {**page}
        out.pop("text_full", None)
        out["text_plain"] = ""
        out["truncated"] = False
        out["policy_applied"] = "none"
        out["original_char_count"] = page.get("original_char_count", 0)
        out["loading"] = False
        out["phase"] = "done"
        return out

    text_full = page.get("text_full") or ""
    orig = len(text_full)
    pol = (oversize_policy or "flowdoc").strip().lower()
    thr = max(1, int(threshold))
    hk = max(1000, min(int(head_keep), 200_000))
    tk = max(1000, min(int(tail_keep), 200_000))
    fam = max(10_000, min(int(full_abs_max), _PLAIN_FULL_ABSOLUTE_MAX_CHARS))

    out: dict[str, Any] = {**page}
    out["original_char_count"] = orig
    out["oversize_threshold_chars"] = thr
    out["pending_flowdoc"] = False

    if pol == "full":
        if orig <= fam:
            out["text_plain"] = text_full
            out["truncated"] = False
            out["policy_applied"] = "full"
            out["omitted_middle_chars"] = 0
        else:
            out["text_plain"] = text_full[:fam] + f"\n\n...[已达单次返回硬上限 {fam} 字符，尾部已截断]..."
            out["truncated"] = True
            out["policy_applied"] = "full_hard_cap"
            out["omitted_middle_chars"] = max(0, orig - fam)
        out.pop("text_full", None)
        out["loading"] = False
        out["phase"] = "done"
        return out

    if pol == "flowdoc":
        if orig <= thr:
            out["text_plain"] = text_full
            out["truncated"] = False
            out["policy_applied"] = "flowdoc_not_needed"
            out["omitted_middle_chars"] = 0
            out.pop("text_full", None)
            out["loading"] = False
            out["phase"] = "done"
            return out
        head_tail, omitted = _head_tail_text(text_full, hk, tk)
        out["text_plain"] = head_tail
        out["truncated"] = True
        out["policy_applied"] = "flowdoc"
        out["omitted_middle_chars"] = omitted
        out["pending_flowdoc"] = True
        out["loading"] = True
        out["phase"] = "flowdoc_writing"
        # text_full 保留给上层写入 FlowDoc
        return out

    # head_tail（默认）
    if orig <= thr:
        out["text_plain"] = text_full
        out["truncated"] = False
        out["policy_applied"] = "head_tail_not_needed"
        out["omitted_middle_chars"] = 0
    else:
        head_tail, omitted = _head_tail_text(text_full, hk, tk)
        out["text_plain"] = head_tail
        out["truncated"] = True
        out["policy_applied"] = "head_tail"
        out["omitted_middle_chars"] = omitted
    out.pop("text_full", None)
    out["loading"] = False
    out["phase"] = "done"
    return out


def _plain_row_failed(url: str, title: str, err: str) -> dict[str, Any]:
    return {
        "url": url,
        "title": title or "",
        "error": err or "抓取失败",
        "text_plain": "",
        "slimmed_with": "none",
        "truncated": False,
        "loading": False,
        "phase": "done",
    }


def _plain_row_placeholder(it: dict[str, Any]) -> dict[str, Any]:
    u = (it.get("url") or "").strip()
    return {
        "url": u,
        "title": str(it.get("title") or ""),
        "error": "无 URL" if not u else "",
        "text_plain": "",
        "slimmed_with": "none",
        "truncated": False,
        "loading": False,
        "phase": "skipped",
    }


async def _playwright_tab_get_html_after_load(page: Any, url: str) -> tuple[str | None, str | None]:  # pyright: ignore[reportUnusedFunction] —— 同 _playwright_page_preview_jpeg_data_url，进程内 Playwright 路径的历史实现，现由 browser_service 子进程接管
    """单 tab：加载 URL 后返回整页 HTML；失败返回 (None, error)。"""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=_FETCH_TIMEOUT_SEC * 1000)
        try:
            await page.wait_for_load_state("load", timeout=_FETCH_TIMEOUT_SEC * 1000)
        except Exception:
            pass
        html = await page.content()
        return html, None
    except Exception as e:
        return None, str(e)


async def _plain_pages_browser_per_tab(
    valid: list[tuple[str, str, str]],
    *,
    headless: bool,
    oversize_policy: str,
    threshold: int,
    head_keep: int,
    tail_keep: int,
    full_abs_max: int,
    stream_sink: Callable[[dict[str, Any]], None] | None = None,
    use_proxy: bool | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """与 _read_pages_browser_per_tab 同模型，仅产出纯文本页结果；经进程外浏览器服务渲染，
    服务不可用时降级 HTTP。"""
    if not valid:
        return []
    client = _get_browser_client() if _get_browser_client else None

    async def tab_pipeline(slot: int) -> tuple[str, dict[str, Any]]:
        result_key, url, title = valid[slot][0], valid[slot][1], valid[slot][2]
        if stream_sink:
            _emit_plain_page(
                stream_sink, result_key,
                _plain_row_streaming_placeholder(url, title, phase="opening"),
            )
        html: str | None = None
        err: str | None = None
        if client is not None:
            try:
                pages = await client.render(
                    [{"url": url}],
                    # proxy 逐 URL 解析（同 _read_pages_browser_per_tab）
                    opts={"headless": headless,
                          "proxy": _resolve_pw_proxy(url, use_proxy=use_proxy),
                          "want_preview": False,
                          "timeout_ms": _FETCH_TIMEOUT_SEC * 1000},
                )
                page = pages[0] if pages else {}
                err = page.get("error") or None
                html = page.get("html") or None
            except Exception as e:
                logger.warning("browser service 渲染失败（plain），降级 HTTP: %s", e)
                html, err = None, None
        if html is None and not err:
            raw = await asyncio.to_thread(_fetch_page, url, use_proxy)
            html, err = raw if isinstance(raw, tuple) else ("", str(raw))  # pyright: ignore[reportUnnecessaryIsInstance] —— _fetch_page 声明返回 tuple[str, str | None]，此处仍按 asyncio.to_thread 结果做防御性形状校验
        if err or not html:
            failed = _plain_row_failed(url, title, err or "抓取失败")
            _emit_plain_page(stream_sink, result_key, failed)
            return (result_key, failed)
        if stream_sink:
            _emit_plain_page(
                stream_sink, result_key,
                _plain_row_streaming_placeholder(url, title, phase="extracting"),
            )
        merged = slim_html_to_plain_text_page(html, url, title)
        merged = apply_plain_text_delivery_policy(
            merged, oversize_policy=oversize_policy, threshold=threshold,
            head_keep=head_keep, tail_keep=tail_keep, full_abs_max=full_abs_max,
        )
        _emit_plain_page(stream_sink, result_key, merged)
        return (result_key, merged)

    results = await asyncio.gather(
        *[tab_pipeline(i) for i in range(len(valid))],
        return_exceptions=True,
    )
    out_pairs: list[tuple[str, dict[str, Any]]] = []
    for i, r in enumerate(results):
        result_key, url, title = valid[i][0], valid[i][1], valid[i][2]
        if isinstance(r, BaseException):
            err_d = _plain_row_failed(url, title, str(r))
            _emit_plain_page(stream_sink, result_key, err_d)
            out_pairs.append((result_key, err_d))
        else:
            out_pairs.append(r)
    return out_pairs



async def fetch_pages_plain_text_parallel(
    items: list[dict[str, Any]],
    *,
    use_browser: bool = True,
    headless: bool = True,
    max_text_chars: int = _READER_MAX_TEXT_CHARS,
    oversize_policy: str = "flowdoc",
    head_keep_chars: int = _PLAIN_HEAD_TAIL_DEFAULT_HEAD,
    tail_keep_chars: int = _PLAIN_HEAD_TAIL_DEFAULT_TAIL,
    max_full_chars: int = _PLAIN_FULL_ABSOLUTE_MAX_CHARS,
    stream_sink: Callable[[dict[str, Any]], None] | None = None,
    use_proxy: bool | None = None,
) -> dict[str, Any]:
    """
    并行抓取多 URL：与 summarize 路径相同的抓取与 slim_page_for_reading 瘦身，但不调用概括 LLM；
    对瘦身后正文再 strip_residual_html_to_plain_text，供 Agent 直接阅读。

    oversize_policy 默认 flowdoc：超长时首尾进上下文、全文待写入 FlowDoc（由 handler 完成）；可选 head_tail（超长仅首尾）| full（尽量全文）。

    返回 { success, pages }，pages 的键与 readings 一致（URL / __no_url__:i / 重复 URL 的 url::__i）。
    """
    if not isinstance(items, list):  # pyright: ignore[reportUnnecessaryIsInstance] —— 工具调用入口，运行时实参可能来自未做静态检查的 LLM 工具调用，保留防御性校验
        return {"success": False, "error": "items 不能为空，且需为列表"}
    if not items:
        return {"success": False, "error": "items 不能为空，且需为列表"}
    pol = (oversize_policy or "flowdoc").strip().lower()
    if pol not in ("head_tail", "flowdoc", "full"):
        return {"success": False, "error": f"无效的 oversize_policy: {oversize_policy}，须为 head_tail、flowdoc 或 full"}
    thr = max(1000, int(max_text_chars))
    hk = max(1000, min(int(head_keep_chars), 200_000))
    tk = max(1000, min(int(tail_keep_chars), 200_000))
    fam = max(10_000, min(int(max_full_chars), _PLAIN_FULL_ABSOLUTE_MAX_CHARS))

    keys = _reading_keys_for_items(items)
    indexed = [(i, (it.get("url") or "").strip(), it.get("title", "")) for i, it in enumerate(items)]
    valid = [(keys[i], url, title) for i, url, title in indexed if url]

    out: dict[str, Any] = {keys[i]: _plain_row_placeholder(items[i]) for i in range(len(items))}

    if stream_sink is not None:
        try:
            init_pages: dict[str, Any] = {}
            for i, k in enumerate(keys):
                row = out[k]
                if row.get("error") == "无 URL":
                    init_pages[k] = copy.deepcopy(row)
                else:
                    it = items[i]
                    u = (it.get("url") or "").strip()
                    init_pages[k] = _plain_row_streaming_placeholder(
                        u,
                        str(it.get("title") or ""),
                        phase=("pending_launch" if use_browser else "pending_fetch"),
                    )
            stream_sink({"set": {"success": True}, "pages_by_url": init_pages})
        except Exception:
            logger.debug("fetch_pages_plain_text initial stream_sink failed", exc_info=True)

    if not valid:
        return {"success": True, "pages": out}

    if use_browser:
        pairs = await _plain_pages_browser_per_tab(
            valid,
            headless=headless,
            oversize_policy=pol,
            threshold=thr,
            head_keep=hk,
            tail_keep=tk,
            full_abs_max=fam,
            stream_sink=stream_sink,
            use_proxy=use_proxy,
        )
        for result_key, merged in pairs:
            out[result_key] = merged
        return {"success": True, "pages": out}

    async def _http_plain_one(slot: int) -> tuple[str, dict[str, Any]]:
        result_key, url, title = valid[slot][0], valid[slot][1], valid[slot][2]
        if stream_sink:
            _emit_plain_page(
                stream_sink,
                result_key,
                _plain_row_streaming_placeholder(url, title, phase="opening"),
            )
        raw = await asyncio.to_thread(_fetch_page, url, use_proxy)
        html, err = raw if isinstance(raw, tuple) else ("", str(raw))  # pyright: ignore[reportUnnecessaryIsInstance] —— _fetch_page 声明返回 tuple[str, str | None]，此处仍按 asyncio.to_thread 结果做防御性形状校验
        if err:
            failed = _plain_row_failed(url, title, err)
            _emit_plain_page(stream_sink, result_key, failed)
            return (result_key, failed)
        if stream_sink:
            _emit_plain_page(
                stream_sink,
                result_key,
                _plain_row_streaming_placeholder(url, title, phase="extracting"),
            )
        merged = slim_html_to_plain_text_page(html, url, title)
        merged = apply_plain_text_delivery_policy(
            merged,
            oversize_policy=pol,
            threshold=thr,
            head_keep=hk,
            tail_keep=tk,
            full_abs_max=fam,
        )
        _emit_plain_page(stream_sink, result_key, merged)
        return (result_key, merged)

    http_results = await asyncio.gather(
        *[_http_plain_one(i) for i in range(len(valid))],
        return_exceptions=True,
    )
    for i, r in enumerate(http_results):
        result_key, url, title = valid[i][0], valid[i][1], valid[i][2]
        if isinstance(r, BaseException):
            err_d = _plain_row_failed(url, title, str(r))
            _emit_plain_page(stream_sink, result_key, err_d)
            out[result_key] = err_d
        else:
            out[r[0]] = r[1]
    return {"success": True, "pages": out}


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


def _parse_first_json_array(raw_text: str) -> list[Any] | None:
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
        from agent.tools.search_engine.engine_crawler import (
            _parse_and_walk_html,  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType] —— 与搜索抽取共用同一 HTML 瘦身 pipeline，同项目内部工具模块间的既定共享；源函数签名未参数化 list[dict]
            _filter_and_dedupe_nodes,  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
            _nodes_to_simple_html,  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType]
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

    api_key, model = _reader_parameters(api_key, model, summarizer_model_id)
    if not api_key and summarizer_model_id is None:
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
        _kw: dict[str, Any] = {"api_key": api_key}
        if litellm_api_base and str(litellm_api_base).strip():
            _kw["api_base"] = str(litellm_api_base).strip()
        _lid = (summarizer_model_id or model or "").strip()
        _kw.update(stream_extra_kwargs_for_usage(_lid))
        response = _litellm_completion(
            summarizer_model_id=summarizer_model_id,
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            **temperature_kwargs(model, 0),
            **_kw,
        )
    except Exception as e:
        logger.warning(
            "页面内链接抽取 LLM 失败 [%s]: %s",
            _summarizer_label(summarizer_model_id, model),
            e,
        )
        return []

    if summarizer_model_id:
        _u = parse_usage_from_chunk_or_response(response)
        report_llm_usage(summarizer_model_id, _u)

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
        item = cast("dict[str, Any]", item)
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
    if summarizer_model_id is not None:
        out["summarizer_model"] = summarizer_model_id

    if not main_text:
        out["error"] = "页面未抽取出有效正文"
        return out

    if len(main_text) > max_text_chars:
        main_text = main_text[:max_text_chars] + "\n...(已截断)"

    api_key, model = _reader_parameters(api_key, model, summarizer_model_id)
    if not api_key and summarizer_model_id is None:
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
        _kw: dict[str, Any] = {"api_key": api_key}
        if litellm_api_base and str(litellm_api_base).strip():
            _kw["api_base"] = str(litellm_api_base).strip()
        _lid = (summarizer_model_id or model or "").strip()
        _kw.update(stream_extra_kwargs_for_usage(_lid))
        response = _litellm_completion(
            summarizer_model_id=summarizer_model_id,
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            **temperature_kwargs(model, 0),
            **_kw,
        )
    except Exception as e:
        logger.warning("有目标阅读 LLM 调用失败: %s", e)
        out["error"] = _read_err_prefix(summarizer_model_id, model) + str(e)
        out["summarizer_model"] = _summarizer_label(summarizer_model_id, model)
        return out

    if summarizer_model_id:
        _u = parse_usage_from_chunk_or_response(response)
        report_llm_usage(summarizer_model_id, _u)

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
    stream_sink: Callable[[dict[str, Any]], None] | None = None,
    use_proxy: bool | None = None,
) -> dict[str, Any]:
    """
    返回 readings：以 URL（或 __no_url__:i、重复 URL 时的 url::__i）为键的对象。
    流式：readings_by_url 逐键合并。
    """
    if not items or not goal:
        return {}
    keys = _reading_keys_for_items(items)
    indexed = [(i, (it.get("url") or "").strip(), it.get("title", "")) for i, it in enumerate(items)]
    valid = [(keys[i], url, title) for i, url, title in indexed if url]

    def _row_for_item(it: dict[str, Any]) -> dict[str, Any]:
        u = (it.get("url") or "").strip()
        return {
            "url": u,
            "title": it.get("title", ""),
            "error": "无 URL" if not u else "",
            "summary": {},
            "takeaway": {"answers": [], "quotes": []},
            "links": [],
        }

    out: dict[str, Any] = {keys[i]: _row_for_item(items[i]) for i in range(len(items))}

    if stream_sink is not None:
        try:
            # 单条 chunk：避免「仅 success:true」卡住到浏览器启动完毕（Playwright launch 可能数十秒）
            init_readings: dict[str, Any] = {}
            pending_phase = "pending_launch" if use_browser else "pending_fetch"
            for i, k in enumerate(keys):
                row = out[k]
                if row.get("error") == "无 URL":
                    init_readings[k] = copy.deepcopy(row)
                else:
                    it = items[i]
                    u = (it.get("url") or "").strip()
                    init_readings[k] = _reading_placeholder(
                        u,
                        str(it.get("title") or ""),
                        phase=pending_phase,
                    )
            stream_sink({"set": {"success": True}, "readings_by_url": init_readings})
        except Exception:
            logger.debug("read_pages initial stream_sink failed", exc_info=True)
    if not valid:
        return out

    if use_browser:
        pairs = await _read_pages_browser_per_tab(
            valid,
            goal,
            headless=headless,
            max_text_chars=max_text_chars,
            api_key=api_key,
            model=model,
            litellm_api_base=litellm_api_base,
            summarizer_model_id=summarizer_model_id,
            stream_sink=stream_sink,
            use_proxy=use_proxy,
        )
        for result_key, merged in pairs:
            out[result_key] = merged
        return out

    async def http_pipeline(slot: int) -> tuple[str, dict[str, Any]]:
        result_key, url, title = valid[slot][0], valid[slot][1], valid[slot][2]
        if stream_sink:
            _emit_reading_entry(
                stream_sink,
                result_key,
                _reading_placeholder(url, title, phase="opening"),
            )
        raw = await asyncio.to_thread(_fetch_page, url, use_proxy)
        html, err = raw if isinstance(raw, tuple) else ("", str(raw))  # pyright: ignore[reportUnnecessaryIsInstance] —— _fetch_page 声明返回 tuple[str, str | None]，此处仍按 asyncio.to_thread 结果做防御性形状校验
        if err:
            failed = _fetch_failed_reading(url, title, err)
            failed["loading"] = False
            failed["phase"] = "done"
            _emit_reading_entry(stream_sink, result_key, failed)
            return (result_key, failed)
        merged, streamed = await _async_read_and_links_merge(
            html,
            url,
            title,
            goal,
            max_text_chars=max_text_chars,
            api_key=api_key,
            model=model,
            litellm_api_base=litellm_api_base,
            summarizer_model_id=summarizer_model_id,
            stream_sink=stream_sink,
            result_key=result_key if stream_sink else None,
        )
        if stream_sink and not streamed:
            _emit_reading_entry(stream_sink, result_key, merged)
        return (result_key, merged)

    http_results = await asyncio.gather(
        *[http_pipeline(i) for i in range(len(valid))],
        return_exceptions=True,
    )
    for i, r in enumerate(http_results):
        result_key, url, title = valid[i][0], valid[i][1], valid[i][2]
        if isinstance(r, BaseException):
            err_d: dict[str, Any] = {
                "url": url,
                "title": title,
                "error": _read_err_prefix(summarizer_model_id, model) + str(r),
                "summarizer_model": _summarizer_label(summarizer_model_id, model),
                "summary": {},
                "takeaway": {"answers": [], "quotes": []},
                "links": [],
                "loading": False,
                "phase": "done",
            }
            _emit_reading_entry(stream_sink, result_key, err_d)
            out[result_key] = err_d
        else:
            out[r[0]] = r[1]
    return out
