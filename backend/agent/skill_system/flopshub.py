"""
FlopsHub — Flops 第一方技能 Registry

存储层：
  - 技能元数据（含 is_pure_prompt 标签）→ Redis (db=7)
  - 技能 zip 包 → COS（与 ClawHub 技能缓存同一 bucket）
  - 技能 SKILL.md 正文（纯提示词技能）→ Redis（供直接全局安装使用）

Redis key 前缀 flopshub:
  flopshub:skill:{slug}           → JSON 元数据
  flopshub:index                  → JSON 列表（按发布时间的 slug 有序列表）
  flopshub:skill:{slug}:skill_md  → SKILL.md 正文（纯提示词技能才有）

设计：
  - Admin 上传 zip → 异步 AI 评估 is_pure_prompt → 存元数据（含 COS zip URL + 可选 skill_md）
  - 用户安装到本地：同 ClawHub，下载 COS zip 送到 executor
  - 用户安装到全局（纯提示词）：直接从 skill_md 字段读出存入 global_skills Redis
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, cast

from infra.redis_types import SyncRedisLike

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,160}$")
_MAX_SKILL_MD_BYTES = 512 * 1024  # 512 KB per skill
_MGET_BATCH_SIZE = 500

# ── Key 工厂 ────────────────────────────────────────────────────────────────

def _meta_key(slug: str) -> str:
    return f"flopshub:skill:{slug}"


def _skill_md_key(slug: str) -> str:
    return f"flopshub:skill:{slug}:skill_md"


_INDEX_KEY = "flopshub:index"


# ── Slug 校验 ────────────────────────────────────────────────────────────────

def validate_slug(slug: str) -> bool:
    s = str(slug or "").strip()
    return bool(s and _SLUG_RE.fullmatch(s) and ".." not in s)


# ── 发布（Admin 写入）────────────────────────────────────────────────────────

def publish_skill(
    r: SyncRedisLike,
    *,
    slug: str,
    name: str,
    description: str,
    zip_cos_url: str,
    is_pure_prompt: bool,
    purity_confidence: str = "high",
    purity_reasoning: str = "",
    detected_local_dependencies: Optional[List[str]] = None,
    skill_md_body: Optional[str] = None,
    version: str = "1.0.0",
    published_by: str = "",
    tags: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    将一个技能发布到 FlopsHub（管理员操作）。
    若 is_pure_prompt=True 且提供了 skill_md_body，则同时存 skill_md Redis key，
    供用户全局安装时直接使用（不必再解压 zip）。
    """
    if not validate_slug(slug):
        return {"success": False, "error": f"Invalid slug: {slug!r}"}

    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    meta: Dict[str, Any] = {
        "slug": slug,
        "name": str(name or slug)[:200],
        "description": str(description or "")[:1000],
        "version": str(version or "1.0.0")[:100],
        "zip_cos_url": str(zip_cos_url or ""),
        "is_pure_prompt": bool(is_pure_prompt),
        "purity_confidence": str(purity_confidence or "high")[:20],
        "purity_reasoning": str(purity_reasoning or "")[:2000],
        "detected_local_dependencies": [str(x) for x in (detected_local_dependencies or [])][:10],
        "tags": [str(t) for t in (tags or [])][:20],
        "published_by": str(published_by or "")[:100],
        "published_at": now,
        "has_skill_md": False,
    }

    try:
        # 存 skill_md（仅纯提示词技能）
        if is_pure_prompt and skill_md_body:
            body = str(skill_md_body).strip()
            if len(body.encode("utf-8")) <= _MAX_SKILL_MD_BYTES:
                r.set(_skill_md_key(slug), body)
                meta["has_skill_md"] = True
            else:
                logger.warning("flopshub publish: skill_md too large for slug=%s, skip skill_md store", slug)

        r.set(_meta_key(slug), json.dumps(meta, ensure_ascii=False))

        # 更新 index
        idx_raw = r.get(_INDEX_KEY)
        idx_any: Any = json.loads(idx_raw) if idx_raw else []
        idx: List[str] = cast(List[str], idx_any) if isinstance(idx_any, list) else []
        if slug not in idx:
            idx.insert(0, slug)  # 最新的在前
        r.set(_INDEX_KEY, json.dumps(idx, ensure_ascii=False))

        logger.info("flopshub publish ok slug=%s is_pure=%s", slug, is_pure_prompt)
        return {"success": True, "slug": slug, "published_at": now, "has_skill_md": meta["has_skill_md"]}
    except Exception as e:
        logger.error("flopshub publish failed slug=%s err=%s", slug, e)
        return {"success": False, "error": str(e)}


# ── 读取元数据 ────────────────────────────────────────────────────────────────

def get_skill_meta(r: SyncRedisLike, slug: str) -> Optional[Dict[str, Any]]:
    """读取单个技能元数据，不存在返回 None。"""
    if not validate_slug(slug):
        return None
    try:
        return _decode_skill_meta(slug, r.get(_meta_key(slug)))
    except Exception as e:
        logger.error("flopshub get_skill_meta failed slug=%s err=%s", slug, e)
        return None


