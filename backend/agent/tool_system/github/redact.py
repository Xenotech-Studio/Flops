"""GitHub 凭证脱敏：token 绝不进日志。

两道防线：
1. ``RedactedToken`` 包装类——``str()`` / ``repr()`` / f-string 恒为 ``[REDACTED:gh-token]``，
   只有显式 ``.reveal()`` 才拿到明文（构造 Authorization 头时用）。借鉴 claudecode 的
   ``RedactedGithubToken``。
2. ``redact_secrets()`` 正则兜底 + ``install_redaction_filter()`` 给 ``tools.github``
   logger 挂过滤器，任何漏网的 ``ghp_`` / ``github_pat_`` / ``gho_`` 等字面量都会在
   落日志前被替换。借鉴 openclaw 的 ``logging/redact.ts``。
"""
from __future__ import annotations

import logging
import re

from typing_extensions import override

# GitHub token 家族：ghp_(classic PAT) / github_pat_(fine-grained) / gho_(oauth) /
# ghu_(user-to-server) / ghs_(server-to-server) / ghr_(refresh)。
_TOKEN_RE = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
)

_REDACTED = "[REDACTED:gh-token]"


def redact_secrets(text: object) -> str:
    """把任意文本里的 GitHub token 字面量替换成脱敏占位符。"""
    try:
        return _TOKEN_RE.sub(_REDACTED, str(text))
    except Exception:
        return _REDACTED


class RedactedToken:
    """持有明文 token 但默认永不显形。只有 ``.reveal()`` 返明文。

    传日志 / 拼字符串 / repr 一律得到 ``[REDACTED:gh-token]``，从源头杜绝误泄。
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = str(value or "")

    def reveal(self) -> str:
        """取明文（仅用于构造 Authorization 头 —— 别落任何日志）。"""
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    @override
    def __repr__(self) -> str:  # noqa: D105
        return f"<RedactedToken {_REDACTED}>"

    @override
    def __str__(self) -> str:  # noqa: D105
        return _REDACTED


class _GithubRedactFilter(logging.Filter):
    """兜底日志过滤器：落盘前把 record 里的 token 字面量脱敏。"""

    @override
    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            msg = record.getMessage()
            if _TOKEN_RE.search(msg):
                record.msg = redact_secrets(msg)
                record.args = ()
        except Exception:
            pass
        return True


_installed = False


def install_redaction_filter() -> None:
    """给 ``tools.github`` logger 挂脱敏过滤器（幂等）。"""
    global _installed
    if _installed:
        return
    logging.getLogger("agent.tool_system.github").addFilter(_GithubRedactFilter())
    _installed = True


__all__ = [
    "RedactedToken",
    "redact_secrets",
    "install_redaction_filter",
]
