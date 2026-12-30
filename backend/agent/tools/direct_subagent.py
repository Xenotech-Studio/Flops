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

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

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

DIRECT_SUBAGENT_BACKGROUND_FLAGS = frozenset({"--background", "--bg"})
DIRECT_SUBAGENT_EXECUTION_FOREGROUND = "foreground"
DIRECT_SUBAGENT_EXECUTION_BACKGROUND = "background"

MAX_DIRECT_SUBAGENT_TITLE_LEN = 200

# Internal flags injected at runtime by FlopsRunner for programmatic direct-subagent
# calls only (double-underscore prefix is stripped from model/HTTP inputs by internal_args).
# Retained ONLY for pre-upgrade legacy in-flight history calls without `title`; all new
# `mode="start"` admissions strictly require an explicit non-empty `title`.
DIRECT_SUBAGENT_INTERNAL_ALLOW_UNTITLED_KEY = "__direct_subagent_allow_untitled"
DIRECT_SUBAGENT_INTERNAL_WAKE_ON_DONE_KEY = "__wake_on_done"

_CMD_PREFIX_RE = re.compile(r"^/(codex|cc|cursor|agy)(?=\s|$)", re.IGNORECASE)
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_LEAD_CMD_RE = re.compile(r"^/(?P<cmd>codex|cc|cursor|agy)(?P<after>[\s\S]*)$", re.IGNORECASE)
_LEADING_TOKEN_RE = re.compile(r"^(?P<token>\S+)(?P<sep>[ \t]|\r?\n)?(?P<rest>[\s\S]*)$")
_SINGLE_LINE_NEW_TITLE_ESCAPE_RE = re.compile(r"[ \t]+--(?P<sep>[ \t])(?P<rest>[\s\S]*)$")


def validate_direct_subagent_title(raw_title: Any) -> Tuple[Optional[str], Optional[str]]:
    """Validate explicit title for ``@new:<title>`` direct-subagent starts.

    Preserves user's exact visible text (trimmed at edges, internal spaces intact).
    Never fabricates or silently truncates titles.
    """
    if not isinstance(raw_title, str):
        return None, "新建会话必须填写预期标题（格式：@new:预期标题）。"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_title):
        return None, "新建会话标题不能包含换行或控制字符。"
    cleaned = raw_title.strip()
    if not cleaned:
        return None, "新建会话必须填写预期标题（格式：@new:预期标题）。"
    if len(cleaned) > MAX_DIRECT_SUBAGENT_TITLE_LEN:
        return None, f"新建会话标题过长（最多 {MAX_DIRECT_SUBAGENT_TITLE_LEN} 字符），请精简后重试。"
    return cleaned, None


def normalize_direct_subagent_background(
    raw_background: Any = None,
    raw_execution_mode: Any = None,
) -> Tuple[bool, Optional[str]]:
    """Normalize direct-subagent foreground/background flag.

    Default is foreground (``False`` -> ``track="sync"``). Only explicit
    ``background=True`` or ``execution_mode="background"`` switches to async
    ``track="notify"``.
    """
    bg_from_bool: Optional[bool] = None
    if raw_background is not None:
        if not isinstance(raw_background, bool):
            return False, "background 参数必须是布尔值。"
        bg_from_bool = raw_background

    bg_from_mode: Optional[bool] = None
    if raw_execution_mode is not None:
        if not isinstance(raw_execution_mode, str):
            return False, "execution_mode 参数必须是字符串（foreground 或 background）。"
        mode_s = raw_execution_mode.strip().lower()
        if mode_s == DIRECT_SUBAGENT_EXECUTION_FOREGROUND:
            bg_from_mode = False
        elif mode_s == DIRECT_SUBAGENT_EXECUTION_BACKGROUND:
            bg_from_mode = True
        elif mode_s:
            return False, f"不支持的 execution_mode：{raw_execution_mode}（仅支持 foreground 或 background）。"

    if bg_from_bool is not None and bg_from_mode is not None and bg_from_bool != bg_from_mode:
        return False, "background 与 execution_mode 参数冲突。"
    if bg_from_bool is not None:
        return bg_from_bool, None
    if bg_from_mode is not None:
        return bg_from_mode, None
    return False, None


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
    allow_legacy_untitled_start: bool = False,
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

    background, bg_err = normalize_direct_subagent_background(
        data.get("background"),
        data.get("execution_mode"),
    )
    if bg_err:
        return None, bg_err

    mode = str(data.get("mode") or "").strip().lower()
    auto_resumed = data.get("auto_resumed") is True
    if mode not in ("start", "continue", "auto_resume"):
        return None, "请继续选择该设备上的已有 @会话 或 @new。"
    # Security invariant: any client claiming `auto_resumed=True` MUST go through
    # server-authoritative previous-turn + online + capability + authorization resolution,
    # NEVER bypassing admission by smuggling `mode="continue"` with client-chosen IDs.
    if auto_resumed:
        mode = "auto_resume"

    device_id = "" if mode == "auto_resume" else str(data.get("device_id") or "").strip()
    if mode != "auto_resume":
        if not device_id or len(device_id) > 256 or any(ord(ch) < 32 for ch in device_id):
            return None, "请先通过 Tab 补全选择目标 @设备名。"

    session_id = "" if mode == "auto_resume" else str(data.get("session_id") or "").strip()
    raw_title = data.get("title")
    title: Optional[str] = None
    if mode == "continue":
        if not session_id or not _SESSION_ID_RE.fullmatch(session_id):
            return None, "续接已有会话需要合法的 session_id，请通过 Tab 补全重新选择会话。"
        if raw_title is not None and (not isinstance(raw_title, str) or raw_title.strip() != ""):
            return None, "续接已有会话不支持 title 字段，请勿在续接时附加标题。"
    elif mode == "auto_resume":
        if raw_title is not None and (not isinstance(raw_title, str) or raw_title.strip() != ""):
            return None, "自动续接已有会话不支持 title 字段。"
    elif mode == "start":
        if session_id:
            return None, "@new:标题 新建会话不允许同时指定 session_id。"
        if raw_title is None and allow_legacy_untitled_start:
            title = None
        else:
            title, title_err = validate_direct_subagent_title(raw_title)
            if title_err:
                return None, title_err

    raw_prompt = data.get("prompt")
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return None, "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。"

    cwd_raw = None if mode == "auto_resume" else data.get("cwd")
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
        "mode": mode,
        "background": background,
        "execution_mode": (
            DIRECT_SUBAGENT_EXECUTION_BACKGROUND
            if background
            else DIRECT_SUBAGENT_EXECUTION_FOREGROUND
        ),
        "prompt": raw_prompt,
    }
    if mode == "auto_resume":
        spec["auto_resumed"] = True
    if device_id:
        spec["device_id"] = device_id
    if mode == "continue":
        spec["session_id"] = session_id
    if mode == "start" and title is not None:
        spec["title"] = title
    if cwd:
        spec["cwd"] = cwd

    if mode != "auto_resume":
        dev_snap = _sanitize_snapshot(data.get("device_name_snapshot"))
        if dev_snap:
            spec["device_name_snapshot"] = dev_snap
        sess_snap = _sanitize_snapshot(data.get("session_title_snapshot"))
        if sess_snap:
            spec["session_title_snapshot"] = sess_snap
    return spec, None


