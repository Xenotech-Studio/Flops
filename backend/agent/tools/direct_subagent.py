"""Direct slash-command subagent invocation (/codex, /cc, /cursor, /agy).

Lets a user bypass main-LLM inference and dispatch their verbatim prompt directly
to a Coding Agent (``subagent_start`` for ``@new``, ``subagent_continue`` for an
existing session) via a zero-LLM programmatic terminal step in ``FlopsRunner``.

Design invariants:
- Never fabricate titles, session lists, or delivery receipts.
- Never silently fall back an incomplete ``/codex`` / ``/cc`` / ``/cursor`` /
  ``/agy`` command to the main LLM.
- Preserve user prompt text verbatim (byte-for-byte, including indentation,
  leading/trailing spaces inside the body, newlines, Markdown, and ``@``/``/``).
- Keep plaintext out of unencrypted metadata (``metadata.llm`` stores only
  ``agent_type`` and ``action``; ``metadata.direct_subagent`` is encrypted into
  ``metadata.direct_subagent_ciphertext`` in encrypted conversations).
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Sequence, Tuple, cast

DIRECT_SUBAGENT_COMMANDS: Dict[str, str] = {
    "/codex": "codex",
    "/cc": "claude",
    "/cursor": "cursor",
    "/agy": "agy",
}

DIRECT_SUBAGENT_AGENT_TO_COMMAND: Dict[str, str] = {
    agent: cmd for cmd, agent in DIRECT_SUBAGENT_COMMANDS.items()
}

DIRECT_SUBAGENT_SUPPORTED_AGENTS = frozenset(DIRECT_SUBAGENT_COMMANDS.values())

DIRECT_SUBAGENT_SOURCE = "direct_subagent_slash"
DIRECT_SUBAGENT_CALL_ID_SUFFIX = "_flops_direct_subagent"

DIRECT_SUBAGENT_METADATA_KEY = "direct_subagent"
DIRECT_SUBAGENT_CIPHERTEXT_KEY = "direct_subagent_ciphertext"
DIRECT_SUBAGENT_KIND_KEY = "direct_subagent_kind"

# Internal flags injected at runtime by FlopsRunner for programmatic direct-subagent
# calls only (double-underscore prefix is stripped from model/HTTP inputs by internal_args).
DIRECT_SUBAGENT_INTERNAL_ALLOW_UNTITLED_KEY = "__direct_subagent_allow_untitled"
DIRECT_SUBAGENT_INTERNAL_WAKE_ON_DONE_KEY = "__wake_on_done"

_CMD_PREFIX_RE = re.compile(r"^/(codex|cc|cursor|agy)(?=\s|$)", re.IGNORECASE)
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_PLAIN_TOKENS_RE = re.compile(
    r"^/(?P<cmd>codex|cc|cursor|agy)"
    r"(?:[ \t]+@(?P<device>[^\s@]+)"
    r"(?:[ \t]+@(?P<session>[^\s@]+)(?P<sep>[ \t]|\r?\n)?(?P<prompt>[\s\S]*))?)?$",
    re.IGNORECASE,
)


def extract_plain_text_from_raw_message(raw_message: Any) -> str:
    """Return raw text without trimming so verbatim prompt preservation stays intact."""
    if isinstance(raw_message, str):
        return raw_message
    if isinstance(raw_message, list):
        parts: list[str] = []
        for item in cast(list[Any], raw_message):
            if isinstance(item, dict):
                d = cast(Dict[str, Any], item)
                if d.get("type") == "text" and isinstance(d.get("text"), str):
                    parts.append(d["text"])
        return "".join(parts)
    return ""


def raw_message_has_media_or_attachments(raw_message: Any, attachments: Sequence[Any] = ()) -> bool:
    """True when the outbound message carries images or non-text attachments."""
    if attachments:
        return True
    if isinstance(raw_message, list):
        for item in cast(list[Any], raw_message):
            if isinstance(item, dict):
                t = str(cast(Dict[str, Any], item).get("type") or "").strip().lower()
                if t and t != "text":
                    return True
    return False


def detect_direct_subagent_command(text: str) -> Optional[str]:
    """Return canonical lowercase slash command if text begins with /codex|/cc|/cursor|/agy."""
    if not text:
        return None
    m = _CMD_PREFIX_RE.match(text)
    if not m:
        return None
    return "/" + m.group(1).lower()


def _sanitize_snapshot(value: Any, *, max_len: int = 256) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = value.replace("\x00", "").strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def validate_direct_subagent_payload(
    raw: Any,
    *,
    has_attachments: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate structured ``direct_subagent`` request payload.

    Returns ``(normalized_spec, None)`` on success or ``(None, error_message)`` on error.
    ``prompt`` is preserved verbatim without stripping.
    """
    if not isinstance(raw, dict):
        return None, "direct_subagent 参数格式非法。"
    data = cast(Dict[str, Any], raw)

    if has_attachments:
        return None, "直调 Coding Agent 暂不支持附带图片或文件附件，请移除附件后发送。"

    raw_cmd = str(data.get("command") or "").strip().lower()
    raw_agent = str(data.get("agent_type") or "").strip().lower()

    if raw_cmd and raw_cmd not in DIRECT_SUBAGENT_COMMANDS:
        return None, f"不支持的直调命令：{raw_cmd}（仅支持 /codex、/cc、/cursor、/agy）。"
    if raw_agent and raw_agent not in DIRECT_SUBAGENT_SUPPORTED_AGENTS:
        return None, f"不支持的 Coding Agent 类型：{raw_agent}。"

    if raw_cmd and raw_agent:
        if DIRECT_SUBAGENT_COMMANDS[raw_cmd] != raw_agent:
            return None, f"命令 {raw_cmd} 与 agent_type={raw_agent} 不一致。"
        command = raw_cmd
        agent_type = raw_agent
    elif raw_cmd:
        command = raw_cmd
        agent_type = DIRECT_SUBAGENT_COMMANDS[raw_cmd]
    elif raw_agent:
        agent_type = raw_agent
        command = DIRECT_SUBAGENT_AGENT_TO_COMMAND[raw_agent]
    else:
        return None, "缺少直调命令（/codex、/cc、/cursor 或 /agy）。"

    device_id = str(data.get("device_id") or "").strip()
    if not device_id or len(device_id) > 256 or any(ord(ch) < 32 for ch in device_id):
        return None, "请先通过 Tab 补全选择目标 @设备名。"

    mode = str(data.get("mode") or "").strip().lower()
    if mode not in ("start", "continue"):
        return None, "请继续选择该设备上的已有 @会话 或 @new。"

    session_id = str(data.get("session_id") or "").strip()
    if mode == "continue":
        if not session_id or not _SESSION_ID_RE.fullmatch(session_id):
            return None, "续接已有会话需要合法的 session_id，请通过 Tab 补全重新选择会话。"
    else:
        if session_id:
            return None, "@new 新建会话不允许同时指定 session_id。"

    raw_prompt = data.get("prompt")
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return None, "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。"

    cwd_raw = data.get("cwd")
    cwd: Optional[str] = None
    if cwd_raw is not None:
        if not isinstance(cwd_raw, str):
            return None, "cwd 必须是字符串。"
        if "\x00" in cwd_raw or len(cwd_raw) > 4096:
            return None, "cwd 路径格式非法。"
        cwd_trimmed = cwd_raw.strip()
        if cwd_trimmed:
            cwd = cwd_trimmed

    spec: Dict[str, Any] = {
        "version": 1,
        "command": command,
        "agent_type": agent_type,
        "device_id": device_id,
        "mode": mode,
        "prompt": raw_prompt,
    }
    if mode == "continue":
        spec["session_id"] = session_id
    if cwd:
        spec["cwd"] = cwd

    dev_snap = _sanitize_snapshot(data.get("device_name_snapshot"))
    if dev_snap:
        spec["device_name_snapshot"] = dev_snap
    sess_snap = _sanitize_snapshot(data.get("session_title_snapshot"))
    if sess_snap:
        spec["session_title_snapshot"] = sess_snap
    return spec, None


