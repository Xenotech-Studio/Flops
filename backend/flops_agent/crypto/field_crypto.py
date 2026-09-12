"""通用「按字段加密的字典记录」信封加密。

跟 aes.py 的关系：这一层不碰 nonce/tag，只管「一个 dict 里哪些字段该整段密文化」。
调用方显式给 (plain_key, ciphertext_key) 对的列表——本模块不预设任何具体字段名，
不知道也不关心调用方管这叫「消息」还是别的什么记录。谁的字段谁的 K 全由调用方决定，
这正是 docs/TODO.md 第 3 条要的「keys 只走 explicit 参数」形状。

每个字段独立 nonce/tag：单字段坏不牵连别的字段。ciphertext 落地为 base64 字符串
（方便进 JSON / Redis / SQL text 列）。

三个函数分别对应三种调用时机：
- encrypt_fields_for_storage：明文 → 密文，落库前调
- decrypt_fields_for_use：密文 → 明文，读出来给业务用前调
- merge_preexisting_ciphertext：防御性 ratchet —— 见函数自身 docstring
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Optional, Tuple

from .aes import aes_gcm_decrypt, aes_gcm_encrypt


FieldPair = Tuple[str, str]

# 密文长度阈值，用于识别"空/null 载荷的加密结果"（见 merge_preexisting_ciphertext）。
# AES-GCM-256 加密 json.dumps(None)="null" → 12B nonce + 4B ct + 16B tag = 32B → 44 字符 base64；
# 加密 []/""/{}  同量级。真实内容（如 tool_calls 数组、思考段落）密文远超 100 字符 base64。
# 60 是 "null-encrypt" 与 "有实质内容" 之间的安全阈值。
DEFAULT_NULL_LIKE_CT_MAX_LEN = 60


def _encrypt_one_field(value: Any, key: bytes) -> str:
    payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
    blob = aes_gcm_encrypt(payload, key)
    return base64.b64encode(blob).decode("ascii")


def _decrypt_one_field(blob_b64: str, key: bytes) -> Any:
    blob = base64.b64decode(blob_b64)
    plaintext = aes_gcm_decrypt(blob, key)
    return json.loads(plaintext.decode("utf-8"))


def encrypt_fields_for_storage(
    record: Dict[str, Any],
    key: Optional[bytes],
    fields: List[FieldPair],
) -> Dict[str, Any]:
    """返回新 dict：``fields`` 里列出的受保护字段被搬到对应 ciphertext 字段。

    key 可以是 None —— 此时只能处理"已加密 / 双在 / 缺失"三种情形，
    "明文待加密" 会静默保留明文（不抛错，见下方分支注释）。
    """
    if not isinstance(record, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return record
    out = dict(record)
    for plain_key, ct_key in fields:
        plain_in = plain_key in out
        ct_in = ct_key in out
        if ct_in and plain_in:
            # 双在：密文 canonical，drop 明文 sentinel（典型场景：读→回环写）
            out.pop(plain_key, None)
        elif ct_in and not plain_in:
            continue  # 已加密，skip
        elif not plain_in:
            continue  # 两都不在，无事
        else:
            # plain_in and not ct_in：需要加密
            if key is None:
                # 没 key 也不抛——让"没有 key 也要跑一遍回环写、且不碰内容"的调用方
                # 能过。这种情况下明文照原样写回（没有新增的明文泄露：本来就是明文）。
                continue
            value = out.pop(plain_key)
            out[ct_key] = _encrypt_one_field(value, key)
    return out


def _looks_like_null_encrypt(ct: Any, max_len: int) -> bool:
    """启发式：base64 密文短于 max_len 几乎必是 JSON 空值（null/[]/""/{}/0）的加密结果，
    真实内容加密后长得多。"""
    return isinstance(ct, str) and len(ct) <= max_len


def merge_preexisting_ciphertext(
    stored: Dict[str, Any],
    existing: Dict[str, Any],
    fields: List[FieldPair],
    *,
    null_like_ct_max_len: int = DEFAULT_NULL_LIKE_CT_MAX_LEN,
) -> Dict[str, Any]:
    """Ratchet 防御：永不让已存的 *实质* ciphertext 被覆盖丢失。

    保护两种上层写路径 bug：
    1. ``stored`` 没 ct 也没 plain（或 plain=None）→ 老路径，直接 carry forward
       existing 的 ct。
    2. ``stored`` 有 ct 但短到看起来像 encrypt(null/[]/"")，而 existing 有明显
       更长的 ct → 视为本次写把真 ct 覆盖成了 null-encrypt，preserve existing。

    "caller 主动赋了非空 plain" 仍然是 ratchet 放行的信号——那是真的内容更新。
    """
    if not isinstance(stored, dict) or not isinstance(existing, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return stored
    out = dict(stored)
    for plain_key, ct_key in fields:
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
            continue  # caller is providing fresh content; let encrypt produce a new ct.
        new_ct = out.get(ct_key)
        if new_ct:
            # 已有 stored ct——决定是否被 ratchet 覆盖：只有当 new 短得像
            # null-encrypt 且 old 实质上更长时才 preserve old。
            if _looks_like_null_encrypt(new_ct, null_like_ct_max_len) and not _looks_like_null_encrypt(
                old_ct, null_like_ct_max_len
            ):
                out[ct_key] = old_ct
                out.pop(plain_key, None)
            continue  # 否则 new ct 跟 old 等量级，让 caller 的写入生效
        # 既无 new ct 也无实质 plain：carry forward existing
        out[ct_key] = old_ct
        out.pop(plain_key, None)
    return out


def decrypt_fields_for_use(
    record: Dict[str, Any],
    key: bytes,
    fields: List[FieldPair],
) -> Dict[str, Any]:
    """ciphertext 字段解出明文写回原字段名。单字段失败 sentinel，不牵连其他。"""
    if not isinstance(record, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return record
    out = dict(record)
    for plain_key, ct_key in fields:
        if ct_key not in out:
            continue
        blob_b64 = out.pop(ct_key)
        try:
            out[plain_key] = _decrypt_one_field(blob_b64, key)
        except Exception as e:
            out[plain_key] = f"[encrypted {plain_key} — decrypt failed: {type(e).__name__}]"
    return out


__all__ = [
    "FieldPair",
    "DEFAULT_NULL_LIKE_CT_MAX_LEN",
    "encrypt_fields_for_storage",
    "decrypt_fields_for_use",
    "merge_preexisting_ciphertext",
]
