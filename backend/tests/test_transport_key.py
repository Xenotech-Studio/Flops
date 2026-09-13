"""Product transport-key composition and legacy wire compatibility."""

import os
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flops_agent.crypto import (
    decrypt_with_transport_priv,
    encrypt_with_transport_pub,
    public_key_pem,
    transport_key_from_pem,
)
from infra.transport_key import (
    TRANSPORT_KEY,
    _private_key_der_from_pem,
    github_credentials_master_key,
    transport_private_key_der,
)


def _rsa_pem() -> bytes:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _legacy_encrypt(private_key: rsa.RSAPrivateKey, plaintext: bytes) -> bytes:
    return private_key.public_key().encrypt(
        plaintext,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )


def test_explicit_transport_key_decrypts_legacy_oaep_wire():
    pem = _rsa_pem()
    legacy_private_key = serialization.load_pem_private_key(pem, password=None)
    assert isinstance(legacy_private_key, rsa.RSAPrivateKey)
    transport_key = transport_key_from_pem(pem)
    plaintext = b"32-byte-conversation-key-payload!"

    legacy_ciphertext = _legacy_encrypt(legacy_private_key, plaintext)
    assert decrypt_with_transport_priv(transport_key, legacy_ciphertext) == plaintext

    new_ciphertext = encrypt_with_transport_pub(transport_key, plaintext)
    assert legacy_private_key.decrypt(
        new_ciphertext,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    ) == plaintext
    assert public_key_pem(transport_key) == legacy_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def test_product_transport_import_does_not_mutate_environment(monkeypatch):
    monkeypatch.delenv("TRANSPORT_PRIVATE_KEY_PATH", raising=False)
    repo = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.pop("TRANSPORT_PRIVATE_KEY_PATH", None)
    env["PYTHONPATH"] = (
        f"{repo / 'backend'}:{repo / 'backend' / 'flops_agent' / 'src'}"
        + (f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else "")
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os; "
                "import infra.transport_key; "
                "print(os.environ.get('TRANSPORT_PRIVATE_KEY_PATH'))"
            ),
        ],
        cwd=str(repo),
        env=env,
        check=True,
        text=True,
        capture_output=True,
    )
    assert result.stdout.strip() == "None"


def test_product_der_and_github_master_key_match_legacy_derivation():
    legacy_der = _private_key_der_from_pem(
        Path(__import__("config").FLOPS_TRANSPORT_PRIVATE_KEY_PATH).read_bytes()
    )
    assert transport_private_key_der() == legacy_der
    expected = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"flops-github-cred-aes-key-v1"
    ).derive(legacy_der)
    assert github_credentials_master_key() == expected
    assert public_key_pem(TRANSPORT_KEY).startswith("-----BEGIN PUBLIC KEY-----")
