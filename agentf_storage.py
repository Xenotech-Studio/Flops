# -*- coding: utf-8 -*-
"""
用户维度下的逻辑 agent 文件（agentfs）：Redis 键 agentf:{user_id}/{相对路径}。
阶段 0 仅开放以 SOUL.md 结尾的路径；后续可扩展 MEMORY 等。
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Optional, Tuple

if TYPE_CHECKING:
    from redis import Redis

# SOUL 单文件字符上限（与 MEMORY_SYSTEM_TECH 一致）
AGENTF_SOUL_MAX_CHARS = 32000

# 仅允许 {agent_id}/SOUL.md；agent_id 为单段安全标识（不存在「无 agent」的 SOUL）
_AGENTF_SOUL_PATH_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}/SOUL\.md$")

# 早期误用 file=SOUL.md 时写入的 Redis 键 agentf:{user_id}/SOUL.md；仅注入时只读回退，API 不再接受该路径
_LEGACY_SOUL_REDIS_SUFFIX = "SOUL.md"

_MAX_REL_PATH_LEN = 200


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
    uid = (user_id or "").strip()
    if not uid:
        raise ValueError("user_id is required")
    return f"agentf:{uid}/{relpath}"


def max_chars_for_path(relpath: str) -> int:
    if relpath.endswith("SOUL.md"):
        return AGENTF_SOUL_MAX_CHARS
    return AGENTF_SOUL_MAX_CHARS


def get_agentf_text(r: "Redis | None", user_id: str, relpath: str) -> str:
    if not r:
        return ""
    rel = validate_agentf_path_phase0(normalize_agentf_file_param(relpath))
    key = agentf_redis_key(user_id, rel)
    if not r.exists(key):
        return ""
    raw = r.get(key)
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def set_agentf_text(r: "Redis", user_id: str, relpath: str, text: str) -> str:
    """写入逻辑文件；超长抛 ValueError；仅空白则删键。返回保存后的文本（strip 后）。"""
    if not isinstance(text, str):
        raise ValueError("content must be a string")
    rel = validate_agentf_path_phase0(normalize_agentf_file_param(relpath))
    limit = max_chars_for_path(rel)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized) > limit:
        raise ValueError(f"content exceeds max length ({limit} characters)")
    stripped = normalized.strip()
    key = agentf_redis_key(user_id, rel)
    if not stripped:
        r.delete(key)
        return ""
    r.set(key, stripped.encode("utf-8"))
    return stripped


def _read_legacy_root_soul_raw(r: "Redis", user_id: str) -> str:
    """读取旧版键 agentf:{user_id}/SOUL.md（当时错误地当作「无 agent」路径）。"""
    uid = (user_id or "").strip()
    if not uid:
        return ""
    key = f"agentf:{uid}/{_LEGACY_SOUL_REDIS_SUFFIX}"
    if not r.exists(key):
        return ""
    raw = r.get(key)
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def get_soul_text_for_chat(r: "Redis | None", user_id: str) -> str:
    """
    读「用户级」SOUL：先 default/SOUL.md，再旧键 agentf:{user_id}/SOUL.md。
    主对话路径已改为按会话 bound_agent_id 调用 get_soul_text_for_agent；本函数供脚本/兼容使用。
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
    return legacy if legacy.strip() else ""


def list_agentf_soul_agent_ids(r: "Redis | None", user_id: str) -> list[str]:
    """
    扫描 Redis，返回存在键 agentf:{user_id}/{agent_id}/SOUL.md 的 agent_id 列表（字母序、去重）。
    不含旧版 agentf:{user_id}/SOUL.md（无 agent 段）。
    """
    uid = (user_id or "").strip()
    if not r or not uid:
        return []
    prefix = f"agentf:{uid}/"
    found: set[str] = set()
    for raw_key in r.scan_iter(match=f"{prefix}*"):
        k = raw_key.decode("utf-8", errors="replace") if isinstance(raw_key, bytes) else str(raw_key)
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
        if r.exists(k):
            found.add(agent_id)
    return sorted(found)


def _is_valid_agent_id_token(agent_id: str) -> bool:
    """agent_id 为单段且符合阶段 0 路径规则（可对应 {agent_id}/SOUL.md）。"""
    aid = (agent_id or "").strip()
    if not aid or "/" in aid:
        return False
    return bool(_AGENTF_SOUL_PATH_RE.fullmatch(f"{aid}/SOUL.md"))


def ensure_agent_soul_file_exists(r: "Redis | None", user_id: str, agent_id: str) -> bool:
    """
    若 agentf:{user_id}/{agent_id}/SOUL.md 不存在或正文为空，则写入 DEFAULT_SOUL_SEED_FOR_NEW_USER。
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
    """读取指定逻辑 agent 的 SOUL 正文（{agent_id}/SOUL.md）。"""
    aid = (agent_id or "").strip()
    if not r or not aid:
        return ""
    try:
        return get_agentf_text(r, user_id, f"{aid}/SOUL.md")
    except ValueError:
        return ""


def ensure_user_has_at_least_one_agentf_soul(r: "Redis | None", user_id: str) -> None:
    """
    若用户没有任何 <agent_id>/SOUL.md 键：先将旧版根键 SOUL.md 迁入 default/SOUL.md（若有内容）；
    否则写入 default/SOUL.md，正文为 prompts.DEFAULT_SOUL_SEED_FOR_NEW_USER。
    """
    uid = (user_id or "").strip()
    if not r or not uid:
        return
    if list_agentf_soul_agent_ids(r, uid):
        return
    legacy = _read_legacy_root_soul_raw(r, uid)
    if legacy.strip():
        set_agentf_text(r, uid, "default/SOUL.md", legacy)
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
    - 已声明且合法：保持该 agent；若仅有绑定但 Redis 中尚无对应 SOUL 键，则补建 {agent_id}/SOUL.md（种子正文），不改为绑定别的 agent。
    - 未声明或非法：在用户至少有一个 agent 文件的前提下，绑定字母序第一个，并写回对话 JSON。

    返回 (选中的 agent_id, 是否执行了对话对象的 Redis 写入)。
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
