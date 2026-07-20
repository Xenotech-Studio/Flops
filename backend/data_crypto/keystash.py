"""Compatibility shim — moved to ``flops_agent.crypto.keystash``.

Re-exports the moved module's public API. The underlying libkeyutils handle and
its process-global state live in ``flops_agent.crypto.keystash`` (single
instance), so ``data_crypto.keystash`` and ``flops_agent.crypto.keystash`` share
the same keyring session.
"""

from flops_agent.crypto.keystash import *  # noqa: F401,F403
from flops_agent.crypto.keystash import (  # noqa: F401
    put,
    take,
    peek,
    evict,
    available,
)
