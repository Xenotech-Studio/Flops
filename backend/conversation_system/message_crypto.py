"""消息持久化层的加密 / 解密滤镜。

加密 message dict 里两个用户数据字段：`content`（对话文本，可能是多模态 list）
和 `tool_calls`（含工具函数名 + arguments，往往含用户数据）。

路由 / 操作字段保留明文，让 admin / 列表 / session 查询不受影响：
  role / metadata / tool_call_id / name / _msg_id / _msg_index / isMeta

每个字段独立加密（独立 nonce / 独立 tag）：单字段坏不会牵连别的字段。
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Tuple

from backend.data_crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt


# (plaintext_field, ciphertext_field) 对。加密时 pop plaintext → 写 ciphertext；
# 解密时反过来。
_ENCRYPTED_FIELDS: List[Tuple[str, str]] = [
    ("content", "content_ciphertext"),
    ("tool_calls", "tool_calls_ciphertext"),
]


def _encrypt_one_field(value: Any, k_conv: bytes) -> str:
    payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
    blob = aes_gcm_encrypt(payload, k_conv)
    return base64.b64encode(blob).decode("ascii")


def _decrypt_one_field(blob_b64: str, k_conv: bytes) -> Any:
    blob = base64.b64decode(blob_b64)
    plaintext = aes_gcm_decrypt(blob, k_conv)
    return json.loads(plaintext.decode("utf-8"))


def encrypt_message_for_storage(msg: Dict[str, Any], k_conv: bytes) -> Dict[str, Any]:
    """返回新 dict：受保护字段被搬到对应 ciphertext 字段。

    幂等：已经是加密形态的字段（密文在、明文不在）保持原样。
    缺字段（如 user 消息没有 tool_calls）也正常跳过。
    """
    if not isinstance(msg, dict):
        return msg
    out = dict(msg)
    for plain_key, ct_key in _ENCRYPTED_FIELDS:
        if ct_key in out and plain_key not in out:
            continue  # 已加密
        if plain_key not in out:
            continue  # 字段不存在
        value = out.pop(plain_key)
        out[ct_key] = _encrypt_one_field(value, k_conv)
    return out


def decrypt_message_for_use(msg: Dict[str, Any], k_conv: bytes) -> Dict[str, Any]:
    """反过来：ciphertext 字段解出明文写回原字段名。不动其他字段。

    每个字段单独 try：单字段失败标 sentinel，不影响其他字段。
    """
    if not isinstance(msg, dict):
        return msg
    out = dict(msg)
    for plain_key, ct_key in _ENCRYPTED_FIELDS:
        if ct_key not in out:
            continue
        blob_b64 = out.pop(ct_key)
        try:
            out[plain_key] = _decrypt_one_field(blob_b64, k_conv)
        except Exception as e:
            # K_conv 不对 / blob 坏 / JSON 坏 —— 不丢消息但标红
            out[plain_key] = f"[encrypted {plain_key} — decrypt failed: {type(e).__name__}]"
    return out


__all__ = [
    "encrypt_message_for_storage",
    "decrypt_message_for_use",
]
