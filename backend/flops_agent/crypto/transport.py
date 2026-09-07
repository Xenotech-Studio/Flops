"""服务端 transport keypair：让 client 用 pub 加密 K_conv，server 用 priv 解开。

- priv 启动加载进内存（lru_cache），用于解 wire 上来的 K_conv 包
- pub 通过 GET /api/transport/pubkey 暴露，客户端本地缓存 forever
- priv 文件位置：
    1) 环境变量 TRANSPORT_PRIVATE_KEY_PATH
    2) 默认 /home/ubuntu/secrets/transport.priv
- pub PEM 直接从 priv 派生（避免 priv / pub 漂移）

跟 steven.key / envelope.py 的关键区别：transport.priv **每次启动都加载**；
steven.key 永不进生产进程。它是辅助 key 不是万能 key —— 拖 DB 无用，必须
"transport.priv + wire 截获" 两者同时才能解某些对话内容。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


DEFAULT_PRIV_PATH = Path("/home/ubuntu/secrets/transport.priv")
ENV_VAR = "TRANSPORT_PRIVATE_KEY_PATH"


class TransportError(RuntimeError):
    """transport keypair 相关错误的统一类型。"""


def _resolve_priv_path() -> Path:
    env_path = os.getenv(ENV_VAR)
    if env_path:
        return Path(env_path).expanduser().resolve()
    return DEFAULT_PRIV_PATH


@lru_cache(maxsize=1)
def _load_private_key() -> rsa.RSAPrivateKey:
    path = _resolve_priv_path()
    if not path.exists():
        raise TransportError(
            f"transport private key not found at {path}; "
            f"set {ENV_VAR} or generate via "
            f"`openssl genrsa -out {path} 4096`"
        )
    pem = path.read_bytes()
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise TransportError(f"transport key at {path} is not RSA")
    if key.key_size < 2048:
        raise TransportError(f"transport key too small ({key.key_size} bits)")
    return key


@lru_cache(maxsize=1)
def public_key_pem() -> str:
    """暴露给 client 的 PEM 公钥（每次启动从 priv 派生一次，缓存）。"""
    priv = _load_private_key()
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return pub_pem.decode("ascii")


def decrypt_with_transport_priv(ciphertext: bytes) -> bytes:
    """RSA-OAEP-SHA256 解密一个 K_conv 包。

    ciphertext 是 client 用 transport.pub OAEP(SHA-256) 加密 K_conv (32 bytes) 的结果。
    返回原始 K_conv bytes。tag / padding 失败抛 TransportError。
    """
    if not isinstance(ciphertext, (bytes, bytearray)):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise TransportError("ciphertext must be bytes")
    priv = _load_private_key()
    try:
        plaintext = priv.decrypt(
            bytes(ciphertext),
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
    except Exception as e:
        raise TransportError(f"transport decrypt failed: {e}") from e
    return plaintext


def encrypt_with_transport_pub(plaintext: bytes) -> bytes:
    """RSA-OAEP-SHA256 用 transport 公钥包一个 key（与 decrypt_with_transport_priv 对称）。

    用途：服务端自主起 run（如 spawn 加密 flops 子对话时驱动 child run）需要把一把
    服务端已持有的 K_conv 以 wire 形态喂进 self-call chat_stream —— 客户端不在场无法算 wire，
    服务端用自己的 transport.pub 现算。解包仍走既有 decrypt_with_transport_priv。
    注意：这不削弱零知识——服务端本就短暂持有该 K_conv（正要用它驱动 run），wire 只是传输形态。
    """
    if not isinstance(plaintext, (bytes, bytearray)):  # pyright: ignore[reportUnnecessaryIsInstance] —— 类型标注是契约，运行时防误传非法类型
        raise TransportError("plaintext must be bytes")
    priv = _load_private_key()
    pub = priv.public_key()
    try:
        return pub.encrypt(
            bytes(plaintext),
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
    except Exception as e:
        raise TransportError(f"transport encrypt failed: {e}") from e


def reset_transport_cache() -> None:
    """key 轮换时调用（生成新 keypair 后重启进程或显式 reset）。"""
    _load_private_key.cache_clear()
    public_key_pem.cache_clear()


__all__ = [
    "TransportError",
    "decrypt_with_transport_priv",
    "encrypt_with_transport_pub",
    "public_key_pem",
    "reset_transport_cache",
]
