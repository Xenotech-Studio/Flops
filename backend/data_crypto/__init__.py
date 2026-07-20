"""Compatibility shim — implementation moved to ``flops_agent.crypto``.

Kept so existing ``import data_crypto`` / ``from data_crypto import ...`` call
sites keep working unchanged after the P1 kernel extraction. New code should
import from ``flops_agent.crypto`` directly.

Submodules (``data_crypto.aes`` / ``.transport`` / ``.transport_apis`` /
``.keystash``) have their own shim files re-exporting the moved modules.
"""

from flops_agent.crypto import *  # noqa: F401,F403
from flops_agent.crypto import (  # noqa: F401  explicit re-export (mirrors old __all__)
    AesGcmError,
    aes_gcm_encrypt,
    aes_gcm_decrypt,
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
