#!/usr/bin/env python3
"""Tier 3 用户密码恢复 helper —— **只在离线设备跑**。

参见 docs/devdoc/tier3-recovery-sop.md。

子命令：
  unwrap   用 steven.key 解 k_user_envelope，输出 K_user base64
  rewrap   给定 K_user + 新密码 + user_id，输出新 SRP 三件套 + 新 k_user_blob

要求：cryptography + argon2-cffi（用 srptools 也行；这里直接复用 backend 同款 deps）。

⚠️ 离线机器规则：
  - 物理隔离 / 飞行模式 / 拔网线
  - 跑完 shred steven.key 缓存 / 关机
  - **绝对不要把这个脚本部署到生产服务器上**
"""

from __future__ import annotations

import argparse
import base64
import json
import secrets
import sys
from typing import Tuple

try:
    from argon2.low_level import Type, hash_secret_raw
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError as e:
    sys.stderr.write(
        f"missing dep: {e}\nrun: pip install cryptography argon2-cffi srptools\n"
    )
    sys.exit(2)


KEY_LEN = 32
NONCE_LEN = 12

# 必须与 backend/subsystems/user_system/srp_helper.py 完全一致
ARGON2_OPTS = dict(time_cost=3, memory_cost=64 * 1024, parallelism=4, hash_len=32, type=Type.ID)


def _derive_srp_password(plaintext: str, salt_hex: str) -> str:
    raw = hash_secret_raw(
        secret=plaintext.encode("utf-8"),
        salt=bytes.fromhex(salt_hex),
        **ARGON2_OPTS,
    )
    return raw.hex()


def _derive_kdk(srp_password_hex: str, salt_hex: str, user_id: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_LEN,
        salt=bytes.fromhex(salt_hex),
        info=b"kuser/" + user_id.encode("utf-8"),
    ).derive(bytes.fromhex(srp_password_hex))


def _aes_gcm_encrypt(plaintext: bytes, key: bytes) -> bytes:
    nonce = secrets.token_bytes(NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, plaintext, None)
    return nonce + ct


def _aes_gcm_decrypt(blob: bytes, key: bytes) -> bytes:
    nonce = blob[:NONCE_LEN]
    ct = blob[NONCE_LEN:]
    return AESGCM(key).decrypt(nonce, ct, None)


