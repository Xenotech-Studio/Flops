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

为什么不在 chat_v2 Redis buffer 写入侧加密？因为：
- buffer 是 server 内部存储，跟落地加密对话同等级别（用 K_conv 加密合理）
- 但 wire 侧客户端拿到 chunk 时也需要 K_conv 解 —— 跟落地端用同一把 K_conv
- 所以无论写 buffer 还是发 wire，都是一把 K_conv 包；放在 SSE wrapper 是唯一的地方做
- 副作用：chat_v2 Redis buffer 落的也是加密 chunk → 满足"DB 里密文"原则

无 K_conv（普通明文对话）时 wrapper 是 zero-cost pass-through。
"""

from __future__ import annotations

import base64
import json
from typing import Any, AsyncIterator, Optional, cast

from flops_agent.crypto.aes import aes_gcm_encrypt

from agent.crypto_system.crypto_context import get_active_kconv


_DATA_PREFIX = "data: "
_DATA_SUFFIX = "\n\n"


def _wrap_sse_chunk_with_kconv(chunk: str, kconv: bytes) -> str:
    """parse "data: {JSON}\n\n" → 加密 inner JSON → 重组为 encrypted_chunk SSE 字符串。

    任何格式异常（非 data: 前缀 / 内部不是 JSON）→ 原样返回，让上层路径不卡。
    这是 best-effort 加密；流式生成器里偶尔的 heartbeat / 协议性字符串能透传。
    """
    if not isinstance(chunk, str):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return chunk
    if not chunk.startswith(_DATA_PREFIX):
        return chunk
    body = chunk[len(_DATA_PREFIX):]
    if body.endswith(_DATA_SUFFIX):
        body = body[: -len(_DATA_SUFFIX)]
    body = body.strip()
    if not body:
        return chunk
    # 不解析 JSON 也行，但解析一下能确认这是 SSE 数据帧（不是奇怪东西）
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict) and cast(dict[str, Any], parsed).get("type") == "encrypted_chunk":
            return chunk  # A product Runner may already protect its persisted run buffer.
    except Exception:
        return chunk
    blob = aes_gcm_encrypt(body.encode("utf-8"), kconv)
    ct_b64 = base64.b64encode(blob).decode("ascii")
    wrapper = json.dumps(
        {"type": "encrypted_chunk", "ciphertext": ct_b64},
        ensure_ascii=False,
    )
    return f"{_DATA_PREFIX}{wrapper}{_DATA_SUFFIX}"


def encrypt_sse_frame(chunk: str, kconv: bytes) -> str:
    """Protect a product-generated JSON frame before it enters a persisted Run log."""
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
    "encrypt_sse_frame",
    "maybe_encrypt_sse_stream",
    "_wrap_sse_chunk_with_kconv",
]
