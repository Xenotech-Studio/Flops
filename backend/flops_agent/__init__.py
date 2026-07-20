"""FLOPS agent framework — extractable kernel.

This package is the independently-installable core of FLOPS, carved out of the
product per the《FLOPS：开源的服务式agent框架》strategy (P1 kernel extraction).

Subpackages
-----------
- ``flops_agent.crypto`` — user-data cryptography engine: AES-256-GCM helpers,
  the RSA transport keypair (wire wrapping of K_conv / K_agent), and the kernel
  keyring keystash (hot-reload survival of session keys). Depends only on the
  standard library + ``cryptography``; it has **no** dependency on any product
  module (Redis, FastAPI app wiring, user_system, agentf, …).

The product currently imports this package via the shared ``backend/`` sys.path
root (``backend/flops_agent``). It also ships its own ``pyproject.toml`` so it can
be ``pip install -e`` -ed as a standalone dependency — the "reverse-install" step —
without any change to the consuming code.

Compatibility: the legacy import path ``data_crypto.*`` is preserved as thin
re-export shims (``backend/data_crypto/``) so existing call sites keep working
unchanged.
"""

__all__ = ["crypto"]

__version__ = "0.1.0"
