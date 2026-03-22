# -*- coding: utf-8 -*-
"""
逻辑 agent 存储（权威）：Redis
  - agent:{user_id}:{agent_id}  -> JSON（含 soul 等，关系查询以 user_agents SET 为准）
  - user_agents:{user_id}        -> SET of agent_id

阶段 0 API 仍使用逻辑路径 <agent_id>/SOUL.md；实现上映射到上述 JSON 的 soul 字段。

兼容：若仅有旧键 agentf:{user_id}/{agent_id}/SOUL.md 或根键 agentf:{user_id}/SOUL.md，
在首次 reconcile 或按 agent 读取时会迁入新结构并删除旧键。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, Optional, Tuple

if TYPE_CHECKING:
    from redis import Redis

# SOUL 单文件字符上限（与 MEMORY_SYSTEM_TECH 一致）
AGENTF_SOUL_MAX_CHARS = 32000
# 对话气泡显示名、系统提示中的称呼/自称（UTF-8 字符数上限）
AGENT_DISPLAY_NAME_MAX_CHARS = 64
AGENT_CALL_NAME_MAX_CHARS = 64

AGENT_RECORD_VERSION = 1

# 仅允许 {agent_id}/SOUL.md；agent_id 为单段安全标识
_AGENTF_SOUL_PATH_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}/SOUL\.md$")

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


def validate_agentf_path_phase0(relpath: str) -> str:
    """阶段 0：仅允许 <agent_id>/SOUL.md。"""
    if not _AGENTF_SOUL_PATH_RE.fullmatch(relpath):
        raise ValueError(
            "unsupported file path for this phase; allowed: <agent_id>/SOUL.md (e.g. default/SOUL.md)"
        )
    return relpath


def agentf_redis_key(user_id: str, relpath: str) -> str:
    """旧版 agentf 键（迁移后应删除）；保留供删除/读回退。"""
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    return f"agentf:{uid}/{relpath}"


def max_chars_for_path(relpath: str) -> int:
    if relpath.endswith("SOUL.md"):
        return AGENTF_SOUL_MAX_CHARS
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
    rel = validate_agentf_path_phase0(normalize_agentf_file_param(relpath))
    agent_id = rel[: -len("/SOUL.md")]
    uid = (user_id or "").strip()
    if not _is_valid_agent_id_token(agent_id):
        return ""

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
    """写入 soul；超长抛 ValueError；仅空白则删除该 agent 记录并从 SET 移除。"""
    if not isinstance(text, str):
        raise ValueError("content must be a string")
    rel = validate_agentf_path_phase0(normalize_agentf_file_param(relpath))
    limit = max_chars_for_path(rel)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized) > limit:
        raise ValueError(f"content exceeds max length ({limit} characters)")
    stripped = normalized.strip()
    agent_id = rel[: -len("/SOUL.md")]
    uid = (user_id or "").strip()

    _write_agent_soul(r, uid, agent_id, stripped)
    try:
        r.delete(agentf_redis_key(uid, rel))
    except ValueError:
        pass
    if agent_id == "default":
        r.delete(f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}")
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
    """
    uid = (user_id or "").strip()
    cid = (conversation_id or "").strip()
    if not r or not uid or not cid or not isinstance(conv_data, dict):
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
        r.set(k, json.dumps(conv_data))
    return chosen, changed
