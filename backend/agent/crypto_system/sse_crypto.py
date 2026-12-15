"""SSE chunk 层的加密包装 wrapper。

应用场景：chat_v2 流式响应里一条 SSE chunk 长这样：
    data: {"type": "content_delta", "content": "你好"}\n\n
encrypted 对话需要在 wire 上隐藏这串明文。这层做的事：

    chunk_in =  data: {<JSON>}\n\n
    chunk_out = data: {"type":"encrypted_chunk","ciphertext":"<base64>"}\n\n

`ciphertext` 是 AES-GCM(K_conv, json.dumps(<原 payload>))。客户端拿到
type=encrypted_chunk 时，用本机 K_conv 解出 ciphertext → 还原内层 JSON →
分发。整个 chunk 的 `type` 字段在内层（被加密），外层 wrapper 只暴露
"这是一个加密 chunk" 这个事实。

为什么不在每个 yield 点改？SSE emit 点有 100+ 处（tool_call_delta、
content_delta、thinking_delta、tool_result、safety_confirmation_required ...），
逐个改危险且易遗漏；包装在 generator 出口最稳。

HTTP 出口包装只保护传输。需要保护 Redis 回放时，写入方必须在帧进入
RunStore 前调用 encrypt_sse_frame；此处会透传已包裹的回放帧。

无 K_conv（普通明文对话）时 wrapper 是 zero-cost pass-through。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any, AsyncIterator, Optional, cast

from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt

from agent.crypto_system.crypto_context import get_active_kconv


_DATA_PREFIX = "data: "
_DATA_SUFFIX = "\n\n"


def _parse_sse_json(chunk: str) -> Optional[tuple[str, Any]]:
    if not isinstance(chunk, str):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return None
    if not chunk.startswith(_DATA_PREFIX):
        return None
    body = chunk[len(_DATA_PREFIX):]
    if body.endswith(_DATA_SUFFIX):
        body = body[: -len(_DATA_SUFFIX)]
    body = body.strip()
    if not body:
        return None
    try:
        parsed = json.loads(body)
    except Exception:
        return None
    return body, parsed


def _is_terminal_sse_payload(parsed: Any) -> bool:
    if not isinstance(parsed, dict):
        return False
    d = cast(dict[str, Any], parsed)
    return bool(d.get("done")) or d.get("type") == "cancelled"


def _wrap_sse_chunk_with_kconv(
    chunk: str,
    kconv: bytes,
    *,
    mark_terminal: bool = False,
) -> str:
    """parse "data: {JSON}\n\n" → 加密 inner JSON → 重组为 encrypted_chunk SSE 字符串。

    任何格式异常（非 data: 前缀 / 内部不是 JSON）→ 原样返回，让上层路径不卡。
    这是 best-effort 加密；流式生成器里偶尔的 heartbeat / 协议性字符串能透传。
    """
    parsed_pair = _parse_sse_json(chunk)
    if parsed_pair is None:
        return chunk
    body, parsed = parsed_pair
    if isinstance(parsed, dict) and cast(dict[str, Any], parsed).get("type") == "encrypted_chunk":
        return chunk  # A product Runner may already protect its persisted run buffer.
    blob = aes_gcm_encrypt(body.encode("utf-8"), kconv)
    ct_b64 = base64.b64encode(blob).decode("ascii")
    envelope: dict[str, Any] = {"type": "encrypted_chunk", "ciphertext": ct_b64}
    if mark_terminal and _is_terminal_sse_payload(parsed):
        # Non-sensitive structural bit for ChatV2RunStore._trim_trailing_done on hot-reload resume.
        envelope["_terminal"] = True
    wrapper = json.dumps(envelope, ensure_ascii=False)
    return f"{_DATA_PREFIX}{wrapper}{_DATA_SUFFIX}"


def is_encrypted_sse_frame(chunk: str) -> bool:
    """Return True iff ``chunk`` is a valid JSON SSE frame whose outer type is ``encrypted_chunk``."""
    parsed_pair = _parse_sse_json(chunk)
    if parsed_pair is None:
        return False
    _, parsed = parsed_pair
    return isinstance(parsed, dict) and cast(dict[str, Any], parsed).get("type") == "encrypted_chunk"


def protect_kconv_buffer_frame(chunk: str, kconv: bytes) -> str:
    """Protect a coalesced SSE frame with K_conv before it enters Run._log / Redis buffer.

    Non-sensitive SSE keepalive comments (``: ...``) and empty strings pass through unchanged;
    already-sealed ``encrypted_chunk`` frames pass through unchanged; every JSON frame is sealed
    into an ``encrypted_chunk`` (preserving ``_terminal`` only on ``done``/``cancelled`` frames so
    reload resume can still trim trailing terminal frames). Any non-comment, non-JSON frame fails
    closed by raising ``ValueError`` rather than writing plaintext to Redis.
    """
    if not isinstance(chunk, str):  # pyright: ignore[reportUnnecessaryIsInstance] -- defensive runtime guard
        raise ValueError("Encrypted run buffer frame must be a string")
    stripped = chunk.strip()
    if not stripped or stripped.startswith(":"):
        return chunk
    parsed_pair = _parse_sse_json(chunk)
    if parsed_pair is None:
        raise ValueError("Refusing to persist non-JSON SSE frame into encrypted run buffer")
    return _wrap_sse_chunk_with_kconv(chunk, kconv, mark_terminal=True)


def compute_run_kconv_tag(kconv: bytes, user_id: str, conversation_id: str, run_id: str) -> str:
    """Compute a per-run HMAC-SHA256 key-identity tag for ``chatv2:run:{run_id}:meta``."""
    msg = f"flops:chatv2-run-kconv:v1:{user_id}:{conversation_id}:{run_id}".encode("utf-8")
    digest = hmac.new(kconv, msg, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_aes_gcm_b64_key(ciphertext_b64: str, key: bytes) -> bool:
    """Return True iff ``key`` authenticates ``ciphertext_b64`` (AES-GCM tag check; plaintext discarded)."""
    if not ciphertext_b64.strip() or len(key) != 32:
        return False
    try:
        blob = base64.b64decode(ciphertext_b64.strip())
        aes_gcm_decrypt(blob, key)
        return True
    except Exception:
        return False


def verify_encrypted_sse_frame_key(chunk: str, key: bytes) -> Optional[bool]:
    """Verify ``key`` against a K_conv-encrypted SSE frame.

    Returns ``True`` if authenticated, ``False`` if it is a K_conv ``encrypted_chunk``
    that fails authentication, or ``None`` if ``chunk`` is not a K_conv ``encrypted_chunk``
    (e.g., plaintext/keepalive/protected_agent_run frame).
    """
    parsed_pair = _parse_sse_json(chunk)
    if parsed_pair is None:
        return None
    _, parsed = parsed_pair
    if not isinstance(parsed, dict):
        return None
    d = cast(dict[str, Any], parsed)
    if d.get("type") != "encrypted_chunk" or d.get("protected_agent_run") is not None:
        return None
    ct = d.get("ciphertext")
    if not isinstance(ct, str) or not ct.strip():
        return False
    return verify_aes_gcm_b64_key(ct, key)


def encrypt_sse_frame(chunk: str, kconv: bytes, *, strict: bool = False) -> str:
    """Protect a product-generated JSON frame before it enters a persisted Run log."""
    if strict:
        if not chunk.startswith(_DATA_PREFIX):
            raise ValueError("Expected a JSON SSE frame")
        try:
            body = json.loads(chunk[len(_DATA_PREFIX):])
        except ValueError:
            raise ValueError("Expected a JSON SSE frame") from None
        if not isinstance(body, dict) or cast(dict[str, Any], body).get("type") == "encrypted_chunk":
            raise ValueError("Expected an unwrapped JSON SSE frame")
    return _wrap_sse_chunk_with_kconv(chunk, kconv)


async def maybe_encrypt_sse_stream(
    inner: AsyncIterator[str],
    *,
    force_kconv: Optional[bytes] = None,
) -> AsyncIterator[str]:
    """如果当前 contextvar 有 K_conv（或 caller 显式 force_kconv），把每个 chunk
    包装成 encrypted_chunk；否则零开销 pass-through。

    force_kconv 给那些 contextvar 跨 task 丢失的场景兜底（chat_v2 worker task
    可能跑在另一个 context；caller 可以从主请求把 K_conv 抓住再传进来）。
    """
    kconv = force_kconv if force_kconv is not None else get_active_kconv()
    if kconv is None:
        async for chunk in inner:
            yield chunk
        return
    async for chunk in inner:
        yield _wrap_sse_chunk_with_kconv(chunk, kconv)


__all__ = [
    "compute_run_kconv_tag",
    "encrypt_sse_frame",
    "is_encrypted_sse_frame",
    "maybe_encrypt_sse_stream",
    "protect_kconv_buffer_frame",
    "verify_aes_gcm_b64_key",
    "verify_encrypted_sse_frame_key",
    "_wrap_sse_chunk_with_kconv",
]
