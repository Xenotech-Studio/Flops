"""Compatibility shim — moved to ``flops_agent.crypto.crypto_context``.

Re-exports the moved functions (identity-preserved), so both this path and
``flops_agent.crypto.crypto_context`` operate on the SAME underlying
``ContextVar`` objects — the per-request K_conv / K_agent transport is shared,
not duplicated.
"""

from flops_agent.crypto.crypto_context import *  # noqa: F401,F403
from flops_agent.crypto.crypto_context import (  # noqa: F401
    set_active_kconv,  # pyright: ignore[reportUnusedImport]
    get_active_kconv,  # pyright: ignore[reportUnusedImport]
    clear_active_kconv,  # pyright: ignore[reportUnusedImport]
    set_active_kagent,  # pyright: ignore[reportUnusedImport]
    get_active_kagent,  # pyright: ignore[reportUnusedImport]
    clear_active_kagent,  # pyright: ignore[reportUnusedImport]
)
