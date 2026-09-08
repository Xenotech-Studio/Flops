"""Compatibility shim — moved to ``flops_agent.crypto.message_crypto``.

Preserves both absolute (``conversation_system.message_crypto``) and relative
(``from .message_crypto import ...`` in store.py / fork.py) import sites.
"""

from flops_agent.crypto.message_crypto import *  # noqa: F401,F403
from flops_agent.crypto.message_crypto import (  # noqa: F401
    encrypt_message_for_storage,  # pyright: ignore[reportUnusedImport]
    decrypt_message_for_use,  # pyright: ignore[reportUnusedImport]
    merge_preexisting_ciphertext,  # pyright: ignore[reportUnusedImport]
)
