"""Actual Desktop Core -> HTTP contract -> isolated backend, without sending a chat."""
import asyncio
import base64
import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from test_fork_checkpoints import env
from test_context_boundary_consistency import Conv, UID, MODEL, rounds, env as boundary_env
from agent.conversation_system.data import hybrid_store
from agent.identity_system.crypto import encrypt_agent_record_for_storage
from flops_agent.crypto import aes_gcm_encrypt
from infra import sqlite


@pytest.mark.parametrize('encrypted', [False, True])
@pytest.mark.parametrize('media', [False, True])
def test_actual_desktop_fork_and_existing_fork_readonly_recovery(env, encrypted, media, monkeypatch, tmp_path):
    desktop = Path(__file__).resolve().parents[2] / 'FlopsDesktop'
    if not (desktop / 'python_core').is_dir():
        pytest.skip('Desktop checkout required for cross-project contract')
    monkeypatch.syspath_prepend(str(desktop))
    from python_core.client import remote, srp_client
    from python_core.shared.service.runtime_service import RuntimeService
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (tmp_path / 'dad2026_priv.pem').write_bytes(private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (tmp_path / 'dad2026_pub.pem').write_bytes(private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    monkeypatch.setenv('FLOPS_DAD2026_KEY_DIR', str(tmp_path))
    import server
    monkeypatch.setattr(server, 'redis_client_user', env.r)
    monkeypatch.setattr(server.app.state, 'redis_user', env.r, raising=False)
    srp_client.clear_cached_kconv()
    srp_client.clear_cached_kagent()
    srp_client.clear_cached_conv_crypto_meta()
    kuser, kagent = os.urandom(32), os.urandom(32)
    agent_id = 'fork-encrypted-identity'
    record = encrypt_agent_record_for_storage({
        'agent_id': agent_id, 'user_id': UID, 'encrypted': True,
        'soul': 'Isolated persona for trustworthy fork accounting.',
        'memory': 'Isolated memory.', 'memory_recent': '', 'memory_days': {},
        'conversation_impressions': [],
        'k_agent_blob': base64.b64encode(aes_gcm_encrypt(kagent, kuser)).decode(),
    }, kagent)
    agent_record_key = f'agent:{UID}:{agent_id}'
    env.r.set(agent_record_key, json.dumps(record))
    source = Conv(env, rounds(12), encrypted=encrypted)
    meta = {'bound_agent_id': agent_id}
    if encrypted:
        meta['k_conv_blob'] = base64.b64encode(aes_gcm_encrypt(source.k, kuser)).decode()
    env.db.patch_meta(source.cid, meta, owner_id=UID)
    assert source.compact().startswith('ok:')
    if media:
        from agent.conversation_system import context_usage
        monkeypatch.setattr(context_usage, 'strip_image_url_parts_for_nonvision_model', lambda wire, model: wire)
        session = source.load_session()
        session.append({'role': 'user', 'content': [
            {'type': 'text', 'text': 'Synthetic screenshot-equivalent image input'},
            {'type': 'image_url', 'image_url': {'url': 'https://invalid.example/fixture.png'}}]})
        source.sync(session)
    def assert_display(usage):
        if media:
            assert usage['basis'] == 'unknown' and usage['current_tokens'] is None
            assert usage['display_estimate']['tokens'] > 0
            assert usage['display_estimate']['omitted'] == {'image': 1}
        else:
            assert usage['current_tokens'] > 0 and usage['basis'] == 'wire_estimate'
    token = 'isolated-desktop-fork-token'
    env.r.set(f'user:{UID}', json.dumps({'id': UID}))
    env.r.set(f'access_token:{UID}:{token}', 'fixture-device')
    env.r.set(f'access_token_lookup:{token}', UID)
    requests = []

    def request_json(*, method, path, token=None, payload=None, query=None, **kwargs):
        requests.append((method, path, copy.deepcopy(payload)))
        async def perform():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://fixture') as client:
                res = await client.request(method, path, params=query, json=payload,
                                           headers={'Authorization': f'Bearer {token}'})
                assert res.status_code == 200, res.text[:300]
                return res.json()
        return asyncio.run(perform())

    monkeypatch.setattr(remote, 'request_json', request_json)
    monkeypatch.setattr(srp_client, 'fetch_transport_pubkey', lambda *a: server.TRANSPORT_KEY.public_pem)
    svc = RuntimeService.__new__(RuntimeService)
    session = SimpleNamespace(user_id=UID, server_base_url='http://fixture', access_token=token,
                              device_id='fixture-device', k_user_base64=base64.b64encode(kuser).decode())
    svc._load_session_or_raise = lambda: session
    svc.client_remote = remote.ClientRemote()
    result = svc.continue_conversation({'conversation_id': source.cid, 'src_title': 'Isolated'})
    child = result['conversation']
    cid = child['id']
    fork_body = next(body for method, path, body in requests if path.endswith('/continue'))
    assert fork_body['k_agent_wire'] and fork_body['k_agent_wire'] != base64.b64encode(kagent).decode()
    assert bool(fork_body.get('k_child_wire')) == encrypted
    assert_display(child['context_usage'])
    assert child['context_usage']['last_input'] is None
    assert child['context_usage']['model_id'] == MODEL
    assert 'context_usage_snapshot' not in child

    # Reproduce the old Desktop request exactly: independent K_agent omitted.
    legacy_body = {k: v for k, v in fork_body.items() if k != 'k_agent_wire'}
    legacy_child = svc.client_remote.continue_conversation(
        base_url=session.server_base_url, access_token=token, device_id=session.device_id,
        conversation_id=source.cid, body=legacy_body)
    cid = legacy_child['id']
    assert legacy_child['context_usage']['current_tokens'] is None
    def stored():
        return tuple(sqlite.get_conn().execute('SELECT * FROM conversations WHERE id=?', (cid,)).fetchone())
    before = stored()
    agent_before = env.r.get(agent_record_key)
    old = request_json(method='GET', path=f'/api/conversations/{cid}', token=token,
                       query={'mark_read': 'false', 'messages_limit': '2'})
    assert old['context_usage']['current_tokens'] is None
    reopened = svc.get_conversation(cid, messages_limit=2, mark_read=False)['conversation']
    assert_display(reopened['context_usage'])
    if media and not encrypted and os.getenv('FLOPS_PARTIAL_USAGE_ARTIFACT'):
        Path(os.environ['FLOPS_PARTIAL_USAGE_ARTIFACT']).write_text(json.dumps(reopened['context_usage']))
    assert reopened['context_usage']['history_boundary'] == old['context_usage']['history_boundary']
    assert_display(svc.get_conversation_meta(cid)['conversation']['context_usage'])
    assert stored() == before
    assert env.r.get(agent_record_key) == agent_before
    assert hybrid_store.load_conversation_meta(env.r, UID, cid).get('context_usage_snapshot') is None
    assert not any('/chat' in path for _, path, _ in requests)

    # Missing and authenticated-but-wrong keys cannot certify placeholders.
    for bad_key in (None, os.urandom(32)):
        usage = svc.client_remote.preview_fork_context_usage(
            base_url=session.server_base_url, access_token=token, device_id=session.device_id,
            conversation_id=cid, k_agent_bytes=bad_key, k_conv_bytes=srp_client.get_cached_kconv(cid))['context_usage']
        assert usage['current_tokens'] is None
    if encrypted:
        usage = svc.client_remote.preview_fork_context_usage(
            base_url=session.server_base_url, access_token=token, device_id=session.device_id,
            conversation_id=cid, k_agent_bytes=kagent, k_conv_bytes=os.urandom(32))['context_usage']
        assert usage['current_tokens'] is None
    assert stored() == before
    srp_client.clear_cached_kconv()
    srp_client.clear_cached_kagent()
    srp_client.clear_cached_conv_crypto_meta()
