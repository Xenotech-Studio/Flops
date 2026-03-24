# -*- coding: utf-8 -*-
"""
逻辑 agent 存储（权威）：Redis
  - agent:{user_id}:{agent_id}  -> JSON（含 soul 等，关系查询以 user_agents SET 为准）
  - user_agents:{user_id}        -> SET of agent_id

API 逻辑路径：<agent_id>/SOUL.md、MEMORY.md、MEMORY_RECENT.md、memory/YYYY-MM-DD.md；
除按日文件存在 memory_days 字典外，长期/近期记忆映射到 agent JSON 的 memory / memory_recent 字段。

兼容：若仅有旧键 agentf:{user_id}/{agent_id}/SOUL.md 或根键 agentf:{user_id}/SOUL.md，
在首次 reconcile 或按 agent 读取时会迁入新结构并删除旧键。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    from redis import Redis

# 各逻辑文件字符上限（与 docs/MEMORY_SYSTEM_TECH.md 一致）
AGENTF_SOUL_MAX_CHARS = 32000
AGENTF_MEMORY_MAX_CHARS = 32000
AGENTF_MEMORY_RECENT_MAX_CHARS = 12000
AGENTF_MEMORY_DAY_MAX_CHARS = 8000
# 对话气泡显示名、系统提示中的称呼/自称（UTF-8 字符数上限）
AGENT_DISPLAY_NAME_MAX_CHARS = 64
AGENT_CALL_NAME_MAX_CHARS = 64
# 对话印象单段摘要上限；agent 侧「按日 × 会话」索引单条上限（字符）
AGENTF_CONV_IMPRESSION_SEGMENT_MAX_CHARS = 4000
AGENT_MEMORY_DAY_SNIPPET_PER_CONV_MAX_CHARS = 2000
# 单会话最多保留的印象段数（超出删最旧）
CONVERSATION_MEMORY_IMPRESSION_SEGMENTS_MAX = 80

AGENT_RECORD_VERSION = 1

# agent_id 为单段安全标识（与 SOUL 路径一致）
_AGENTF_SOUL_PATH_RE = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9_-]{0,63})/SOUL\.md$")
_AGENTF_MEMORY_PATH_RE = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9_-]{0,63})/MEMORY\.md$")
_AGENTF_MEMORY_RECENT_PATH_RE = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9_-]{0,63})/MEMORY_RECENT\.md$")
_AGENTF_MEMORY_DAY_PATH_RE = re.compile(
    r"^([a-zA-Z0-9][a-zA-Z0-9_-]{0,63})/memory/(\d{4}-\d{2}-\d{2})\.md$"
)

_LEGACY_SOUL_REDIS_SUFFIX = "SOUL.md"

_MAX_REL_PATH_LEN = 200


def _user_agents_set_key(user_id: str) -> str:
    return f"user_agents:{(user_id or '').strip()}"


def _agent_record_key(user_id: str, agent_id: str) -> str:
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    return f"agent:{uid}:{aid}"


def normalize_agentf_file_param(file_param: str) -> str:
    s = (file_param or "").strip()
    s = s.replace("\\", "/").lstrip("/")
    if not s:
        raise ValueError("file query parameter is required")
    if len(s) > _MAX_REL_PATH_LEN:
        raise ValueError("file path too long")
    if ".." in s or "//" in s:
        raise ValueError("invalid file path")
    parts = [p for p in s.split("/") if p]
    if any(not p or p == "." or p == ".." for p in parts):
        raise ValueError("invalid file path")
    return "/".join(parts)


def validate_agentf_relpath(relpath: str) -> Tuple[str, str, Optional[str]]:
    """
    校验逻辑路径。返回 (kind, agent_id, day_iso|None)。
    kind ∈ soul | memory_long | memory_recent | memory_day
    """
    s = (relpath or "").strip()
    if not s:
        raise ValueError("invalid file path")
    if _AGENTF_SOUL_PATH_RE.fullmatch(s):
        return ("soul", s[: -len("/SOUL.md")], None)
    m = _AGENTF_MEMORY_PATH_RE.fullmatch(s)
    if m:
        return ("memory_long", m.group(1), None)
    m = _AGENTF_MEMORY_RECENT_PATH_RE.fullmatch(s)
    if m:
        return ("memory_recent", m.group(1), None)
    m = _AGENTF_MEMORY_DAY_PATH_RE.fullmatch(s)
    if m:
        return ("memory_day", m.group(1), m.group(2))
    raise ValueError(
        "unsupported file path; allowed: <agent_id>/SOUL.md, MEMORY.md, MEMORY_RECENT.md, "
        "memory/YYYY-MM-DD.md"
    )


def validate_agentf_path_phase0(relpath: str) -> str:
    """兼容旧名：校验逻辑路径并返回 strip 后的 rel。"""
    s = (relpath or "").strip()
    validate_agentf_relpath(s)
    return s


def agentf_redis_key(user_id: str, relpath: str) -> str:
    """旧版 agentf 键（迁移后应删除）；保留供删除/读回退。"""
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    return f"agentf:{uid}/{relpath}"


def max_chars_for_path(relpath: str) -> int:
    try:
        kind, _, _ = validate_agentf_relpath((relpath or "").strip())
    except ValueError:
        return AGENTF_SOUL_MAX_CHARS
    if kind == "soul":
        return AGENTF_SOUL_MAX_CHARS
    if kind == "memory_long":
        return AGENTF_MEMORY_MAX_CHARS
    if kind == "memory_recent":
        return AGENTF_MEMORY_RECENT_MAX_CHARS
    if kind == "memory_day":
        return AGENTF_MEMORY_DAY_MAX_CHARS
    return AGENTF_SOUL_MAX_CHARS


def _decode_redis_str(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _parse_agent_record(raw: Any) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    s = _decode_redis_str(raw)
    if not s.strip():
        return None
    try:
        d = json.loads(s)
    except json.JSONDecodeError:
        return None
    if not isinstance(d, dict):
        return None
    return d


def _soul_from_record(rec: Dict[str, Any]) -> str:
    v = rec.get("soul")
    return v if isinstance(v, str) else ""


def _memory_days_from_record(rec: Optional[Dict[str, Any]]) -> Dict[str, str]:
    if not rec:
        return {}
    md = rec.get("memory_days")
    if not isinstance(md, dict):
        return {}
    out: Dict[str, str] = {}
    for k, v in md.items():
        if isinstance(k, str) and isinstance(v, str):
            out[k] = v
    return out


def impression_segment_gap_hours() -> float:
    try:
        return float((os.getenv("FLOPS_MEMORY_IMPRESSION_GAP_HOURS") or "4").strip())
    except ValueError:
        return 4.0


def _parse_iso_datetime_for_impression(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    t = raw.strip()
    if not t:
        return None
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(t)
    except ValueError:
        return None


def _memory_day_conv_snippets_from_record(rec: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    if not rec:
        return {}
    raw = rec.get("memory_day_conv_snippets")
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Dict[str, str]] = {}
    for dk, inner in raw.items():
        if not isinstance(dk, str):
            continue
        try:
            ndk = date.fromisoformat(dk[:10]).isoformat()
        except ValueError:
            continue
        if not isinstance(inner, dict):
            continue
        day_map: Dict[str, str] = {}
        for cid, txt in inner.items():
            if isinstance(cid, str) and isinstance(txt, str):
                tx = txt.strip()
                if tx:
                    day_map[cid] = tx
        if day_map:
            out[ndk] = day_map
    return out


def _prune_memory_days_and_conv_snippets_in_record(rec: Dict[str, Any], *, keep_last: int = 7) -> None:
    """按「按日概括 + 按日会话印象索引」中出现的日历日并集，保留最近 keep_last 个日历日。"""
    md = _memory_days_from_record(rec)
    sn = _memory_day_conv_snippets_from_record(rec)
    dset: List[date] = []
    for k in set(md.keys()) | set(sn.keys()):
        try:
            dset.append(date.fromisoformat(k[:10]))
        except ValueError:
            continue
    if not dset:
        rec.pop("memory_days", None)
        rec.pop("memory_day_conv_snippets", None)
        return
    keep_dates = sorted(set(dset), reverse=True)[:keep_last]
    allowed = set(keep_dates)
    new_md: Dict[str, str] = {}
    for k, v in md.items():
        try:
            d = date.fromisoformat(k[:10])
        except ValueError:
            continue
        if d not in allowed:
            continue
        t = (v or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if t:
            new_md[d.isoformat()] = t
    new_sn: Dict[str, Dict[str, str]] = {}
    for k, inner in sn.items():
        try:
            d = date.fromisoformat(k[:10])
        except ValueError:
            continue
        if d not in allowed:
            continue
        imap = {
            cid: txt
            for cid, txt in inner.items()
            if isinstance(cid, str) and isinstance(txt, str) and txt.strip()
        }
        if imap:
            new_sn[d.isoformat()] = imap
    if new_md:
        rec["memory_days"] = new_md
    else:
        rec.pop("memory_days", None)
    if new_sn:
        rec["memory_day_conv_snippets"] = new_sn
    else:
        rec.pop("memory_day_conv_snippets", None)


def _truncate_impression_text(s: str, max_chars: int) -> str:
    t = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(t) <= max_chars:
        return t
    suf = "\n\n…（截断）"
    return t[: max(0, max_chars - len(suf))] + suf


def build_conv_day_snippet_for_calendar_day(conv: Dict[str, Any], day_iso: str) -> str:
    """从会话 JSON 的 memory_impressions 汇总某一日历日的各段 summary（换行拼接）。"""
    try:
        nd = date.fromisoformat((day_iso or "")[:10]).isoformat()
    except ValueError:
        return ""
    imps = conv.get("memory_impressions")
    if not isinstance(imps, list):
        return ""
    lines: List[str] = []
    for seg in imps:
        if not isinstance(seg, dict):
            continue
        cd = seg.get("calendar_day")
        if not isinstance(cd, str):
            continue
        try:
            cdn = date.fromisoformat(cd[:10]).isoformat()
        except ValueError:
            continue
        if cdn != nd:
            continue
        summary = (seg.get("summary") or "").strip() if isinstance(seg.get("summary"), str) else ""
        if summary:
            lines.append(summary)
    return "\n".join(lines)


def _normalize_impression_segments(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: List[Dict[str, Any]] = []
    for seg in raw:
        if isinstance(seg, dict):
            out.append(dict(seg))
    return out


def _trim_impression_segments_by_count(segs: List[Dict[str, Any]], max_n: int) -> List[Dict[str, Any]]:
    if len(segs) <= max_n:
        return segs
    scored: List[Tuple[datetime, int, Dict[str, Any]]] = []
    for i, s in enumerate(segs):
        dt = _parse_iso_datetime_for_impression(s.get("started_at")) or datetime.min
        scored.append((dt, i, s))
    scored.sort(key=lambda x: (x[0], x[1]))
    kept = scored[-max_n:]
    kept.sort(key=lambda x: x[1])
    return [x[2] for x in kept]


def apply_conversation_impression_segment(
    r: "Redis",
    user_id: str,
    conversation_id: str,
    summary_text: str,
    *,
    calendar_day: str,
    now: Optional[datetime] = None,
) -> bool:
    """
    写入/合并本会话「对话级印象」段：默认以 FLOPS_MEMORY_IMPRESSION_GAP_HOURS（默认 4）小时
    无活动为界新开一段，否则更新末段的 summary 与 ended_at。
    """
    uid = (user_id or "").strip()
    cid = (conversation_id or "").strip()
    if not r or not uid or not cid:
        return False
    try:
        cday = date.fromisoformat((calendar_day or "")[:10]).isoformat()
    except ValueError:
        return False
    body = _truncate_impression_text((summary_text or "").strip(), AGENTF_CONV_IMPRESSION_SEGMENT_MAX_CHARS)
    if not body:
        return False
    key = f"conversation:{uid}:{cid}"
    raw = r.get(key)
    if not raw:
        return False
    try:
        conv = json.loads(_decode_redis_str(raw))
    except json.JSONDecodeError:
        return False
    if not isinstance(conv, dict):
        return False
    segs = _normalize_impression_segments(conv.get("memory_impressions"))
    now_dt = now or datetime.now()
    now_iso = now_dt.isoformat()
    gap = timedelta(hours=impression_segment_gap_hours())
    if not segs:
        segs.append(
            {
                "segment_id": str(uuid.uuid4()),
                "started_at": now_iso,
                "ended_at": now_iso,
                "summary": body,
                "calendar_day": cday,
            }
        )
    else:
        last = segs[-1]
        last_end = _parse_iso_datetime_for_impression(last.get("ended_at"))
        if last_end is None:
            last_end = _parse_iso_datetime_for_impression(last.get("started_at"))
        if last_end is not None and (now_dt - last_end) > gap:
            segs.append(
                {
                    "segment_id": str(uuid.uuid4()),
                    "started_at": now_iso,
                    "ended_at": now_iso,
                    "summary": body,
                    "calendar_day": cday,
                }
            )
        else:
            last["summary"] = body
            last["ended_at"] = now_iso
            lcd = last.get("calendar_day")
            if not (isinstance(lcd, str) and lcd.strip()):
                last["calendar_day"] = cday
    segs = _trim_impression_segments_by_count(segs, CONVERSATION_MEMORY_IMPRESSION_SEGMENTS_MAX)
    conv["memory_impressions"] = segs
    r.set(key, json.dumps(conv, ensure_ascii=False))
    return True


def sync_agent_memory_day_conv_snippet_for_conversation_redis(
    r: "Redis",
    user_id: str,
    agent_id: str,
    conversation_id: str,
    day_iso: str,
) -> None:
    """根据会话 Redis 中的 memory_impressions 重建 agent 记录里「某日 → 会话 id → 文本」索引。"""
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    cid = (conversation_id or "").strip()
    if not r or not uid or not aid or not cid:
        return
    try:
        dkey = date.fromisoformat((day_iso or "")[:10]).isoformat()
    except ValueError:
        return
    key = f"conversation:{uid}:{cid}"
    raw = r.get(key)
    if not raw:
        return
    try:
        conv = json.loads(_decode_redis_str(raw))
    except json.JSONDecodeError:
        return
    if not isinstance(conv, dict):
        return
    snippet = build_conv_day_snippet_for_calendar_day(conv, dkey)
    snippet = _truncate_impression_text(snippet, AGENT_MEMORY_DAY_SNIPPET_PER_CONV_MAX_CHARS).strip()
    ensure_agent_soul_file_exists(r, uid, aid)
    rec = _load_agent_record(r, uid, aid)
    if not rec:
        return
    m = rec.get("memory_day_conv_snippets")
    if not isinstance(m, dict):
        m = {}
    day_map = m.get(dkey)
    if not isinstance(day_map, dict):
        day_map = {}
    if snippet:
        day_map[cid] = snippet
    else:
        day_map.pop(cid, None)
    if day_map:
        m[dkey] = day_map
    else:
        m.pop(dkey, None)
    if m:
        rec["memory_day_conv_snippets"] = m
    else:
        rec.pop("memory_day_conv_snippets", None)
    _prune_memory_days_and_conv_snippets_in_record(rec, keep_last=7)
    _save_agent_record(r, uid, aid, rec)


def format_agent_memory_daily_for_prompt(rec: Optional[Dict[str, Any]], *, max_days: int = 7) -> str:
    """
    将按日记忆格式化为注入用文本（新→旧，最多 max_days 个日历日）。
    每日块含：【日级概括】（memory_days）与【各会话当日印象】（memory_day_conv_snippets，读时拼接）。
    """
    md = _memory_days_from_record(rec)
    sn = _memory_day_conv_snippets_from_record(rec)
    dset: List[date] = []
    for k in set(md.keys()) | set(sn.keys()):
        try:
            dset.append(date.fromisoformat(k[:10]))
        except ValueError:
            continue
    if not dset:
        return ""
    ordered = sorted(set(dset), reverse=True)[:max_days]
    parts: List[str] = []
    for d in ordered:
        k = d.isoformat()
        day_body = (md.get(k) or "").strip()
        inner = sn.get(k) or {}
        has_snips = any((t or "").strip() for t in inner.values())
        if not day_body and not has_snips:
            continue
        block = [f"### {k}"]
        block.append("【日级概括】")
        block.append(day_body if day_body else "（暂无）")
        if has_snips:
            block.append("【各会话当日印象】")
            for conv_id, txt in sorted(inner.items()):
                t = (txt or "").strip()
                if t:
                    block.append(f"- {conv_id}: {t}")
        parts.append("\n".join(block))
    return "\n\n".join(parts)


def _load_agent_record(r: "Redis", user_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        return None
    key = _agent_record_key(uid, aid)
    if not r.exists(key):
        return None
    raw = r.get(key)
    return _parse_agent_record(raw)


def _save_agent_record(r: "Redis", user_id: str, agent_id: str, rec: Dict[str, Any]) -> None:
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        raise ValueError("user_id and agent_id are required")
    rec = dict(rec)
    rec.setdefault("version", AGENT_RECORD_VERSION)
    rec["agent_id"] = aid
    now = datetime.now().isoformat()
    rec.setdefault("created_at", now)
    rec["updated_at"] = now
    key = _agent_record_key(uid, aid)
    r.set(key, json.dumps(rec, ensure_ascii=False))
    r.sadd(_user_agents_set_key(uid), aid)


def _write_agent_soul(r: "Redis", user_id: str, agent_id: str, soul: str) -> None:
    """soul 已为 strip 后正文；空串表示删除 agent 记录并从 SET 移除。"""
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        raise ValueError("user_id and agent_id are required")
    set_key = _user_agents_set_key(uid)
    rec_key = _agent_record_key(uid, aid)
    if not soul:
        r.delete(rec_key)
        r.srem(set_key, aid)
        try:
            r.delete(agentf_redis_key(uid, f"{aid}/SOUL.md"))
        except ValueError:
            pass
        if aid == "default":
            r.delete(f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}")
        return
    existing = _load_agent_record(r, uid, aid)
    if existing:
        existing["soul"] = soul
        _save_agent_record(r, uid, aid, existing)
    else:
        now = datetime.now().isoformat()
        _save_agent_record(
            r,
            uid,
            aid,
            {
                "version": AGENT_RECORD_VERSION,
                "soul": soul,
                "created_at": now,
                "updated_at": now,
            },
        )


def _read_legacy_agentf_soul_file(r: "Redis", user_id: str, agent_id: str) -> str:
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        return ""
    try:
        rel = f"{aid}/SOUL.md"
        key = agentf_redis_key(uid, rel)
    except ValueError:
        return ""
    if not r.exists(key):
        return ""
    return _decode_redis_str(r.get(key)).strip()


def _read_legacy_root_soul_raw(r: "Redis", user_id: str) -> str:
    uid = (user_id or "").strip()
    if not uid:
        return ""
    key = f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}"
    if not r.exists(key):
        return ""
    return _decode_redis_str(r.get(key))


def _maybe_reconcile_legacy_to_agent_records(r: "Redis", user_id: str) -> None:
    """
    当 user_agents SET 为空时，从旧 agentf:* 键一次性迁入 agent:{uid}:{id} 并 SADD。
    避免日常列举依赖 SCAN；仅在 SET 尚未建立时执行。
    """
    uid = (user_id or "").strip()
    if not r or not uid:
        return
    set_key = _user_agents_set_key(uid)
    if r.scard(set_key) > 0:
        return

    prefix = f"agentf:{uid}/"
    keys_to_delete: list[str] = []

    for raw_key in r.scan_iter(match=f"{prefix}*"):
        k = _decode_redis_str(raw_key)
        if not k.startswith(prefix):
            continue
        tail = k[len(prefix) :]
        if tail == _LEGACY_SOUL_REDIS_SUFFIX:
            continue
        if not tail.endswith("/SOUL.md"):
            continue
        agent_id = tail[: -len("/SOUL.md")]
        if not agent_id or "/" in agent_id:
            continue
        if not _AGENTF_SOUL_PATH_RE.fullmatch(f"{agent_id}/SOUL.md"):
            continue
        text = _decode_redis_str(r.get(k)).strip()
        if not text:
            keys_to_delete.append(k)
            continue
        existing = _load_agent_record(r, uid, agent_id)
        if existing and _soul_from_record(existing).strip():
            keys_to_delete.append(k)
            r.sadd(set_key, agent_id)
            continue
        _write_agent_soul(r, uid, agent_id, text)
        keys_to_delete.append(k)

    for k in keys_to_delete:
        r.delete(k)

    legacy = _read_legacy_root_soul_raw(r, uid).strip()
    if legacy:
        existing = _load_agent_record(r, uid, "default")
        if not existing or not _soul_from_record(existing).strip():
            _write_agent_soul(r, uid, "default", legacy)
        r.delete(f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}")


def _list_agent_ids_from_set(r: "Redis", user_id: str) -> list[str]:
    uid = (user_id or "").strip()
    if not uid:
        return []
    set_key = _user_agents_set_key(uid)
    out: list[str] = []
    for m in r.smembers(set_key):
        aid = _decode_redis_str(m).strip()
        if not _is_valid_agent_id_token(aid):
            r.srem(set_key, m)
            continue
        rec = _load_agent_record(r, uid, aid)
        if not rec or not _soul_from_record(rec).strip():
            r.delete(_agent_record_key(uid, aid))
            r.srem(set_key, m)
            continue
        out.append(aid)
    return sorted(out)


def get_agentf_text(r: "Redis | None", user_id: str, relpath: str) -> str:
    if not r:
        return ""
    try:
        rel = normalize_agentf_file_param(relpath)
        kind, agent_id, day_key = validate_agentf_relpath(rel)
    except ValueError:
        return ""
    uid = (user_id or "").strip()
    if not _is_valid_agent_id_token(agent_id):
        return ""

    if kind == "memory_long":
        rec = _load_agent_record(r, uid, agent_id)
        v = (rec or {}).get("memory")
        return v.strip() if isinstance(v, str) else ""

    if kind == "memory_recent":
        rec = _load_agent_record(r, uid, agent_id)
        v = (rec or {}).get("memory_recent")
        return v.strip() if isinstance(v, str) else ""

    if kind == "memory_day":
        rec = _load_agent_record(r, uid, agent_id)
        md = _memory_days_from_record(rec)
        v = md.get(day_key or "", "")
        return v.strip() if isinstance(v, str) else ""

    # soul
    rec = _load_agent_record(r, uid, agent_id)
    soul = _soul_from_record(rec) if rec else ""
    if soul.strip():
        return soul

    leg = _read_legacy_agentf_soul_file(r, uid, agent_id)
    if leg.strip():
        _write_agent_soul(r, uid, agent_id, leg)
        try:
            r.delete(agentf_redis_key(uid, rel))
        except ValueError:
            pass
        return leg

    return ""


def set_agentf_text(r: "Redis", user_id: str, relpath: str, text: str) -> str:
    """
    写入逻辑文件。SOUL：超长抛 ValueError；仅空白则删除该 agent 记录并从 SET 移除。
    MEMORY / MEMORY_RECENT / 按日文件：空白则清除对应字段；按日写入时会裁剪为最近 7 个日历日。
    """
    if not isinstance(text, str):
        raise ValueError("content must be a string")
    rel = normalize_agentf_file_param(relpath)
    kind, agent_id, day_key = validate_agentf_relpath(rel)
    limit = max_chars_for_path(rel)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized) > limit:
        raise ValueError(f"content exceeds max length ({limit} characters)")
    stripped = normalized.strip()
    uid = (user_id or "").strip()

    if kind == "soul":
        _write_agent_soul(r, uid, agent_id, stripped)
        try:
            r.delete(agentf_redis_key(uid, rel))
        except ValueError:
            pass
        if agent_id == "default":
            r.delete(f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}")
        return stripped

    ensure_agent_soul_file_exists(r, uid, agent_id)
    rec = _load_agent_record(r, uid, agent_id)
    if not rec:
        raise ValueError("agent record missing")

    if kind == "memory_long":
        if stripped:
            rec["memory"] = stripped
        else:
            rec.pop("memory", None)
    elif kind == "memory_recent":
        if stripped:
            rec["memory_recent"] = stripped
        else:
            rec.pop("memory_recent", None)
    elif kind == "memory_day":
        md = _memory_days_from_record(rec)
        dk = day_key or ""
        if stripped:
            md[dk] = stripped
        else:
            md.pop(dk, None)
        md_clean: Dict[str, str] = {}
        for k, v in md.items():
            t = (v or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if t:
                md_clean[k] = t
        if md_clean:
            rec["memory_days"] = md_clean
        else:
            rec.pop("memory_days", None)
        _prune_memory_days_and_conv_snippets_in_record(rec, keep_last=7)
    else:
        raise ValueError("unsupported agentf path kind")

    _save_agent_record(r, uid, agent_id, rec)
    return stripped


def get_soul_text_for_chat(r: "Redis | None", user_id: str) -> str:
    """
    读「用户级」SOUL：default agent；兼容旧根键。
    主对话路径已改为按会话 bound_agent_id 调用 get_soul_text_for_agent。
    """
    if not r:
        return ""
    try:
        t = get_agentf_text(r, user_id, "default/SOUL.md")
    except ValueError:
        t = ""
    if t.strip():
        return t
    legacy = _read_legacy_root_soul_raw(r, user_id)
    if legacy.strip():
        _write_agent_soul(r, user_id, "default", legacy.strip())
        r.delete(f"agentf:{(user_id or '').strip()}/{_LEGACY_SOUL_REDIS_SUFFIX}")
        return legacy.strip()
    return ""


def list_agentf_soul_agent_ids(r: "Redis | None", user_id: str) -> list[str]:
    """
    返回当前用户的逻辑 agent_id 列表（字母序）。
    以 user_agents:{user_id} 为主；若 SET 为空则尝试一次性从旧 agentf: 键 reconcile。
    """
    uid = (user_id or "").strip()
    if not r or not uid:
        return []
    _maybe_reconcile_legacy_to_agent_records(r, uid)
    return _list_agent_ids_from_set(r, uid)


def _is_valid_agent_id_token(agent_id: str) -> bool:
    aid = (agent_id or "").strip()
    if not aid or "/" in aid:
        return False
    return bool(_AGENTF_SOUL_PATH_RE.fullmatch(f"{aid}/SOUL.md"))


def is_valid_bound_agent_id(agent_id: str) -> bool:
    """供 API 校验会话绑定的逻辑 agent_id（与 {agent_id}/SOUL.md 规则一致）。"""
    return _is_valid_agent_id_token(agent_id)


def _normalize_agent_profile_field(raw: Any, max_len: int, field_label: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"{field_label} must be a string")
    t = raw.strip()
    if len(t) > max_len:
        raise ValueError(f"{field_label} exceeds max length ({max_len} characters)")
    return t


def get_agent_profile(r: "Redis | None", user_id: str, agent_id: str) -> Dict[str, str]:
    """读取 agent JSON 中的显示名与称呼名；无记录或缺字段时返回空串。"""
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not r or not uid or not aid:
        return {"agent_id": aid, "display_name": "", "call_name": ""}
    rec = _load_agent_record(r, uid, aid)
    if not rec:
        return {"agent_id": aid, "display_name": "", "call_name": ""}
    dn = rec.get("display_name")
    cn = rec.get("call_name")
    return {
        "agent_id": aid,
        "display_name": dn.strip() if isinstance(dn, str) else "",
        "call_name": cn.strip() if isinstance(cn, str) else "",
    }


def set_agent_profile(
    r: "Redis",
    user_id: str,
    agent_id: str,
    *,
    display_name: Optional[str] = None,
    call_name: Optional[str] = None,
) -> Dict[str, str]:
    """
    更新显示名 / 称呼名。传入 None 表示不修改该字段；传入 \"\" 表示清除。
    会确保 agent 记录存在（必要时补种子 SOUL）。
    """
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        raise ValueError("user_id and agent_id are required")
    if not _is_valid_agent_id_token(aid):
        raise ValueError("invalid agent_id")
    if display_name is None and call_name is None:
        return get_agent_profile(r, uid, aid)

    ensure_agent_soul_file_exists(r, uid, aid)
    rec = _load_agent_record(r, uid, aid)
    if not rec:
        raise ValueError("agent record missing after ensure")

    if display_name is not None:
        dn = _normalize_agent_profile_field(display_name, AGENT_DISPLAY_NAME_MAX_CHARS, "display_name")
        if dn:
            rec["display_name"] = dn
        else:
            rec.pop("display_name", None)
    if call_name is not None:
        cn = _normalize_agent_profile_field(call_name, AGENT_CALL_NAME_MAX_CHARS, "call_name")
        if cn:
            rec["call_name"] = cn
        else:
            rec.pop("call_name", None)

    _save_agent_record(r, uid, aid, rec)
    return get_agent_profile(r, uid, aid)


def ensure_agent_soul_file_exists(r: "Redis | None", user_id: str, agent_id: str) -> bool:
    """
    若该 agent 尚无非空 soul，则写入 DEFAULT_SOUL_SEED_FOR_NEW_USER。
    agent_id 非法时返回 False 且不写。
    """
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not r or not uid or not _is_valid_agent_id_token(aid):
        return False
    try:
        cur = get_agentf_text(r, uid, f"{aid}/SOUL.md")
    except ValueError:
        return False
    if (cur or "").strip():
        return True
    from prompts import DEFAULT_SOUL_SEED_FOR_NEW_USER

    set_agentf_text(r, uid, f"{aid}/SOUL.md", DEFAULT_SOUL_SEED_FOR_NEW_USER)
    return True


def get_soul_text_for_agent(r: "Redis | None", user_id: str, agent_id: str) -> str:
    """读取指定逻辑 agent 的 SOUL 正文。"""
    aid = (agent_id or "").strip()
    if not r or not aid:
        return ""
    try:
        return get_agentf_text(r, user_id, f"{aid}/SOUL.md")
    except ValueError:
        return ""


def ensure_user_has_at_least_one_agentf_soul(r: "Redis | None", user_id: str) -> None:
    """
    若用户没有任何带非空 soul 的 agent：先 reconcile 旧键；
    若仍无，则写入 default agent 种子正文。
    """
    uid = (user_id or "").strip()
    if not r or not uid:
        return
    _maybe_reconcile_legacy_to_agent_records(r, uid)
    if _list_agent_ids_from_set(r, uid):
        return
    from prompts import DEFAULT_SOUL_SEED_FOR_NEW_USER

    set_agentf_text(r, uid, "default/SOUL.md", DEFAULT_SOUL_SEED_FOR_NEW_USER)


def resolve_conversation_bound_agent_id(
    r: "Redis | None",
    user_id: str,
    conversation_id: str,
    conv_data: dict,
    *,
    redis_key: Optional[str] = None,
) -> Tuple[str, bool]:
    """
    确定 conv_data['bound_agent_id']：
    - 已声明且合法：保持该 agent；若无记录则补建 soul（种子正文），不偷偷改绑。
    - 未声明或非法：在至少有一个 agent 的前提下，绑定字母序第一个，并写回对话 JSON。

    性能：若已绑定合法 agent_id，仅补建该 agent 的 soul，不列举全量 agent（避免 list + SCAN reconcile）。
    """
    uid = (user_id or "").strip()
    cid = (conversation_id or "").strip()
    if not r or not uid or not cid or not isinstance(conv_data, dict):
        return "default", False

    bound = str(conv_data.get("bound_agent_id") or "").strip()
    changed = False

    # 已绑定合法 token：不跑 list_agentf_soul_agent_ids / reconcile（首包前热点路径）
    if _is_valid_agent_id_token(bound):
        ensure_agent_soul_file_exists(r, uid, bound)
        chosen = bound
        if conv_data.get("bound_agent_id") != chosen:
            conv_data["bound_agent_id"] = chosen
            changed = True
        if changed:
            k = redis_key if redis_key else f"conversation:{uid}:{cid}"
            r.set(k, json.dumps(conv_data))
        return chosen, changed

    # 未绑定或非法：需至少一个 agent + 字母序第一个
    ensure_user_has_at_least_one_agentf_soul(r, uid)
    ids = list_agentf_soul_agent_ids(r, uid)
    if not ids:
        return "default", False

    chosen = ids[0]
    if conv_data.get("bound_agent_id") != chosen:
        conv_data["bound_agent_id"] = chosen
        changed = True

    if changed:
        k = redis_key if redis_key else f"conversation:{uid}:{cid}"
        r.set(k, json.dumps(conv_data))
    return chosen, changed


def get_agent_memory_system_section_text(
    r: "Redis | None",
    user_id: str,
    agent_id: str,
    *,
    extra_reference_text: str = "",
) -> str:
    """
    读取 agent 记忆三件套并格式化为可拼入单条 system 的文本（无内容则空串）。
    与同 agent 的 SOUL 及 extra_reference_text（一般为称呼 + 记忆之后的整段平台 system）去重后再注入。
    """
    from prompts import format_agent_memory_system_section

    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not r or not uid or not _is_valid_agent_id_token(aid):
        return ""
    rec = _load_agent_record(r, uid, aid)
    if not rec:
        return ""
    try:
        soul_s = get_agentf_text(r, uid, f"{aid}/SOUL.md")
    except ValueError:
        soul_s = ""
    m1 = rec.get("memory")
    long_s = m1.strip() if isinstance(m1, str) else ""
    m2 = rec.get("memory_recent")
    recent_s = m2.strip() if isinstance(m2, str) else ""
    daily_s = format_agent_memory_daily_for_prompt(rec)
    return format_agent_memory_system_section(
        long_s,
        recent_s,
        daily_s,
        soul_text=soul_s,
        extra_reference_text=extra_reference_text or "",
    )
