# -*- coding: utf-8 -*-
"""
逻辑 agent 存储（权威）：Redis
  - agent:{user_id}:{agent_id}  -> JSON（含 soul 等，关系查询以 user_agents SET 为准）
  - user_agents:{user_id}        -> SET of agent_id
  - user_agent_id_order:{user_id} -> JSON 数组，用户自定义的 agent_id 全序（与 set 中 SOUL 非空者一致时生效）

API 逻辑路径：<agent_id>/SOUL.md、MEMORY.md、MEMORY_RECENT.md、memory/YYYY-MM-DD.md；
除按日文件存在 memory_days 字典外，长期/近期记忆映射到 agent JSON 的 memory / memory_recent 字段。

兼容：若仅有旧键 agentf:{user_id}/{agent_id}/SOUL.md 或根键 agentf:{user_id}/SOUL.md，
在首次 reconcile 或按 agent 读取时会迁入新结构并删除旧键。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from flops_agent.crypto import aes_gcm_encrypt
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, cast

from infra.time_policy import parse_instant, utc_iso, utc_now

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

# 各逻辑文件字符上限（与 docs/devdoc/MEMORY_SYSTEM_TECH.md 一致）
AGENTF_SOUL_MAX_CHARS = 32000
AGENTF_MEMORY_MAX_CHARS = 32000
AGENTF_MEMORY_RECENT_MAX_CHARS = 32000
AGENTF_MEMORY_DAY_MAX_CHARS = 8000
# 对话气泡显示名、系统提示中的称呼/自称（UTF-8 字符数上限）
AGENT_DISPLAY_NAME_MAX_CHARS = 64
AGENT_CALL_NAME_MAX_CHARS = 64
# 对话印象单段摘要上限（字符）
AGENTF_CONV_IMPRESSION_SEGMENT_MAX_CHARS = 4000
# 单会话最多保留的印象段数（超出删最旧）
CONVERSATION_MEMORY_IMPRESSION_SEGMENTS_MAX = 80

AGENT_RECORD_VERSION = 1

_AGENT_RECORD_CAS_MAX_RETRIES = 8


class AgentRecordConflictError(RuntimeError):
    """乐观并发写冲突：目标 agent 记录或目标字段在读改写期间已被其他写入者更新。"""


def _field_text_sha256(text: str) -> str:
    norm = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _parse_agent_record_raw(raw: Any) -> Optional[Dict[str, Any]]:
    """仅解析 Redis 中 agent JSON 原始结构，不解密任何密文字段。"""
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
    return cast(Dict[str, Any], d)


def _read_plain_field_from_raw(raw_rec: Dict[str, Any], plain_key: str, ct_key: str) -> Any:
    """从原始记录读取单个受保护字段的明文（仅按需解密该字段，不触碰其他密文字段）。"""
    if ct_key in raw_rec:
        from agent.crypto_system.crypto_context import get_active_kagent
        from agent.identity_system.crypto import decrypt_agent_record_for_use

        k_agent = get_active_kagent()
        if k_agent is None:
            raise RuntimeError(
                "write to encrypted agent requires active K_agent in contextvar "
                "(set via set_active_kagent() before updating encrypted fields)"
            )
        sub = decrypt_agent_record_for_use({ct_key: raw_rec[ct_key]}, k_agent)
        val: Any = sub.get(plain_key)
        if isinstance(val, str) and val.startswith(f"[encrypted {plain_key} — decrypt failed:"):
            raise RuntimeError(val)
        if isinstance(val, dict):
            val_dict = cast(Dict[str, Any], val)
            if "_decrypt_failed" in val_dict:
                raise RuntimeError(f"decrypt failed for {plain_key}")
            return val_dict
        return val
    return raw_rec.get(plain_key)


def _write_field_into_raw(raw_rec: Dict[str, Any], plain_key: str, ct_key: str, value: Any) -> None:
    """只更新原始记录中的单个目标字段；加密记录仅重加密该字段，其他密文字段原字节保留。"""
    is_enc = bool(raw_rec.get("encrypted"))
    k_agent: Optional[bytes] = None
    if is_enc:
        from agent.crypto_system.crypto_context import get_active_kagent

        k_agent = get_active_kagent()
        if k_agent is None:
            raise RuntimeError(
                "write to encrypted agent requires active K_agent in contextvar "
                "(set via set_active_kagent() before _save_agent_record)"
            )
    raw_rec.pop(plain_key, None)
    raw_rec.pop(ct_key, None)
    if value is None or value == "" or value == {}:
        return
    if is_enc:
        from agent.identity_system.crypto import encrypt_agent_record_for_storage

        assert k_agent is not None
        enc = encrypt_agent_record_for_storage({plain_key: value}, k_agent)
        raw_rec[ct_key] = enc[ct_key]
    else:
        raw_rec[plain_key] = value


def _redis_watch_error_type() -> Tuple[type[BaseException], ...]:
    try:
        from redis.exceptions import WatchError

        return (WatchError,)
    except Exception:
        return ()


def _update_agent_record_atomic(
    r: "SyncRedisLike",
    user_id: str,
    agent_id: str,
    mutator: Callable[[Optional[Dict[str, Any]]], Dict[str, Any]],
    *,
    expected_updated_at: Optional[str] = None,
    require_atomic: bool = False,
    max_retries: int = _AGENT_RECORD_CAS_MAX_RETRIES,
) -> Dict[str, Any]:
    """使用 Redis WATCH/MULTI/EXEC 原子更新 agent 记录，防止并发读写互相覆盖。

    - mutator 接收当前原始 JSON dict（或 None），只原地/拷贝修改目标字段，不重加密未触碰字段；
    - 若提供 expected_updated_at，发现版本变化即抛 AgentRecordConflictError，不强行覆盖；
    - 并发冲突（WatchError）时，在未指定 expected_updated_at 的情况下基于最新记录重试，
      由 mutator 内的目标字段期望校验决定是安全合并（改不同字段）还是拒绝冲突（改同一字段）；
    - 当 require_atomic=True 或提供 expected_updated_at 时，若 Redis 客户端不支持
      pipeline(WATCH/MULTI/EXEC)，直接抛 RuntimeError，绝不静默降级为非原子读写。
    """
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        raise ValueError("user_id and agent_id are required")
    key = _agent_record_key(uid, aid)
    set_key = _user_agents_set_key(uid)
    watch_errors = _redis_watch_error_type()
    pipeline_fn = getattr(r, "pipeline", None)
    has_pipeline = callable(pipeline_fn)
    must_be_atomic = require_atomic or (expected_updated_at is not None)

    def _apply_on_raw(raw_bytes: Any) -> Dict[str, Any]:
        raw_rec = _parse_agent_record_raw(raw_bytes)
        if expected_updated_at is not None:
            cur_ts = str((raw_rec or {}).get("updated_at") or "")
            if cur_ts != expected_updated_at:
                raise AgentRecordConflictError(
                    f"agent record updated_at mismatch for {uid}/{aid}: "
                    f"expected={expected_updated_at!r}, actual={cur_ts!r}"
                )
        updated = dict(mutator(dict(raw_rec) if raw_rec is not None else None))
        updated.setdefault("version", AGENT_RECORD_VERSION)
        updated["agent_id"] = aid
        now = utc_iso()
        updated.setdefault("created_at", now)
        updated["updated_at"] = now
        return updated

    if not has_pipeline:
        if must_be_atomic:
            raise RuntimeError(
                "atomic agent record update requires Redis client supporting pipeline(WATCH/MULTI/EXEC)"
            )
        updated = _apply_on_raw(r.get(key))
        r.set(key, json.dumps(updated, ensure_ascii=False))
        r.sadd(set_key, aid)
        return updated

    for _attempt in range(max(1, int(max_retries))):
        pipe = r.pipeline(transaction=True)
        if not (
            callable(getattr(pipe, "watch", None))
            and callable(getattr(pipe, "multi", None))
            and callable(getattr(pipe, "execute", None))
        ):
            if must_be_atomic:
                raise RuntimeError(
                    "atomic agent record update requires pipeline supporting watch/multi/execute"
                )
            updated = _apply_on_raw(r.get(key))
            r.set(key, json.dumps(updated, ensure_ascii=False))
            r.sadd(set_key, aid)
            return updated
        try:
            pipe.watch(key)
            updated = _apply_on_raw(pipe.get(key))
            payload = json.dumps(updated, ensure_ascii=False)
            pipe.multi()
            pipe.set(key, payload)
            pipe.sadd(set_key, aid)
            pipe.execute()
            return updated
        except watch_errors:
            if expected_updated_at is not None:
                raise AgentRecordConflictError(
                    f"agent record modified concurrently for {uid}/{aid}"
                ) from None
            continue
        finally:
            try:
                pipe.reset()
            except Exception:
                pass

    raise AgentRecordConflictError(
        f"agent record concurrent update retries exhausted for {uid}/{aid}"
    )


def get_agentf_snapshot(
    r: "Optional[SyncRedisLike]", user_id: str, relpath: str
) -> Tuple[str, str, str]:
    """读取目标逻辑文件的一致性快照：(正文, record.updated_at, 正文 sha256)。

    对正常 ``agent:{uid}:{aid}`` 记录字段仅执行一次 Redis GET，确保返回的 ``updated_at`` 与正文
    严格来自同一版本，不会因两次读取之间的并发写入而产生版本与正文错配。
    仅当目标是 ``SOUL.md`` 且记录内 ``soul`` 为空时，才会额外只读回退旧键
    ``agentf:{uid}/{aid}/SOUL.md``（旧键无独立版本号，写回时依赖 ``expected_text`` /
    ``expected_field_sha256`` 校验；``_write_agent_soul`` 具备一致的旧键回退校验）。
    """
    if not r:
        return "", "", _field_text_sha256("")
    rel = normalize_agentf_file_param(relpath)
    kind, agent_id, day_key = validate_agentf_relpath(rel)
    uid = (user_id or "").strip()
    if not _is_valid_agent_id_token(agent_id):
        return "", "", _field_text_sha256("")

    raw_rec = _parse_agent_record_raw(r.get(_agent_record_key(uid, agent_id)))
    updated_at = str((raw_rec or {}).get("updated_at") or "")
    text = ""
    if raw_rec is not None:
        if kind == "memory_long":
            v = _read_plain_field_from_raw(raw_rec, "memory", "memory_ciphertext")
            text = v.strip() if isinstance(v, str) else ""
        elif kind == "memory_recent":
            v = _read_plain_field_from_raw(raw_rec, "memory_recent", "memory_recent_ciphertext")
            text = v.strip() if isinstance(v, str) else ""
        elif kind == "memory_day":
            v = _read_plain_field_from_raw(raw_rec, "memory_days", "memory_days_ciphertext")
            if isinstance(v, dict):
                dv = cast(Dict[Any, Any], v).get(day_key or "", "")
                text = dv.strip() if isinstance(dv, str) else ""
        elif kind == "soul":
            v = _read_plain_field_from_raw(raw_rec, "soul", "soul_ciphertext")
            text = v.strip() if isinstance(v, str) else ""
    if kind == "soul" and not text:
        leg = _read_legacy_agentf_soul_file(r, uid, agent_id)
        if leg.strip():
            text = leg.strip()
    return text, updated_at, _field_text_sha256(text)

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


def _user_agent_id_order_key(user_id: str) -> str:
    return f"user_agent_id_order:{(user_id or '').strip()}"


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
    d = cast(Dict[str, Any], d)
    # 加密 agent record（encrypted=True）：用 contextvar 里的 K_agent 解出
    # soul/memory/memory_recent/memory_days/conversation_impressions 等敏感字段。
    # K_agent 不在 = 调用方不持有该 agent 权限 → 字段保持密文状态（上层 sentinel）。
    if d.get("encrypted"):
        try:
            from agent.crypto_system.crypto_context import get_active_kagent
            from agent.identity_system.crypto import decrypt_agent_record_for_use
            k_agent = get_active_kagent()
            if k_agent is not None:
                d = decrypt_agent_record_for_use(d, k_agent)
        except Exception:
            # 任何 import / 解密异常都不让上层路径挂掉；密文字段透传，上层照旧 _strip
            pass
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
    md = cast(Dict[str, Any], md)
    out: Dict[str, str] = {}
    for k, v in md.items():
        if isinstance(v, str):
            out[k] = v
    return out


def impression_segment_gap_hours() -> float:
    try:
        return float((os.getenv("FLOPS_MEMORY_IMPRESSION_GAP_HOURS") or "4").strip())
    except ValueError:
        return 4.0


def _parse_iso_datetime_for_impression(raw: Any) -> Optional[datetime]:
    try:
        return parse_instant(raw, naive_time_zone=None)
    except (ValueError, OSError, OverflowError):
        return None


def _prune_memory_days_in_record(rec: Dict[str, Any], *, keep_last: int = 7) -> None:
    """保留最近 keep_last 个日历日的按日概括（memory_days）；去除已弃用的 memory_day_conv_snippets 字段。"""
    rec.pop("memory_day_conv_snippets", None)
    md = _memory_days_from_record(rec)
    dset: List[date] = []
    for k in md.keys():
        try:
            dset.append(date.fromisoformat(k[:10]))
        except ValueError:
            continue
    if not dset:
        rec.pop("memory_days", None)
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
    if new_md:
        rec["memory_days"] = new_md
    else:
        rec.pop("memory_days", None)


def _truncate_impression_text(s: str, max_chars: int) -> str:
    t = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(t) <= max_chars:
        return t
    suf = "\n\n…（截断）"
    return t[: max(0, max_chars - len(suf))] + suf


def _normalize_impression_segments(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: List[Dict[str, Any]] = []
    for seg in cast(List[Any], raw):
        if isinstance(seg, dict):
            out.append(dict(cast(Dict[str, Any], seg)))
    return out


def _trim_impression_segments_by_count(segs: List[Dict[str, Any]], max_n: int) -> List[Dict[str, Any]]:
    if len(segs) <= max_n:
        return segs
    scored: List[Tuple[datetime, int, Dict[str, Any]]] = []
    for i, s in enumerate(segs):
        dt = _parse_iso_datetime_for_impression(s.get("started_at")) or datetime.min.replace(tzinfo=timezone.utc)
        scored.append((dt, i, s))
    scored.sort(key=lambda x: (x[0], x[1]))
    kept = scored[-max_n:]
    kept.sort(key=lambda x: x[1])
    return [x[2] for x in kept]


def _encrypt_impression_segments_inplace(segs: List[Dict[str, Any]]) -> None:
    """
    对话印象段：把每段 `summary` 用 K_agent（contextvar）加密为 `summary_ciphertext`。
    - K_agent 不在 contextvar → 留明文（兼容老 agent / 还没启用加密的 user）
    - 段里同时存在 summary 和 summary_ciphertext → 重新加密 summary，丢掉旧密文
    - 仅有 summary_ciphertext → 视为已加密形态，跳过
    幂等；老明文段在下次触发时自动被升级为密文（懒迁移）。
    """
    try:
        from agent.crypto_system.crypto_context import get_active_kagent
    except Exception:
        return
    k_agent = get_active_kagent()
    if k_agent is None:
        return
    import base64
    for seg in segs:
        if not isinstance(seg, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
            continue
        if "summary" not in seg:
            continue
        plain = seg.get("summary")
        if not isinstance(plain, str):
            continue
        blob = aes_gcm_encrypt(json.dumps(plain, ensure_ascii=False).encode("utf-8"), k_agent)
        seg["summary_ciphertext"] = base64.b64encode(blob).decode("ascii")
        del seg["summary"]


def apply_conversation_impression_segment(
    r: "SyncRedisLike",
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
    conv = cast(Dict[str, Any], conv)
    from agent.crypto_system.crypto_context import get_active_kagent, get_active_kconv

    if get_active_kagent() is None:
        agent_id = str(conv.get("bound_agent_id") or "").strip()
        facts = agent_record_access_facts(r, uid, agent_id) if agent_id else None
        if conv.get("encrypted") or get_active_kconv() is not None or (facts and facts[0]):
            return False
    segs = _normalize_impression_segments(conv.get("memory_impressions"))
    # `now` is injectable for tests/callers.  Normalize it as an instant so a
    # legacy naive caller has the same meaning on every host too.
    now_dt = parse_instant(now) if now is not None else utc_now()
    now_iso = utc_iso(now_dt)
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
    _encrypt_impression_segments_inplace(segs)
    conv["memory_impressions"] = segs
    r.set(key, json.dumps(conv, ensure_ascii=False))
    return True


def format_agent_memory_daily_for_prompt(rec: Optional[Dict[str, Any]], *, max_days: int = 7) -> str:
    """
    将按日记忆格式化为文本（新→旧，最多 max_days 个日历日）。
    仅含【日级概括】（memory_days）。
    主对话 system 默认不注入本串；供记忆 steward 对照与按日存储使用。
    """
    md = _memory_days_from_record(rec)
    if not md:
        return ""
    dset: List[date] = []
    for k in md.keys():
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
        if not day_body:
            continue
        block = [f"### {k}", "【日级概括】", day_body]
        parts.append("\n".join(block))
    return "\n\n".join(parts)


def get_agent_daily_memory_snapshot_text(
    r: "Optional[SyncRedisLike]",
    user_id: str,
    agent_id: str,
    *,
    max_days: int = 7,
) -> str:
    """
    近 max_days 个日历日的按日概括（新→旧）。
    供记忆 steward 维护 MEMORY_RECENT 时与「按日窗口」对照；主对话默认不注入。
    """
    if not r:
        return ""
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        return ""
    rec = _load_agent_record(r, uid, aid)
    return format_agent_memory_daily_for_prompt(rec, max_days=max_days)


def _load_agent_record(r: "SyncRedisLike", user_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        return None
    key = _agent_record_key(uid, aid)
    if not r.exists(key):
        return None
    raw = r.get(key)
    return _parse_agent_record(raw)


def agent_record_access_facts(
    r: "Optional[SyncRedisLike]", user_id: str, agent_id: str
) -> Optional[Tuple[bool, str]]:
    """记忆注入的访问前提（不解密、不返回正文）：无 Redis / 无效 id / 无记录 → None；
    否则 (是否加密, record 的 created_at)。created_at 标识 record 身份 —— agent 被删后
    重建是新 record。供 run 内记忆定格判断授权前提是否仍与定格时一致。"""
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not r or not uid or not _is_valid_agent_id_token(aid):
        return None
    raw = r.get(_agent_record_key(uid, aid))
    if raw is None:
        return None
    s = _decode_redis_str(raw)
    if not s.strip():
        return None
    try:
        d = json.loads(s)
    except json.JSONDecodeError:
        return None
    if not isinstance(d, dict) or not d:
        return None
    rec = cast(Dict[str, Any], d)
    if "encrypted" in rec:
        if not isinstance(rec["encrypted"], bool):
            return None
        encrypted = rec["encrypted"]
    else:
        created_at = rec.get("created_at")
        if not isinstance(created_at, str) or not created_at.strip():
            return None
        encrypted = False
    return encrypted, str(rec.get("created_at") or "")


def get_agent_memory_recall_corpus_blocks(
    r: "Optional[SyncRedisLike]", user_id: str, agent_id: str
) -> List[Dict[str, str]]:
    """
    供 memory_recall 工具：返回可检索记忆块列表，每项 {\"source\": 逻辑路径或标签, \"text\": 正文}。
    含：MEMORY.md、MEMORY_RECENT.md、各按日概括（memory_days）。
    会话级对话印象仅存在各会话 Redis 的 memory_impressions，由 memory_recall 另并当前会话块。
    """
    if not r:
        return []
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid or not _is_valid_agent_id_token(aid):
        return []
    rec = _load_agent_record(r, uid, aid)
    if not rec:
        return []
    out: List[Dict[str, str]] = []

    m_long = rec.get("memory")
    if isinstance(m_long, str) and m_long.strip():
        out.append({"source": f"{aid}/MEMORY.md", "text": m_long.strip()})

    m_recent = rec.get("memory_recent")
    if isinstance(m_recent, str) and m_recent.strip():
        out.append({"source": f"{aid}/MEMORY_RECENT.md", "text": m_recent.strip()})

    md = _memory_days_from_record(rec)
    day_keys: List[Tuple[date, str]] = []
    for raw_k in md.keys():
        try:
            day_keys.append((date.fromisoformat(raw_k[:10]), raw_k))
        except ValueError:
            continue
    for _d, raw_k in sorted(day_keys, key=lambda x: x[0], reverse=True):
        body = (md.get(raw_k) or "").strip()
        if body:
            nk = _d.isoformat()
            out.append({"source": f"{aid}/memory/{nk}.md", "text": body})

    return out


def read_agent_memory_text_by_recall_source(
    r: "Optional[SyncRedisLike]",
    user_id: str,
    agent_id: str,
    logical_source: str,
) -> Optional[str]:
    """
    按 memory_recall / url 使用的逻辑路径读取 agent 正文（不省略空按日槽）。
    返回 None：Redis 不可用、记录不存在、路径无法识别或路径中的 agent 与传入的 agent_id 不一致。
    返回 str（可为空）：路径有效；空串表示该槽尚无正文（如该日无按日概括）。
    """
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    path = (logical_source or "").strip().replace("\\", "/")
    if not r or not uid or not aid or not _is_valid_agent_id_token(aid):
        return None

    m_long = _AGENTF_MEMORY_PATH_RE.fullmatch(path)
    m_recent = _AGENTF_MEMORY_RECENT_PATH_RE.fullmatch(path)
    m_day = _AGENTF_MEMORY_DAY_PATH_RE.fullmatch(path)
    if not m_long and not m_recent and not m_day:
        return None

    _m = m_long or m_recent or m_day
    assert _m is not None  # 上面已排除三者全空
    path_aid = _m.group(1)
    if path_aid != aid:
        return None

    rec = _load_agent_record(r, uid, aid)
    if not rec:
        return None

    if m_long:
        v = rec.get("memory")
        return (v.strip() if isinstance(v, str) else "") or ""
    if m_recent:
        v = rec.get("memory_recent")
        return (v.strip() if isinstance(v, str) else "") or ""

    assert m_day is not None  # m_long/m_recent 均已在上面 return，能到这里说明 m_day 非空
    day_iso = m_day.group(2)[:10]
    try:
        target = date.fromisoformat(day_iso)
    except ValueError:
        return None
    md = _memory_days_from_record(rec)
    for k, v in md.items():
        try:
            dk = date.fromisoformat(k[:10])
        except ValueError:
            continue
        if dk == target:
            return v.strip() or ""
    return ""


def _save_agent_record(r: "SyncRedisLike", user_id: str, agent_id: str, rec: Dict[str, Any]) -> None:  # pyright: ignore[reportUnusedFunction] —— 兼容历史直调保留，常规写路径已统一走 _update_agent_record_atomic
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        raise ValueError("user_id and agent_id are required")
    rec = dict(rec)
    rec.setdefault("version", AGENT_RECORD_VERSION)
    rec["agent_id"] = aid
    now = utc_iso()
    rec.setdefault("created_at", now)
    rec["updated_at"] = now
    # 加密 agent record（encrypted=True）：用 contextvar 里的 K_agent 把
    # soul/memory/memory_recent/memory_days/conversation_impressions 加密成 ciphertext。
    # K_agent 不在 → fail-loud（避免明文意外写进加密 agent）。
    if rec.get("encrypted"):
        from agent.crypto_system.crypto_context import get_active_kagent
        from agent.identity_system.crypto import encrypt_agent_record_for_storage
        k_agent = get_active_kagent()
        if k_agent is None:
            raise RuntimeError(
                "write to encrypted agent requires active K_agent in contextvar "
                "(set via set_active_kagent() before _save_agent_record)"
            )
        rec = encrypt_agent_record_for_storage(rec, k_agent)
    key = _agent_record_key(uid, aid)
    r.set(key, json.dumps(rec, ensure_ascii=False))
    r.sadd(_user_agents_set_key(uid), aid)


def _write_agent_soul(
    r: "SyncRedisLike",
    user_id: str,
    agent_id: str,
    soul: str,
    *,
    expected_text: Optional[str] = None,
    expected_field_sha256: Optional[str] = None,
    expected_updated_at: Optional[str] = None,
) -> None:
    """soul 已为 strip 后正文；空串表示删除 agent 记录并从 SET 移除。"""
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not uid or not aid:
        raise ValueError("user_id and agent_id are required")
    set_key = _user_agents_set_key(uid)
    rec_key = _agent_record_key(uid, aid)
    want_sha = expected_field_sha256
    if want_sha is None and expected_text is not None:
        want_sha = _field_text_sha256(expected_text)
    if not soul:
        if expected_updated_at is not None or want_sha is not None:
            raw_rec = _parse_agent_record_raw(r.get(rec_key))
            if expected_updated_at is not None and str((raw_rec or {}).get("updated_at") or "") != expected_updated_at:
                raise AgentRecordConflictError(f"soul delete updated_at conflict for {uid}/{aid}")
            if want_sha is not None:
                cur_soul = _read_plain_field_from_raw(raw_rec, "soul", "soul_ciphertext") if raw_rec else ""
                cur_str = cur_soul.strip() if isinstance(cur_soul, str) else ""
                if not cur_str:
                    cur_str = _read_legacy_agentf_soul_file(r, uid, aid)
                if _field_text_sha256(cur_str) != want_sha:
                    raise AgentRecordConflictError(f"soul delete content conflict for {uid}/{aid}")
        r.delete(rec_key)
        r.srem(set_key, aid)
        try:
            r.delete(agentf_redis_key(uid, f"{aid}/SOUL.md"))
        except ValueError:
            pass
        if aid == "default":
            r.delete(f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}")
        return

    def _mutate(raw_rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        rec = dict(raw_rec) if raw_rec is not None else {"version": AGENT_RECORD_VERSION}
        if want_sha is not None:
            cur_val = _read_plain_field_from_raw(rec, "soul", "soul_ciphertext") if raw_rec is not None else ""
            cur_str = cur_val.strip() if isinstance(cur_val, str) else ""
            if not cur_str:
                cur_str = _read_legacy_agentf_soul_file(r, uid, aid)
            if _field_text_sha256(cur_str) != want_sha:
                raise AgentRecordConflictError(f"soul modified concurrently for {uid}/{aid}")
        _write_field_into_raw(rec, "soul", "soul_ciphertext", soul)
        return rec

    _update_agent_record_atomic(
        r,
        uid,
        aid,
        _mutate,
        expected_updated_at=expected_updated_at,
        require_atomic=(want_sha is not None or expected_updated_at is not None),
    )


def _read_legacy_agentf_soul_file(r: "SyncRedisLike", user_id: str, agent_id: str) -> str:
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


def _read_legacy_root_soul_raw(r: "SyncRedisLike", user_id: str) -> str:
    uid = (user_id or "").strip()
    if not uid:
        return ""
    key = f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}"
    if not r.exists(key):
        return ""
    return _decode_redis_str(r.get(key))


def _maybe_reconcile_legacy_to_agent_records(r: "SyncRedisLike", user_id: str) -> None:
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
        # 加密 agent 在 K_agent 不在 contextvar 时 _soul_from_record 返空（rec 只剩
        # soul_ciphertext）。这种情况视为 "soul 已存在"，不覆盖；否则会触发
        # _write_agent_soul → _save_agent_record fail-loud 抛 RuntimeError。
        # 参 [[feedback-encryption-field-read-audit]]。
        _has_plain_soul = bool(existing and _soul_from_record(existing).strip())
        _has_soul_ct = bool(existing and (existing.get("soul_ciphertext") or "").strip())
        if existing and (_has_plain_soul or _has_soul_ct):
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
        _has_plain_soul = bool(existing and _soul_from_record(existing).strip())
        _has_soul_ct = bool(existing and (existing.get("soul_ciphertext") or "").strip())
        if not existing or not (_has_plain_soul or _has_soul_ct):
            _write_agent_soul(r, uid, "default", legacy)
        r.delete(f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}")


def _list_agent_ids_from_set(r: "SyncRedisLike", user_id: str) -> list[str]:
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
        if not rec:
            r.delete(_agent_record_key(uid, aid))
            r.srem(set_key, m)
            continue
        # 加密 agent 在 K_agent 不在 contextvar 的 listing 调用里，_load_agent_record
        # 会跳过解密，rec 里只有 soul_ciphertext 没有 plain soul —— 这种情况不能当成
        # "空 soul agent" 误 GC（之前因此把 steven 的 default agent 干掉过一次）。
        has_plain_soul = bool(_soul_from_record(rec).strip())
        has_soul_ct = bool((rec.get("soul_ciphertext") or "").strip())
        if not (has_plain_soul or has_soul_ct):
            r.delete(_agent_record_key(uid, aid))
            r.srem(set_key, m)
            continue
        out.append(aid)
    return sorted(out)


def _apply_user_agent_id_order(r: "SyncRedisLike", user_id: str, canonical_sorted: list[str]) -> list[str]:
    """
    将 Redis 中保存的自定义顺序与 canonical（字母序 SOUL 列表）合并：
    先按已保存顺序列出仍存在的 id，再按 canonical 顺序追加未出现在保存序中的 id（新建 agent 等）。
    """
    if not canonical_sorted:
        return []
    uid = (user_id or "").strip()
    if not uid:
        return list(canonical_sorted)
    try:
        raw = r.get(_user_agent_id_order_key(uid))
    except Exception:
        return list(canonical_sorted)
    s = _decode_redis_str(raw).strip() if raw else ""
    if not s:
        return list(canonical_sorted)
    try:
        parsed = json.loads(s)
    except (json.JSONDecodeError, TypeError, ValueError):
        return list(canonical_sorted)
    if not isinstance(parsed, list):
        return list(canonical_sorted)
    order = [str(x).strip() for x in cast(List[Any], parsed) if str(x).strip()]
    canon_set = set(canonical_sorted)
    seen: set[str] = set()
    out: list[str] = []
    for x in order:
        if x in canon_set and x not in seen:
            out.append(x)
            seen.add(x)
    for x in canonical_sorted:
        if x not in seen:
            out.append(x)
    return out


def set_user_agentf_id_order(r: "Optional[SyncRedisLike]", user_id: str, order: list[str]) -> None:
    """
    持久化全序：body 的 agent_ids 须为当前 SOUL 非空 agent 的集合的一个无重排列，否则 ValueError。
    """
    if not r:
        raise ValueError("Redis not available")
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    canon = _list_agent_ids_from_set(r, uid)
    wanted = [str(x).strip() for x in order if str(x).strip()]
    if not canon and not wanted:
        try:
            r.delete(_user_agent_id_order_key(uid))
        except Exception:
            pass
        return
    if len(wanted) != len(canon) or set(wanted) != set(canon) or len(set(wanted)) != len(wanted):
        raise ValueError("agent_ids must be a permutation of the current SOUL agent list")
    r.set(_user_agent_id_order_key(uid), json.dumps(wanted, ensure_ascii=True))


def get_agentf_text(r: "Optional[SyncRedisLike]", user_id: str, relpath: str) -> str:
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
        return v.strip()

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


def set_agentf_text(
    r: "SyncRedisLike",
    user_id: str,
    relpath: str,
    text: str,
    *,
    expected_text: Optional[str] = None,
    expected_field_sha256: Optional[str] = None,
    expected_updated_at: Optional[str] = None,
) -> str:
    """
    写入逻辑文件（经 Redis WATCH/MULTI/EXEC 原子字段级合并，保留非目标密文字段不变）。
    SOUL：超长抛 ValueError；仅空白则删除该 agent 记录并从 SET 移除。
    MEMORY / MEMORY_RECENT / 按日文件：空白则清除对应字段；按日写入时会裁剪为最近 7 个日历日。
    传入 expected_text / expected_field_sha256 / expected_updated_at 时开启乐观并发冲突检查，
    目标字段被他人并发修改时抛 AgentRecordConflictError，绝不覆盖他人新写入。
    """
    if not isinstance(text, str):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise ValueError("content must be a string")
    rel = normalize_agentf_file_param(relpath)
    kind, agent_id, day_key = validate_agentf_relpath(rel)
    limit = max_chars_for_path(rel)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized) > limit:
        raise ValueError(f"content exceeds max length ({limit} characters)")
    stripped = normalized.strip()
    uid = (user_id or "").strip()
    want_sha = expected_field_sha256
    if want_sha is None and expected_text is not None:
        want_sha = _field_text_sha256(expected_text)

    if kind == "soul":
        _write_agent_soul(
            r,
            uid,
            agent_id,
            stripped,
            expected_field_sha256=want_sha,
            expected_updated_at=expected_updated_at,
        )
        try:
            r.delete(agentf_redis_key(uid, rel))
        except ValueError:
            pass
        if agent_id == "default":
            r.delete(f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}")
        return stripped

    ensure_agent_soul_file_exists(r, uid, agent_id)

    def _mutate(raw_rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not raw_rec:
            raise ValueError("agent record missing")
        rec = dict(raw_rec)
        if kind == "memory_long":
            if want_sha is not None:
                cur_val = _read_plain_field_from_raw(rec, "memory", "memory_ciphertext")
                cur_str = cur_val if isinstance(cur_val, str) else ""
                if _field_text_sha256(cur_str) != want_sha:
                    raise AgentRecordConflictError(f"memory modified concurrently for {uid}/{agent_id}")
            _write_field_into_raw(rec, "memory", "memory_ciphertext", stripped or None)
        elif kind == "memory_recent":
            if want_sha is not None:
                cur_val = _read_plain_field_from_raw(rec, "memory_recent", "memory_recent_ciphertext")
                cur_str = cur_val if isinstance(cur_val, str) else ""
                if _field_text_sha256(cur_str) != want_sha:
                    raise AgentRecordConflictError(f"memory_recent modified concurrently for {uid}/{agent_id}")
            _write_field_into_raw(rec, "memory_recent", "memory_recent_ciphertext", stripped or None)
        elif kind == "memory_day":
            raw_md = _read_plain_field_from_raw(rec, "memory_days", "memory_days_ciphertext")
            md: Dict[str, str] = {}
            if isinstance(raw_md, dict):
                for k_raw, v_raw in cast(Dict[Any, Any], raw_md).items():
                    if isinstance(v_raw, str):
                        md[str(k_raw)] = v_raw
            dk = day_key or ""
            if want_sha is not None:
                cur_day = md.get(dk, "")
                if _field_text_sha256(cur_day) != want_sha:
                    raise AgentRecordConflictError(f"memory_days[{dk}] modified concurrently for {uid}/{agent_id}")
            if stripped:
                md[dk] = stripped
            else:
                md.pop(dk, None)
            tmp_rec: Dict[str, Any] = {"memory_days": md}
            _prune_memory_days_in_record(tmp_rec, keep_last=7)
            pruned_md = tmp_rec.get("memory_days")
            _write_field_into_raw(rec, "memory_days", "memory_days_ciphertext", pruned_md if pruned_md else None)
            rec.pop("memory_day_conv_snippets", None)
        else:
            raise ValueError("unsupported agentf path kind")
        return rec

    _update_agent_record_atomic(
        r,
        uid,
        agent_id,
        _mutate,
        expected_updated_at=expected_updated_at,
        require_atomic=(want_sha is not None or expected_updated_at is not None),
    )
    return stripped


def get_soul_text_for_chat(r: "Optional[SyncRedisLike]", user_id: str) -> str:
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


def list_agentf_soul_agent_ids(r: "Optional[SyncRedisLike]", user_id: str) -> list[str]:
    """
    返回当前用户的逻辑 agent_id 列表。
    基准为字母序；若存在 user_agent_id_order 且与当前集合一致则按用户保存的顺序返回（新建、未入序者接在末尾，按字母序）。
    以 user_agents:{user_id} 为主；若 SET 为空则尝试一次性从旧 agentf: 键 reconcile。
    """
    uid = (user_id or "").strip()
    if not r or not uid:
        return []
    _maybe_reconcile_legacy_to_agent_records(r, uid)
    canon = _list_agent_ids_from_set(r, uid)
    return _apply_user_agent_id_order(r, uid, canon)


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


def _agent_key_revision(record: Dict[str, Any]) -> str:
    blob = record.get("k_agent_blob")
    if not record.get("encrypted") or not isinstance(blob, str) or not blob:
        return ""
    return hashlib.sha256(json.dumps([str(record.get("created_at") or ""), blob]).encode()).hexdigest()


def get_agent_key_revision(r: "Optional[SyncRedisLike]", user_id: str, agent_id: str) -> str:
    if r is None or not user_id or not is_valid_bound_agent_id(agent_id):
        return ""
    raw = r.get(_agent_record_key(user_id, agent_id))
    try:
        record = json.loads(_decode_redis_str(raw))
    except ValueError:
        return ""
    return _agent_key_revision(cast(Dict[str, Any], record)) if isinstance(record, dict) else ""


def get_agent_profile(r: "Optional[SyncRedisLike]", user_id: str, agent_id: str) -> Dict[str, str]:
    """读取 agent JSON 中的显示名与称呼名；无记录或缺字段时返回空串。

    encrypted agent 会附带 k_agent_blob，client 可派 K_agent 用于本地解密
    agent record 字段 / chat_v2 k_agent_wire 包。
    """
    uid = (user_id or "").strip()
    aid = (agent_id or "").strip()
    if not r or not uid or not aid:
        return {"agent_id": aid, "display_name": "", "call_name": ""}
    rec = _load_agent_record(r, uid, aid)
    if not rec:
        return {"agent_id": aid, "display_name": "", "call_name": ""}
    dn = rec.get("display_name")
    cn = rec.get("call_name")
    out: Dict[str, Any] = {
        "agent_id": aid,
        "display_name": dn.strip() if isinstance(dn, str) else "",
        "call_name": cn.strip() if isinstance(cn, str) else "",
    }
    if rec.get("encrypted"):
        out["encrypted"] = True
        if isinstance(rec.get("k_agent_blob"), str):
            out["k_agent_blob"] = rec["k_agent_blob"]
            revision = _agent_key_revision(rec)
            if revision:
                out["key_revision"] = revision
    return out


def set_agent_profile(
    r: "SyncRedisLike",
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
    dn_clean = (
        _normalize_agent_profile_field(display_name, AGENT_DISPLAY_NAME_MAX_CHARS, "display_name")
        if display_name is not None
        else None
    )
    cn_clean = (
        _normalize_agent_profile_field(call_name, AGENT_CALL_NAME_MAX_CHARS, "call_name")
        if call_name is not None
        else None
    )

    def _mutate(raw_rec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not raw_rec:
            raise ValueError("agent record missing after ensure")
        rec = dict(raw_rec)
        if dn_clean is not None:
            if dn_clean:
                rec["display_name"] = dn_clean
            else:
                rec.pop("display_name", None)
        if cn_clean is not None:
            if cn_clean:
                rec["call_name"] = cn_clean
            else:
                rec.pop("call_name", None)
        return rec

    _update_agent_record_atomic(r, uid, aid, _mutate)
    return get_agent_profile(r, uid, aid)


def ensure_agent_soul_file_exists(r: "Optional[SyncRedisLike]", user_id: str, agent_id: str) -> bool:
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
    # 加密 agent 在 K_agent 不在 contextvar 时 get_agentf_text 拿不到 plain soul
    # （只剩 soul_ciphertext）。直接看 rec 有没有 soul_ciphertext —— 有就说明 soul
    # 已经在了，别盲目写 seed（会触发 _save_agent_record 在 K_agent 不在时 fail-loud
    # 引发 500，而且会用 seed 把真实 soul 覆盖掉）。参 [[feedback-encryption-field-read-audit]]。
    rec = _load_agent_record(r, uid, aid)
    if rec and (rec.get("soul_ciphertext") or "").strip():
        return True
    from agent.llm_system.prompts import DEFAULT_SOUL_SEED_FOR_NEW_USER

    set_agentf_text(r, uid, f"{aid}/SOUL.md", DEFAULT_SOUL_SEED_FOR_NEW_USER)
    return True


def get_soul_text_for_agent(r: "Optional[SyncRedisLike]", user_id: str, agent_id: str) -> str:
    """读取指定逻辑 agent 的 SOUL 正文。"""
    aid = (agent_id or "").strip()
    if not r or not aid:
        return ""
    try:
        return get_agentf_text(r, user_id, f"{aid}/SOUL.md")
    except ValueError:
        return ""


def ensure_user_has_at_least_one_agentf_soul(r: "Optional[SyncRedisLike]", user_id: str) -> None:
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
    from agent.llm_system.prompts import DEFAULT_SOUL_SEED_FOR_NEW_USER

    set_agentf_text(r, uid, "default/SOUL.md", DEFAULT_SOUL_SEED_FOR_NEW_USER)


def resolve_conversation_bound_agent_id(
    r: "Optional[SyncRedisLike]",
    user_id: str,
    conversation_id: str,
    conv_data: Dict[str, Any],
    *,
    redis_key: Optional[str] = None,
) -> Tuple[str, bool]:
    """
    确定 conv_data['bound_agent_id']：
    - 已声明且合法：保持该 agent；若无记录则补建 soul（种子正文），不偷偷改绑。
    - 未声明或非法：在至少有一个 agent 的前提下，绑定 list_agentf_soul_agent_ids 第一个（与 GET agent-ids 顺序一致：用户可排序，否则字母序），并写回对话 JSON。
    """
    uid = (user_id or "").strip()
    cid = (conversation_id or "").strip()
    if not r or not uid or not cid or not isinstance(conv_data, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return "default", False

    ensure_user_has_at_least_one_agentf_soul(r, uid)
    ids = list_agentf_soul_agent_ids(r, uid)
    if not ids:
        return "default", False

    bound = str(conv_data.get("bound_agent_id") or "").strip()
    changed = False

    if _is_valid_agent_id_token(bound):
        if bound not in ids:
            ensure_agent_soul_file_exists(r, uid, bound)
        chosen = bound
        if conv_data.get("bound_agent_id") != chosen:
            conv_data["bound_agent_id"] = chosen
            changed = True
    else:
        chosen = ids[0]
        if conv_data.get("bound_agent_id") != chosen:
            conv_data["bound_agent_id"] = chosen
            changed = True

    if changed:
        k = redis_key if redis_key else f"conversation:{uid}:{cid}"
        from agent.conversation_system.store import patch_conversation_root_meta

        # 只改 bound_agent_id 一个 meta 字段：手术 patch，不整存重写消息
        patch_conversation_root_meta(r, k, patch={"bound_agent_id": conv_data.get("bound_agent_id")})
    return chosen, changed


def soul_text_for_injection(soul_text: str, window_tokens: int) -> str:
    """主请求实际注入的 SOUL 正文：window_tokens>0 时按窗口等比上限做头尾保留裁剪；
    0 表示不限（run 外的预览/诊断路径）。人设段与记忆段的去重参照都用这一份，保证一致。"""
    from agent.llm_system.prompts import (
        clip_injection_middle,
        identity_injection_limits,
        soul_injection_retrieval_hint,
    )

    s = (soul_text or "").strip()
    if window_tokens <= 0 or not s:
        return s
    return clip_injection_middle(
        s,
        identity_injection_limits(window_tokens).soul,
        original_chars=len(s),
        retrieval_hint=soul_injection_retrieval_hint(),
    )


def get_agent_memory_system_section_text(
    r: "Optional[SyncRedisLike]",
    user_id: str,
    agent_id: str,
    *,
    extra_reference_text: str = "",
    window_tokens: int = 0,
) -> str:
    """
    读取 agent 记忆并格式化为可拼入单条 system 的文本（无内容则空串）。
    主对话注入：MEMORY（长期）、MEMORY_RECENT（近期）；不注入近七日按日块（按日仅由记忆 steward 维护并对照）。
    与同 agent 的 SOUL 及 extra_reference_text（一般为称呼 + 记忆之后的整段平台 system）去重后再注入。
    window_tokens>0（主请求，当前模型窗口）时：SOUL 参照取实际注入的裁剪版本，长期/近期在去重后
    按窗口等比上限裁注入版本；存储原文不动。0 表示不限（run 外预览/诊断路径的旧行为）。
    """
    from agent.llm_system.prompts import (
        clip_memory_with_pinned_blocks,
        format_agent_memory_system_section,
        identity_injection_limits,
        memory_injection_retrieval_hint,
    )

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
    clip_layer: Callable[[str, str], str] | None = None
    if window_tokens > 0:
        limits = identity_injection_limits(window_tokens)
        soul_s = soul_text_for_injection(soul_s, window_tokens)
        layers = {
            "long": (limits.memory_long, len(long_s), "MEMORY.md"),
            "recent": (limits.memory_recent, len(recent_s), "MEMORY_RECENT.md"),
        }

        def clip_memory_layer(layer: str, text: str) -> str:
            cap, original, file_name = layers[layer]
            return clip_memory_with_pinned_blocks(
                text,
                cap,
                original_chars=original,
                retrieval_hint=memory_injection_retrieval_hint(aid, file_name),
                deduplicated=len(text) != original,
            )

        clip_layer = clip_memory_layer

    return format_agent_memory_system_section(
        long_s,
        recent_s,
        "",
        soul_text=soul_s,
        extra_reference_text=extra_reference_text or "",
        clip_layer=clip_layer,
    )
