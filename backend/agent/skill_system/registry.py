"""
技能 registry 抽象：按 registry 标识路由到具体实现，供 HTTP API、Agent 工具复用。
支持：clawhub（第三方社区）、flopshub（第一方）。
新增 registry 时在此扩展分支即可。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, cast

import httpx

import agent.skill_system.clawhub.client
import agent.skill_system.clawhub.hot_cache
import agent.skill_system.clawhub.skill_detail_cache
import agent.skill_system.clawhub.scrape
import agent.skill_system.flopshub

REGISTRY_CLAWHUB = "clawhub"
REGISTRY_FLOPSHUB = "flopshub"
SUPPORTED_REGISTRIES = (REGISTRY_CLAWHUB, REGISTRY_FLOPSHUB)

logger = logging.getLogger(__name__)


def clawhub_api_skill_slug(skill_slug: Optional[str]) -> Optional[str]:
    """
    ClawHub GET /api/v1/skills/{slug} 使用「技能名」单段 slug。
    站点列表链接为 /{owner}/{name} 时，仅末段 name 参与 API（与 owner 无关）。
    """
    s = str(skill_slug or "").strip()
    if not s:
        return None
    if "/" in s:
        s = s.split("/")[-1].strip()
    if not s or len(s) > 160:
        return None
    if "\\" in s or "/" in s or ".." in s:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._-]+", s):
        return None
    return s


async def _with_clawhub_client(
    *,
    site: str,
    token: Optional[str],
    proxy: Optional[str],
    fn: Callable[[httpx.AsyncClient, str], Awaitable[Dict[str, Any]]],
) -> Dict[str, Any]:
    async with agent.skill_system.clawhub.client.create_clawhub_httpx_client(proxy=proxy) as client:
        registry_base = await agent.skill_system.clawhub.client.discover_registry_base(
            client,
            site=site,
            redis_client=None,
        )
        return await fn(client, registry_base)


async def registry_search_skills(
    *,
    registry: str,
    query: str,
    limit: int = 25,
    clawhub_site: Optional[str] = None,
    token: Optional[str] = None,
    proxy: Optional[str] = None,
    redis_client: Any = None,
) -> Dict[str, Any]:
    reg = str(registry or "").strip().lower()
    q = str(query or "").strip()
    if not q:
        return {"success": False, "error": "query is required"}

    # ── FlopsHub ────────────────────────────────────────────────────────────
    if reg == REGISTRY_FLOPSHUB:
        if not redis_client:
            return {"success": False, "error": "FlopsHub search requires Redis connection"}
        try:
            result = await asyncio.to_thread(agent.skill_system.flopshub.search_skills, redis_client, q, limit)
            logger.info("skill_registry search ok registry=flopshub q_len=%d result_count=%d", len(q), len(result.get("results", [])))
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ── ClawHub ─────────────────────────────────────────────────────────────
    if reg != REGISTRY_CLAWHUB:
        return {"success": False, "error": f"Unsupported registry '{registry}'. Supported: {', '.join(SUPPORTED_REGISTRIES)}."}
    site = (clawhub_site or "").strip() or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    try:

        async def _run(client: httpx.AsyncClient, rb: str) -> Dict[str, Any]:
            return await agent.skill_system.clawhub.client.search_skills(
                client, rb, q, limit=limit, token=token
            )

        data = await _with_clawhub_client(site=site, token=token, proxy=proxy, fn=_run)
        results_any = data.get("results")
        results: List[Any] = cast(List[Any], results_any) if isinstance(results_any, list) else []
        logger.info(
            "skill_registry search ok registry=%s site=%s q_len=%d result_count=%d",
            reg,
            site,
            len(q),
            len(results),
        )
        return {
            "success": True,
            "registry": reg,
            "query": q,
            "results": results,
            "raw": data,
        }
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except httpx.HTTPStatusError as e:
        body = ""
        try:
            body = (e.response.text or "")[:800]
        except Exception:
            body = ""
        return {
            "success": False,
            "error": f"Registry HTTP {e.response.status_code}: {body or e.response.reason_phrase}",
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


async def registry_list_skill_hotspots(
    *,
    registry: str,
    sort: str = "trending",
    limit: int = 25,
    clawhub_site: Optional[str] = None,
    token: Optional[str] = None,
    proxy: Optional[str] = None,
    redis_client: Any = None,
) -> Dict[str, Any]:
    reg = str(registry or "").strip().lower()

    # ── FlopsHub ────────────────────────────────────────────────────────────
    if reg == REGISTRY_FLOPSHUB:
        if not redis_client:
            return {"success": False, "error": "FlopsHub hotspots requires Redis connection"}
        try:
            result = await asyncio.to_thread(agent.skill_system.flopshub.list_skills, redis_client, limit)
            items = result.get("items", [])
            return {
                "success": True,
                "registry": REGISTRY_FLOPSHUB,
                "sort": sort,
                "items": items,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    if reg != REGISTRY_CLAWHUB:
        return {"success": False, "error": f"Unsupported registry '{registry}'. Supported: {', '.join(SUPPORTED_REGISTRIES)}."}
    site = (clawhub_site or "").strip() or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    try:
        if redis_client is not None:
            try:
                cached = await asyncio.to_thread(
                    agent.skill_system.clawhub.hot_cache.try_read_cached_hot_list,
                    redis_client,
                    site=site,
                    sort=sort,
                    limit=limit,
                )
            except Exception:
                cached = None
            if cached:
                items_any = cached.get("items")
                items: List[Any] = cast(List[Any], items_any) if isinstance(items_any, list) else []
                return {
                    "success": True,
                    "registry": reg,
                    "sort": sort,
                    "items": items,
                    "raw": {
                        "items": items,
                        "nextCursor": None,
                        "source": "redis_hot_cache",
                    },
                    "hot_cache": {
                        "beijing_date": cached.get("hot_cache_beijing_date"),
                        "scraped_at_iso": cached.get("hot_cache_scraped_at_iso"),
                    },
                }

        async def _run(client: httpx.AsyncClient, rb: str) -> Dict[str, Any]:
            return await agent.skill_system.clawhub.client.list_skills_explore(
                client, rb, limit=limit, sort=sort, token=token
            )

        data = await _with_clawhub_client(site=site, token=token, proxy=proxy, fn=_run)
        items_any = data.get("items")
        items: List[Any] = cast(List[Any], items_any) if isinstance(items_any, list) else []
        playwright_scrape: Optional[Dict[str, Any]] = None
        _pw_off = os.environ.get("FLOPS_DISABLE_CLAWHUB_PLAYWRIGHT_FALLBACK", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        if not items and not _pw_off:
            try:
                scrape = await agent.skill_system.clawhub.scrape.scrape_clawhub_skills_directory(
                    site=site,
                    sort=sort,
                    limit=limit,
                    headless=True,
                )
                playwright_scrape = {
                    "success": scrape.get("success"),
                    "error": scrape.get("error"),
                    "url": scrape.get("url"),
                    "raw_row_count": scrape.get("raw_row_count"),
                }
                sc_items = scrape.get("items")
                if scrape.get("success") and isinstance(sc_items, list) and sc_items:
                    items = cast(List[Any], sc_items)
                    logger.info(
                        "skill_registry hot playwright fallback registry=%s site=%s sort=%s limit=%d item_count=%d",
                        reg,
                        site,
                        sort,
                        limit,
                        len(items),
                    )
            except Exception as e:
                logger.warning("skill_registry hot playwright fallback failed: %s", e)
                playwright_scrape = {"success": False, "error": str(e), "url": None, "raw_row_count": None}
        logger.info(
            "skill_registry hot ok registry=%s site=%s sort=%s limit=%d item_count=%d next_cursor=%s",
            reg,
            site,
            sort,
            limit,
            len(items),
            data.get("nextCursor"),
        )
        out: Dict[str, Any] = {
            "success": True,
            "registry": reg,
            "sort": sort,
            "items": items,
            "raw": data,
        }
        if playwright_scrape is not None:
            out["playwright_scrape"] = playwright_scrape
        return out
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except httpx.HTTPStatusError as e:
        body = ""
        try:
            body = (e.response.text or "")[:800]
        except Exception:
            body = ""
        return {
            "success": False,
            "error": f"Registry HTTP {e.response.status_code}: {body or e.response.reason_phrase}",
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


async def _fetch_skill_detail_from_clawhub(
    *,
    registry: str,
    skill_slug: str,
    include_versions: bool = False,
    versions_limit: int = 25,
    clawhub_site: Optional[str] = None,
    token: Optional[str] = None,
    proxy: Optional[str] = None,
    redis_client: Any = None,
) -> Dict[str, Any]:
    reg = str(registry or "").strip().lower()
    if reg != REGISTRY_CLAWHUB:
        return {"success": False, "error": f"Unsupported registry '{registry}'. Supported: {', '.join(SUPPORTED_REGISTRIES)}."}
    slug = clawhub_api_skill_slug(skill_slug)
    if not slug:
        return {"success": False, "error": "Invalid or missing skill_slug"}
    site = (clawhub_site or "").strip() or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    try:
        async with agent.skill_system.clawhub.client.create_clawhub_httpx_client(proxy=proxy) as client:
            registry_base = await agent.skill_system.clawhub.client.discover_registry_base(
                client, site=site, redis_client=redis_client
            )
            skill_doc = await agent.skill_system.clawhub.client.fetch_skill_metadata(
                client, registry_base, slug, token=token
            )
            blocked = agent.skill_system.clawhub.client.moderation_blocked(skill_doc)
            if blocked:
                return {"success": False, "error": blocked}
            out: Dict[str, Any] = {
                "success": True,
                "registry": reg,
                "skill_slug": slug,
                "skill": skill_doc,
            }
            if include_versions:
                vdata = await agent.skill_system.clawhub.client.fetch_skill_versions_page(
                    client,
                    registry_base,
                    slug,
                    limit=versions_limit,
                    token=token,
                )
                items = vdata.get("items")
                out["versions"] = items if isinstance(items, list) else []
            logger.info(
                "skill_registry detail ok registry=%s site=%s slug=%s include_versions=%s",
                reg,
                site,
                slug,
                include_versions,
            )
            return out
    except httpx.HTTPStatusError as e:
        body = ""
        try:
            body = (e.response.text or "")[:800]
        except Exception:
            body = ""
        return {
            "success": False,
            "error": f"Registry HTTP {e.response.status_code}: {body or e.response.reason_phrase}",
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


async def registry_get_skill_detail(
    *,
    registry: str,
    skill_slug: str,
    include_versions: bool = False,
    versions_limit: int = 25,
    clawhub_site: Optional[str] = None,
    token: Optional[str] = None,
    proxy: Optional[str] = None,
    redis_client: Any = None,
    use_cache: bool = True,
    count_hit: bool = True,
) -> Dict[str, Any]:
    reg = str(registry or "").strip().lower()

    # ── FlopsHub ────────────────────────────────────────────────────────────
    if reg == REGISTRY_FLOPSHUB:
        if not redis_client:
            return {"success": False, "error": "FlopsHub detail requires Redis connection"}
        slug = clawhub_api_skill_slug(skill_slug)
        if not slug:
            return {"success": False, "error": "Invalid or missing skill_slug"}
        try:
            meta = await asyncio.to_thread(agent.skill_system.flopshub.get_skill_meta, redis_client, slug)
            if not meta:
                return {"success": False, "error": f"Skill '{slug}' not found in FlopsHub"}
            return {
                "success": True,
                "registry": REGISTRY_FLOPSHUB,
                "skill_slug": slug,
                "skill": meta,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    slug = clawhub_api_skill_slug(skill_slug)
    site = (clawhub_site or "").strip() or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    site_key = agent.skill_system.clawhub.skill_detail_cache.normalize_site_key(site)
    auth = agent.skill_system.clawhub.skill_detail_cache.auth_tag(token)

    if (
        use_cache
        and redis_client
        and reg == REGISTRY_CLAWHUB
        and slug
    ):
        cached = await asyncio.to_thread(
            agent.skill_system.clawhub.skill_detail_cache.try_read_cache,
            redis_client,
            site_key=site_key,
            auth=auth,
            slug=slug,
            include_versions=include_versions,
            versions_limit=versions_limit,
        )
        if isinstance(cached, dict) and cached.get("success"):
            if count_hit:
                await asyncio.to_thread(
                    agent.skill_system.clawhub.skill_detail_cache.increment_hit,
                    redis_client,
                    site_key=site_key,
                    slug=slug,
                )
            logger.info(
                "skill_registry detail cache hit registry=%s site=%s slug=%s include_versions=%s",
                reg,
                site,
                slug,
                include_versions,
            )
            return cached

    out = await _fetch_skill_detail_from_clawhub(
        registry=registry,
        skill_slug=skill_slug,
        include_versions=include_versions,
        versions_limit=versions_limit,
        clawhub_site=clawhub_site,
        token=token,
        proxy=proxy,
        redis_client=redis_client,
    )
    if (
        out.get("success")
        and redis_client
        and reg == REGISTRY_CLAWHUB
        and slug
    ):
        await asyncio.to_thread(
            agent.skill_system.clawhub.skill_detail_cache.write_cache,
            redis_client,
            site_key=site_key,
            auth=auth,
            slug=slug,
            include_versions=include_versions,
            versions_limit=versions_limit,
            payload=out,
        )
        if count_hit:
            await asyncio.to_thread(
                agent.skill_system.clawhub.skill_detail_cache.increment_hit,
                redis_client,
                site_key=site_key,
                slug=slug,
            )
    return out
