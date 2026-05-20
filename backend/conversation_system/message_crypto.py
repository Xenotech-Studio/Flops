"""消息持久化层的加密 / 解密滤镜。

只动 message dict 里的 `content` 字段（也是隐私核心）；role / metadata /
tool_call_id 等路由 / 操作字段保留明文，让 admin / 列表 / session 查询不受影响。

content 形态：可以是 string，也可以是 list（多模态 [{type: 'text', ...}, ...]）。
本层不 care 形态，统一 json.dumps → AES-GCM → base64 → 落 `content_ciphertext`，
读回再反过来。

TODO（独立 PR）：
- tool_calls 的 function.arguments 字段也含用户数据，下一轮加进加密范围
- attachments 元数据里如有文件名，也敏感
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict

from backend.data_crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt


_CIPHERTEXT_FIELD = "content_ciphertext"


def encrypt_message_for_storage(msg: Dict[str, Any], k_conv: bytes) -> Dict[str, Any]:
    """返回新 dict：`content` 被搬到 `content_ciphertext`（base64 AES-GCM blob）。

    本函数幂等：已经是加密形态的 msg（只有 content_ciphertext 没有 content）原样返回。
    不动 _msg_id / _msg_index / role / metadata 等。
    """
    if not isinstance(msg, dict):
        return msg
    if _CIPHERTEXT_FIELD in msg and "content" not in msg:
        # 已经是密文形态（来自之前一次加密落地）
        return dict(msg)
    if "content" not in msg:
        # 无 content 的消息（如纯 tool_call 结果占位）跳过
        return dict(msg)

    out = dict(msg)
    content = out.pop("content")
    payload = json.dumps(content, ensure_ascii=False).encode("utf-8")
    blob = aes_gcm_encrypt(payload, k_conv)
    out[_CIPHERTEXT_FIELD] = base64.b64encode(blob).decode("ascii")
    return out


def decrypt_message_for_use(msg: Dict[str, Any], k_conv: bytes) -> Dict[str, Any]:
    """反过来：`content_ciphertext` → 解出 `content`。不动其他字段。

    出错时返回原 msg + 一个 sentinel content（避免单条坏数据整段对话挂掉）。
    本函数幂等：已经是明文形态的 msg 原样返回。
    """
    if not isinstance(msg, dict):
        return msg
    if _CIPHERTEXT_FIELD not in msg:
        return dict(msg)

    out = dict(msg)
    blob_b64 = out.pop(_CIPHERTEXT_FIELD)
    try:
        blob = base64.b64decode(blob_b64)
        plaintext = aes_gcm_decrypt(blob, k_conv)
        out["content"] = json.loads(plaintext.decode("utf-8"))
    except Exception as e:
        # K_conv 不对 / blob 坏 / JSON 坏 —— 不丢消息但标红
        out["content"] = f"[encrypted message — decrypt failed: {type(e).__name__}]"
    return out


__all__ = [
    "encrypt_message_for_storage",
    "decrypt_message_for_use",
]