def get_skill_md_body(r: SyncRedisLike, slug: str) -> Optional[str]:
    """读取纯提示词技能的 SKILL.md 正文（只有 is_pure_prompt=True 且上传时有的才有）。"""
    if not validate_slug(slug):
        return None
    try:
        raw = r.get(_skill_md_key(slug))
        if isinstance(raw, bytes):
            return raw.decode("utf-8")
        return cast(Optional[str], raw or None)
    except Exception:
        return None


def _decode_skill_meta(slug: Any, raw: Any) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        parsed: Any = json.loads(raw)
        return cast(Dict[str, Any], parsed) if isinstance(parsed, dict) else None
    except Exception as e:
        logger.error("flopshub get_skill_meta failed slug=%s err=%s", slug, e)
        return None


def _get_skill_metas_batch(r: SyncRedisLike, slugs: List[Any]) -> Dict[Any, Optional[Dict[str, Any]]]:
    """按批 MGET 读取多个技能元数据；客户端无 mget 或单批异常时回退逐键 get_skill_meta。"""
    unique_valid: List[Any] = []
    seen: set[Any] = set()
    for slug in slugs:
        if not validate_slug(slug) or slug in seen:
            continue
        seen.add(slug)
        unique_valid.append(slug)
    if not unique_valid:
        return {}

    out: Dict[Any, Optional[Dict[str, Any]]] = {}
    has_mget = hasattr(r, "mget")
    for offset in range(0, len(unique_valid), _MGET_BATCH_SIZE):
        batch = unique_valid[offset : offset + _MGET_BATCH_SIZE]
        if has_mget:
            try:
                raw_batch = r.mget([_meta_key(s) for s in batch])
                if raw_batch is not None:
                    for slug, raw in zip(batch, cast(List[Any], list(raw_batch))):
                        out[slug] = _decode_skill_meta(slug, raw)
                    continue
            except Exception:
                pass
        for slug in batch:
            out[slug] = get_skill_meta(r, slug)
    return out


# ── 列表 ─────────────────────────────────────────────────────────────────────

def list_skills(r: SyncRedisLike, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
    """列出所有已发布技能（摘要，按发布时间倒序）。"""
    try:
        idx_raw = r.get(_INDEX_KEY)
        slugs_any: Any = json.loads(idx_raw) if idx_raw else []
        slugs: List[str] = cast(List[str], slugs_any) if isinstance(slugs_any, list) else []
        total = len(slugs)
        page = slugs[offset: offset + limit]
        metas = _get_skill_metas_batch(r, page)
        items: List[Dict[str, Any]] = []
        for slug in page:
            meta = metas.get(slug)
            if meta:
                items.append({
                    "slug": slug,
                    "name": meta.get("name", slug),
                    "description": meta.get("description", ""),
                    "version": meta.get("version", ""),
                    "is_pure_prompt": meta.get("is_pure_prompt", False),
                    "purity_confidence": meta.get("purity_confidence", ""),
                    "tags": meta.get("tags", []),
                    "published_at": meta.get("published_at", ""),
                    "has_skill_md": meta.get("has_skill_md", False),
                })
        return {"success": True, "total": total, "items": items}
    except Exception as e:
        logger.error("flopshub list_skills failed: %s", e)
        return {"success": False, "error": str(e), "items": []}


# ── 搜索（简易关键词匹配）────────────────────────────────────────────────────

def search_skills(r: SyncRedisLike, query: str, limit: int = 25) -> Dict[str, Any]:
    """简易关键词搜索：在 name、description、tags 中匹配（不区分大小写）。"""
    q = str(query or "").strip().lower()
    if not q:
        return {"success": False, "error": "query is required"}
    try:
        all_skills = list_skills(r, limit=500)
        if not all_skills.get("success"):
            return all_skills
        results: List[Dict[str, Any]] = []
        for item in cast(List[Dict[str, Any]], all_skills.get("items", [])):
            text = " ".join([
                item.get("slug", ""),
                item.get("name", ""),
                item.get("description", ""),
                " ".join(item.get("tags", [])),
            ]).lower()
            if q in text:
                results.append(item)
            if len(results) >= limit:
                break
        return {"success": True, "query": query, "results": results, "registry": "flopshub"}
    except Exception as e:
        return {"success": False, "error": str(e), "results": []}


# ── 删除（Admin）─────────────────────────────────────────────────────────────

def delete_skill(r: SyncRedisLike, slug: str) -> Dict[str, Any]:
    """从 FlopsHub 删除技能（仅管理员）。"""
    if not validate_slug(slug):
        return {"success": False, "error": f"Invalid slug: {slug!r}"}
    try:
        r.delete(_meta_key(slug))
        r.delete(_skill_md_key(slug))
        idx_raw = r.get(_INDEX_KEY)
        if idx_raw:
            idx_any: Any = json.loads(idx_raw)
            if isinstance(idx_any, list):
                idx = cast(List[Any], idx_any)
                if slug in idx:
                    idx.remove(slug)
                    r.set(_INDEX_KEY, json.dumps(idx, ensure_ascii=False))
        return {"success": True, "slug": slug}
    except Exception as e:
        return {"success": False, "error": str(e)}
