"""Compatibility shim — moved to ``flops_agent.crypto.crypto_context``.

Re-exports the moved functions (identity-preserved), so both this path and
``flops_agent.crypto.crypto_context`` operate on the SAME underlying
``ContextVar`` objects — the per-request K_conv / K_agent transport is shared,
not duplicated.
"""

from flops_agent.crypto.crypto_context import *  # noqa: F401,F403
from flops_agent.crypto.crypto_context import (  # noqa: F401
    set_active_kconv,
    get_active_kconv,
    clear_active_kconv,
    set_active_kagent,
    get_active_kagent,
    clear_active_kagent,
)
