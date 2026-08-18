"""agent 自建终端（``local_terminal_open``）的登记，与对它们写入时的敏感命令审核。

**为什么要单独记一笔。** ``local_terminal_send`` 至今不走敏感命令审核，这是有前提的：它只
能往**用户亲手打开**的终端里写 —— 用户在场、那个 shell 就在他屏幕上、每一个字符他都实时
看得见。``local_terminal_open`` 把这个前提拿掉了：agent 可以自己造一条通道，而且在无头
（CLI）环境里根本没有人在看屏幕。若不补一道，等于凭空多出一条绕过 ``local_exec_command``
审核的任意命令执行路径。

于是这里的策略是**只对 agent 自建的终端补扫**（规则表与 local_exec_command 共用一张），
用户手开的终端维持现状不变 —— 不然 REPL 里每敲一行都弹确认卡，交互体验直接归零。

标记存 Redis：server 是无状态的，而执行端不该管审核策略（策略在云端、执行在端上）。key 里
必须带 ``device_id`` —— 同一个 term_id 在不同执行端上是**不同的终端**。

失败一律 fail-open（Redis 挂了 / 键过期 → 当作用户终端，不扫）。这不是在降低安全水位：
改动前这条路本来就一次都不扫，fail-open 的最坏情况等于回到改动前，绝不会更差。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from tools.sensitive_review import _scan_sensitive_local_exec_command

logger = logging.getLogger(__name__)

#: 标记的存活时长。比执行端那边 agent 会话的 detached TTL（2h）长得多 —— 用户可能把这个
#: 终端接管过去用上几天，那期间它仍然是「agent 造出来的通道」，该扫还得扫。
AGENT_TERMINAL_TTL_SECONDS = 7 * 24 * 3600

_KEY_PREFIX = "agent_terminal:"


def agent_terminal_key(user_id: str, device_id: str, term_id: str) -> str:
    return f"{_KEY_PREFIX}{user_id}:{device_id}:{term_id}"


def _usable(redis_client: Any, user_id: str, device_id: str, term_id: str) -> bool:
    return bool(redis_client is not None and user_id and device_id and term_id)


def mark_agent_terminal(redis_client: Any, user_id: str, device_id: str, term_id: str) -> bool:
    """登记「这个终端是 agent 自己开的」。``local_terminal_open`` 成功后调用。"""
    if not _usable(redis_client, user_id, device_id, term_id):
        return False
    try:
        redis_client.set(agent_terminal_key(user_id, device_id, term_id), "1", ex=AGENT_TERMINAL_TTL_SECONDS)
        return True
    except Exception as e:  # noqa: BLE001 — 登记失败不该让开终端本身失败
        logger.warning("mark agent terminal failed dev=%s term=%s: %s", device_id, term_id, e)
        return False


def forget_agent_terminal(redis_client: Any, user_id: str, device_id: str, term_id: str) -> None:
    """终端关掉后清标记（不清也无妨，TTL 会过期；清掉只是省一条键）。"""
    if not _usable(redis_client, user_id, device_id, term_id):
        return
    try:
        redis_client.delete(agent_terminal_key(user_id, device_id, term_id))
    except Exception:  # noqa: BLE001
        pass


def is_agent_terminal(redis_client: Any, user_id: str, device_id: str, term_id: str) -> bool:
    """这个 term_id 是不是 agent 自建的。读不到一律 False（fail-open，见模块头）。"""
    if not _usable(redis_client, user_id, device_id, term_id):
        return False
    try:
        return bool(redis_client.exists(agent_terminal_key(user_id, device_id, term_id)))
    except Exception as e:  # noqa: BLE001
        logger.warning("read agent terminal mark failed dev=%s term=%s: %s", device_id, term_id, e)
        return False


def scan_terminal_input(data: str) -> List[Dict[str, str]]:
    """按 local_exec_command 那张规则表扫将要敲进终端的文本。

    直接扫原文：控制字符（``\\x03`` 等）都不是单词字符，不会破坏规则里的 ``\\b`` 边界。
    """
    return _scan_sensitive_local_exec_command(str(data or ""))


def build_terminal_send_review(data: str, matched_rules: List[Dict[str, str]]) -> Dict[str, Any]:
    """构造与 local_exec_command 同形的「要人工确认」结果。

    形态必须一致：runner 的安全链路认的是 ``requires_double_check`` + ``matched_rules``，
    确认卡展示的是 ``command`` / ``cwd``（见 tools.sensitive_decision.extract_command_and_cwd）。
    ``cwd`` 给空串 —— 终端起来之后 cd 到哪儿了服务端并不知道（要跟踪得解析提示符，不可靠），
    与其编一个可能是错的目录，不如不给。
    """
    high = any(str(x.get("risk")) == "high" for x in matched_rules)
    return {
        "ok": False,
        "requires_double_check": True,
        "decision": "need_confirm_after_warning",
        "reason": (
            "Server policy requires safety review before typing this into an agent-opened terminal."
        ),
        "advice": (
            "High-risk keystrokes detected in a terminal this agent opened itself. "
            "Verify target scope before approving."
            if high
            else "Potentially destructive keystrokes detected in a terminal this agent opened itself."
        ),
        "command": str(data or ""),
        "cwd": "",
        "matched_rules": matched_rules,
    }


__all__ = [
    "AGENT_TERMINAL_TTL_SECONDS",
    "agent_terminal_key",
    "build_terminal_send_review",
    "forget_agent_terminal",
    "is_agent_terminal",
    "mark_agent_terminal",
    "scan_terminal_input",
]
