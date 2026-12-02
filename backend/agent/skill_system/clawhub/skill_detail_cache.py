"""
ClawHub 技能详情 API 响应缓存（Redis）。

- 用户请求：cache miss 时直连 ClawHub，成功后写入 Redis；hit 时递增站内访问计数。
- 定时：与热榜同一调度窗口（北京时间 01:00 tick）内后台刷新「缓存超过 7 天」或
  「访问次数排名处于全部已缓存条目前 20%」的条目。
- 管理端：可强制刷新指定技能（忽略读缓存，写回新数据）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, cast

import agent.skill_system.clawhub.client
import agent.skill_system.clawhub.hot_cache
from infra.time_policy import parse_instant

logger = logging.getLogger(__name__)

REDIS_NS = "flops:clawhub:skill_detail:v1"

MAX_AGE_DAYS = int(os.environ.get("FLOPS_CLAWHUB_SKILL_DETAIL_CACHE_MAX_AGE_DAYS", "7") or "7")
TOP_FRAC = float(os.environ.get("FLOPS_CLAWHUB_SKILL_DETAIL_CACHE_TOP_FRAC", "0.2") or "0.2")
SCHEDULE_MAX_REFRESH = int(os.environ.get("FLOPS_SKILL_DETAIL_SCHEDULE_MAX_REFRESH", "400") or "400")
SCHEDULE_CONCURRENCY = int(os.environ.get("FLOPS_SKILL_DETAIL_SCHEDULE_CONCURRENCY", "4") or "4")
_REDIS_BATCH_SIZE = 500


def normalize_site_key(site: str) -> str:
    return agent.skill_system.clawhub.hot_cache.normalize_site_key(site)


def _redis_decode(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def auth_tag(token: Optional[str]) -> str:
    return "h" if (token and str(token).strip()) else "a"


def slot_key(include_versions: bool, versions_limit: int) -> str:
    if not include_versions:
        return "m"
    try:
        vl = int(versions_limit)
    except (TypeError, ValueError):
        vl = 25
    vl = max(1, min(200, vl))
    return f"v:{vl}"


def index_member(auth: str, slug: str, slot: str) -> str:
    return f"{auth}|{slug}|{slot}"


def parse_index_member(member: str) -> Optional[Tuple[str, str, str, bool, int]]:
    """
    Returns (auth, slug, slot, include_versions, versions_limit).
    Member format: auth|slug|m 或 auth|slug|v:25（slot 内可有冒号，故最多拆成 3 段）。
    """
    parts = str(member).split("|", 2)
    if len(parts) != 3:
        return None
    auth, slug, slot = parts[0], parts[1], parts[2]
    if slot == "m":
        return auth, slug, "m", False, 25
    if slot.startswith("v:"):
        try:
            vl = int(slot[2:])
        except ValueError:
            return None
        vl = max(1, min(200, vl))
        return auth, slug, f"v:{vl}", True, vl
    return None


def _data_key(site_key: str, auth: str, slug: str, slot: str) -> str:
    return f"{REDIS_NS}:{site_key}:data:{auth}:{slug}:{slot}"


def _index_key(site_key: str) -> str:
    return f"{REDIS_NS}:{site_key}:index"


def _hits_key(site_key: str) -> str:
    return f"{REDIS_NS}:{site_key}:hits"


def cache_disabled_read() -> bool:
    return os.environ.get("FLOPS_DISABLE_CLAWHUB_SKILL_DETAIL_CACHE_READ", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def cache_disabled_write() -> bool:
    return os.environ.get("FLOPS_DISABLE_CLAWHUB_SKILL_DETAIL_CACHE_WRITE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def try_read_cache(
    redis_client: Any,
    *,
    site_key: str,
    auth: str,
    slug: str,
    include_versions: bool,
    versions_limit: int,
) -> Optional[Dict[str, Any]]:
    if not redis_client or cache_disabled_read():
        return None
    slot = slot_key(include_versions, versions_limit)
    raw = _redis_decode(redis_client.get(_data_key(site_key, auth, slug, slot)))
    if not raw:
        return None
    try:
        env_any: Any = json.loads(raw)
    except Exception:
        return None
    if not isinstance(env_any, dict):
        return None
    env = cast(Dict[str, Any], env_any)
    payload_any = env.get("payload")
    if not isinstance(payload_any, dict):
        return None
    payload = cast(Dict[str, Any], payload_any)
    if not payload.get("success"):
        return None
    return payload


def write_cache(
    redis_client: Any,
    *,
    site_key: str,
    auth: str,
    slug: str,
    include_versions: bool,
    versions_limit: int,
    payload: Dict[str, Any],
) -> None:
    if not redis_client or cache_disabled_write():
        return
    if not isinstance(payload, dict) or not payload.get("success"):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
        return
    slot = slot_key(include_versions, versions_limit)
    key = _data_key(site_key, auth, slug, slot)
    env = {
        "refreshed_at_iso": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
    }
    try:
        redis_client.set(key, json.dumps(env, ensure_ascii=False))
        redis_client.sadd(_index_key(site_key), index_member(auth, slug, slot))
    except Exception:
        logger.exception("skill_detail_cache write failed site_key=%s slug=%s", site_key, slug)


def increment_hit(redis_client: Any, *, site_key: str, slug: str) -> None:
    if not redis_client:
        return
    try:
        redis_client.hincrby(_hits_key(site_key), slug, 1)
    except Exception:
        pass


def _decode_hit_count(raw: Any) -> int:
    try:
        s = _redis_decode(raw)
        if not s:
            return 0
        return max(0, int(s))
    except Exception:
        return 0


def read_hit_count(redis_client: Any, *, site_key: str, slug: str) -> int:
    if not redis_client:
        return 0
    try:
        raw = redis_client.hget(_hits_key(site_key), slug)
        return _decode_hit_count(raw)
    except Exception:
        return 0


def _read_hit_counts_batch(redis_client: Any, *, site_key: str, slugs: List[str]) -> Dict[str, int]:
    """按批 HMGET 读取多个 slug 的访问计数；无 hmget 或单批异常/长度不符时回退逐键 read_hit_count。"""
    if not redis_client or not slugs:
        return {}
    unique_slugs = list(dict.fromkeys(slugs))
    out: Dict[str, int] = {}
    hits_key = _hits_key(site_key)
    has_hmget = hasattr(redis_client, "hmget")
    for offset in range(0, len(unique_slugs), _REDIS_BATCH_SIZE):
        batch = unique_slugs[offset : offset + _REDIS_BATCH_SIZE]
        if has_hmget:
            try:
                raw_batch = redis_client.hmget(hits_key, batch)
                if raw_batch is not None:
                    raw_list = cast(List[Any], list(raw_batch))
                    if len(raw_list) == len(batch):
                        for slug, raw in zip(batch, raw_list):
                            out[slug] = _decode_hit_count(raw)
                        continue
            except Exception:
                pass
        for slug in batch:
            out[slug] = read_hit_count(redis_client, site_key=site_key, slug=slug)
    return out


def _cache_entry_age_days(refreshed_at_iso: str) -> float:
    try:
        dt = parse_instant(refreshed_at_iso)
        delta = datetime.now(timezone.utc) - dt
        return max(0.0, delta.total_seconds() / 86400.0)
    except Exception:
        return 9999.0


def _decode_entry_info(raw: Any) -> Optional[Tuple[float, bool, str]]:
    """Decode cached detail JSON once into (age_days, success_payload, refreshed_at_iso)."""
    text = _redis_decode(raw)
    if not text:
        return None
    try:
        env_any: Any = json.loads(text)
    except Exception:
        return None
    if not isinstance(env_any, dict):
        return None
    env = cast(Dict[str, Any], env_any)
    refreshed = str(env.get("refreshed_at_iso") or "")
    payload_any = env.get("payload")
    ok = isinstance(payload_any, dict) and bool(cast(Dict[str, Any], payload_any).get("success"))
    return _cache_entry_age_days(refreshed), ok, refreshed


def _load_entry_meta(
    redis_client: Any,
    *,
    site_key: str,
    auth: str,
    slug: str,
    slot: str,
) -> Optional[Tuple[float, bool]]:
    """Returns (age_days, success_payload) or None if missing."""
    info = _decode_entry_info(redis_client.get(_data_key(site_key, auth, slug, slot)))
    if info is None:
        return None
    return info[0], info[1]


def _load_entries_info_batch(
    redis_client: Any,
    keys: List[str],
) -> Dict[str, Optional[Tuple[float, bool, str]]]:
    """按批 MGET 读取并解码缓存记录；无 mget 或单批异常/长度不符时回退逐键 GET。"""
    if not redis_client or not keys:
        return {}
    unique_keys = list(dict.fromkeys(keys))
    out: Dict[str, Optional[Tuple[float, bool, str]]] = {}
    has_mget = hasattr(redis_client, "mget")
    for offset in range(0, len(unique_keys), _REDIS_BATCH_SIZE):
        batch = unique_keys[offset : offset + _REDIS_BATCH_SIZE]
        if has_mget:
            try:
                raw_batch = redis_client.mget(batch)
                if raw_batch is not None:
                    raw_list = cast(List[Any], list(raw_batch))
                    if len(raw_list) == len(batch):
                        for key, raw in zip(batch, raw_list):
                            out[key] = _decode_entry_info(raw)
                        continue
            except Exception:
                pass
        for key in batch:
            out[key] = _decode_entry_info(redis_client.get(key))
    return out


def list_index_members(redis_client: Any, *, site_key: str) -> List[str]:
    if not redis_client:
        return []
    try:
        raw: Any = redis_client.smembers(_index_key(site_key))
    except Exception:
        return []
    out: List[str] = []
    members: Iterable[Any] = raw or []
    for x in members:
        s = _redis_decode(x)
        if s:
            out.append(s)
    return out


def select_scheduled_refresh_members(
    redis_client: Any,
    *,
    site_key: str,
    max_age_days: float = MAX_AGE_DAYS,
    top_frac: float = TOP_FRAC,
    max_refresh: int = SCHEDULE_MAX_REFRESH,
) -> List[str]:
    """
    返回需在定时任务中刷新的 index member 字符串列表。
    条件：缓存年龄 >= max_age_days，或访问次数排名位于全部已缓存条目前 top_frac。
    """
    if not redis_client:
        return []
    members = list_index_members(redis_client, site_key=site_key)
    if not members:
        return []

    parsed_rows: List[Tuple[str, str, str]] = []
    for m in members:
        parsed = parse_index_member(m)
        if not parsed:
            continue
        auth, slug, slot, _iv, _vl = parsed
        parsed_rows.append((m, slug, _data_key(site_key, auth, slug, slot)))
    if not parsed_rows:
        return []

    entries = _load_entries_info_batch(redis_client, [key for _, _, key in parsed_rows])
    ok_rows: List[Tuple[str, str, float]] = []
    for m, slug, key in parsed_rows:
        info = entries.get(key)
        if info is None or not info[1]:
            continue
        ok_rows.append((m, slug, info[0]))
    if not ok_rows:
        return []

    hits_by_slug = _read_hit_counts_batch(redis_client, site_key=site_key, slugs=[slug for _, slug, _ in ok_rows])
    rows: List[Dict[str, Any]] = [
        {"member": m, "age_days": age_days, "hits": hits_by_slug.get(slug, 0)}
        for m, slug, age_days in ok_rows
    ]

    n = len(rows)
    rows.sort(key=lambda r: (-int(r["hits"]), -float(r["age_days"]), str(r["member"])))
    top_k = max(1, int(math.ceil(n * max(0.01, min(1.0, top_frac)))))
    top_members = {r["member"] for r in rows[:top_k]}

    age_by_member: Dict[str, float] = {}
    need: List[str] = []
    for r in rows:
        mem = str(r["member"])
        age_by_member.setdefault(mem, float(r["age_days"]))
        if r["age_days"] >= max_age_days or r["member"] in top_members:
            need.append(mem)

    # 去重保序；优先刷新更旧、再更高 hit
    need.sort(key=lambda mem: age_by_member.get(mem, 0.0), reverse=True)
    seen: Set[str] = set()
    ordered: List[str] = []
    for m in need:
        if m not in seen:
            seen.add(m)
            ordered.append(m)
    return ordered[: max(1, max_refresh)]


def admin_summary_payload(redis_client: Any, *, site: Optional[str] = None, sample_limit: int = 40) -> Dict[str, Any]:
    site_resolved = (site or "").strip() or agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    site_key = normalize_site_key(site_resolved)
    members = list_index_members(redis_client, site_key=site_key) if redis_client else []

    parsed_rows: List[Tuple[str, str, str, str, bool, int, str]] = []
    for m in members:
        parsed = parse_index_member(m)
        if not parsed:
            continue
        auth, slug, slot, iv, vl = parsed
        parsed_rows.append((m, auth, slug, slot, iv, vl, _data_key(site_key, auth, slug, slot)))

    entries = _load_entries_info_batch(redis_client, [row[6] for row in parsed_rows]) if redis_client else {}
    present_rows: List[Tuple[str, str, str, str, bool, int, Tuple[float, bool, str]]] = []
    for m, auth, slug, slot, iv, vl, key in parsed_rows:
        info = entries.get(key)
        if info is None:
            continue
        present_rows.append((m, auth, slug, slot, iv, vl, info))

    hits_by_slug = (
        _read_hit_counts_batch(redis_client, site_key=site_key, slugs=[row[2] for row in present_rows])
        if redis_client
        else {}
    )
    rows: List[Dict[str, Any]] = []
    for m, auth, slug, slot, iv, vl, (age_days, ok, refreshed_iso) in present_rows:
        rows.append(
            {
                "index_member": m,
                "auth": auth,
                "slug": slug,
                "slot": slot,
                "include_versions": iv,
                "versions_limit": vl,
                "hits": hits_by_slug.get(slug, 0),
                "age_days": round(age_days, 3),
                "ok": ok,
                "refreshed_at_iso": refreshed_iso,
            }
        )
    rows.sort(key=lambda r: (-int(r["hits"]), str(r["slug"]), str(r["slot"])))
    return {
        "site": site_resolved,
        "site_key": site_key,
        "max_age_days": MAX_AGE_DAYS,
        "top_frac": TOP_FRAC,
        "schedule_max_refresh": SCHEDULE_MAX_REFRESH,
        "total_cached_entries": len(rows),
        "sample": rows[: max(1, min(200, sample_limit))],
    }


def _registry_token_and_proxy() -> Tuple[Optional[str], Optional[str]]:
    token = None
    try:
        from config import CLAWHUB_TOKEN as t  # type: ignore

        t_any = cast(Any, t)  # config 可能没定义 CLAWHUB_TOKEN（上行 type: ignore 兜底），此处收口为 Any
        if t_any and str(t_any).strip():
            token = str(t_any).strip()
    except Exception:
        pass
    proxy = None
    try:
        from agent.llm_system.proxy_config import get_proxy_url

        proxy = get_proxy_url()
    except Exception:
        pass
    return token, proxy


async def run_scheduled_refresh(redis_client: Any) -> None:
    """
    在定时 tick 中调用：后台刷新应更新的缓存条目（不递增访问计数）。
    """
    if not redis_client:
        return
    if os.environ.get("FLOPS_DISABLE_CLAWHUB_SKILL_DETAIL_CACHE_SCHEDULE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        return
    import agent.skill_system.registry as fsr

    site = agent.skill_system.clawhub.client.DEFAULT_CLAWHUB_SITE
    site_key = normalize_site_key(site)
    token, proxy = _registry_token_and_proxy()
    to_refresh = await asyncio.to_thread(
        select_scheduled_refresh_members,
        redis_client,
        site_key=site_key,
    )
    if not to_refresh:
        logger.info("skill_detail_cache schedule: nothing to refresh site_key=%s", site_key)
        return
    logger.info(
        "skill_detail_cache schedule: refreshing %d entries (site_key=%s max_age_days=%s top_frac=%s)",
        len(to_refresh),
        site_key,
        MAX_AGE_DAYS,
        TOP_FRAC,
    )
    sem = asyncio.Semaphore(max(1, SCHEDULE_CONCURRENCY))

    async def _one(member: str) -> None:
        parsed = parse_index_member(member)
        if not parsed:
            return
        _auth, slug, _slot, include_versions, versions_limit = parsed
        async with sem:
            try:
                await fsr.registry_get_skill_detail(
                    registry="clawhub",
                    skill_slug=slug,
                    include_versions=include_versions,
                    versions_limit=versions_limit,
                    clawhub_site=site,
                    token=token,
                    proxy=proxy,
                    redis_client=redis_client,
                    use_cache=False,
                    count_hit=False,
                )
            except Exception:
                logger.exception("skill_detail_cache schedule refresh failed slug=%s member=%s", slug, member)

    await asyncio.gather(*[_one(m) for m in to_refresh])
