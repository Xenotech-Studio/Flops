"""Flops 消息持久化的字段加密约定。

包了 ``flops_agent.crypto.field_crypto`` 的通用信封加密，钉死 Flops 自己的字段名：

加密字段：content（对话文本 / 多模态 list）+ tool_calls（工具名 + arguments）+
reasoning_content（思考文本，往往复述用户问题）+ reasoning_seconds（思考耗时）。
路由 / 操作字段保留明文：role / metadata / tool_call_id / name / _msg_id / _msg_index / isMeta / arrival。
（arrival='trigger'|'injection'：消息落进对话时是否有活跃 run；纯 UI/路由字段，顶层透传不加密。）

幂等 / 回环 save 容错：
- 密文字段在 + 明文字段在（GET 回环 save 场景：read 加了 sentinel content + 保留 ciphertext）
  → drop 明文 sentinel，保留密文不变。不需要 K_conv
- 密文在 + 明文不在 → 已加密，skip
- 明文在 + 密文不在 → 需要 K_conv 加密（K_conv 缺失 → 抛错）
- 两都不在 → 无事

这套使 GET 路径的"读 → server 内部回环 save"不强求 K_conv 在 contextvar 里。
"""

from __future__ import annotations

from typing import Any, Dict

from flops_agent.crypto.field_crypto import (
    FieldPair,
    decrypt_fields_for_use,
    encrypt_fields_for_storage,
)
from flops_agent.crypto.field_crypto import merge_preexisting_ciphertext as _merge_fields


ENCRYPTED_FIELDS: list[FieldPair] = [
    ("content", "content_ciphertext"),
    ("tool_calls", "tool_calls_ciphertext"),
    ("reasoning_content", "reasoning_content_ciphertext"),
    ("reasoning_seconds", "reasoning_seconds_ciphertext"),
]


def encrypt_message_for_storage(msg: Dict[str, Any], k_conv: bytes | None) -> Dict[str, Any]:
    return encrypt_fields_for_storage(msg, k_conv, ENCRYPTED_FIELDS)


def decrypt_message_for_use(msg: Dict[str, Any], k_conv: bytes) -> Dict[str, Any]:
    return decrypt_fields_for_use(msg, k_conv, ENCRYPTED_FIELDS)


def merge_preexisting_ciphertext(stored: Dict[str, Any], existing: Dict[str, Any]) -> Dict[str, Any]:
    """Ratchet 防御——见 flops_agent.crypto.field_crypto.merge_preexisting_ciphertext。

    保护两种 chat 路径 bug: stored 没 ct 也没 plain 的老路径 carry-forward、
    以及"chat 路径手里 msg.tool_calls=None 但 K_conv 仍跑 encrypt(None)"这种
    会把真 ct 覆盖成 null-encrypt 的静默数据损坏。
    """
    return _merge_fields(stored, existing, ENCRYPTED_FIELDS)


__all__ = [
    "encrypt_message_for_storage",
    "decrypt_message_for_use",
    "merge_preexisting_ciphertext",
]
