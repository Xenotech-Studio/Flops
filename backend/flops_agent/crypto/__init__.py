"""flops_agent.crypto —— 服务端用户数据加密引擎（extractable framework 的地基）。

原 ``backend/data_crypto``。P1 framework 抽取后搬到 ``flops_agent.crypto``；老路径
``data_crypto.*`` 由 ``backend/data_crypto/`` 下的 re-export shim 保持可用。

子模块：
- aes: AES-256-GCM 助手（per-call 随机 nonce），用于消息内容 / K_user wrap / K_conv wrap
- transport: RSA-4096 transport keypair (服务端加载 priv，client 用 pub 加密 K_conv 包)；
  把公钥暴露成 HTTP 端点是产品层的事（Flops：routers/transport.py）
- keystash: Linux framework keyring 暂存 K_conv / K_agent，扛 hot-reload（按需 import，
  不在包 import 时加载 libkeyutils）

设计原则：
- nonce 永不复用（每次调用 secrets.token_bytes(12)）
- 只放纯密码学原语，不依赖任何产品模块（Redis / FastAPI app / user_system / agentf）
- 不在这里做密钥派生 / SRP / boss-envelope —— 那些**归属 user_system**（共享用户池
  鉴权域，5 个 server 共用的 submodule，必须零框架依赖）。
  vendor 进来的 srp.py / envelope.py 已搬回 user_system 并从框架删除，不再回迁。
"""

from .aes import AesGcmError, aes_gcm_encrypt, aes_gcm_decrypt
from .transport import (
    TransportError,
    decrypt_with_transport_priv,
    public_key_pem,
    reset_transport_cache,
)
from .message_crypto import (
    encrypt_message_for_storage,
    decrypt_message_for_use,
    merge_preexisting_ciphertext,
)

__all__ = [
    "AesGcmError",
    "aes_gcm_encrypt",
    "aes_gcm_decrypt",
    "TransportError",
    "decrypt_with_transport_priv",
    "public_key_pem",
    "reset_transport_cache",
    "encrypt_message_for_storage",
    "decrypt_message_for_use",
    "merge_preexisting_ciphertext",
]
