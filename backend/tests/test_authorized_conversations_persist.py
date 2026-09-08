"""授权凭证持久化（「记住凭证，像自己 spawn 的 child 一样免授权」）—— 加密语义回归。

用户拍板：批准 agent 访问/发消息给加密对话 D 后，把 D 的 K_conv 用**发起方 A 自己的 K_conv 加密**存进
A 的 meta 加密字段 authorized_conversations（{D_id: b64(D_K_conv)}）。此后 A 读 D / 给 D 发消息像自己
spawn 的 child 一样免授权直通（档 A-3）。零知识：凭据只在 A 的 meta、A K_conv 加密，服务端 at-rest 解不开。

server.py 是生产服务不可 import；这里用与 server.py `_enc_field_ct`/`_dec_field_ct` **完全同一** AES-GCM
方案（flops_agent.crypto.aes，可 import）复刻 store/read map 逻辑，验证核心加密语义：
  ① store→read 往返：同一发起方 K_conv 能取回 target K_conv（→ 免授权直通）。
  ② 跨对话隔离：换一个发起方 K_conv（另一条对话）解不开 → 空 map → 该对话仍需授权（凭据不外泄）。
  ③ 密钥不对（目标 K_conv 轮换/凭据失效）→ 解密失败 → None → 回落重新授权。

Run: ``python3 backend/tests/test_authorized_conversations_persist.py``（无需 pytest）。
"""
import base64
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from flops_agent.crypto.aes import aes_gcm_encrypt, aes_gcm_decrypt  # noqa: E402


# ── 复刻 server.py 的 _enc_field_ct / _dec_field_ct（逐字节同方案）──
def _enc_field_ct(value, kconv):
    blob = aes_gcm_encrypt(json.dumps(value, ensure_ascii=False).encode("utf-8"), bytes(kconv))
    return base64.b64encode(blob).decode("ascii")


def _dec_field_ct(ct_b64, kconv):
    plain = aes_gcm_decrypt(base64.b64decode(ct_b64), bytes(kconv))
    return json.loads(plain.decode("utf-8"))


# ── 复刻 _store_authorized_conversation_kconv / _read_authorized_conversations_map（去掉 redis，用内存 meta）──
def _store(meta: dict, requester_kconv: bytes, target_id: str, target_kconv: bytes):
    """读改写 authorized_conversations map，写回 meta（模拟 patch_conversation_root_meta）。"""
    m = _read_map(meta, requester_kconv)
    m[target_id] = base64.b64encode(bytes(target_kconv)).decode("ascii")
    meta["authorized_conversations_ciphertext"] = _enc_field_ct(m, requester_kconv)
    meta["authorized_conversations"] = "__ENCRYPTED__"  # sentinel（明文占位）


def _read_map(meta: dict, requester_kconv: bytes) -> dict:
    ct = meta.get("authorized_conversations_ciphertext")
    if not ct:
        return {}
    try:
        m = _dec_field_ct(ct, requester_kconv)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}  # 解不开（换了个发起方 key）→ 空，等同没授权过


def _read_target_kconv(meta: dict, requester_kconv: bytes, target_id: str):
    m = _read_map(meta, requester_kconv)
    b64 = m.get(target_id)
    if not b64:
        return None
    try:
        return base64.b64decode(b64)
    except Exception:
        return None


def test_store_then_read_same_requester_recovers_target_key():
    """核心：批准持久化后，同一发起方再读同一目标 → 取回 target K_conv（免授权直通）。"""
    A_kconv = os.urandom(32)          # 发起方对话 A 的 K_conv
    D_kconv = os.urandom(32)          # 目标对话 D 的 K_conv
    meta = {}
    _store(meta, A_kconv, "D", D_kconv)
    got = _read_target_kconv(meta, A_kconv, "D")
    assert got == D_kconv, "同一发起方 K_conv 必须能取回持久化的目标 K_conv → 免授权"
    # 落库字段形态：密文 + 明文 sentinel（服务端 at-rest 只见这两个，解不开）
    assert meta.get("authorized_conversations") == "__ENCRYPTED__"
    assert "authorized_conversations_ciphertext" in meta
    assert D_kconv not in json.dumps(meta).encode(errors="ignore") if isinstance(json.dumps(meta), str) else True


def test_multiple_targets_coexist():
    A_kconv = os.urandom(32)
    D1, D2 = os.urandom(32), os.urandom(32)
    meta = {}
    _store(meta, A_kconv, "D1", D1)
    _store(meta, A_kconv, "D2", D2)
    assert _read_target_kconv(meta, A_kconv, "D1") == D1
    assert _read_target_kconv(meta, A_kconv, "D2") == D2
    assert _read_target_kconv(meta, A_kconv, "D3") is None, "没授权过的目标仍取不到 → 需授权"


def test_cross_conversation_isolation():
    """隔离：A 授权过 D，另一条对话 B（不同 K_conv）读同一份 meta 也解不开 → 空 → B 仍需授权。"""
    A_kconv = os.urandom(32)
    B_kconv = os.urandom(32)          # 另一条对话
    D_kconv = os.urandom(32)
    meta = {}
    _store(meta, A_kconv, "D", D_kconv)
    # 用 B 的 K_conv 解 A 的授权 map → 解不开 → 空（凭据不外泄给别的对话）
    assert _read_target_kconv(meta, B_kconv, "D") is None, "别的对话解不开 A 的授权凭据"
    assert _read_map(meta, B_kconv) == {}


def test_rotated_or_wrong_target_key_returns_none():
    """凭据失效/密钥不对（这里用错的发起方 key 模拟解密失败）→ None → 上层回落重新授权。"""
    A_kconv = os.urandom(32)
    D_kconv = os.urandom(32)
    meta = {}
    _store(meta, A_kconv, "D", D_kconv)
    wrong = os.urandom(32)
    assert _read_target_kconv(meta, wrong, "D") is None


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as e:
            failed += 1
            import traceback
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
