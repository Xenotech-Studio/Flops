"""Visible-only projection of an authorized research run's existing SSE buffer."""
from __future__ import annotations

import base64
import json
from collections.abc import Iterable
from typing import Any, cast

from flops_agent.crypto import aes_gcm_decrypt
from agent.llm_system import x_research_display


def live_message(chunks: Iterable[str], *, run_id: str, encrypted: bool,
                 k_conv: bytes | None) -> dict[str, Any] | None:
    if encrypted and k_conv is None:
        raise ValueError("加密研究缺少会话密钥。")
    text: list[str] = []
    summary: list[str] = []
    activity: list[dict[str, Any]] = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                value: Any = json.loads(line[5:].strip())
            except ValueError:
                continue
            if not isinstance(value, dict):
                continue
            frame = cast(dict[str, Any], value)
            if frame.get("type") == "encrypted_chunk":
                if k_conv is None:
                    raise ValueError("加密研究缺少会话密钥。")
                decoded: Any = json.loads(aes_gcm_decrypt(base64.b64decode(frame["ciphertext"], validate=True), k_conv))
                if not isinstance(decoded, dict):
                    raise ValueError("研究实时消息格式异常。")
                frame = cast(dict[str, Any], decoded)
            elif encrypted:
                # Never downgrade a protected run buffer to plaintext.
                raise ValueError("加密研究实时消息未受保护。")
            kind = frame.get("type")
            if kind is None and isinstance(frame.get("content"), str):
                text.append(frame["content"])
            elif kind == "thinking_delta" and isinstance(frame.get("content"), str):
                summary.append(frame["content"])  # xAI channel emits summaries only.
            elif kind == "provider_activity":
                safe = x_research_display.safe_event(frame)
                safe.update(provider="xai", type=frame.get("provider_type"))
                activity.append(safe)
    if not text and not summary and not activity:
        return None
    return {"role": "assistant", "content": "".join(text), "reasoning_content": "".join(summary),
            "run_id": run_id, "_msg_id": "live-research-" + run_id,
            "metadata": {"reasoning_kind": "summary", "live_research": True, "responses_display": x_research_display.merge_display(activity)}}
