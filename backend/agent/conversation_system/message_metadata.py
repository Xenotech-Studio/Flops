"""消息 metadata 的模型/估算/管理导出公共投影；内容 sidecar 及密文不进入系统行。"""

from __future__ import annotations

from typing import Any, Dict

from .message_crypto import FLOPS_REFS_DECRYPTION_ERROR


def format_message_metadata(meta: Dict[str, Any]) -> str:
    parts: list[str] = []
    if meta.get("timestamp"):
        parts.append(f"sent_at={meta['timestamp']}")
    if meta.get("device_id"):
        parts.append(f"device_id={meta['device_id']}")
    for key, value in meta.items():
        if (
            key in ("timestamp", "device_id", "isMeta", "flops_attachments", "flops_refs", FLOPS_REFS_DECRYPTION_ERROR)
            or key.endswith("_ciphertext")
            or value is None
        ):
            continue
        parts.append(f"{key}={value}")
    return "; ".join(parts)