def cmd_unwrap(args: argparse.Namespace) -> int:
    """读 steven.key + envelope (base64) → 解出 K_user 字节，输出 base64。"""
    priv_pem = open(args.priv, "rb").read()
    priv = serialization.load_pem_private_key(priv_pem, password=None)
    if not isinstance(priv, rsa.RSAPrivateKey):
        sys.stderr.write("steven.key is not an RSA private key\n")
        return 1
    envelope_b64 = args.envelope_b64.strip()
    if not envelope_b64:
        sys.stderr.write("--envelope-b64 is empty\n")
        return 1
    ct = base64.b64decode(envelope_b64)
    try:
        k_user = priv.decrypt(
            ct,
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
    except Exception as e:
        sys.stderr.write(f"OAEP decrypt failed: {e}\n")
        return 1
    if len(k_user) != KEY_LEN:
        sys.stderr.write(
            f"decrypted K_user has wrong length {len(k_user)} (expected {KEY_LEN}). "
            "envelope might be corrupted.\n"
        )
        return 1
    print(base64.b64encode(k_user).decode("ascii"))
    return 0


def cmd_rewrap(args: argparse.Namespace) -> int:
    """给定 K_user base64 + user_id + 新密码：算出新 SRP 三件套 + 新 k_user_blob。

    与服务端 set_srp_credentials 字段一一对应 —— admin 把输出 4 项分别写回 Redis user 记录。
    """
    try:
        k_user = base64.b64decode(args.k_user_b64.strip())
    except Exception as e:
        sys.stderr.write(f"--k-user-b64 decode failed: {e}\n")
        return 1
    if len(k_user) != KEY_LEN:
        sys.stderr.write(f"K_user must be {KEY_LEN} bytes (got {len(k_user)})\n")
        return 1

    user_id = args.user_id.strip()
    new_password = args.new_password
    if not user_id or not new_password:
        sys.stderr.write("--user-id and --new-password are required\n")
        return 1

    # 1) 新 salt（16B 随机）
    new_salt_bytes = secrets.token_bytes(16)
    new_salt_hex = new_salt_bytes.hex()

    # 2) srp_password = argon2id(new_password, new_salt)
    new_srp_pw_hex = _derive_srp_password(new_password, new_salt_hex)

    # 3) verifier = g^x mod N（用 srptools 复用 backend 同款 PRIME_2048）
    try:
        from srptools import SRPContext, constants
        from srptools.utils import hex_from
    except ImportError:
        sys.stderr.write("missing dep srptools；pip install srptools\n")
        return 2
    ctx = SRPContext(
        user_id, new_srp_pw_hex,
        prime=constants.PRIME_2048,
        generator=constants.PRIME_2048_GEN,
        hash_func=constants.HASH_SHA_256,
        bits_random=1024, bits_salt=128,
    )
    x = ctx.get_common_password_hash(new_salt_bytes)
    v = ctx.get_common_password_verifier(x)
    verifier_h = hex_from(v)
    new_verifier_hex = verifier_h.decode("ascii") if isinstance(verifier_h, bytes) else verifier_h

    # 4) password_envelope = RSA-OAEP(new_password, steven.pub)
    pub_pem_path = args.pub if args.pub else None
    if not pub_pem_path:
        sys.stderr.write(
            "--pub (steven.pub) is required for password envelope; "
            "without it the new account will have no boss-recovery envelope\n"
        )
        return 1
    pub_pem = open(pub_pem_path, "rb").read()
    pub = serialization.load_pem_public_key(pub_pem)
    if not isinstance(pub, rsa.RSAPublicKey):
        sys.stderr.write("steven.pub is not an RSA public key\n")
        return 1
    pw_env_ct = pub.encrypt(
        new_password.encode("utf-8"),
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    new_password_envelope = base64.b64encode(pw_env_ct).decode("ascii")

    # 5) 新 KDK + 重封 K_user
    new_kdk = _derive_kdk(new_srp_pw_hex, new_salt_hex, user_id)
    new_k_user_blob = base64.b64encode(_aes_gcm_encrypt(k_user, new_kdk)).decode("ascii")

    # 6) k_user_envelope 不变（K_user 没变）—— 但为了简化 admin 写回流程，
    #    一并 emit 出新的一份（同样 K_user，OAEP 内置随机所以密文每次不一样）
    k_user_envelope = base64.b64encode(
        pub.encrypt(
            k_user,
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()),
                algorithm=hashes.SHA256(),
                label=None,
            ),
        )
    ).decode("ascii")

    out = {
        "srp_salt": new_salt_hex,
        "srp_verifier": new_verifier_hex,
        "password_envelope": new_password_envelope,
        "k_user_blob": new_k_user_blob,
        "k_user_envelope_optional_rewrap": k_user_envelope,
    }
    print(json.dumps(out, indent=2, ensure_ascii=False))
    sys.stderr.write(
        "\n[INFO] write the 4 main fields back to Redis user:{uid}; "
        "k_user_envelope_optional_rewrap is the same K_user re-enveloped (you can "
        "leave the old field as-is — it's still valid).\n"
    )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)

    p_unwrap = sp.add_parser("unwrap", help="steven.key 解 k_user_envelope → K_user base64")
    p_unwrap.add_argument("--priv", required=True, help="steven.key 路径（RSA-4096 PEM 无口令）")
    p_unwrap.add_argument("--envelope-b64", required=True, help="k_user_envelope 字段（base64）")
    p_unwrap.set_defaults(func=cmd_unwrap)

    p_rewrap = sp.add_parser("rewrap", help="K_user + 新密码 + user_id → 新 SRP 三件套 + k_user_blob")
    p_rewrap.add_argument("--k-user-b64", required=True, help="step 'unwrap' 输出的 K_user base64")
    p_rewrap.add_argument("--user-id", required=True)
    p_rewrap.add_argument("--new-password", required=True, help="新明文密码（用户协商好的）")
    p_rewrap.add_argument("--pub", required=True, help="steven.pub 路径（用于新 password_envelope）")
    p_rewrap.set_defaults(func=cmd_rewrap)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
