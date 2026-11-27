"""Conversation-bound ciphertext for failed compaction diagnostics."""
from __future__ import annotations

import base64
import json
from typing import TypedDict, cast

from flops_agent.crypto.aes import KEY_LEN, aes_gcm_decrypt, aes_gcm_encrypt


class RejectedSummaryCiphertext(TypedDict):
    encoding: str
    user_id: str
    conv_id: str
    ciphertext_b64: str


class RejectedSummaryFormatError(ValueError):
    """A fixed diagnostic input error safe to display without input values."""


_ENCODING = "flops-compaction-summary:aes256gcm-kconv:v1"


def _aad(user_id: str, conv_id: str, task_id: str, request_id: str, code: str) -> bytes:
    return json.dumps([_ENCODING, user_id, conv_id, task_id, request_id, code],
                      ensure_ascii=True, separators=(",", ":")).encode("ascii")


def encrypt_rejected_summary(summary: str, key: bytes, *, user_id: str, conv_id: str,
                             task_id: str, request_id: str, code: str) -> RejectedSummaryCiphertext:
    raw = aes_gcm_encrypt(summary.encode("utf-8"), key, aad=_aad(user_id, conv_id, task_id, request_id, code))
    return {"encoding": _ENCODING, "user_id": user_id, "conv_id": conv_id,
            "ciphertext_b64": base64.b64encode(raw).decode("ascii")}


def decrypt_rejected_summary(report: dict[str, object], bundle: dict[str, object]) -> str:
    """Recover one candidate with the exact owner, conversation and key in its diagnostic bundle."""
    raw_capture = report.get("failed_summary_ciphertext")
    if not isinstance(raw_capture, dict):
        raise RejectedSummaryFormatError("No supported failed-summary ciphertext")
    capture = cast(dict[str, object], raw_capture)
    if capture.get("encoding") != _ENCODING:
        raise RejectedSummaryFormatError("No supported failed-summary ciphertext")
    user, conv = bundle.get("user_id"), bundle.get("conv_id")
    if not isinstance(user, str) or not user or not isinstance(conv, str) or not conv:
        raise RejectedSummaryFormatError("Diagnostic bundle has no conversation identity")
    if capture.get("user_id") != user or capture.get("conv_id") != conv:
        raise RejectedSummaryFormatError("Diagnostic bundle belongs to another conversation")
    key_b64 = bundle.get("k_conv_b64")
    if not isinstance(key_b64, str) or not key_b64:
        raise RejectedSummaryFormatError("Diagnostic bundle has no K_conv")
    key = base64.b64decode(key_b64, validate=True)
    if len(key) != KEY_LEN:
        raise RejectedSummaryFormatError("Invalid K_conv length")
    task, request, code = report.get("task_id"), report.get("request_id"), report.get("code")
    encoded = capture.get("ciphertext_b64")
    if not isinstance(task, str) or not isinstance(request, str) or not isinstance(code, str) or not isinstance(encoded, str):
        raise RejectedSummaryFormatError("Malformed failed-summary ciphertext")
    raw = base64.b64decode(encoded, validate=True)
    return aes_gcm_decrypt(raw, key, aad=_aad(user, conv, task, request, code)).decode("utf-8")