def _consume_leading_hspaces(text: str) -> Tuple[str, str]:
    i = 0
    n = len(text)
    while i < n and text[i] in (" ", "\t"):
        i += 1
    return text[:i], text[i:]


def _consume_single_separator(text: str) -> Tuple[str, str]:
    if text.startswith("\r\n"):
        return "\r\n", text[2:]
    if text and text[0] in (" ", "\t", "\n"):
        return text[0], text[1:]
    return "", text


def parse_plain_text_direct_subagent(
    raw_message: Any,
    *,
    has_attachments: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Detect and strictly parse plain-text ``/codex`` / ``/cc`` / ``/cursor`` / ``/agy``.

    Supported forms (prompt is preserved byte-for-byte after a single separator):
    - ``/codex [--background] @device @new [--background] <prompt>``
    - ``/codex [--background] @device @session_id [--background] <prompt>``
    - ``/codex [--background] [--] <prompt>`` -> ``mode="auto_resume"`` (resolves strictly
      from the immediately preceding turn of the same agent type; never falls back to LLM).

    Returns:
    - ``(None, None)`` if the message does NOT start with one of the 4 commands
      (caller treats it as an ordinary chat message).
    - ``(parsed_draft, None)`` when complete; ``device_selector`` (or ``auto_resume``)
      still needs server-side resolution before dispatch.
    - ``(None, error_message)`` whenever the message starts with one of the 4
      commands but is incomplete or invalid (NEVER falls back to the main LLM).
    """
    text = extract_plain_text_from_raw_message(raw_message)
    cmd = detect_direct_subagent_command(text)
    if cmd is None:
        return None, None
    if has_attachments:
        return None, "直调 Coding Agent 暂不支持附带图片或文件附件，请移除附件后发送。"

    lead = _LEAD_CMD_RE.match(text)
    if not lead:
        return None, f"直调命令 {cmd} 格式不完整。"

    agent_type = DIRECT_SUBAGENT_COMMANDS[cmd]
    after_cmd = lead.group("after")
    if not after_cmd or not after_cmd.strip():
        return (
            None,
            f"直调命令 {cmd} 缺少正文或目标：请输入正文（自动续接上一轮同类会话）或选择 @设备名 与 @会话/@new。",
        )

    # Consume single separator right after /cmd so any extra leading spaces in an
    # auto-resume prompt stay intact unless followed by directive tokens.
    sep0, rem0 = _consume_single_separator(after_cmd)
    if not sep0:
        return None, f"直调命令 {cmd} 格式不完整。"

    background = False
    cursor = rem0

    # Check optional leading --background / --bg flag (only when separated horizontally from /cmd).
    if sep0 in (" ", "\t"):
        _, trimmed_h = _consume_leading_hspaces(cursor)
        tok_m = _LEADING_TOKEN_RE.match(trimmed_h)
        if tok_m and tok_m.group("token").lower() in DIRECT_SUBAGENT_BACKGROUND_FLAGS:
            background = True
            flag_sep = tok_m.group("sep") or ""
            flag_rest = tok_m.group("rest") or ""
            if not flag_sep or not flag_rest.strip():
                return (
                    None,
                    "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                )
            cursor = flag_rest
            sep0 = flag_sep

    # Explicit target mode: begins with @<device> on the same line.
    if sep0 in (" ", "\t"):
        _, trimmed_dev = _consume_leading_hspaces(cursor)
        if trimmed_dev.startswith("@"):
            dev_m = _LEADING_TOKEN_RE.match(trimmed_dev)
            device_raw = dev_m.group("token") if dev_m else ""
            device_token = device_raw[1:] if device_raw.startswith("@") else ""
            dev_sep = dev_m.group("sep") if dev_m else ""
            after_dev = dev_m.group("rest") if dev_m else ""
            if not device_token:
                return (
                    None,
                    f"直调命令 {cmd} 缺少目标设备：请按 Tab 补全选择 @设备名，再选择 @会话 或 @new 并输入正文。",
                )
            if dev_sep not in (" ", "\t") or not after_dev.strip():
                return (
                    None,
                    f"直调命令 {cmd} @{device_token} 缺少目标会话：请按 Tab 补全选择 @会话 或 @new，再输入正文。",
                )
            _, trimmed_sess = _consume_leading_hspaces(after_dev)
            if not trimmed_sess.startswith("@"):
                return (
                    None,
                    f"直调命令 {cmd} @{device_token} 缺少目标会话：请按 Tab 补全选择 @会话 或 @new:预期标题，再输入正文。",
                )
            # Explicit new-session syntax: `@new:<expected title>` (title is REQUIRED!).
            # Bare `@new` without `:<title>` is rejected cleanly — never fabricates a title.
            if trimmed_sess[:5].lower() == "@new:":
                after_colon = trimmed_sess[5:]
                nl_pos = -1
                nl_len = 0
                for idx_c, ch_c in enumerate(after_colon):
                    if ch_c == "\n":
                        nl_pos = idx_c
                        nl_len = 1
                        break
                    if ch_c == "\r":
                        nl_pos = idx_c
                        nl_len = 2 if idx_c + 1 < len(after_colon) and after_colon[idx_c + 1] == "\n" else 1
                        break
                if nl_pos >= 0:
                    # Rule 1 (preferred, matches pill serialization & displayMessage):
                    # `@new:<title with optional spaces>\n<verbatim prompt>`
                    title_raw = after_colon[:nl_pos]
                    raw_prompt = after_colon[nl_pos + nl_len :]
                    title_clean, title_err = validate_direct_subagent_title(title_raw)
                    if title_err or title_clean is None:
                        return None, title_err
                    if not raw_prompt.strip():
                        return (
                            None,
                            "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                        )
                    return {
                        "version": 1,
                        "command": cmd,
                        "agent_type": agent_type,
                        "device_selector": device_token,
                        "mode": "start",
                        "title": title_clean,
                        "background": background,
                        "execution_mode": (
                            DIRECT_SUBAGENT_EXECUTION_BACKGROUND
                            if background
                            else DIRECT_SUBAGENT_EXECUTION_FOREGROUND
                        ),
                        "prompt": raw_prompt,
                    }, None

                # Single line (no newline):
                # Rule 2: explicit ` -- ` delimiter supports spaces in title on one line:
                # `@new:<title with spaces> -- <verbatim prompt>`
                dd_m = _SINGLE_LINE_NEW_TITLE_ESCAPE_RE.search(after_colon)
                if dd_m:
                    title_raw = after_colon[: dd_m.start()]
                    raw_prompt = dd_m.group("rest") or ""
                    title_clean, title_err = validate_direct_subagent_title(title_raw)
                    if title_err or title_clean is None:
                        return None, title_err
                    if not raw_prompt.strip():
                        return (
                            None,
                            "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                        )
                    return {
                        "version": 1,
                        "command": cmd,
                        "agent_type": agent_type,
                        "device_selector": device_token,
                        "mode": "start",
                        "title": title_clean,
                        "background": background,
                        "execution_mode": (
                            DIRECT_SUBAGENT_EXECUTION_BACKGROUND
                            if background
                            else DIRECT_SUBAGENT_EXECUTION_FOREGROUND
                        ),
                        "prompt": raw_prompt,
                    }, None

                # Rule 3: single-token title on one line (`@new:<title> [--background] [--] <prompt>`).
                if not after_colon or after_colon[0] in (" ", "\t"):
                    return None, "新建会话必须填写预期标题（格式：@new:预期标题）。"
                nt_m = _LEADING_TOKEN_RE.match(after_colon)
                title_raw = nt_m.group("token") if nt_m else ""
                sess_sep = nt_m.group("sep") if nt_m else ""
                raw_prompt = nt_m.group("rest") if nt_m else ""
                title_clean, title_err = validate_direct_subagent_title(title_raw)
                if title_err or title_clean is None:
                    return None, title_err
                if sess_sep in (" ", "\t"):
                    _, trimmed_after_sess = _consume_leading_hspaces(raw_prompt)
                    post_m = _LEADING_TOKEN_RE.match(trimmed_after_sess)
                    if post_m:
                        post_tok = post_m.group("token")
                        post_tok_lower = post_tok.lower()
                        if post_tok == "--":
                            post_sep = post_m.group("sep") or ""
                            post_rest = post_m.group("rest") or ""
                            if not post_sep or not post_rest.strip():
                                return (
                                    None,
                                    "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                                )
                            raw_prompt = post_rest
                            sess_sep = post_sep
                        elif not background and post_tok_lower in DIRECT_SUBAGENT_BACKGROUND_FLAGS:
                            background = True
                            post_sep = post_m.group("sep") or ""
                            post_rest = post_m.group("rest") or ""
                            if not post_sep or not post_rest.strip():
                                return (
                                    None,
                                    "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                                )
                            raw_prompt = post_rest
                            sess_sep = post_sep
                            if sess_sep in (" ", "\t"):
                                _, after_bg_trim = _consume_leading_hspaces(raw_prompt)
                                esc2_m = _LEADING_TOKEN_RE.match(after_bg_trim)
                                if esc2_m and esc2_m.group("token") == "--":
                                    esc2_sep = esc2_m.group("sep") or ""
                                    esc2_rest = esc2_m.group("rest") or ""
                                    if not esc2_sep or not esc2_rest.strip():
                                        return (
                                            None,
                                            "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                                        )
                                    raw_prompt = esc2_rest
                                    sess_sep = esc2_sep
                if not sess_sep or not raw_prompt.strip():
                    return (
                        None,
                        "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                    )
                return {
                    "version": 1,
                    "command": cmd,
                    "agent_type": agent_type,
                    "device_selector": device_token,
                    "mode": "start",
                    "title": title_clean,
                    "background": background,
                    "execution_mode": (
                        DIRECT_SUBAGENT_EXECUTION_BACKGROUND
                        if background
                        else DIRECT_SUBAGENT_EXECUTION_FOREGROUND
                    ),
                    "prompt": raw_prompt,
                }, None

            sess_m = _LEADING_TOKEN_RE.match(trimmed_sess)
            sess_raw = sess_m.group("token") if sess_m else ""
            session_token = sess_raw[1:] if sess_raw.startswith("@") else ""
            sess_sep = sess_m.group("sep") if sess_m else ""
            raw_prompt = sess_m.group("rest") if sess_m else ""
            if not session_token:
                return (
                    None,
                    f"直调命令 {cmd} @{device_token} 缺少目标会话：请按 Tab 补全选择 @会话 或 @new:预期标题，再输入正文。",
                )
            if session_token.lower() == "new":
                return (
                    None,
                    "新建会话必须填写预期标题（格式：@new:预期标题）。",
                )
            if not _SESSION_ID_RE.fullmatch(session_token):
                return (
                    None,
                    f"会话标识 @{session_token} 格式非法：请按 Tab 补全选择该设备上的具体会话或 @new:预期标题。",
                )
            # Optional `--background` / `--bg` and/or `--` end-of-options sentinel right after `@session`.
            if sess_sep in (" ", "\t"):
                _, trimmed_after_sess = _consume_leading_hspaces(raw_prompt)
                post_m = _LEADING_TOKEN_RE.match(trimmed_after_sess)
                if post_m:
                    post_tok = post_m.group("token")
                    post_tok_lower = post_tok.lower()
                    if post_tok == "--":
                        post_sep = post_m.group("sep") or ""
                        post_rest = post_m.group("rest") or ""
                        if not post_sep or not post_rest.strip():
                            return (
                                None,
                                "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                            )
                        raw_prompt = post_rest
                        sess_sep = post_sep
                    elif not background and post_tok_lower in DIRECT_SUBAGENT_BACKGROUND_FLAGS:
                        background = True
                        post_sep = post_m.group("sep") or ""
                        post_rest = post_m.group("rest") or ""
                        if not post_sep or not post_rest.strip():
                            return (
                                None,
                                "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                            )
                        raw_prompt = post_rest
                        sess_sep = post_sep
                        if sess_sep in (" ", "\t"):
                            _, after_bg_trim = _consume_leading_hspaces(raw_prompt)
                            esc2_m = _LEADING_TOKEN_RE.match(after_bg_trim)
                            if esc2_m and esc2_m.group("token") == "--":
                                esc2_sep = esc2_m.group("sep") or ""
                                esc2_rest = esc2_m.group("rest") or ""
                                if not esc2_sep or not esc2_rest.strip():
                                    return (
                                        None,
                                        "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                                    )
                                raw_prompt = esc2_rest
                                sess_sep = esc2_sep

            if not sess_sep or not isinstance(raw_prompt, str) or not raw_prompt.strip():
                return (
                    None,
                    "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
                )

            draft: Dict[str, Any] = {
                "version": 1,
                "command": cmd,
                "agent_type": agent_type,
                "device_selector": device_token,
                "mode": "continue",
                "session_id": session_token,
                "background": background,
                "execution_mode": (
                    DIRECT_SUBAGENT_EXECUTION_BACKGROUND
                    if background
                    else DIRECT_SUBAGENT_EXECUTION_FOREGROUND
                ),
                "prompt": raw_prompt,
            }
            return draft, None

    # Auto-resume mode: `/codex [--background] [--] <prompt>`
    prompt_body = cursor
    if sep0 in (" ", "\t"):
        # Optional standard `--` end-of-options delimiter so prompts starting with `@` or `--background`
        # can still use auto-resume without being parsed as directive tokens.
        esc_m = _LEADING_TOKEN_RE.match(prompt_body)
        if esc_m and esc_m.group("token") == "--" and esc_m.group("sep"):
            prompt_body = esc_m.group("rest") or ""

    if not prompt_body.strip():
        return (
            None,
            "正文不能为空：请补充要直接发送给 Coding Agent 的原始指令。",
        )

    return {
        "version": 1,
        "command": cmd,
        "agent_type": agent_type,
        "mode": "auto_resume",
        "background": background,
        "execution_mode": (
            DIRECT_SUBAGENT_EXECUTION_BACKGROUND
            if background
            else DIRECT_SUBAGENT_EXECUTION_FOREGROUND
        ),
        "prompt": prompt_body,
    }, None


def _parse_json_object(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return cast(Dict[str, Any], raw)
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return cast(Dict[str, Any], parsed)
            except (ValueError, TypeError):
                return None
    return None


def is_direct_subagent_turn_boundary(msg: Dict[str, Any]) -> bool:
    """Canonical standalone turn boundary aligned with ``_is_standalone_user_turn`` and
    ``FlopsSession.rewind_to_reply`` / Web ``rawMessagesToLocal`` / Mobile ``regenerateRequest``:

    - Standalone user turn: ``role == "user"``, not ``isMeta``, not ``kind == "task_event"``,
      and ``arrival != "injection"`` (mid-turn user injections stay inside the active turn).
    - Standalone non-injection background event turn: ``kind == "task_event"`` (or local
      ``role == "task_event"``) with ``arrival != "injection"`` (e.g. ``arrival == "trigger"``).
    """
    role = msg.get("role")
    arrival = msg.get("arrival")
    if arrival == "injection":
        return False
    if role == "task_event" or (role == "user" and msg.get("kind") == "task_event"):
        return True
    if role == "user" and not msg.get("isMeta"):
        return True
    return False


def _is_subagent_done_event_msg(msg: Dict[str, Any]) -> bool:
    """True when ``msg`` is ANY ``subagent_done`` task_event message (trigger or mid-turn injection)."""
    role = msg.get("role")
    if not (role == "task_event" or (role == "user" and msg.get("kind") == "task_event")):
        return False
    te = msg.get("task_event")
    if not isinstance(te, dict):
        return False
    return str(cast(Dict[str, Any], te).get("kind") or "").strip().lower() == "subagent_done"


def _is_subagent_done_trigger_boundary(msg: Dict[str, Any]) -> bool:
    """True when ``msg`` is a standalone (non-injection) ``subagent_done`` task_event turn boundary."""
    if msg.get("arrival") == "injection":
        return False
    return _is_subagent_done_event_msg(msg)


def _subagent_done_wake_polarity(msg: Dict[str, Any]) -> bool:
    """True for waking ``subagent_done`` notifications; False for explicit ``wake=False`` quiet notices."""
    te = msg.get("task_event")
    if not isinstance(te, dict):
        return True
    return cast(Dict[str, Any], te).get("wake") is not False


def _is_subagent_done_failed_or_unconfirmed(te: Dict[str, Any]) -> bool:
    """Fail-closed check for ``subagent_done`` notifications: reject failed, partial, interrupted,
    undelivered, delivery-unknown, or session-not-found outcomes (including encrypted rows where
    ``terminal_error`` was stripped from ``task_event`` while ``agent_ok=False``/``status='failed'`` remain)."""
    done_status = str(te.get("status") or "").strip().lower()
    exec_status = str(te.get("execution_status") or "").strip().lower()
    result_state = str(te.get("result_state") or "").strip().lower()
    if (
        te.get("agent_ok") is False
        or te.get("ok") is False
        or done_status in ("failed", "error", "errored", "cancelled", "canceled", "aborted", "interrupted", "partial", "unknown", "superseded")
        or exec_status in ("failed", "error", "interrupted", "cancelled", "canceled", "partial", "unknown", "superseded")
        or result_state == "receipt_unknown"
    ):
        return True
    delivery_raw = te.get("delivery")
    delivery_status = (
        str(cast(Dict[str, Any], delivery_raw).get("status") or "").strip().lower()
        if isinstance(delivery_raw, dict)
        else ""
    )
    if delivery_status in ("not_delivered", "unknown", "failed", "rejected"):
        return True
    term_err_raw = te.get("terminal_error")
    term_err_code = (
        str(cast(Dict[str, Any], term_err_raw).get("code") or "").strip().lower()
        if isinstance(term_err_raw, dict)
        else ""
    )
    err_code = str(te.get("error_code") or term_err_code or "").strip().lower()
    if err_code and (
        err_code == "session_not_found"
        or err_code.endswith("_session_not_found")
        or te.get("agent_ok") is not True
    ):
        return True
    return False


def extract_previous_turn_direct_subagent_target(
    messages: Sequence[Dict[str, Any]],
    agent_type: str,
) -> Dict[str, Any]:
    """Inspect STRICTLY the immediately preceding standalone turn to locate a resumable
    same-agent Coding Agent session.

    Invariants:
    - Never scans older turns prior to the latest standalone turn boundary (user turn or
      non-injection ``task_event`` trigger turn).
    - When the immediately preceding standalone turn boundary is a ``subagent_done``
      completion notification (or contiguous batch of ``subagent_done`` trigger notifications),
      its authoritative ``(device_id, session_id)`` is accepted ONLY for the matching
      ``subagent_kind == agent_type`` (never crosses ordinary turns or non-``subagent_done``
      events, never fabricates missing ``device_id``/``session_id``, and refuses ambiguous
      multi-session batches).
    - Mid-turn ``arrival == "injection"`` user messages remain part of the same turn
      (matching ``FlopsSession.is_user_turn`` and Web/Desktop ``rawMessagesToLocal``).
    - Never guesses session/device from free-form text; relies solely on structured
      ``subagent_start`` / ``subagent_continue`` tool calls & tool result JSON or
      structured ``subagent_done`` task_event metadata.
    - Never mistakes a different ``agent_type`` (e.g. ``claude`` for ``codex``).
    - Rejects undelivered failed calls (``delivery.status == "not_delivered"``) for BOTH
      ``subagent_start`` / ``subagent_continue`` and ``subagent_done``.
    - Refuses ambiguous turns where multiple distinct sessions of ``agent_type`` ran.
    """
    target_agent = str(agent_type or "").strip().lower()
    if target_agent not in DIRECT_SUBAGENT_SUPPORTED_AGENTS:
        return {"ok": False, "code": "unsupported_agent", "reason": f"不支持的 Coding Agent 类型：{target_agent}"}

    if not messages:
        return {"ok": False, "code": "no_previous_turn_session", "reason": "当前对话尚无上一轮记录。"}

    # Locate the immediately preceding standalone turn boundary (standalone user OR non-injection task_event).
    last_turn_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if not isinstance(msg, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
            continue
        if is_direct_subagent_turn_boundary(msg):
            last_turn_idx = i
            break

    if last_turn_idx < 0:
        return {"ok": False, "code": "no_previous_turn_session", "reason": "当前对话尚无上一轮记录。"}

    # If the latest turn boundary is a standalone `subagent_done` trigger notification,
    # include any immediately contiguous `subagent_done` trigger notifications that share
    # the SAME wake polarity (do NOT merge an earlier `wake=False` quiet notice into a
    # subsequent waking notification that triggered the assistant reply).
    if _is_subagent_done_trigger_boundary(messages[last_turn_idx]):
        latest_wake = _subagent_done_wake_polarity(messages[last_turn_idx])
        while last_turn_idx > 0:
            prev_m = messages[last_turn_idx - 1]
            if (
                isinstance(prev_m, dict)  # pyright: ignore[reportUnnecessaryIsInstance]
                and _is_subagent_done_trigger_boundary(prev_m)
                and _subagent_done_wake_polarity(prev_m) == latest_wake
            ):
                last_turn_idx -= 1
            else:
                break

    turn_msgs = [m for m in messages[last_turn_idx:] if isinstance(m, dict)]  # pyright: ignore[reportUnnecessaryIsInstance]

    # Map tool_call_id -> parsed tool result dict within this turn only.
    tool_results_by_id: Dict[str, Dict[str, Any]] = {}
    for m in turn_msgs:
        if m.get("role") != "tool":
            continue
        tcid = str(m.get("tool_call_id") or "").strip()
        if not tcid:
            continue
        parsed_res = _parse_json_object(m.get("content"))
        if parsed_res is not None:
            tool_results_by_id[tcid] = parsed_res

    # Optional structured metadata on the previous user turn itself (for device_name_snapshot / cwd fallback
    # ONLY when paired with a real tool call in the same turn).
    prev_user_meta_raw = turn_msgs[0].get("metadata") if turn_msgs else None
    prev_direct_meta: Optional[Dict[str, Any]] = None
    if isinstance(prev_user_meta_raw, dict):
        dm = cast(Dict[str, Any], prev_user_meta_raw).get(DIRECT_SUBAGENT_METADATA_KEY)
        if isinstance(dm, dict):
            prev_direct_meta = cast(Dict[str, Any], dm)

    other_agents: List[str] = []
    same_agent_attempted = False
    incomplete_done_sids: List[str] = []
    candidates_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}

    # 1) Inspect ALL `subagent_done` notifications within this turn (both leading trigger
    #    notifications and mid-turn `arrival == "injection"` notifications) so multi-target
    #    completions interleaved during an active turn are reliably detected as ambiguous.
    for m in turn_msgs:
        if not _is_subagent_done_event_msg(m):
            continue
        te = cast(Dict[str, Any], m.get("task_event"))
        done_agent = str(te.get("subagent_kind") or "").strip().lower()
        if not done_agent:
            continue
        if done_agent != target_agent:
            if done_agent not in other_agents:
                other_agents.append(done_agent)
            continue
        same_agent_attempted = True
        if _is_subagent_done_failed_or_unconfirmed(te):
            continue
        sid = str(te.get("session_id") or "").strip()
        dev_id = str(te.get("device_id") or "").strip()
        if not sid or not _SESSION_ID_RE.fullmatch(sid) or not dev_id:
            incomplete_done_sids.append(sid)
            continue
        dev_name = _sanitize_snapshot(te.get("device_name"))
        title = _sanitize_snapshot(te.get("title"))
        key = (dev_id, sid)
        existing = candidates_by_key.get(key)
        if existing is None:
            candidates_by_key[key] = {
                "device_id": dev_id,
                "session_id": sid,
                "cwd": "",
                "device_name_snapshot": dev_name,
                "session_title_snapshot": title,
            }
        else:
            if dev_name and not existing.get("device_name_snapshot"):
                existing["device_name_snapshot"] = dev_name
            if title and not existing.get("session_title_snapshot"):
                existing["session_title_snapshot"] = title

    for m in turn_msgs:
        if m.get("role") != "assistant":
            continue
        tcs = m.get("tool_calls")
        if not isinstance(tcs, list):
            continue
        for tc_raw in cast(List[Any], tcs):
            if not isinstance(tc_raw, dict):
                continue
            tc = cast(Dict[str, Any], tc_raw)
            fn_raw = tc.get("function")
            if not isinstance(fn_raw, dict):
                continue
            fn = cast(Dict[str, Any], fn_raw)
            fn_name = str(fn.get("name") or "").strip()
            if fn_name not in ("subagent_start", "subagent_continue"):
                continue
            args_obj = _parse_json_object(fn.get("arguments")) or {}
            tcid = str(tc.get("id") or "").strip()
            res_obj = tool_results_by_id.get(tcid)

            call_agent = str(
                args_obj.get("agent_type")
                or (res_obj or {}).get("agent_type")
                or ""
            ).strip().lower()
            if not call_agent:
                continue
            if call_agent != target_agent:
                if call_agent not in other_agents:
                    other_agents.append(call_agent)
                continue

            same_agent_attempted = True
            # Reject undelivered failed calls for BOTH subagent_start AND subagent_continue
            # (e.g., offline device, session_not_found, rejected delivery).
            if res_obj is not None:
                res_failed = res_obj.get("success") is False or res_obj.get("ok") is False
                delivery_raw = res_obj.get("delivery")
                delivery_status = (
                    str(cast(Dict[str, Any], delivery_raw).get("status") or "").strip().lower()
                    if isinstance(delivery_raw, dict)
                    else ""
                )
                err_code = str(res_obj.get("error_code") or "").strip().lower()
                err_text = str(res_obj.get("error") or "").strip().lower()
                if res_failed and (
                    delivery_status == "not_delivered"
                    or err_code == "session_not_found"
                    or err_text == "session_not_found"
                ):
                    continue
            sid = str(
                (res_obj or {}).get("session_id")
                or (args_obj.get("session_id") if fn_name == "subagent_continue" else "")
                or ""
            ).strip()
            if not sid or not _SESSION_ID_RE.fullmatch(sid):
                continue
            # For failed subagent_start with no confirmed session_id in result, skip.
            if res_obj is not None and (res_obj.get("success") is False or res_obj.get("ok") is False):
                if fn_name == "subagent_start" and not str(res_obj.get("session_id") or "").strip():
                    continue

            dev_id = str(
                (res_obj or {}).get("device_id")
                or (res_obj or {}).get("executor_device_id")
                or args_obj.get("device_id")
                or (
                    prev_direct_meta.get("device_id")
                    if prev_direct_meta and str(prev_direct_meta.get("agent_type") or "").strip().lower() == target_agent
                    else ""
                )
                or ""
            ).strip()
            if not dev_id:
                continue

            cwd = str(
                (res_obj or {}).get("cwd")
                or args_obj.get("cwd")
                or (
                    prev_direct_meta.get("cwd")
                    if prev_direct_meta
                    and str(prev_direct_meta.get("device_id") or "").strip() == dev_id
                    and (
                        not prev_direct_meta.get("session_id")
                        or str(prev_direct_meta.get("session_id") or "").strip() == sid
                    )
                    else ""
                )
                or ""
            ).strip()
            dev_name = _sanitize_snapshot(
                (res_obj or {}).get("device_name")
                or (res_obj or {}).get("executor_device_name")
                or (
                    prev_direct_meta.get("device_name_snapshot")
                    if prev_direct_meta and str(prev_direct_meta.get("device_id") or "").strip() == dev_id
                    else None
                )
            )
            title = _sanitize_snapshot(
                (res_obj or {}).get("title")
                or args_obj.get("update_title")
                or args_obj.get("title")
                or (
                    prev_direct_meta.get("session_title_snapshot")
                    if prev_direct_meta and str(prev_direct_meta.get("session_id") or "").strip() == sid
                    else None
                )
            )
            key = (dev_id, sid)
            existing = candidates_by_key.get(key)
            if existing is None:
                candidates_by_key[key] = {
                    "device_id": dev_id,
                    "session_id": sid,
                    "cwd": cwd,
                    "device_name_snapshot": dev_name,
                    "session_title_snapshot": title,
                }
            else:
                if cwd and not existing.get("cwd"):
                    existing["cwd"] = cwd
                if dev_name and not existing.get("device_name_snapshot"):
                    existing["device_name_snapshot"] = dev_name
                if title and not existing.get("session_title_snapshot"):
                    existing["session_title_snapshot"] = title

    resolved_sids = {k[1] for k in candidates_by_key}
    has_unresolved_other_done = any((not s) or (s not in resolved_sids) for s in incomplete_done_sids)
    if len(candidates_by_key) == 1 and not has_unresolved_other_done:
        only = next(iter(candidates_by_key.values()))
        return {"ok": True, **only}

    if len(candidates_by_key) > 1 or (len(candidates_by_key) >= 1 and has_unresolved_other_done):
        return {
            "ok": False,
            "code": "previous_turn_ambiguous",
            "reason": f"上一轮同时涉及多个 {target_agent} 会话，无法自动判断续接哪一个，请明确选择 @设备 与 @会话。",
            "candidates": list(candidates_by_key.values()),
        }

    if same_agent_attempted:
        return {
            "ok": False,
            "code": "previous_turn_no_session_id",
            "reason": f"上一轮调用 {target_agent} 未产生可续接的会话或设备定位信息，请手动选择 @设备 与 @会话/@new。",
        }

    if other_agents:
        others = "、".join(other_agents)
        return {
            "ok": False,
            "code": "previous_turn_wrong_agent",
            "reason": f"上一轮调用的是 {others} 而非 {target_agent}，不能自动跨类型续接，请选择 @设备 与 @会话/@new。",
            "other_agents": other_agents,
        }

    return {
        "ok": False,
        "code": "no_previous_turn_session",
        "reason": f"上一轮未调用 {target_agent}，无法自动续接，请选择目标 @设备 与 @会话/@new。",
    }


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
    background: bool = False,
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
            "execution_mode": (
                DIRECT_SUBAGENT_EXECUTION_BACKGROUND
                if background
                else DIRECT_SUBAGENT_EXECUTION_FOREGROUND
            ),
        },
    }


def build_direct_subagent_tool_call(
    spec: Dict[str, Any],
    *,
    client_msg_id: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Build clean canonical ``(function_name, arguments)`` for ``subagent_start`` or ``subagent_continue``.

    Default execution is FOREGROUND (``track="sync"``) so users get live foreground
    progress, interactive blocking/cancellation, and a real terminal receipt. Only an
    explicit ``--background`` flag (``spec["background"] is True``) selects async
    ``track="notify"``.

    Note: Internal runtime-only flags (``__wake_on_done``, ``__direct_subagent_allow_untitled``)
    are NOT stored in canonical history; ``FlopsRunner.execute_tool`` attaches them at dispatch
    time solely for calls carrying ``DIRECT_SUBAGENT_CALL_ID_SUFFIX``.
    """
    mode = str(spec.get("mode") or "").strip().lower()
    agent_type = str(spec.get("agent_type") or "").strip().lower()
    device_id = str(spec.get("device_id") or "").strip()
    prompt = str(spec.get("prompt") or "")
    cwd = str(spec.get("cwd") or "").strip()
    is_bg = spec.get("background") is True or (
        str(spec.get("execution_mode") or "").strip().lower() == DIRECT_SUBAGENT_EXECUTION_BACKGROUND
    )
    track = "notify" if is_bg else "sync"

    args: Dict[str, Any] = {
        "agent_type": agent_type,
        "device_id": device_id,
        "track": track,
        "prompt": prompt,
    }
    if cwd:
        args["cwd"] = cwd
    if client_msg_id:
        args["message_id"] = f"direct:{client_msg_id}"[:256]

    if mode == "continue":
        args["session_id"] = str(spec.get("session_id") or "").strip()
        return "subagent_continue", args

    # Pass user-supplied `@new:<title>` verbatim to `subagent_start` (never fabricate from prompt).
    start_title = spec.get("title")
    if isinstance(start_title, str) and start_title.strip():
        args["title"] = start_title.strip()
    return "subagent_start", args
