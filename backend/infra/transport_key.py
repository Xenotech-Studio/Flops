"""Flops deployment defaults for the framework transport-key helper.

``flops_agent.crypto.transport`` deliberately has a generic framework default
(``~/.flops/secrets/transport.priv``). The Flops product deployment keeps its
long-lived transport key at the historical production path below, so product
entrypoints must set ``TRANSPORT_PRIVATE_KEY_PATH`` before unwrapping K_conv /
K_agent wires or deriving service-side credentials from the transport key.
"""
from __future__ import annotations

import os


TRANSPORT_PRIVATE_KEY_ENV = "TRANSPORT_PRIVATE_KEY_PATH"
FLOPS_TRANSPORT_PRIVATE_KEY_PATH = "/home/ubuntu/secrets/transport.priv"


def ensure_transport_private_key_path() -> str:
    """Set the Flops transport private-key path unless the environment overrides it."""
    return os.environ.setdefault(
        TRANSPORT_PRIVATE_KEY_ENV,
        FLOPS_TRANSPORT_PRIVATE_KEY_PATH,
    )


# Import side effect is intentional: modules that decrypt transport-wrapped keys
# can import this module before calling flops_agent.crypto.transport helpers.
ensure_transport_private_key_path()


__all__ = [
    "FLOPS_TRANSPORT_PRIVATE_KEY_PATH",
    "TRANSPORT_PRIVATE_KEY_ENV",
    "ensure_transport_private_key_path",
]