def parse_plain_text_direct_subagent(
    raw_message: Any,
    *,
    has_attachments: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Detect and strictly parse plain-text ``/codex`` / ``/cc`` / ``/cursor`` / ``/agy``.

    Returns:
    - ``(None, None)`` if the message does NOT start with one of the 4 commands
      (caller treats it as an ordinary chat message).
    - ``(parsed_draft, None)`` when complete; ``device_selector`` still needs
      server-side device resolution before dispatch.
    - ``(None, error_message)`` whenever the message starts with one of the 4
      commands but is incomplete or invalid (NEVER falls back to the main LLM).
    """
    text = extract_plain_text_from_raw_message(raw_message)
    cmd = detect_direct_subagent_command(text)
    if cmd is None:
        return None, None
    if has_attachments:
        return None, "直调 Coding Agent 暂不支持附带图片或文件附件，请移除附件后发送。"

    m = _PLAIN_TOKENS_RE.match(text)
    if not m:
        return (
            None,
            f"直调命令 {cmd} 格式不完整：请按 Tab 补全依次选择 @设备名、@会话ID 或 @new，再输入正文原话。",
        )

    device_token = m.group("device")
    session_token = m.group("session")
    raw_prompt = m.group("prompt")

    if not device_token:
        return (
            None,
            f"直调命令 {cmd} 缺少目标设备：请按 Tab 补全选择 @设备名，再选择 @会话 或 @new 并输入正文。",
        )
    if not session_token:
        return (
            None,
            f"直调命令 {cmd} @{device_token} 缺少目标会话：请按 Tab 补全选择 @会话 或 @new，再输入正文。",
        )
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return (
            None,
            "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
        )

    is_new = session_token.lower() == "new"
    if not is_new and not _SESSION_ID_RE.fullmatch(session_token):
        return (
            None,
            f"会话标识 @{session_token} 格式非法：请按 Tab 补全选择该设备上的具体会话或 @new。",
        )

    agent_type = DIRECT_SUBAGENT_COMMANDS[cmd]
    draft: Dict[str, Any] = {
        "version": 1,
        "command": cmd,
        "agent_type": agent_type,
        "device_selector": device_token,
        "mode": "start" if is_new else "continue",
        "prompt": raw_prompt,
    }
    if not is_new:
        draft["session_id"] = session_token
    return draft, None


def extract_trailing_unanswered_direct_subagent(
    messages: Sequence[Dict[str, Any]],
    *,
    min_index: int = 0,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """Locate the trailing unanswered user message carrying ``metadata.direct_subagent``.

    Stops immediately at the first ``assistant`` or ``tool`` message from the tail,
    guaranteeing idempotency across retries, reloads, and failures.

    Returns ``(direct_subagent_spec, anchor_id, client_msg_id)`` or ``(None, None, None)``.
    """
    if not messages:
        return None, None, None
    start = max(0, int(min_index))
    for i in range(len(messages) - 1, start - 1, -1):
        msg = messages[i]
        if not isinstance(msg, dict):  # pyright: ignore[reportUnnecessaryIsInstance] -- loaded from store/JSON
            continue
        role = msg.get("role")
        if role in ("assistant", "tool"):
            break
        if role != "user":
            continue
        if msg.get("isMeta") or msg.get("kind") == "task_event":
            continue
        meta_raw = msg.get("metadata")
        if not isinstance(meta_raw, dict):
            continue
        meta = cast(Dict[str, Any], meta_raw)
        spec_raw = meta.get(DIRECT_SUBAGENT_METADATA_KEY)
        if not isinstance(spec_raw, dict):
            # Undecrypted encrypted message or normal user turn.
            continue
        anchor = str(msg.get("_msg_id") or f"idx:{i}")
        client_msg_id = str(meta.get("client_msg_id") or "").strip() or None
        return dict(cast(Dict[str, Any], spec_raw)), anchor, client_msg_id
    return None, None, None


def build_direct_subagent_programmatic_meta(
    *,
    identity: Dict[str, Any],
    agent_type: str,
    mode: str,
) -> Dict[str, Any]:
    """Build non-LLM programmatic metadata for a direct subagent dispatch turn.

    Strictly omits user plaintext (prompt, cwd, device_name, session_title, session_id)
    so encrypted conversations preserve zero-knowledge semantics.
    """
    return {
        "kind": "programmatic",
        "programmatic": True,
        "source": DIRECT_SUBAGENT_SOURCE,
        "model": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "cached_tokens": None,
        "cache_creation_input_tokens": None,
        "request_id": identity.get("request_id"),
        "run_id": identity.get("run_id"),
        "step": identity.get("step"),
        "attempt": identity.get("attempt"),
        "direct_subagent": {
            "agent_type": agent_type,
            "action": mode,
        },
    }


def build_direct_subagent_tool_call(
    spec: Dict[str, Any],
    *,
    client_msg_id: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Build clean canonical ``(function_name, arguments)`` for ``subagent_start`` or ``subagent_continue``.

    Note: Internal runtime-only flags (``__wake_on_done``, ``__direct_subagent_allow_untitled``)
    are NOT stored in canonical history; ``FlopsRunner.execute_tool`` attaches them at dispatch
    time solely for calls carrying ``DIRECT_SUBAGENT_CALL_ID_SUFFIX``.
    """
    mode = str(spec.get("mode") or "").strip().lower()
    agent_type = str(spec.get("agent_type") or "").strip().lower()
    device_id = str(spec.get("device_id") or "").strip()
    prompt = str(spec.get("prompt") or "")
    cwd = str(spec.get("cwd") or "").strip()

    args: Dict[str, Any] = {
        "agent_type": agent_type,
        "device_id": device_id,
        "track": "notify",
        "prompt": prompt,
    }
    if cwd:
        args["cwd"] = cwd
    if client_msg_id:
        args["message_id"] = f"direct:{client_msg_id}"[:256]

    if mode == "continue":
        args["session_id"] = str(spec.get("session_id") or "").strip()
        return "subagent_continue", args

    # Direct @new starts do NOT fabricate a fake title from the user prompt.
    return "subagent_start", args
