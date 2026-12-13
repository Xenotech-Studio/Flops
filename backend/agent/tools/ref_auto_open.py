"""Structured ``flops_refs`` → tool package auto-open mapping & programmatic turn helpers.

When a user sends a message carrying structured references whose domain tool
package is not yet opened in the conversation, FlopsRunner runs a programmatic
``open_tool_packages`` step *before* the first LLM request so:
  1. the actual tool call and result appear in conversation history;
  2. the very first LLM request receives the newly activated tool schemas and
     package system prompts;
  3. the programmatic turn never pretends to be an LLM model (``model=None`` and
     no fabricated token/cache metrics).

The mapping is designed to be extensible: add new structured reference kinds to
``REF_KIND_AUTO_OPEN_PACKAGES`` or register predicate rules via
``register_ref_auto_open_rule``.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Dict, List, Optional, Set, Tuple, cast

PROGRAMMATIC_LLM_KIND = "programmatic"
REF_AUTO_OPEN_SOURCE = "ref_auto_open_tool_packages"
REF_AUTO_OPEN_CALL_ID_SUFFIX = "_flops_ref_auto_open"

RefPackageRule = Callable[[Mapping[str, Any]], Sequence[str]]


def _nonempty_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _source_mapping(ref: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    source_raw = ref.get("source")
    if not isinstance(source_raw, Mapping):
        return None
    return cast(Mapping[str, Any], source_raw)


def _is_valid_flowtask_ref(kind: str, ref: Mapping[str, Any]) -> bool:
    """Require structured FlowTask identity in ``source``; plain text never triggers."""
    source = _source_mapping(ref)
    if source is None:
        return False
    project_id = _nonempty_str(source.get("project_id"))
    task_id = _nonempty_str(source.get("task_id"))
    if kind == "flowtask_project":
        return bool(project_id)
    if kind in ("flowtask_task", "flowtask_subtree"):
        return bool(project_id or task_id)
    return False


def _is_valid_flowdoc_ref(kind: str, ref: Mapping[str, Any]) -> bool:
    if kind not in ("flowdoc_full", "flowdoc_selection"):
        return False
    source = _source_mapping(ref)
    if source is None:
        return False
    return bool(_nonempty_str(source.get("doc_id")))


def _is_valid_local_fs_ref(kind: str, ref: Mapping[str, Any]) -> bool:
    if kind not in ("local_file_full", "local_file_lines", "local_dir"):
        return False
    source = _source_mapping(ref)
    if source is None:
        return False
    return bool(_nonempty_str(source.get("path")))


def _is_valid_git_ref(kind: str, ref: Mapping[str, Any]) -> bool:
    """Local workspace Git refs always route to ``/tools/on_executor/basic``, never ``/tools/github``."""
    source = _source_mapping(ref)
    if source is None:
        return False
    repo_path = _nonempty_str(source.get("repo_path"))
    sha = _nonempty_str(source.get("sha")) or _nonempty_str(source.get("short_sha"))
    rel_path = _nonempty_str(source.get("rel_path"))
    if kind == "git_commit":
        return bool(repo_path and sha)
    if kind == "git_commit_file":
        return bool(repo_path and sha and rel_path)
    if kind == "git_working_file":
        return bool(repo_path and rel_path)
    return False


def _is_valid_shell_ref(kind: str, ref: Mapping[str, Any]) -> bool:
    """Only traceable terminal refs with a live ``term_id`` open ``/tools/on_executor/cocoder``.

    Snapshot-only ``shell_selection`` refs without ``term_id`` cannot call
    ``local_terminal_read`` and therefore intentionally do not auto-open any package.
    """
    if kind not in ("shell_session", "shell_selection"):
        return False
    source = _source_mapping(ref)
    if source is None:
        return False
    return bool(_nonempty_str(source.get("term_id")))


def _is_valid_browser_tab_ref(kind: str, ref: Mapping[str, Any]) -> bool:
    if kind not in ("browser_tab_full", "browser_tab_selection"):
        return False
    source = _source_mapping(ref)
    if source is None:
        return False
    return bool(_nonempty_str(source.get("window_id")))


def _is_valid_url_ref(kind: str, ref: Mapping[str, Any]) -> bool:
    if kind != "url_full":
        return False
    source = _source_mapping(ref)
    if source is None:
        return False
    url = _nonempty_str(source.get("url")).lower()
    return url.startswith("http://") or url.startswith("https://")


def _is_valid_conversation_ref(kind: str, ref: Mapping[str, Any]) -> bool:
    source = _source_mapping(ref)
    if source is None:
        return False
    cid = _nonempty_str(source.get("conversation_id"))
    if not cid:
        return False
    if kind == "conversation_full":
        return True
    if kind == "conversation_message":
        return bool(_nonempty_str(source.get("msg_id")) or _nonempty_str(source.get("run_id")))
    return False


# FlowDoc sub-type refinement for ``flowdoc_full`` / ``flowdoc_selection`` when
# ``source.doc_type`` (or ``source.host_doc_type``) specifies a specialized FlowDoc
# node whose read/write tools live in a FlowDoc subpackage rather than ``/tools/flowdoc``.
FLOWDOC_DOC_TYPE_AUTO_OPEN_PACKAGES: Dict[str, Tuple[str, ...]] = {
    "document": ("/tools/flowdoc",),
    "webpage": ("/tools/flowdoc",),
    "paper": ("/tools/flowdoc/paper",),
    "transcription": ("/tools/flowdoc/transcription",),
    "flowbase": ("/tools/flowdoc/base",),
}


def _resolve_flowdoc_packages(
    ref: Mapping[str, Any],
    fallback: Sequence[str],
) -> Tuple[str, ...]:
    source = _source_mapping(ref)
    if source is None:
        return tuple(fallback)
    doc_type = _nonempty_str(source.get("doc_type")).lower()
    pkgs: List[str] = list(FLOWDOC_DOC_TYPE_AUTO_OPEN_PACKAGES.get(doc_type, tuple(fallback)))
    host_doc_id = _nonempty_str(source.get("host_doc_id"))
    host_doc_type = _nonempty_str(source.get("host_doc_type")).lower()
    if host_doc_id and host_doc_type in FLOWDOC_DOC_TYPE_AUTO_OPEN_PACKAGES:
        for p in FLOWDOC_DOC_TYPE_AUTO_OPEN_PACKAGES[host_doc_type]:
            if p not in pkgs:
                pkgs.append(p)
    return tuple(pkgs)


# Default static structured-ref kind → tool package paths mapping.
# Kept explicit (no loose prefix wildcard) so only vetted structured ref kinds
# auto-open packages. Keep in sync with ``flops-chat-ui/refAutoOpenPackages.js``
# and ``FlopsMobile/src/chat/refAutoOpenPackages.ts`` (enforced by parity tests).
REF_KIND_AUTO_OPEN_PACKAGES: Dict[str, Tuple[str, ...]] = {
    # FlowTask project / task / subtree
    "flowtask_project": ("/tools/planning",),
    "flowtask_task": ("/tools/planning",),
    "flowtask_subtree": ("/tools/planning",),
    # FlowDoc document & excerpt (refined by source.doc_type for paper/transcription/flowbase)
    "flowdoc_full": ("/tools/flowdoc",),
    "flowdoc_selection": ("/tools/flowdoc",),
    # Local files, code snippets & directories (executor basic; never switches default device)
    "local_file_full": ("/tools/on_executor/basic",),
    "local_file_lines": ("/tools/on_executor/basic",),
    "local_dir": ("/tools/on_executor/basic",),
    # Local Git workspace / commit refs (via local_exec_command in basic; NEVER /tools/github)
    "git_commit": ("/tools/on_executor/basic",),
    "git_commit_file": ("/tools/on_executor/basic",),
    "git_working_file": ("/tools/on_executor/basic",),
    # Interactive terminal refs (traceable term_id only)
    "shell_session": ("/tools/on_executor/cocoder",),
    "shell_selection": ("/tools/on_executor/cocoder",),
    # CoBrowser built-in browser tab & selection (identity is window_id)
    "browser_tab_full": ("/tools/on_executor/cobrowser",),
    "browser_tab_selection": ("/tools/on_executor/cobrowser",),
    # Public web URL
    "url_full": ("/tools/web_search",),
    # Cross-conversation refs (subagent_get_session lives in /tools/subagent, not root /tools)
    "conversation_full": ("/tools/subagent",),
    "conversation_message": ("/tools/subagent",),
}

# Optional per-kind structural validators. Kinds absent from this dict only
# require a non-empty structured ref dict (default True for future extensions).
_REF_KIND_VALIDATORS: Dict[str, Callable[[str, Mapping[str, Any]], bool]] = {
    "flowtask_project": _is_valid_flowtask_ref,
    "flowtask_task": _is_valid_flowtask_ref,
    "flowtask_subtree": _is_valid_flowtask_ref,
    "flowdoc_full": _is_valid_flowdoc_ref,
    "flowdoc_selection": _is_valid_flowdoc_ref,
    "local_file_full": _is_valid_local_fs_ref,
    "local_file_lines": _is_valid_local_fs_ref,
    "local_dir": _is_valid_local_fs_ref,
    "git_commit": _is_valid_git_ref,
    "git_commit_file": _is_valid_git_ref,
    "git_working_file": _is_valid_git_ref,
    "shell_session": _is_valid_shell_ref,
    "shell_selection": _is_valid_shell_ref,
    "browser_tab_full": _is_valid_browser_tab_ref,
    "browser_tab_selection": _is_valid_browser_tab_ref,
    "url_full": _is_valid_url_ref,
    "conversation_full": _is_valid_conversation_ref,
    "conversation_message": _is_valid_conversation_ref,
}

# Additional predicate rules registered dynamically (evaluated in registration order).
_CUSTOM_REF_AUTO_OPEN_RULES: List[RefPackageRule] = []


def register_ref_auto_open_kind(
    kind: str,
    packages: Sequence[str],
    *,
    validator: Optional[Callable[[str, Mapping[str, Any]], bool]] = None,
) -> None:
    """Register or update a structured ref kind → package paths mapping."""
    k = _nonempty_str(kind)
    if not k:
        raise ValueError("ref kind must be non-empty")
    normalized = tuple(
        p.strip()
        for p in packages
        if p.strip().startswith("/tools/") and p.strip() != "/tools"
    )
    if not normalized:
        raise ValueError("packages must contain at least one valid /tools/... path")
    REF_KIND_AUTO_OPEN_PACKAGES[k] = normalized
    if validator is not None:
        _REF_KIND_VALIDATORS[k] = validator


def register_ref_auto_open_rule(rule: RefPackageRule) -> None:
    """Register an extensible predicate rule ``(ref) -> Sequence[package_path]``."""
    _CUSTOM_REF_AUTO_OPEN_RULES.append(rule)


def _normalize_package_set(paths: Sequence[Any]) -> Set[str]:
    out: Set[str] = set()
    for p in paths:
        if isinstance(p, str):
            ps = p.strip()
            if ps.startswith("/tools/") and ps != "/tools":
                out.add(ps)
    return out


def resolve_ref_auto_open_packages(
    flops_refs: Any,
    *,
    opened_packages: Optional[Sequence[Any]] = (),
    overlay_packages: Optional[Sequence[Any]] = (),
    mapping: Optional[Mapping[str, Sequence[str]]] = None,
    rules: Sequence[RefPackageRule] = (),
) -> List[str]:
    """Return deduplicated, ordered tool package paths to auto-open for ``flops_refs``.

    Packages already present in ``opened_packages`` or ``overlay_packages`` are
    omitted so already-open packages are never opened again.
    """
    if not isinstance(flops_refs, list) or not flops_refs:
        return []
    kind_map: Mapping[str, Sequence[str]] = (
        mapping if mapping is not None else REF_KIND_AUTO_OPEN_PACKAGES
    )
    effective_rules: Tuple[RefPackageRule, ...] = (
        tuple(rules) if rules else tuple(_CUSTOM_REF_AUTO_OPEN_RULES)
    )
    already_open = _normalize_package_set(
        list(opened_packages or ()) + list(overlay_packages or ())
    )

    planned: List[str] = []
    seen: Set[str] = set()

    def _add(raw_paths: Sequence[Any]) -> None:
        for raw_p in raw_paths:
            if not isinstance(raw_p, str):
                continue
            ps = raw_p.strip()
            if not ps.startswith("/tools/") or ps == "/tools":
                continue
            if ps in already_open or ps in seen:
                continue
            seen.add(ps)
            planned.append(ps)

    for raw_ref in cast(List[Any], flops_refs):
        if not isinstance(raw_ref, Mapping):
            continue
        ref = cast(Mapping[str, Any], raw_ref)
        kind = _nonempty_str(ref.get("kind"))
        if kind and kind in kind_map:
            validator = _REF_KIND_VALIDATORS.get(kind)
            if validator is None or validator(kind, ref):
                if mapping is None and kind in ("flowdoc_full", "flowdoc_selection"):
                    _add(_resolve_flowdoc_packages(ref, kind_map[kind]))
                else:
                    _add(kind_map[kind])
        for rule in effective_rules:
            try:
                _add(rule(ref))
            except Exception:
                continue

    return planned


def extract_trailing_unanswered_user_flops_refs(
    messages: Sequence[Mapping[str, Any]],
    *,
    min_index: int = 0,
) -> Tuple[List[Dict[str, Any]], Tuple[str, ...]]:
    """Collect decrypted ``metadata.flops_refs`` from trailing unanswered user turn(s).

    Scans backward from the end of ``messages`` down to ``min_index`` and stops at
    the first ``assistant`` or ``tool`` message. This guarantees:
      - once *any* assistant turn (including a programmatic auto-open step,
        whether it succeeded or failed) exists after the user message, nothing
        is returned (preventing loops and ensuring retry/resume idempotency);
      - ``isMeta`` system messages and ``task_event`` messages are skipped;
      - undecrypted encrypted messages (only ``flops_refs_ciphertext`` present,
        no decrypted ``flops_refs`` list) yield an empty list safely.
    """
    collected_batches: List[List[Dict[str, Any]]] = []
    anchors: List[str] = []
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
        metadata_raw = msg.get("metadata")
        if not isinstance(metadata_raw, Mapping):
            continue
        metadata = cast(Mapping[str, Any], metadata_raw)
        refs_raw = metadata.get("flops_refs")
        if not isinstance(refs_raw, list) or not refs_raw:
            continue
        batch = [
            dict(cast(Mapping[str, Any], item))
            for item in cast(List[Any], refs_raw)
            if isinstance(item, Mapping)
        ]
        if batch:
            collected_batches.append(batch)
            mid = _nonempty_str(msg.get("_msg_id"))
            anchors.append(mid if mid else f"idx:{idx}")

    if not collected_batches:
        return [], ()

    refs_chronological: List[Dict[str, Any]] = []
    for batch in reversed(collected_batches):
        refs_chronological.extend(batch)
    anchors.reverse()
    return refs_chronological, tuple(anchors)


def build_programmatic_call_meta(
    *,
    source: str,
    identity: Mapping[str, Any],
    duration_ms: Optional[int] = None,
    packages: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Build non-LLM metadata for a programmatically executed tool step.

    Never fabricates a model name or token/cache numbers, and never embeds user
    plaintext (safe for encrypted conversations).
    """
    meta: Dict[str, Any] = {
        "kind": PROGRAMMATIC_LLM_KIND,
        "programmatic": True,
        "source": str(source or REF_AUTO_OPEN_SOURCE),
        "model": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "cached_tokens": None,
        "cache_creation_input_tokens": None,
        "request_id": str(identity["request_id"]),
        "run_id": str(identity["run_id"]),
        "step": int(identity["step"]),
        "attempt": int(identity["attempt"]),
    }
    if duration_ms is not None:
        meta["duration_ms"] = max(0, int(duration_ms))
    if packages:
        meta["auto_open_packages"] = [str(p) for p in packages if isinstance(p, str) and p.strip()]  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
    return meta


