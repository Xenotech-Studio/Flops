"""
用户全局技能虚拟文件系统（Redis-backed，db=7）

每个用户独立存储；Native skill 不在此，由 skill_system.native 管理。

Redis key 格式：
  global_skill:{user_id}:{slug}       → JSON 技能记录（含 skill_md_body）
  global_skill_index:{user_id}        → JSON 列表（已安装 slug 有序列表）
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
_MAX_SKILL_MD_BYTES = 512 * 1024  # 512 KB
_MGET_BATCH_SIZE = 500


# ── Key 工厂 ────────────────────────────────────────────────────────────────

def _key(user_id: str, slug: str) -> str:
    return f"global_skill:{user_id}:{slug}"


def _index_key(user_id: str) -> str:
    return f"global_skill_index:{user_id}"


# ── Slug 校验 ────────────────────────────────────────────────────────────────

def validate_slug(slug: str) -> bool:
    s = str(slug or "").strip()
    return bool(s and _SLUG_RE.fullmatch(s) and ".." not in s)


# ── 写入（安装到用户全局）────────────────────────────────────────────────────

def write_global_skill(
    r: SyncRedisLike,
    user_id: str,
    slug: str,
    *,
    skill_md_body: str,
    is_pure_prompt: bool = True,
    purity_reasoning: str = "",
    purity_confidence: str = "high",
    detected_local_dependencies: Optional[List[str]] = None,
    source: Optional[Dict[str, Any]] = None,
    description: str = "",
) -> Dict[str, Any]:
    """
    写入（安装）一个全局技能到 Redis。
    返回 {"success": True/False, ...}
    """
    if not validate_slug(slug):
        return {"success": False, "error": f"Invalid skill slug: {slug!r}"}

    body = str(skill_md_body or "").strip()
    body_bytes = body.encode("utf-8")
    if len(body_bytes) > _MAX_SKILL_MD_BYTES:
        return {"success": False, "error": f"SKILL.md too large ({len(body_bytes)} bytes, max {_MAX_SKILL_MD_BYTES})"}

    record: Dict[str, Any] = {
        "slug": slug,
        "skill_md_body": body,
        "is_pure_prompt": bool(is_pure_prompt),
        "purity_reasoning": str(purity_reasoning or "")[:2000],
        "purity_confidence": str(purity_confidence or "high")[:20],
        "detected_local_dependencies": [str(x) for x in (detected_local_dependencies or [])][:10],
        "source": source if isinstance(source, dict) else {},
        "description": str(description or "")[:500],
        "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    key = _key(user_id, slug)
    idx_key = _index_key(user_id)
    try:
        r.set(key, json.dumps(record, ensure_ascii=False))
        # 更新 index（追加新 slug，去重）
        idx_raw = r.get(idx_key)
        idx_any: Any = json.loads(idx_raw) if idx_raw else []
        idx: List[str] = cast(List[str], idx_any) if isinstance(idx_any, list) else []
        if slug not in idx:
            idx.append(slug)
        r.set(idx_key, json.dumps(idx, ensure_ascii=False))
        logger.info("global_skill write ok user=%s slug=%s body_len=%d", user_id, slug, len(body))
        return {"success": True, "slug": slug, "installed_at": record["installed_at"]}
    except Exception as e:
        logger.error("global_skill write failed user=%s slug=%s err=%s", user_id, slug, e)
        return {"success": False, "error": str(e)}


# ── 读取 ────────────────────────────────────────────────────────────────────

def read_global_skill(r: SyncRedisLike, user_id: str, slug: str) -> Optional[Dict[str, Any]]:
    """读取完整技能记录（含 skill_md_body），不存在返回 None。"""
    if not validate_slug(slug):
        return None
    key = _key(user_id, slug)
    try:
        raw = r.get(key)
        if not raw:
            return None
        return cast(Dict[str, Any], json.loads(raw))
    except Exception as e:
        logger.error("global_skill read failed user=%s slug=%s err=%s", user_id, slug, e)
        return None


def read_global_skill_body(r: SyncRedisLike, user_id: str, slug: str) -> Optional[str]:
    """只取 skill_md_body 字段，便于 invoke 时使用。"""
    rec = read_global_skill(r, user_id, slug)
    if rec is None:
        return None
    return str(rec.get("skill_md_body") or "")


def _decode_global_skill(user_id: str, slug: Any, raw: Any) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        return cast(Dict[str, Any], json.loads(raw))
    except Exception as e:
        logger.error("global_skill read failed user=%s slug=%s err=%s", user_id, slug, e)
        return None


def _read_global_skills_batch(
    r: SyncRedisLike,
    user_id: str,
    slugs: List[Any],
    slug_keys: List[Optional[str]],
) -> Dict[str, Optional[Dict[str, Any]]]:
    """按批 MGET 读取用户全局技能记录；无 mget 或单批异常/长度不符时回退逐键 read_global_skill。"""
    unique_pairs: List[tuple[str, Any]] = []
    seen_keys: set[str] = set()
    for slug, key in zip(slugs, slug_keys):
        if key is None or key in seen_keys:
            continue
        seen_keys.add(key)
        unique_pairs.append((key, slug))
    if not unique_pairs:
        return {}

    out: Dict[str, Optional[Dict[str, Any]]] = {}
    has_mget = hasattr(r, "mget")
    for offset in range(0, len(unique_pairs), _MGET_BATCH_SIZE):
        batch = unique_pairs[offset : offset + _MGET_BATCH_SIZE]
        if has_mget:
            try:
                raw_batch = r.mget([key for key, _ in batch])
                if raw_batch is not None:
                    raw_list = cast(List[Any], list(raw_batch))
                    if len(raw_list) == len(batch):
                        for (key, slug), raw in zip(batch, raw_list):
                            out[key] = _decode_global_skill(user_id, slug, raw)
                        continue
            except Exception:
                pass
        for key, slug in batch:
            out[key] = read_global_skill(r, user_id, slug)
    return out


# ── 列表（摘要，不含正文）────────────────────────────────────────────────────

def list_global_skills(r: SyncRedisLike, user_id: str) -> List[Dict[str, Any]]:
    """列出用户全局技能摘要（不含 skill_md_body）。"""
    idx_key = _index_key(user_id)
    try:
        idx_raw = r.get(idx_key)
        if not idx_raw:
            return []
        slugs_any: Any = json.loads(idx_raw)
        if not isinstance(slugs_any, list):
            return []
        slugs = cast(List[Any], slugs_any)
        slug_keys: List[Optional[str]] = [
            _key(user_id, slug) if validate_slug(slug) else None
            for slug in slugs
        ]
        records = _read_global_skills_batch(r, user_id, slugs, slug_keys)
        out: List[Dict[str, Any]] = []
        for slug, key in zip(slugs, slug_keys):
            if key is None:
                continue
            rec = records.get(key)
            if rec:
                out.append({
                    "slug": slug,
                    "description": rec.get("description", ""),
                    "is_pure_prompt": rec.get("is_pure_prompt", True),
                    "purity_confidence": rec.get("purity_confidence", "high"),
                    "installed_at": rec.get("installed_at", ""),
                    "source": rec.get("source", {}),
                })
        return out
    except Exception as e:
        logger.error("list_global_skills failed user=%s err=%s", user_id, e)
        return []


# ── 删除（卸载）────────────────────────────────────────────────────────────

def delete_global_skill(r: SyncRedisLike, user_id: str, slug: str) -> Dict[str, Any]:
    """删除（卸载）用户全局技能。"""
    if not validate_slug(slug):
        return {"success": False, "error": f"Invalid slug: {slug!r}"}
    key = _key(user_id, slug)
    try:
        deleted = r.delete(key)
        # 从 index 移除
        idx_key = _index_key(user_id)
        idx_raw = r.get(idx_key)
        if idx_raw:
            idx_any: Any = json.loads(idx_raw)
            if isinstance(idx_any, list):
                idx = cast(List[Any], idx_any)
                if slug in idx:
                    idx.remove(slug)
                    r.set(idx_key, json.dumps(idx, ensure_ascii=False))
        logger.info("global_skill delete user=%s slug=%s deleted=%s", user_id, slug, deleted)
        return {"success": True, "slug": slug, "was_present": bool(deleted)}
    except Exception as e:
        logger.error("global_skill delete failed user=%s slug=%s err=%s", user_id, slug, e)
        return {"success": False, "error": str(e)}


# ── 检查是否已安装 ────────────────────────────────────────────────────────────

def global_skill_exists(r: SyncRedisLike, user_id: str, slug: str) -> bool:
    if not validate_slug(slug):
        return False
    return bool(r.exists(_key(user_id, slug)))
