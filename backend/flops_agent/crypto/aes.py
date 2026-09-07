"""AES-256-GCM 助手。

约定：
- key 必须是 32 字节
- nonce 每次随机生成 12 字节，**绝不复用**（GCM 复用 nonce → 灾难）
- 输出格式：nonce(12) || ciphertext(任意) || tag(16)，整个一串 bytes 由调用方落地
- aad 可选；若给了，加密 / 解密双方必须给一致的 aad（这一层不持有 aad 语义）
"""

from __future__ import annotations

import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


NONCE_LEN = 12
KEY_LEN = 32


class AesGcmError(RuntimeError):
    """所有 AES-GCM 相关错误的统一类型。"""


def _check_key(key: bytes) -> None:
    if not isinstance(key, (bytes, bytearray)):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise AesGcmError("key must be bytes")
    if len(key) != KEY_LEN:
        raise AesGcmError(f"key must be {KEY_LEN} bytes (got {len(key)})")


def aes_gcm_encrypt(plaintext: bytes, key: bytes, *, aad: bytes | None = None) -> bytes:
    """返回 nonce || ciphertext_with_tag。

    每次调用 nonce 都是新的，所以同明文同 key 也会出不同密文。
    """
    if not isinstance(plaintext, (bytes, bytearray)):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise AesGcmError("plaintext must be bytes")
    _check_key(key)
    nonce = secrets.token_bytes(NONCE_LEN)
    aesgcm = AESGCM(bytes(key))
    ct = aesgcm.encrypt(nonce, bytes(plaintext), aad)
    return nonce + ct


def aes_gcm_decrypt(blob: bytes, key: bytes, *, aad: bytes | None = None) -> bytes:
    """blob 必须是 aes_gcm_encrypt 的输出格式。tag 校验失败 → AesGcmError。"""
    if not isinstance(blob, (bytes, bytearray)):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise AesGcmError("blob must be bytes")
    if len(blob) < NONCE_LEN + 16:
        raise AesGcmError("blob too short")
    _check_key(key)
    nonce = bytes(blob[:NONCE_LEN])
    ct = bytes(blob[NONCE_LEN:])
    aesgcm = AESGCM(bytes(key))
    try:
        return aesgcm.decrypt(nonce, ct, aad)
    except InvalidTag as e:
        raise AesGcmError("AES-GCM auth tag verification failed") from e


__all__ = [
    "AesGcmError",
    "NONCE_LEN",
    "KEY_LEN",
    "aes_gcm_encrypt",
    "aes_gcm_decrypt",
]
