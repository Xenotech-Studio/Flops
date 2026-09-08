"""agent record 持久化层的加密 / 解密滤镜。

跟 message_crypto 同形态，加密以下字段（per agent record）：

  soul / memory / memory_recent
    string；直接 json.dumps + AES-GCM
  memory_days
    dict {YYYY-MM-DD: str}；整体 json.dumps + AES-GCM
  conversation_impressions
    list of segments；整体 json.dumps + AES-GCM

路由 / 操作字段保留明文，让 admin / 列表查询不受影响：
  agent_id / user_id / version / created_at / updated_at /
  display_name / call_name / encrypted / k_agent_blob

K_agent 是 per-agent key，由本进程通过 chat_v2 body 里的 k_agent_wire（
RSA-OAEP(K_agent, transport.pub)）解出，在 contextvar 里透传。
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, List, Tuple

from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt


_ENCRYPTED_FIELDS: List[Tuple[str, str]] = [
    ("soul", "soul_ciphertext"),
    ("memory", "memory_ciphertext"),
    ("memory_recent", "memory_recent_ciphertext"),
    ("memory_days", "memory_days_ciphertext"),
    ("conversation_impressions", "conversation_impressions_ciphertext"),
]


def _encrypt_one_field(value: Any, k_agent: bytes) -> str:
    payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
    blob = aes_gcm_encrypt(payload, k_agent)
    return base64.b64encode(blob).decode("ascii")


def _decrypt_one_field(blob_b64: str, k_agent: bytes) -> Any:
    blob = base64.b64decode(blob_b64)
    plaintext = aes_gcm_decrypt(blob, k_agent)
    return json.loads(plaintext.decode("utf-8"))


def encrypt_agent_record_for_storage(rec: Dict[str, Any], k_agent: bytes) -> Dict[str, Any]:
    """返回新 dict：受保护字段被搬到 ciphertext 字段。

    幂等：已经是加密形态的字段（密文在、明文不在）保持原样。
    缺字段（如新建 agent 没 memory_days）正常跳过。
    """
    if not isinstance(rec, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return rec
    out = dict(rec)
    for plain_key, ct_key in _ENCRYPTED_FIELDS:
        if ct_key in out and plain_key not in out:
            continue
        if plain_key not in out:
            continue
        value = out.pop(plain_key)
        out[ct_key] = _encrypt_one_field(value, k_agent)
    return out


def decrypt_agent_record_for_use(rec: Dict[str, Any], k_agent: bytes) -> Dict[str, Any]:
    """ciphertext 字段解出明文写回原字段名。单字段失败 sentinel，不牵连其他。"""
    if not isinstance(rec, dict):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        return rec
    out = dict(rec)
    for plain_key, ct_key in _ENCRYPTED_FIELDS:
        if ct_key not in out:
            continue
        blob_b64 = out.pop(ct_key)
        try:
            out[plain_key] = _decrypt_one_field(blob_b64, k_agent)
        except Exception as e:
            # 不丢字段；用一个 marker 让上层知道这是损坏 / wrong K_agent
            if plain_key == "memory_days":
                out[plain_key] = {"_decrypt_failed": f"{type(e).__name__}"}
            elif plain_key == "conversation_impressions":
                out[plain_key] = []
            else:
                out[plain_key] = f"[encrypted {plain_key} — decrypt failed: {type(e).__name__}]"
    return out


__all__ = [
    "encrypt_agent_record_for_storage",
    "decrypt_agent_record_for_use",
]
