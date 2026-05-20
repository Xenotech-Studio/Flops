"""服务端用户数据加密工具集（Phase 0 起的地基）。

子模块：
- transport: RSA-4096 transport keypair (服务端加载 priv，client 用 pub 加密 K_conv 包)
- aes: AES-GCM 助手（per-call 随机 nonce），用于消息内容 / K_user wrap / K_conv wrap
- transport_apis: 暴露 GET /api/transport/pubkey 端点

设计原则：
- nonce 永不复用（每次调用 secrets.token_bytes(12)）
- 不在这里做密钥派生 / SRP / boss-envelope 那些已在 backend/user_system/ 里搞定的事
- 暂时**只服务 Phase 0 双轨期**：老明文对话照常走原路径，加密对话才会用到这里
"""

from .aes import AesGcmError, aes_gcm_encrypt, aes_gcm_decrypt
from .transport import (
    TransportError,
    decrypt_with_transport_priv,
    public_key_pem,
    reset_transport_cache,
)

__all__ = [
    "AesGcmError",
    "aes_gcm_encrypt",
    "aes_gcm_decrypt",
    "TransportError",
    "decrypt_with_transport_priv",
    "public_key_pem",
    "reset_transport_cache",
]
