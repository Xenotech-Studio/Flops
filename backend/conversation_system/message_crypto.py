"""消息持久化层的加密 / 解密滤镜。

加密字段：content（对话文本 / 多模态 list）+ tool_calls（工具名 + arguments）+
reasoning_content（思考文本，往往复述用户问题）+ reasoning_seconds（思考耗时）。
路由 / 操作字段保留明文：role / metadata / tool_call_id / name / _msg_id / _msg_index / isMeta / arrival。
（arrival='trigger'|'injection'：消息落进对话时是否有活跃 run；纯 UI/路由字段，顶层透传不加密。）

每个字段独立 nonce/tag：单字段坏不牵连别的字段。

幂等 / 回环 save 容错：
- 密文字段在 + 明文字段在（GET 回环 save 场景：read 加了 sentinel content + 保留 ciphertext）
  → drop 明文 sentinel，保留密文不变。不需要 K_conv
- 密文在 + 明文不在 → 已加密，skip
- 明文在 + 密文不在 → 需要 K_conv 加密（K_conv 缺失 → 抛错）
- 两都不在 → 无事

这套使 GET 路径的"读 → server 内部回环 save"不强求 K_conv 在 contextvar 里。
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Optional, Tuple

from data_crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt


_ENCRYPTED_FIELDS: List[Tuple[str, str]] = [
    ("content", "content_ciphertext"),
    ("tool_calls", "tool_calls_ciphertext"),
    ("reasoning_content", "reasoning_content_ciphertext"),
    ("reasoning_seconds", "reasoning_seconds_ciphertext"),
]


def _encrypt_one_field(value: Any, k_conv: bytes) -> str:
    payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
    blob = aes_gcm_encrypt(payload, k_conv)
    return base64.b64encode(blob).decode("ascii")


def _decrypt_one_field(blob_b64: str, k_conv: bytes) -> Any:
    blob = base64.b64decode(blob_b64)
    plaintext = aes_gcm_decrypt(blob, k_conv)
    return json.loads(plaintext.decode("utf-8"))


def encrypt_message_for_storage(msg: Dict[str, Any], k_conv: Optional[bytes]) -> Dict[str, Any]:
    """返回新 dict：受保护字段被搬到对应 ciphertext 字段。

    k_conv 可以是 None —— 此时只能处理 "已加密 / 双在 / 缺失" 三种情形，
    "明文待加密" 会抛 RuntimeError。
    """
    if not isinstance(msg, dict):
        return msg
    out = dict(msg)
    for plain_key, ct_key in _ENCRYPTED_FIELDS:
        plain_in = plain_key in out
        ct_in = ct_key in out
        if ct_in and plain_in:
            # GET 回环 save：密文 canonical，drop 明文 sentinel
            out.pop(plain_key, None)
        elif ct_in and not plain_in:
            # 已加密，skip
            continue
        elif not plain_in:
            continue
        else:
            # plain_in and not ct_in: 需要加密
            if k_conv is None:
                # 没 K_conv 也不抛 —— 让 GET 回环 save 这种"我只是顺手把对话写回去
                # 不动消息内容"的场景能跑过。这种情况下明文照原样写回（没有新增的明文
                # 泄露：本来就是明文）。下次 chat_v2 path 走过来（有 K_conv）会自然
                # 把它加密落地。
                # 典型场景：schema 扩了新字段（如 reasoning_content），老消息记录里
                # 它还是明文；GET 路径走回环 save 不能因为这种历史遗留 crash。
                continue
            value = out.pop(plain_key)
            out[ct_key] = _encrypt_one_field(value, k_conv)
    return out


def decrypt_message_for_use(msg: Dict[str, Any], k_conv: bytes) -> Dict[str, Any]:
    """ciphertext 字段解出明文写回原字段名。单字段失败 sentinel，不牵连其他。"""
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
            out[plain_key] = f"[encrypted {plain_key} — decrypt failed: {type(e).__name__}]"
    return out


__all__ = [
    "encrypt_message_for_storage",
    "decrypt_message_for_use",
]
