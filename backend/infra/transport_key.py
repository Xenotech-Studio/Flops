"""Product-owned transport-key composition.

The framework accepts an already-created :class:`TransportKey`; resolving the
Flops deployment's PEM path and retaining product-specific key material belong
here instead. This module is imported during server boot, so configuration
errors fail fast rather than appearing on an encrypted request.
"""

from __future__ import annotations

from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from flops_agent.crypto import TransportError, transport_key_from_pem


def _read_transport_private_key_pem() -> bytes:
    try:
        from config import FLOPS_TRANSPORT_PRIVATE_KEY_PATH
    except Exception as exc:
        raise TransportError(
            "FLOPS_TRANSPORT_PRIVATE_KEY_PATH must be configured in config.py"
        ) from exc
    if not isinstance(FLOPS_TRANSPORT_PRIVATE_KEY_PATH, str) or not FLOPS_TRANSPORT_PRIVATE_KEY_PATH:  # pyright: ignore[reportUnnecessaryIsInstance] -- deployment config remains runtime input
        raise TransportError("FLOPS_TRANSPORT_PRIVATE_KEY_PATH must be a non-empty path")
    path = Path(FLOPS_TRANSPORT_PRIVATE_KEY_PATH).expanduser()
    try:
        return path.read_bytes()
    except OSError as exc:
        raise TransportError(f"cannot read transport private key at {path}") from exc


def _private_key_der_from_pem(pem: bytes) -> bytes:
    """Serialize Flops's service key exactly as the legacy credential path did."""
    private_key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise TransportError("transport key is not RSA")
    return private_key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


_TRANSPORT_PRIVATE_KEY_PEM = _read_transport_private_key_pem()
TRANSPORT_KEY = transport_key_from_pem(_TRANSPORT_PRIVATE_KEY_PEM)
_TRANSPORT_PRIVATE_KEY_DER = _private_key_der_from_pem(_TRANSPORT_PRIVATE_KEY_PEM)
_GITHUB_CREDENTIALS_HKDF_INFO = b"flops-github-cred-aes-key-v1"
_GITHUB_CREDENTIALS_MASTER_KEY = HKDF(
    algorithm=hashes.SHA256(), length=32, salt=None, info=_GITHUB_CREDENTIALS_HKDF_INFO
).derive(_TRANSPORT_PRIVATE_KEY_DER)


def transport_private_key_der() -> bytes:
    """Return the legacy PKCS#8 DER form for product-only key derivation."""
    return _TRANSPORT_PRIVATE_KEY_DER


def github_credentials_master_key() -> bytes:
    """Return the unchanged AES key for Flops's GitHub credential envelopes."""
    return _GITHUB_CREDENTIALS_MASTER_KEY


__all__ = ["TRANSPORT_KEY", "github_credentials_master_key", "transport_private_key_der"]