def is_programmatic_llm_meta(meta: Any) -> bool:
    """Return True when ``metadata.llm`` represents a programmatic (non-LLM) round."""
    if not isinstance(meta, Mapping):
        return False
    m = cast(Mapping[str, Any], meta)
    return m.get("programmatic") is True or m.get("kind") == PROGRAMMATIC_LLM_KIND


def filter_failed_package_action_messages(
    messages: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return a shallow-filtered message list with failed tool calls removed.

    When a matching ``role="tool"`` result message explicitly reports
    ``{"success": false}``, that ``tool_call_id`` is excluded from package-state
    replay so a failed ``open_tool_packages`` / ``close_tool_packages`` call is
    never replayed as having succeeded.
    """
    import json

    failed_ids: Set[str] = set()
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "tool":  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
            continue
        tcid = _nonempty_str(msg.get("tool_call_id"))
        if not tcid:
            continue
        raw_content: Any = msg.get("content")
        parsed: Any = None
        if isinstance(raw_content, dict):
            parsed = cast(Dict[str, Any], raw_content)
        elif isinstance(raw_content, str) and raw_content.strip():
            try:
                parsed = json.loads(raw_content)
            except Exception:
                parsed = None
        if isinstance(parsed, dict) and cast(Dict[str, Any], parsed).get("success") is False:
            failed_ids.add(tcid)

    if not failed_ids:
        return list(messages)

    filtered: List[Dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":  # pyright: ignore[reportUnnecessaryIsInstance] —— 运行时防御
            filtered.append(msg)
            continue
        tcs_raw = msg.get("tool_calls")
        if not isinstance(tcs_raw, list) or not tcs_raw:
            filtered.append(msg)
            continue
        kept_tcs: List[Any] = []
        changed = False
        for tc in cast(List[Any], tcs_raw):
            if isinstance(tc, dict) and _nonempty_str(cast(Dict[str, Any], tc).get("id")) in failed_ids:
                changed = True
                continue
            kept_tcs.append(tc)
        if not changed:
            filtered.append(msg)
        elif kept_tcs:
            copied = dict(msg)
            copied["tool_calls"] = kept_tcs
            filtered.append(copied)
    return filtered


__all__ = [
    "FLOWDOC_DOC_TYPE_AUTO_OPEN_PACKAGES",
    "PROGRAMMATIC_LLM_KIND",
    "REF_AUTO_OPEN_CALL_ID_SUFFIX",
    "REF_AUTO_OPEN_SOURCE",
    "REF_KIND_AUTO_OPEN_PACKAGES",
    "RefPackageRule",
    "build_programmatic_call_meta",
    "extract_trailing_unanswered_user_flops_refs",
    "filter_failed_package_action_messages",
    "is_programmatic_llm_meta",
    "register_ref_auto_open_kind",
    "register_ref_auto_open_rule",
    "resolve_ref_auto_open_packages",
]
