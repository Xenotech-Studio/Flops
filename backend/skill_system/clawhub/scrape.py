"""
ClawHub 技能目录页（SPA）抓取：当 /api/v1/skills 返回空列表时，用 Playwright 打开
https://clawhub.ai/skills?sort=… 等待前端渲染后再从 DOM 抽取 slug。

与 tools/web_reading/goal_reading.py 中 read_page_subagent（原 read_pages）的浏览器模式一致：async_playwright、
get_playwright_proxy、chromium.launch、相同 User-Agent。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Dict, List, Optional

import skill_system.clawhub.client

logger = logging.getLogger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# SPA 查询参数与 API sort 的近似对应（与站点不一致时再改映射）
def _web_sort_query(api_sort: Optional[str]) -> str:
    if api_sort is None:
        return "newest"
    if api_sort == "installsCurrent":
        return "installs"
    return api_sort


def _skills_directory_url(site: str, sort: str) -> str:
    base = str(site or "").strip().rstrip("/")
    api_sort = skill_system.clawhub.client.clawhub_explore_sort_api_param(sort)
    q = _web_sort_query(api_sort)
    return f"{base}/skills?sort={q}"


# 列表页链接是 https://clawhub.ai/{owner}/{skill}；Registry API /api/v1/skills/{slug} 的 slug 仅为技能名 skill（末段）。
_RESERVED_FIRST_SEGMENTS = (
    "skills",
    "plugins",
    "about",
    "api",
    "auth",
    "oauth",
    "settings",
    "admin",
    "cdn",
    "static",
    "blog",
    "docs",
    "signin",
    "login",
    "register",
)

_RESERVED_FIRST_JSON = json.dumps(list(_RESERVED_FIRST_SEGMENTS))

_WAIT_LIST_READY_JS = """() => {
  const reserved = new Set(%s);
  const origin = window.location.origin;
  let n = 0;
  for (const a of document.querySelectorAll("a[href]")) {
    try {
      const u = new URL(a.href);
      if (u.origin !== origin) continue;
      const parts = u.pathname.split("/").filter(Boolean);
      if (parts.length !== 2) continue;
      if (reserved.has(parts[0].toLowerCase())) continue;
      n++;
    } catch (e) {}
  }
  const t = (document.body && document.body.innerText) || "";
  if (n >= 2) return true;
  return /Showing \\d+ of \\d+ skills/i.test(t) && n >= 1;
}""" % _RESERVED_FIRST_JSON

_EXTRACT_JS = """() => {
  const reserved = new Set(%s);
  const origin = window.location.origin;
  const seen = new Set();
  const out = [];
  for (const a of document.querySelectorAll("a[href]")) {
    try {
      const u = new URL(a.href);
      if (u.origin !== origin) continue;
      const parts = u.pathname.split("/").filter(Boolean);
      if (parts.length !== 2) continue;
      const owner = parts[0];
      const name = parts[1];
      if (!owner || !name) continue;
      if (reserved.has(owner.toLowerCase())) continue;
      const slug = name;
      const pathKey = u.pathname;
      if (seen.has(pathKey)) continue;
      seen.add(pathKey);
      const title = (a.textContent || "").replace(/\\s+/g, " ").trim();
      out.push({ slug, owner, href: a.href, title: title.slice(0, 300) });
    } catch (e) {}
  }
  return out;
}""" % _RESERVED_FIRST_JSON


def _rows_to_api_like_items(rows: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in rows[:limit]:
        slug = str((r or {}).get("slug") or "").strip()
        if not slug:
            continue
        title = str((r or {}).get("title") or "").strip()
        out.append(
            {
                "slug": slug,
                "summary": title[:500] if title else "",
                "latestVersion": None,
                "updatedAt": None,
            }
        )
    return out


async def scrape_clawhub_skills_directory(
    *,
    site: str,
    sort: str = "trending",
    limit: int = 25,
    headless: bool = True,
    goto_timeout_ms: int = 60_000,
    render_wait_ms: int = 55_000,
) -> Dict[str, Any]:
    """
    打开 ClawHub 技能目录页，等待列表渲染，抽取技能 slug（可选多次滚动以凑够 limit）。
    需已安装 playwright 且执行过 playwright install chromium。
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {
            "success": False,
            "error": "未安装 playwright，请 pip install playwright && playwright install chromium",
            "items": [],
            "url": "",
        }

    try:
        from common.proxy_config import get_playwright_proxy
    except Exception:
        get_playwright_proxy = lambda: None  # type: ignore[misc, assignment]

    try:
        url = _skills_directory_url(site, sort)
        lim = skill_system.clawhub.client._clamp_explore_limit(limit, 25, 200)
    except ValueError as e:
        return {"success": False, "error": str(e), "items": [], "url": ""}
    proxy = get_playwright_proxy()

    rows_accum: List[Dict[str, Any]] = []
    seen_row_keys: set[str] = set()

    def _merge(rows: object) -> None:
        if not isinstance(rows, list):
            return
        for r in rows:
            if not isinstance(r, dict):
                continue
            s = str(r.get("slug") or "").strip()
            href = str(r.get("href") or "").strip()
            key = href or s
            if not s or not key or key in seen_row_keys:
                continue
            seen_row_keys.add(key)
            rows_accum.append(r)

    try:
        async with async_playwright() as p:
            try:
                browser = await p.chromium.launch(headless=headless, channel="chrome")
            except Exception:
                browser = await p.chromium.launch(headless=headless)
            context = await browser.new_context(
                user_agent=_USER_AGENT,
                viewport={"width": 1280, "height": 720},
                locale="en-US",
                proxy=proxy,
            )
            page = await context.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout_ms)
                try:
                    await page.wait_for_load_state("load", timeout=min(30_000, goto_timeout_ms))
                except Exception:
                    pass
                try:
                    await page.wait_for_load_state("networkidle", timeout=15_000)
                except Exception:
                    pass
                try:
                    await page.wait_for_function(_WAIT_LIST_READY_JS, timeout=render_wait_ms)
                except Exception:
                    logger.debug("clawhub scrape: wait_for_function timed out or failed", exc_info=True)

                scroll_rounds = int(os.environ.get("FLOPS_CLAWHUB_SCRAPE_MAX_SCROLL", "24") or "24")
                scroll_rounds = max(1, min(scroll_rounds, 80))
                stall = 0
                for i in range(scroll_rounds):
                    _merge(await page.evaluate(_EXTRACT_JS))
                    if len(rows_accum) >= lim:
                        break
                    prev = len(rows_accum)
                    await page.evaluate("window.scrollBy(0, 1600)")
                    await asyncio.sleep(0.55)
                    _merge(await page.evaluate(_EXTRACT_JS))
                    if len(rows_accum) >= lim:
                        break
                    if len(rows_accum) == prev:
                        stall += 1
                        if stall >= 4:
                            break
                    else:
                        stall = 0
            finally:
                await browser.close()
    except Exception as e:
        logger.warning("clawhub playwright scrape failed: %s", e)
        return {"success": False, "error": str(e), "items": [], "url": url}

    items = _rows_to_api_like_items(rows_accum, lim)
    ok = len(items) > 0
    if ok:
        logger.info(
            "clawhub skills playwright scrape ok url=%s sort=%s limit=%d scraped=%d",
            url,
            sort,
            lim,
            len(items),
        )
    return {
        "success": ok,
        "error": None if ok else "页面上未解析到技能链接（可能仍停留在 Loading 或选择器不匹配）",
        "items": items,
        "url": url,
        "raw_row_count": len(rows_accum),
    }
