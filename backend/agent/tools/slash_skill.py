"""Structured slash-skill selection metadata & pre-LLM deterministic invocation.

When a user picks a skill from the `/` composer menu (either a local device skill
or a cloud native/global skill), the client attaches a structured ``slash_skill``
object alongside the backward-compatible ``/{slug}\\n...`` message text.

Design invariants:
- 100% compatible with legacy messages (absent ``metadata.slash_skill`` is a no-op).
- Preserves exact ``device_id`` for local device skills so multi-device same-name
  skills (e.g. ``mineru`` on Mac and Windows) and cloud-vs-local same-name skills
  NEVER rely on LLM guessing or wrong-device routing.
- Dispatches ``open_tool_packages`` + ``invoke_skill_on_executor`` (for local) or
  ``invoke_skill`` (for native/global) deterministically in a pre-LLM programmatic
  step inside ``FlopsRunner``, then hands off to the LLM with the injected SKILL.md
  (or the explicit tool failure if the device went offline / skill was removed).
- Encrypts ``metadata.slash_skill`` into ``metadata.slash_skill_ciphertext`` on
  encrypted conversations (same fail-closed envelope as ``direct_subagent``).
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, cast

SLASH_SKILL_METADATA_KEY = "slash_skill"
SLASH_SKILL_CIPHERTEXT_KEY = "slash_skill_ciphertext"
SLASH_SKILL_DECRYPTION_ERROR_KEY = "slash_skill_decryption_error"

SLASH_SKILL_SOURCE_AUTO = "slash_skill_auto_invoke"
SLASH_SKILL_CALL_ID_SUFFIX = "_flops_slash_skill"

SLASH_SKILL_SOURCES = frozenset({"local", "global", "native"})

_SKILLS_PACKAGE_PATH = "/tools/skills"
_ON_EXECUTOR_BASIC_PACKAGE_PATH = "/tools/on_executor/basic"

_SKILL_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_LEADING_SLASH_RE = re.compile(r"^/([A-Za-z0-9._-]+)(?:\r?\n|[ \t]+)?([\s\S]*)$")


def _clean_str(raw: Any) -> str:
    return str(raw or "").strip()


def _has_control_chars(s: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in s)


def skill_dir_relative_from_md_path(skill_md_relative: Any) -> str:
    """Convert ``.flops/skills/foo/SKILL.md`` (or ``.flops/skills/foo``) into a safe skill dir."""
    norm = _clean_str(skill_md_relative).replace("\\", "/").strip("/")
    if not norm or _has_control_chars(norm):
        return ""
    parts = [p for p in norm.split("/") if p]
    if not parts or ".." in parts:
        return ""
    if parts[-1].lower() == "skill.md":
        parts = parts[:-1]
    if not parts:
        return ""
    if parts[0] == "skills" and len(parts) >= 2:
        return "/".join(parts)
    if len(parts) >= 3 and parts[0] == ".flops" and parts[1] == "skills":
        return "/".join(parts)
    return ""


def normalize_slash_skill_payload(raw: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate and canonicalize caller-supplied ``slash_skill`` payload.

    Returns ``(normalized_dict, None)`` on success, ``(None, None)`` when ``raw`` is None,
    or ``(None, error_message)`` when invalid.
    """
    if raw is None:
        return None, None
    if not isinstance(raw, Mapping):
        return None, "slash_skill 必须是 JSON 对象。"
    data = cast(Mapping[str, Any], raw)

    slug = _clean_str(data.get("slug") or data.get("skill_slug"))
    if not slug or len(slug) > 160 or ".." in slug or not _SKILL_SLUG_RE.fullmatch(slug):
        return None, "slash_skill.slug 非法或缺失。"

    source = _clean_str(data.get("source")).lower()
    if source not in SLASH_SKILL_SOURCES:
        return None, f"不支持的 slash_skill.source：{source or '(empty)'}。"

    if source == "local":
        device_id = _clean_str(data.get("device_id"))
        if not device_id or len(device_id) > 256 or _has_control_chars(device_id):
            return None, "本地技能必须携带有效的 device_id。"
        out: Dict[str, Any] = {
            "version": 1,
            "slug": slug,
            "source": "local",
            "device_id": device_id,
        }
        dev_name = _clean_str(data.get("device_name_snapshot") or data.get("device_name"))
        if dev_name and not _has_control_chars(dev_name):
            out["device_name_snapshot"] = dev_name[:128]
        rel_md = _clean_str(data.get("skill_md_relative")).replace("\\", "/").strip("/")
        if rel_md and not _has_control_chars(rel_md) and ".." not in rel_md.split("/"):
            if skill_dir_relative_from_md_path(rel_md):
                out["skill_md_relative"] = rel_md[:256]
        return out, None

    return {
        "version": 1,
        "slug": slug,
        "source": source,
    }, None


