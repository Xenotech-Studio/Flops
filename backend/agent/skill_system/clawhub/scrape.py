"""
ClawHub 技能目录页（SPA）抓取：当 /api/v1/skills 返回空列表时，用 Playwright 打开
https://clawhub.ai/skills?sort=… 等待前端渲染后再从 DOM 抽取 slug。

抓取经进程外浏览器服务（backend/tools/browser_service）的 scrape op 完成：worker 子进程里
goto → 滚动 + 反复 evaluate(JS) 增量抽取，本进程不再启动 Playwright。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional

import agent.skill_system.clawhub.client

# 进程外浏览器服务：clawhub 列表抓取改由独立 worker 子进程做（滚动 + evaluate 抽取），
# 不再在本（多线程）API 进程内启动 Playwright，避免 fork 死锁。
try:
    from agent.tool_system.browser_service.client import get_client as _get_browser_client
except Exception:
    _get_browser_client = None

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
    api_sort = agent.skill_system.clawhub.client.clawhub_explore_sort_api_param(sort)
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
    client = _get_browser_client() if _get_browser_client else None

    try:
        from agent.llm_system.proxy_config import get_playwright_proxy  # pyright: ignore[reportUnknownVariableType] —— proxy_config.py 返回裸 dict，跨目录不在本次改动范围
    except Exception:
        get_playwright_proxy = lambda: None  # type: ignore[misc, assignment]

    try:
        url = _skills_directory_url(site, sort)
        lim = agent.skill_system.clawhub.client.clamp_explore_limit(limit, 25, 200)
    except ValueError as e:
        return {"success": False, "error": str(e), "items": [], "url": ""}

    if client is None:
        return {"success": False, "error": "browser service 不可用（未配置）", "items": [], "url": url}

    scroll_rounds = int(os.environ.get("FLOPS_CLAWHUB_SCRAPE_MAX_SCROLL", "24") or "24")
    scroll_rounds = max(1, min(scroll_rounds, 80))
    try:
        res = await client.scrape(url, opts={
            "headless": headless,
            "proxy": get_playwright_proxy(),
            "user_agent": _USER_AGENT,
            "viewport": {"width": 1280, "height": 720},
            "locale": "en-US",
            "goto_timeout_ms": goto_timeout_ms,
            "render_wait_ms": render_wait_ms,
            "wait_js": _WAIT_LIST_READY_JS,
            "extract_js": _EXTRACT_JS,
            "scroll_rounds": scroll_rounds,
            "scroll_by": 1600,
            "scroll_pause_ms": 550,
            "limit": lim,
            "dedupe_keys": ["href", "slug"],
            "stall_max": 4,
        })
    except Exception as e:
        logger.warning("clawhub browser service scrape failed: %s", e)
        return {"success": False, "error": str(e), "items": [], "url": url}

    rows_accum: List[Dict[str, Any]] = res.get("rows") or []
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
