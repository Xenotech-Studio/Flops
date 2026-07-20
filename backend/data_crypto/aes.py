"""Compatibility shim — moved to ``flops_agent.crypto.aes``."""

from flops_agent.crypto.aes import *  # noqa: F401,F403
from flops_agent.crypto.aes import (  # noqa: F401
    AesGcmError,
    NONCE_LEN,
    KEY_LEN,
    aes_gcm_encrypt,
    aes_gcm_decrypt,
)
