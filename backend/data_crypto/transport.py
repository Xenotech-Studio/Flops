"""Compatibility shim — moved to ``flops_agent.crypto.transport``.

Re-exports the moved objects (same function objects → shared ``lru_cache``,
single loaded private key), so behavior is identical to the pre-move module.
"""

from flops_agent.crypto.transport import *  # noqa: F401,F403
from flops_agent.crypto.transport import (  # noqa: F401
    DEFAULT_PRIV_PATH,
    ENV_VAR,
    TransportError,
    decrypt_with_transport_priv,
    encrypt_with_transport_pub,
    public_key_pem,
    reset_transport_cache,
)