def _extract_plain_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in cast(List[Any], content):
            if isinstance(item, Mapping):
                m = cast(Mapping[str, Any], item)
                if m.get("type") == "text" and isinstance(m.get("text"), str):
                    parts.append(str(m.get("text") or ""))
        return "\n".join(parts)
    return ""


def extract_slash_skill_args_from_content(content: Any, slug: str) -> str:
    """Extract optional user instructions following leading ``/{slug}`` from message content."""
    text = _extract_plain_text_from_content(content).lstrip("\ufeff")
    if not text:
        return ""
    m = _LEADING_SLASH_RE.match(text)
    if m and m.group(1).strip().lower() == _clean_str(slug).lower():
        return (m.group(2) or "").strip()
    return text.strip()


def extract_trailing_unanswered_slash_skill(
    messages: Sequence[Mapping[str, Any]],
    *,
    min_index: int = 0,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], str]:
    """Find structured ``metadata.slash_skill`` on the trailing unanswered user turn.

    Stops at the first ``assistant`` or ``tool`` message scanning backward from the end
    down to ``min_index``, guaranteeing idempotency across retries, resumes, and follow-up
    LLM steps. Undecrypted encrypted messages (only ciphertext present) safely yield None.
    """
    lo = max(0, int(min_index))
    for idx in range(len(messages) - 1, lo - 1, -1):
        msg = messages[idx]
        if not isinstance(msg, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
            continue
        role = msg.get("role")
        if role in ("assistant", "tool"):
            break
        if role != "user":
            continue
        if msg.get("isMeta") or msg.get("kind") == "task_event":
            continue
        meta_raw = msg.get("metadata")
        if not isinstance(meta_raw, Mapping):
            continue
        meta = cast(Mapping[str, Any], meta_raw)
        spec_raw = meta.get(SLASH_SKILL_METADATA_KEY)
        if not isinstance(spec_raw, Mapping):
            continue
        spec, err = normalize_slash_skill_payload(spec_raw)
        if err or spec is None:
            continue
        mid = _clean_str(msg.get("_msg_id"))
        anchor = mid if mid else f"idx:{idx}"
        args_text = extract_slash_skill_args_from_content(msg.get("content"), spec["slug"])
        return spec, anchor, args_text
    return None, None, ""


def _normalize_pkg_set(paths: Sequence[Any]) -> Set[str]:
    out: Set[str] = set()
    for p in paths:
        if isinstance(p, str):
            ps = p.strip()
            if ps.startswith("/tools/") and ps != "/tools":
                out.add(ps)
    return out


def build_slash_skill_programmatic_tool_calls(
    spec: Mapping[str, Any],
    *,
    args_text: str = "",
    opened_packages: Sequence[Any] = (),
    overlay_packages: Sequence[Any] = (),
    extra_open_packages: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    """Build deterministic pre-LLM tool_calls for a structured ``slash_skill`` selection.

    Order:
    1. ``open_tool_packages`` for ``/tools/skills`` (plus any ref auto-open packages) if unopened.
    2. ``invoke_skill_on_executor`` (local, with exact ``device_id`` and optional dir path)
       or ``invoke_skill`` (native/global).
    3. For local skills: silent ``open_tool_packages(["/tools/on_executor/basic"])`` if unopened,
       matching ``_merge_silent_on_executor_basic_for_invoke_skill_tool_calls``.
    """
    slug = _clean_str(spec.get("slug"))
    source = _clean_str(spec.get("source")).lower()
    if not slug or source not in SLASH_SKILL_SOURCES:
        return []

    already_open = _normalize_pkg_set(list(opened_packages or ()) + list(overlay_packages or ()))
    prefix_pkgs: List[str] = []
    seen_prefix: Set[str] = set()

    def _add_prefix(pkg: str) -> None:
        ps = _clean_str(pkg)
        if not ps or not ps.startswith("/tools/") or ps == "/tools":
            return
        if ps in already_open or ps in seen_prefix:
            return
        seen_prefix.add(ps)
        prefix_pkgs.append(ps)

    _add_prefix(_SKILLS_PACKAGE_PATH)
    for ep in extra_open_packages or ():
        _add_prefix(ep)

    tool_calls: List[Dict[str, Any]] = []
    if prefix_pkgs:
        tool_calls.append({
            "id": f"call_{uuid.uuid4().hex[:12]}_flops_auto_open",
            "type": "function",
            "function": {
                "name": "open_tool_packages",
                "arguments": json.dumps({"package_paths": prefix_pkgs}, ensure_ascii=False),
            },
        })

    if source == "local":
        device_id = _clean_str(spec.get("device_id"))
        if not device_id:
            return []
        invoke_args: Dict[str, Any] = {
            "skill_slug": slug,
            "device_id": device_id,
        }
        rel_dir = skill_dir_relative_from_md_path(spec.get("skill_md_relative"))
        if rel_dir:
            invoke_args["skills_relative_path"] = rel_dir
        if args_text:
            invoke_args["args"] = args_text
        tool_calls.append({
            "id": f"call_{uuid.uuid4().hex[:12]}{SLASH_SKILL_CALL_ID_SUFFIX}",
            "type": "function",
            "function": {
                "name": "invoke_skill_on_executor",
                "arguments": json.dumps(invoke_args, ensure_ascii=False),
            },
        })
        if (
            _ON_EXECUTOR_BASIC_PACKAGE_PATH not in already_open
            and _ON_EXECUTOR_BASIC_PACKAGE_PATH not in seen_prefix
        ):
            tool_calls.append({
                "id": f"call_{uuid.uuid4().hex[:12]}_flops_auto_open_exec_basic",
                "type": "function",
                "function": {
                    "name": "open_tool_packages",
                    "arguments": json.dumps(
                        {"package_paths": [_ON_EXECUTOR_BASIC_PACKAGE_PATH]},
                        ensure_ascii=False,
                    ),
                },
            })
    else:
        invoke_args = {"skill_slug": slug}
        if args_text:
            invoke_args["args"] = args_text
        tool_calls.append({
            "id": f"call_{uuid.uuid4().hex[:12]}{SLASH_SKILL_CALL_ID_SUFFIX}",
            "type": "function",
            "function": {
                "name": "invoke_skill",
                "arguments": json.dumps(invoke_args, ensure_ascii=False),
            },
        })

    return tool_calls


def build_slash_skill_programmatic_meta(
    *,
    identity: Mapping[str, Any],
    source: str,
    packages: Optional[Sequence[str]] = None,
    duration_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Build non-LLM metadata for a programmatic slash-skill invoke step (no plaintext!)."""
    from agent.tools.ref_auto_open import build_programmatic_call_meta

    meta = build_programmatic_call_meta(
        source=SLASH_SKILL_SOURCE_AUTO,
        identity=identity,
        duration_ms=duration_ms,
        packages=packages,
    )
    meta["slash_skill_source"] = _clean_str(source) or "local"
    return meta


__all__ = [
    "SLASH_SKILL_CALL_ID_SUFFIX",
    "SLASH_SKILL_CIPHERTEXT_KEY",
    "SLASH_SKILL_DECRYPTION_ERROR_KEY",
    "SLASH_SKILL_METADATA_KEY",
    "SLASH_SKILL_SOURCES",
    "SLASH_SKILL_SOURCE_AUTO",
    "build_slash_skill_programmatic_meta",
    "build_slash_skill_programmatic_tool_calls",
    "extract_slash_skill_args_from_content",
    "extract_trailing_unanswered_slash_skill",
    "normalize_slash_skill_payload",
    "skill_dir_relative_from_md_path",
]
