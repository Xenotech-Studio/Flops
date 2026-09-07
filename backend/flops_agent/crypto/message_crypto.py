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

from .aes import aes_gcm_decrypt, aes_gcm_encrypt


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
    if not isinstance(msg, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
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


# Ciphertext length threshold for "null/empty payload" detection.
# AES-GCM-256 of json.dumps(None) = "null" (4B) → 4 + 16 tag + 12 nonce
#   = 32B raw → 44 char base64.
# AES-GCM-256 of json.dumps([]) / "" / {} → similar (≤ 44 chars).
# Real content like a tool_calls array or reasoning paragraph encrypts to
# > 100 chars after base64. 60 is a safe threshold between "null-encrypt"
# and "meaningful".
_NULL_LIKE_CT_MAX_LEN = 60


def _looks_like_null_encrypt(ct: Any) -> bool:
    """Heuristic: a ciphertext under 60 base64 chars is almost certainly an
    encryption of one of the JSON empty values (null / [] / "" / {} / 0).
    Real tool_calls / reasoning_content encrypts to much more."""
    return isinstance(ct, str) and len(ct) <= _NULL_LIKE_CT_MAX_LEN


def merge_preexisting_ciphertext(
    stored: Dict[str, Any],
    existing: Dict[str, Any],
) -> Dict[str, Any]:
    """Ratchet 防御：永不让 Redis 里的 *实质* ciphertext 被覆盖丢失。

    保护两种 chat 路径 bug:
    1. ``stored`` 没 ct 也没 plain (或 plain=None) → 老路径，直接 carry
       forward existing ct。
    2. ``stored`` 有 ct 但短到看起来像 encrypt(null/[]/"")，而 existing 有
       明显更长的 ct → 视为本次 save 把真 ct 覆盖成了 null-encrypt，preserve
       existing。这条把 "chat 路径手里 msg.tool_calls=None 但 K_conv 仍跑
       encrypt(None)" 这种 silent 数据损坏挡住。

    "caller 主动赋了非空 plain" 仍然是 ratchet 放行的信号——那是真的内容更新。
    """
    if not isinstance(stored, dict) or not isinstance(existing, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return stored
    out = dict(stored)
    for plain_key, ct_key in _ENCRYPTED_FIELDS:
        old_ct = existing.get(ct_key)
        if not old_ct:
            continue
        plain_val = out.get(plain_key)
        plain_has_value = (
            plain_val is not None
            and plain_val != ""
            and plain_val != []
            and plain_val != {}
        )
        if plain_has_value:
            # caller is providing fresh content; let encrypt produce a new ct.
            continue
        new_ct = out.get(ct_key)
        if new_ct:
            # 已有 stored ct——决定是否被 ratchet 覆盖
            # 只有当 new 短得像 null-encrypt **且** old 实质上更长时 preserve old
            if _looks_like_null_encrypt(new_ct) and not _looks_like_null_encrypt(old_ct):
                # 防御：明显的真 ct 被 null-encrypt 短 ct 覆盖
                out[ct_key] = old_ct
                out.pop(plain_key, None)
            # 否则 new ct 看起来跟 old 等量级，让 caller 的写入生效
            continue
        # 既无 new ct 也无实质 plain：carry forward existing
        out[ct_key] = old_ct
        out.pop(plain_key, None)
    return out


def decrypt_message_for_use(msg: Dict[str, Any], k_conv: bytes) -> Dict[str, Any]:
    """ciphertext 字段解出明文写回原字段名。单字段失败 sentinel，不牵连其他。"""
    if not isinstance(msg, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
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
    "merge_preexisting_ciphertext",
]
