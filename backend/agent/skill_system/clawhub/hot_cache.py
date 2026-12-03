"""
ClawHub 技能热榜 Playwright 抓取结果缓存（Redis）：与在线 API 查询分离，按排序维度存盘 + 记录爬虫完成时间（北京时间日期）。

定时：每日北京时间 01:00 若 meta 中 beijing_date 非「今天」则后台全量重爬（各 canonical sort）。
管理端可查看缓存摘要并手动触发重爬。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, cast

from zoneinfo import ZoneInfo

import agent.skill_system.clawhub.client
import agent.skill_system.clawhub.scrape

logger = logging.getLogger(__name__)

BEIJING = ZoneInfo("Asia/Shanghai")
REDIS_NS = "flops:clawhub:hot:v1"
LOCK_TTL_SEC = int(os.environ.get("FLOPS_CLAWHUB_HOT_CACHE_LOCK_TTL_SEC", "7200") or "7200")

CANONICAL_SORTS: Tuple[str, ...] = (
    "trending",
    "newest",
    "downloads",
    "rating",
    "installs",
    "installsAllTime",
)

_scheduler_started = False


def normalize_site_key(site: str) -> str:
    return agent.skill_system.clawhub.client.normalize_site_for_registry_cache(site)


def canonical_hot_sort(user_sort: Optional[str]) -> Optional[str]:
    n = str(user_sort or "").strip().lower()
    if not n or n in ("newest", "updated"):
        return "newest"
    if n in ("downloads", "download"):
        return "downloads"
    if n in ("rating", "stars", "star"):
        return "rating"
    if n in (
        "installs",
        "install",
        "installscurrent",
        "installs-current",
        "current",
    ):
        return "installs"
    if n in ("installsalltime", "installs-all-time"):
        return "installsAllTime"
    if n == "trending":
        return "trending"
    return None


def beijing_today_str(now: Optional[datetime] = None) -> str:
    dt = now or datetime.now(BEIJING)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BEIJING)
    else:
        dt = dt.astimezone(BEIJING)
    return dt.strftime("%Y-%m-%d")


def seconds_until_next_beijing_0100() -> float:
    now = datetime.now(BEIJING)
    target = now.replace(hour=1, minute=0, second=0, microsecond=0)
    if now >= target:
        target += timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


def _meta_key(site_key: str) -> str:
    return f"{REDIS_NS}:{site_key}:meta"


def _sort_key(site_key: str, canonical_sort: str) -> str:
    return f"{REDIS_NS}:{site_key}:sort:{canonical_sort}"


def _lock_key(site_key: str) -> str:
    return f"{REDIS_NS}:{site_key}:crawl_lock"


def _redis_decode(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def read_sort_record(redis_client: Any, site_key: str, canonical_sort: str) -> Optional[Dict[str, Any]]:
    if not redis_client:
        return None
    raw = _redis_decode(redis_client.get(_sort_key(site_key, canonical_sort)))
    if not raw:
        return None
    try:
        d: Any = json.loads(raw)
        return cast(Dict[str, Any], d) if isinstance(d, dict) else None
    except Exception:
        return None


def read_meta(redis_client: Any, site_key: str) -> Optional[Dict[str, Any]]:
    if not redis_client:
        return None
    raw = _redis_decode(redis_client.get(_meta_key(site_key)))
    if not raw:
        return None
    try:
        d: Any = json.loads(raw)
        return cast(Dict[str, Any], d) if isinstance(d, dict) else None
    except Exception:
        return None


def write_sort_record(redis_client: Any, site_key: str, canonical_sort: str, payload: Dict[str, Any]) -> None:
    redis_client.set(_sort_key(site_key, canonical_sort), json.dumps(payload, ensure_ascii=False))


def write_meta(redis_client: Any, site_key: str, payload: Dict[str, Any]) -> None:
    redis_client.set(_meta_key(site_key), json.dumps(payload, ensure_ascii=False))


def acquire_crawl_lock(redis_client: Any, site_key: str, owner: str) -> bool:
    if not redis_client:
        return False
    key = _lock_key(site_key)
    ok = redis_client.set(key, owner, nx=True, ex=LOCK_TTL_SEC)
    return bool(ok)


def release_crawl_lock(redis_client: Any, site_key: str, owner: str) -> None:
    if not redis_client:
        return
    key = _lock_key(site_key)
    try:
        cur = _redis_decode(redis_client.get(key))
        if cur == owner:
            redis_client.delete(key)
    except Exception:
        pass


def is_crawl_locked(redis_client: Any, site_key: str) -> bool:
    if not redis_client:
        return False
    try:
        return bool(redis_client.exists(_lock_key(site_key)))
    except Exception:
        return False


def scrape_limit() -> int:
    try:
        return max(25, min(200, int(os.environ.get("FLOPS_CLAWHUB_HOT_CACHE_SCRAPE_LIMIT", "200"))))
    except (TypeError, ValueError):
        return 200


def try_read_cached_hot_list(
    redis_client: Any,
    *,
    site: str,
    sort: str,
    limit: int,
) -> Optional[Dict[str, Any]]:
    if not redis_client:
        return None
    if os.environ.get("FLOPS_DISABLE_CLAWHUB_HOT_CACHE_READ", "").strip().lower() in ("1", "true", "yes"):
        return None
    cs = canonical_hot_sort(sort)
    if not cs:
        return None
    site_key = normalize_site_key(site)
    rec = read_sort_record(redis_client, site_key, cs)
    if not rec or not rec.get("success"):
        return None
    items_any = rec.get("items")
    if not isinstance(items_any, list) or not items_any:
        return None
    items = cast(List[Any], items_any)
    try:
        lim = max(1, min(200, int(limit)))
    except (TypeError, ValueError):
        lim = 25
    sliced = items[:lim]
    return {
        "items": sliced,
        "hot_cache_beijing_date": rec.get("beijing_date"),
        "hot_cache_scraped_at_iso": rec.get("scraped_at_iso"),
    }


async def run_hot_crawl(redis_client: Any, *, site: str, trigger: str) -> Dict[str, Any]:
    """
    对各 canonical sort 跑 Playwright 抓取并写入 Redis。调用方须已持有 crawl_lock。
    """
    site_resolved = (site or "").strip() or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    site_key = normalize_site_key(site_resolved)
    lim = scrape_limit()
    headless = os.environ.get("FLOPS_CLAWHUB_HOT_CACHE_HEADLESS", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    sort_results: List[Dict[str, Any]] = []
    for cs in CANONICAL_SORTS:
        scrape = await agent.skill_system.clawhub.scrape.scrape_clawhub_skills_directory(
            site=site_resolved,
            sort=cs,
            limit=lim,
            headless=headless,
        )
        items_any = scrape.get("items")
        items: List[Any] = cast(List[Any], items_any) if isinstance(items_any, list) else []
        ok = bool(scrape.get("success")) and len(items) > 0
        err = None if ok else (scrape.get("error") or "empty or scrape failed")
        payload: Dict[str, Any] = {
            "success": ok,
            "items": items,
            "scraped_at_iso": datetime.now(timezone.utc).isoformat(),
            "beijing_date": beijing_today_str(),
            "url": scrape.get("url"),
            "raw_row_count": scrape.get("raw_row_count"),
            "error": err,
        }
        await asyncio.to_thread(write_sort_record, redis_client, site_key, cs, payload)
        sort_results.append(
            {
                "sort": cs,
                "success": ok,
                "item_count": len(items),
                "error": err,
            }
        )
    meta = {
        "beijing_date": beijing_today_str(),
        "finished_at_iso": datetime.now(timezone.utc).isoformat(),
        "trigger": trigger,
        "sorts": sort_results,
    }
    await asyncio.to_thread(write_meta, redis_client, site_key, meta)
    logger.info(
        "clawhub hot cache crawl done site=%s trigger=%s beijing_date=%s ok_sorts=%d/%d",
        site_resolved,
        trigger,
        meta["beijing_date"],
        sum(1 for s in sort_results if s.get("success")),
        len(sort_results),
    )
    return {"success": True, "meta": meta, "sorts": sort_results}


async def try_start_background_crawl(redis_client: Any, *, site: str, trigger: str) -> Dict[str, Any]:
    """
    尝试获取锁并 create_task 后台爬取；若锁被占用则 busy。
    """
    if not redis_client:
        return {"started": False, "busy": False, "error": "no redis"}
    site_resolved = (site or "").strip() or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    site_key = normalize_site_key(site_resolved)
    owner = f"{trigger}:{uuid.uuid4().hex}"
    acquired = await asyncio.to_thread(acquire_crawl_lock, redis_client, site_key, owner)
    if not acquired:
        return {"started": False, "busy": True, "error": "crawl in progress"}

    async def _run() -> None:
        try:
            await run_hot_crawl(redis_client, site=site_resolved, trigger=trigger)
        except Exception:
            logger.exception("clawhub hot background crawl failed trigger=%s", trigger)
        finally:
            await asyncio.to_thread(release_crawl_lock, redis_client, site_key, owner)

    asyncio.create_task(_run())
    return {"started": True, "busy": False}


async def run_scheduled_hot_crawl_if_stale(redis_client: Any) -> None:
    if not redis_client:
        return
    site = agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    site_key = normalize_site_key(site)
    today = beijing_today_str()
    meta = await asyncio.to_thread(read_meta, redis_client, site_key)
    if meta and meta.get("beijing_date") == today:
        logger.info("clawhub hot cache: scheduled skip, already fresh for Beijing %s", today)
        return
    logger.info(
        "clawhub hot cache: scheduled crawl (last meta beijing_date=%s, today=%s)",
        meta.get("beijing_date") if meta else None,
        today,
    )
    r = await try_start_background_crawl(redis_client, site=site, trigger="schedule")
    if not r.get("started"):
        if r.get("busy"):
            logger.info("clawhub hot cache: scheduled crawl skipped (lock busy)")
        else:
            logger.warning("clawhub hot cache: scheduled crawl not started: %s", r.get("error"))


def _decode_json_dict(raw: Any) -> Optional[Dict[str, Any]]:
    text = _redis_decode(raw)
    if not text:
        return None
    try:
        d: Any = json.loads(text)
        return cast(Dict[str, Any], d) if isinstance(d, dict) else None
    except Exception:
        return None


def admin_status_payload(redis_client: Any, site: Optional[str] = None) -> Dict[str, Any]:
    site_resolved = (site or "").strip() or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    site_key = normalize_site_key(site_resolved)
    meta: Optional[Dict[str, Any]] = None
    sort_records: List[Optional[Dict[str, Any]]] = [None] * len(CANONICAL_SORTS)
    if redis_client:
        batched = False
        if hasattr(redis_client, "mget"):
            keys = [_meta_key(site_key), *(_sort_key(site_key, cs) for cs in CANONICAL_SORTS)]
            try:
                raw_batch = redis_client.mget(keys)
                if raw_batch is not None:
                    raw_list = cast(List[Any], list(raw_batch))
                    if len(raw_list) == len(keys):
                        meta = _decode_json_dict(raw_list[0])
                        sort_records = [_decode_json_dict(raw) for raw in raw_list[1:]]
                        batched = True
            except Exception:
                pass
        if not batched:
            meta = read_meta(redis_client, site_key)
            sort_records = [read_sort_record(redis_client, site_key, cs) for cs in CANONICAL_SORTS]
    busy = is_crawl_locked(redis_client, site_key) if redis_client else False
    sorts_out: List[Dict[str, Any]] = []
    for cs, rec in zip(CANONICAL_SORTS, sort_records):
        if not rec:
            sorts_out.append({"sort": cs, "cached": False})
            continue
        items_any = rec.get("items")
        items: List[Any] = cast(List[Any], items_any) if isinstance(items_any, list) else []
        preview_slugs: List[str] = []
        for it in items[:12]:
            if isinstance(it, dict):
                s = str(cast(Dict[str, Any], it).get("slug") or "").strip()
                if s:
                    preview_slugs.append(s)
        sorts_out.append(
            {
                "sort": cs,
                "cached": True,
                "success": bool(rec.get("success")),
                "item_count": len(items),
                "beijing_date": rec.get("beijing_date"),
                "scraped_at_iso": rec.get("scraped_at_iso"),
                "url": rec.get("url"),
                "error": rec.get("error"),
                "preview_slugs": preview_slugs,
            }
        )
    return {
        "site": site_resolved,
        "site_key": site_key,
        "meta": meta,
        "crawl_in_progress": busy,
        "beijing_today": beijing_today_str(),
        "sorts": sorts_out,
    }


async def scheduler_loop(redis_client: Any) -> None:
    await asyncio.sleep(10)
    while True:
        delay = seconds_until_next_beijing_0100()
        logger.info("clawhub hot cache scheduler: sleep %.0fs until next Beijing 01:00 check", delay)
        await asyncio.sleep(delay)
        try:
            await run_scheduled_hot_crawl_if_stale(redis_client)
        except Exception:
            logger.exception("clawhub hot cache scheduled tick failed")
        try:
            import agent.skill_system.clawhub.skill_detail_cache as _sdc

            asyncio.create_task(_sdc.run_scheduled_refresh(redis_client))
        except Exception:
            logger.exception("clawhub skill detail cache scheduled tick dispatch failed")


def start_scheduler(redis_client: Any) -> None:
    global _scheduler_started
    if _scheduler_started:
        return
    if os.environ.get("FLOPS_DISABLE_CLAWHUB_HOT_CACHE_SCHEDULER", "").strip().lower() in ("1", "true", "yes"):
        logger.info("clawhub hot cache scheduler disabled (FLOPS_DISABLE_CLAWHUB_HOT_CACHE_SCHEDULER)")
        return
    if not redis_client:
        return
    _scheduler_started = True
    asyncio.create_task(scheduler_loop(redis_client))
    logger.info("clawhub hot cache scheduler started (daily Beijing 01:00 stale check)")
