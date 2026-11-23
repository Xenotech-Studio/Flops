"""端口转发中继：设备认证（真实 user_system token + 隔离 Redis）与中继状态机（假传输，无网络）。

主线是**越权取不到**：别的账号、没注册的设备、冒称别的 device_id、偷来的授权、超窗的字节，
以及撤权 / 过期 / 掉线之后长连接一定被清掉。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any, Dict, List, Optional, Tuple

import pytest
import redis
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, ".."))

from subsystems.port_relay_system import AuthError, DeviceIdentity, Limits, RedisDeviceAuthority, RelayHub  # noqa: E402
from subsystems.port_relay_system.data import token_hash  # noqa: E402
from subsystems.port_relay_system.protocol import STREAM_WINDOW, decode_data, encode_data  # noqa: E402
from subsystems.port_relay_system.pairing import RedisPairingAuthority  # noqa: E402
from subsystems.user_system import issue_or_reuse_access_token  # noqa: E402


# ====================================================================== 设备认证（真实 token 键 + 隔离 Redis）

@pytest.fixture
def r() -> "redis.Redis[bytes]":
    return redis.Redis(host="localhost", port=6379, db=7)  # 由根 conftest 重定向到本次测试的临时 Redis


def _user() -> str:
    return f"pf_relay_test_{uuid.uuid4().hex[:10]}"


@pytest.fixture
def credentials() -> Dict[Tuple[str, str], str]:
    return {}


@pytest.fixture
def auth(r: Any, credentials: Dict[Tuple[str, str], str]) -> RedisDeviceAuthority:
    # 测试预先登记凭据归属。生产装配没有这个校验器。
    return RedisDeviceAuthority(r, device_credential_lookup=lambda user, token: credentials.get((user, token)))


def _login(r: Any, credentials: Dict[Tuple[str, str], str], user: str, device: str,
           device_name: Optional[str] = None) -> str:
    token = issue_or_reuse_access_token(r, user, device_name or f"name-{device}")
    credentials[user, token] = device
    r.sadd(f"local_executors:{user}", device)
    return token


def _logout(r: Any, user: str, token: str) -> None:
    r.delete(f"access_token:{user}:{token}", f"access_token_lookup:{token}")


def test_valid_login_and_verified_registered_device_authenticates(r: Any, credentials: Any, auth: RedisDeviceAuthority):
    user = _user()
    tok = _login(r, credentials, user, "dev_a")
    ident = auth.authenticate(tok, "dev_a")
    assert (ident.user_id, ident.device_id) == (user, "dev_a")


def test_production_default_requires_device_credential(r: Any, credentials: Any):
    user = _user()
    tok = _login(r, credentials, user, "dev_a")
    with pytest.raises(AuthError, match="device_credential_unavailable"):
        RedisDeviceAuthority(r).authenticate(tok, "dev_a")
    assert r.mget(f"portfwd:devbind:{user}:dev_a", f"portfwd:tokbind:{token_hash(tok)}") == [None, None]


@pytest.mark.parametrize("token", ["", "nope", None, 12, "x" * 300])
def test_invalid_token_rejected(auth: RedisDeviceAuthority, token: Any):
    with pytest.raises(AuthError) as exc:
        auth.authenticate(token, "dev_a")
    assert exc.value.code == "invalid_token"


@pytest.mark.parametrize("device", ["", None, "a b", "a:b", "x" * 200, 7])
def test_malformed_device_rejected(r: Any, credentials: Any, auth: RedisDeviceAuthority, device: Any):
    tok = _login(r, credentials, _user(), "dev_a")
    with pytest.raises(AuthError) as exc:
        auth.authenticate(tok, device)
    assert exc.value.code == "invalid_device"


def test_unregistered_device_rejected(r: Any, credentials: Any, auth: RedisDeviceAuthority):
    user = _user()
    tok = _login(r, credentials, user, "dev_a")
    r.srem(f"local_executors:{user}", "dev_a")
    with pytest.raises(AuthError) as exc:
        auth.authenticate(tok, "dev_a")
    assert exc.value.code == "device_not_registered"


def test_device_registered_under_other_account_rejected(r: Any, credentials: Any, auth: RedisDeviceAuthority):
    first, second = _user(), _user()
    _login(r, credentials, first, "dev_v")
    tok = _login(r, credentials, second, "dev_m")
    with pytest.raises(AuthError) as exc:
        auth.authenticate(tok, "dev_v")
    assert exc.value.code == "device_credential_mismatch"


def test_first_binding_requires_verified_device_match(r: Any, credentials: Any, auth: RedisDeviceAuthority):
    user = _user()
    _login(r, credentials, user, "dev_a")
    tok_b = _login(r, credentials, user, "dev_b")
    with pytest.raises(AuthError, match="device_credential_mismatch"):
        auth.authenticate(tok_b, "dev_a")
    assert r.mget(f"portfwd:devbind:{user}:dev_a", f"portfwd:tokbind:{token_hash(tok_b)}") == [None, None]


def test_competing_valid_credentials_bind_only_one_pair(r: Any, credentials: Any, auth: RedisDeviceAuthority):
    user = _user()
    tokens = [_login(r, credentials, user, "dev_a", name) for name in ("original", "replacement")]
    start = Barrier(2, timeout=5)

    def bind(token: str) -> Optional[DeviceIdentity]:
        start.wait()
        try:
            return auth.authenticate(token, "dev_a")
        except AuthError as exc:
            assert exc.code == "device_bound_to_other_credential"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(bind, tokens))
    accepted = [ident for ident in results if ident is not None]
    assert len(accepted) == 1
    winner = accepted[0]
    assert auth.still_valid(winner)
    assert r.get(f"portfwd:devbind:{user}:dev_a") == winner.token_hash.encode()
    loser_token = next(token for token in tokens if token != winner.token)
    assert r.get(f"portfwd:tokbind:{token_hash(loser_token)}") is None


def test_binding_released_when_old_token_revoked(r: Any, credentials: Any, auth: RedisDeviceAuthority):
    user = _user()
    old = _login(r, credentials, user, "dev_a")
    auth.authenticate(old, "dev_a")
    _logout(r, user, old)
    new = _login(r, credentials, user, "dev_a", device_name="renamed")
    ident = auth.authenticate(new, "dev_a")
    assert auth.still_valid(ident)
    assert r.get(f"portfwd:tokbind:{token_hash(old)}") is None


def test_still_valid_tracks_revocation(r: Any, credentials: Any, auth: RedisDeviceAuthority):
    user = _user()
    tok = _login(r, credentials, user, "dev_a")
    ident = auth.authenticate(tok, "dev_a")
    assert auth.still_valid(ident)
    r.srem(f"local_executors:{user}", "dev_a")
    assert not auth.still_valid(ident)
    r.sadd(f"local_executors:{user}", "dev_a")
    assert auth.still_valid(ident)
    _logout(r, user, tok)
    assert not auth.still_valid(ident)


@pytest.mark.parametrize("changed_side", ["device", "token"])
def test_still_valid_requires_both_binding_directions(r: Any, credentials: Any, auth: RedisDeviceAuthority,
                                                      changed_side: str):
    user = _user()
    tok = _login(r, credentials, user, "dev_a")
    ident = auth.authenticate(tok, "dev_a")
    key = f"portfwd:devbind:{user}:dev_a" if changed_side == "device" else f"portfwd:tokbind:{ident.token_hash}"
    r.delete(key)
    assert not auth.still_valid(ident)


# ====================================================================== 显式设备配对 / 持有证明

def _key() -> Tuple[Ed25519PrivateKey, str]:
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    import base64
    return private, base64.b64encode(public).decode("ascii")


def _sign(private: Ed25519PrivateKey, challenge: str) -> str:
    import base64
    return base64.b64encode(private.sign(base64.b64decode(challenge))).decode("ascii")


def _pair(authority: RedisPairingAuthority, token: str, device: str,
          private: Ed25519PrivateKey, public: str) -> str:
    pending = authority.begin_pairing(token, device, public)
    return authority.complete_pairing(pending, _sign(private, pending.challenge))


def _prove(authority: RedisPairingAuthority, token: str, device: str,
           private: Ed25519PrivateKey, public: str) -> DeviceIdentity:
    pending = authority.begin_auth(token, device, public)
    return authority.complete_auth(pending, _sign(private, pending.challenge))


def test_explicit_pairing_then_fresh_possession_proof_authenticates(r: Any, credentials: Any):
    user, device = _user(), "dev_pair"
    token = _login(r, credentials, user, device)
    private, public = _key()
    authority = RedisPairingAuthority(r)
    key_id = _pair(authority, token, device, private, public)
    ident = _prove(authority, token, device, private, public)
    assert ident.credential_id == key_id
    assert authority.still_valid(ident)


def test_unpaired_device_is_default_denied(r: Any, credentials: Any):
    token = _login(r, credentials, _user(), "dev_unpaired")
    _private, public = _key()
    with pytest.raises(AuthError, match="device_not_paired"):
        RedisPairingAuthority(r).begin_auth(token, "dev_unpaired", public)


def test_pairing_does_not_trust_claimed_device_id(r: Any, credentials: Any):
    user = _user()
    token_a = _login(r, credentials, user, "dev_a")
    token_b = _login(r, credentials, user, "dev_b")
    private, public = _key()
    authority = RedisPairingAuthority(r)
    _pair(authority, token_a, "dev_a", private, public)
    with pytest.raises(AuthError, match="device_not_paired"):
        authority.begin_auth(token_b, "dev_b", public)


def test_proof_is_one_shot_and_wrong_signature_consumes_challenge(r: Any, credentials: Any):
    token = _login(r, credentials, _user(), "dev_once")
    private, public = _key()
    wrong, _ = _key()
    authority = RedisPairingAuthority(r)
    pending = authority.begin_pairing(token, "dev_once", public)
    with pytest.raises(AuthError, match="invalid_proof"):
        authority.complete_pairing(pending, _sign(wrong, pending.challenge))
    with pytest.raises(AuthError, match="proof_expired"):
        authority.complete_pairing(pending, _sign(private, pending.challenge))
    assert not r.exists(next(r.scan_iter(match="portfwd:device-key:*:dev_once"), b"missing"))


def test_captured_auth_proof_cannot_be_replayed(r: Any, credentials: Any):
    token = _login(r, credentials, _user(), "dev_replay")
    private, public = _key()
    authority = RedisPairingAuthority(r)
    _pair(authority, token, "dev_replay", private, public)
    first = authority.begin_auth(token, "dev_replay", public)
    signature = _sign(private, first.challenge)
    authority.complete_auth(first, signature)
    with pytest.raises(AuthError, match="proof_expired"):
        authority.complete_auth(first, signature)
    second = authority.begin_auth(token, "dev_replay", public)
    with pytest.raises(AuthError, match="invalid_proof"):
        authority.complete_auth(second, signature)


def test_revocation_invalidates_live_identity_and_allows_explicit_repair(r: Any, credentials: Any):
    token = _login(r, credentials, _user(), "dev_revoke")
    first_private, first_public = _key()
    authority = RedisPairingAuthority(r)
    _pair(authority, token, "dev_revoke", first_private, first_public)
    ident = _prove(authority, token, "dev_revoke", first_private, first_public)
    assert authority.revoke(ident)
    assert not authority.still_valid(ident)
    with pytest.raises(AuthError, match="device_not_paired"):
        authority.begin_auth(token, "dev_revoke", first_public)
    second_private, second_public = _key()
    _pair(authority, token, "dev_revoke", second_private, second_public)
    assert authority.still_valid(_prove(authority, token, "dev_revoke", second_private, second_public))


# ====================================================================== 中继状态机（假传输）

class FakeTransport:
    def __init__(self) -> None:
        self.texts: List[Dict[str, Any]] = []
        self.frames: List[Tuple[int, bytes]] = []
        self.closed: Optional[Tuple[int, str]] = None

    async def send_text(self, data: str) -> None:
        self.texts.append(json.loads(data))

    async def send_bytes(self, data: bytes) -> None:
        decoded = decode_data(data)
        assert decoded is not None
        self.frames.append(decoded)

    async def close(self, code: int, reason: str) -> None:
        self.closed = (code, reason)

    def of(self, kind: str) -> List[Dict[str, Any]]:
        return [m for m in self.texts if m.get("type") == kind]


class StubAuthority:
    def __init__(self) -> None:
        self.valid = True

    def authenticate(self, token: Any, claimed_device_id: Any) -> DeviceIdentity:
        user, _, dev = str(token).partition("/")
        return DeviceIdentity(user_id=user, device_id=dev, token_hash="h", token=str(token))

    def still_valid(self, ident: DeviceIdentity) -> bool:
        return self.valid


async def _session(hub: RelayHub, user: str, dev: str) -> Tuple[Any, FakeTransport]:
    t = FakeTransport()
    ident = await hub.authenticate({"type": "hello", "v": 1, "access_token": f"{user}/{dev}", "device_id": dev})
    return await hub.register(t, ident), t


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def _req(hub: RelayHub, sess: Any, t: FakeTransport, msg: Dict[str, Any]) -> Dict[str, Any]:
    t.texts.clear()
    await hub.on_text(sess, json.dumps(msg))
    await _settle()
    return t.texts[-1]


async def _setup(limits: Optional[Limits] = None):
    hub = RelayHub(StubAuthority(), limits)
    a, ta = await _session(hub, "alice", "dev_a")
    b, tb = await _session(hub, "alice", "dev_b")
    exp = await _req(hub, a, ta, {"type": "export", "req": 1, "port": 5173})
    imp = await _req(hub, b, tb, {"type": "import", "req": 2, "export": exp["export"]})
    return hub, (a, ta), (b, tb), exp["export"], imp["grant"]


async def _open(hub: RelayHub, b: Any, tb: FakeTransport, a: Any, ta: FakeTransport, grant: str, sid: int = 1) -> int:
    ta.texts.clear()
    await hub.on_text(b, json.dumps({"type": "open", "stream": sid, "grant": grant}))
    await _settle()
    xsid = ta.of("open")[-1]["stream"]
    await hub.on_text(a, json.dumps({"type": "open_ok", "stream": xsid}))
    await _settle()
    return xsid


def test_relay_forwards_bytes_without_target_address():
    async def run() -> None:
        hub, (a, ta), (b, tb), export_id, grant = await _setup()
        ta.texts.clear()
        await hub.on_text(b, json.dumps({"type": "open", "stream": 1, "grant": grant}))
        await _settle()
        open_msg = ta.of("open")[-1]
        # 导出方只拿到 export_id 和流号：中继不下发任何地址 / 端口
        assert set(open_msg) == {"type", "stream", "export"} and open_msg["export"] == export_id
        assert open_msg["stream"] % 2 == 0
        await hub.on_text(a, json.dumps({"type": "open_ok", "stream": open_msg["stream"]}))
        await _settle()
        assert tb.of("open_ok")[-1]["stream"] == 1
        await hub.on_bytes(b, encode_data(1, b"GET / HTTP/1.1\r\n\r\n"))
        await hub.on_bytes(a, encode_data(open_msg["stream"], b"HTTP/1.1 200 OK\r\n\r\n"))
        assert ta.frames[-1] == (open_msg["stream"], b"GET / HTTP/1.1\r\n\r\n")
        assert tb.frames[-1] == (1, b"HTTP/1.1 200 OK\r\n\r\n")
    asyncio.run(run())


def test_cross_account_cannot_see_or_import():
    async def run() -> None:
        hub, (a, ta), _b, export_id, _g = await _setup()
        m, tm = await _session(hub, "mallory", "dev_m")
        assert (await _req(hub, m, tm, {"type": "list", "req": 1}))["exports"] == []
        assert (await _req(hub, m, tm, {"type": "import", "req": 2, "export": export_id}))["code"] == "not_found"
    asyncio.run(run())


def test_self_import_rejected():
    async def run() -> None:
        hub, (a, ta), _b, export_id, _g = await _setup()
        assert (await _req(hub, a, ta, {"type": "import", "req": 3, "export": export_id}))["code"] == "self_import"
    asyncio.run(run())


def test_grant_is_bound_to_importer_session():
    async def run() -> None:
        hub, _a, _b, _e, grant = await _setup()
        c, tc = await _session(hub, "alice", "dev_c")
        await hub.on_text(c, json.dumps({"type": "open", "stream": 1, "grant": grant}))
        await _settle()
        assert tc.of("open_fail")[-1]["reason"] == "grant_invalid"
    asyncio.run(run())


def test_importer_stream_ids_must_be_odd():
    async def run() -> None:
        hub, _a, (b, tb), _e, grant = await _setup()
        reply = await _req(hub, b, tb, {"type": "open", "req": 9, "stream": 2, "grant": grant})
        assert reply.get("code") == "bad_stream"
    asyncio.run(run())


def test_flow_control_violation_closes_stream():
    async def run() -> None:
        hub, (a, ta), (b, tb), _e, grant = await _setup(Limits(window=1024))
        xsid = await _open(hub, b, tb, a, ta, grant)
        await hub.on_bytes(b, encode_data(1, b"x" * 1024))
        await hub.on_bytes(b, encode_data(1, b"x"))
        await _settle()
        assert tb.of("close")[-1]["reason"] == "flow_control_violation"
        assert ta.of("close")[-1] == {"type": "close", "stream": xsid, "reason": "flow_control_violation"}
        assert not a.streams and not b.streams
    asyncio.run(run())


def test_credit_restores_window():
    async def run() -> None:
        hub, (a, ta), (b, tb), _e, grant = await _setup(Limits(window=1024))
        xsid = await _open(hub, b, tb, a, ta, grant)
        for _ in range(4):
            await hub.on_bytes(b, encode_data(1, b"x" * 1024))
            await hub.on_text(a, json.dumps({"type": "credit", "stream": xsid, "n": 1024}))
        await _settle()
        assert len(ta.frames) == 4 and not tb.of("close")
        assert tb.of("credit")[-1] == {"type": "credit", "stream": 1, "n": 1024}
    asyncio.run(run())


def test_close_reason_done_is_forwarded_and_others_abort():
    async def run() -> None:
        hub, (a, ta), (b, tb), _e, grant = await _setup()
        xsid = await _open(hub, b, tb, a, ta, grant)
        await hub.on_text(a, json.dumps({"type": "close", "stream": xsid, "reason": "done"}))
        await _settle()
        assert tb.of("close")[-1] == {"type": "close", "stream": 1, "reason": "done"}
        await _open(hub, b, tb, a, ta, grant, sid=3)
        await hub.on_text(b, json.dumps({"type": "close", "stream": 3, "reason": "anything"}))
        await _settle()
        assert ta.of("close")[-1]["reason"] == "peer_closed"
    asyncio.run(run())


def test_unexport_revokes_grants_and_closes_streams():
    async def run() -> None:
        hub, (a, ta), (b, tb), export_id, grant = await _setup()
        await _open(hub, b, tb, a, ta, grant)
        await _req(hub, a, ta, {"type": "unexport", "req": 5, "export": export_id})
        await _settle()
        assert tb.of("close")[-1]["reason"] == "export_revoked"
        assert tb.of("revoked")[-1] == {"type": "revoked", "grant": grant, "reason": "export_revoked"}
        assert not hub.grants and not hub.exports and not b.streams
    asyncio.run(run())


def test_exporter_disconnect_tears_down_importers():
    async def run() -> None:
        hub, (a, ta), (b, tb), _e, grant = await _setup()
        await _open(hub, b, tb, a, ta, grant)
        await hub.close_session(a, "disconnected")
        await _settle()
        assert tb.of("revoked")[-1]["reason"] == "exporter_offline"
        assert tb.of("close") and not b.streams and not hub.grants
    asyncio.run(run())


def test_grant_expires_without_renew_and_renew_extends():
    async def run() -> None:
        hub, (a, ta), (b, tb), _e, grant = await _setup(Limits(grant_ttl_s=0.6, revalidate_interval_s=0.2))
        await asyncio.sleep(0.4)
        assert (await _req(hub, b, tb, {"type": "renew", "req": 7, "grant": grant}))["type"] == "renew_ok"
        await asyncio.sleep(0.4)
        assert grant in hub.grants
        await asyncio.sleep(1.5)
        assert grant not in hub.grants
        assert any(m.get("reason") == "expired" for m in tb.of("revoked"))
    asyncio.run(run())


def test_revalidation_failure_closes_sessions():
    async def run() -> None:
        hub, (a, ta), (b, tb), _e, grant = await _setup(Limits(revalidate_interval_s=0.2))
        await _open(hub, b, tb, a, ta, grant)
        hub.authority.still_valid = lambda ident: False  # type: ignore[method-assign]
        await asyncio.sleep(1.2)
        assert ta.closed is not None and ta.closed[1] == "revoked"
        assert tb.closed is not None and not hub.sessions and not hub.grants and not hub.exports
    asyncio.run(run())


def test_limits_enforced():
    async def run() -> None:
        limits = Limits(max_exports_per_device=1, max_streams_per_grant=2, max_grants_per_device=1)
        hub, (a, ta), (b, tb), export_id, grant = await _setup(limits)
        assert (await _req(hub, a, ta, {"type": "export", "req": 1, "port": 3000}))["code"] == "too_many_exports"
        assert (await _req(hub, b, tb, {"type": "import", "req": 1, "export": export_id}))["code"] == "too_many_imports"
        for sid in (1, 3):
            await hub.on_text(b, json.dumps({"type": "open", "stream": sid, "grant": grant}))
        await hub.on_text(b, json.dumps({"type": "open", "stream": 5, "grant": grant}))
        await _settle()
        assert tb.of("open_fail")[-1] == {"type": "open_fail", "stream": 5, "reason": "too_many_streams"}
    asyncio.run(run())


def test_new_session_for_same_device_replaces_old():
    async def run() -> None:
        hub, (a, ta), (b, tb), _e, grant = await _setup()
        a2, ta2 = await _session(hub, "alice", "dev_a")
        await _settle()
        assert ta.closed is not None and ta.closed[1] == "replaced"
        assert hub.sessions[("alice", "dev_a")] is a2 and not hub.exports
    asyncio.run(run())


def test_malformed_frames_close_session():
    async def run() -> None:
        hub = RelayHub(StubAuthority())
        s, t = await _session(hub, "alice", "dev_a")
        await hub.on_bytes(s, b"\x02\x00\x00\x00\x01xx")
        assert t.closed is not None and t.closed[1] == "bad_frame"
        s2, t2 = await _session(hub, "alice", "dev_b")
        await hub.on_text(s2, "x" * 5000)
        assert t2.closed is not None and t2.closed[1] == "control_too_large"
    asyncio.run(run())


def test_frame_codec_bounds():
    assert decode_data(encode_data(7, b"abc")) == (7, b"abc")
    assert decode_data(b"\x01\x00\x00\x00\x00") is None
    with pytest.raises(ValueError):
        encode_data(1, b"x" * (STREAM_WINDOW))
