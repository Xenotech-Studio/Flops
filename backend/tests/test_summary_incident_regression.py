"""Synthetic regression for legacy timestamp saves and summary ownership."""
import copy
import json
import os

import pytest

from test_message_identity_invariant import Conv, UID, env as identity_env, rounds
from agent.conversation_system import context_policy
from agent.conversation_system.data import context_policy as persistence
from agent.conversation_system.fork import fork_conversation
from agent.conversation_system.store import save_merged_conversation
from flops_agent.engine import stable_compaction as stable
from infra.sqlite import get_conn


@pytest.fixture
def env(identity_env, monkeypatch, tmp_path):
    # Older suites repoint SQLite and leave module-level schema flags behind.
    # Give this regression its own database within the root sandbox.
    import threading
    from infra import sqlite
    from agent.conversation_system.data import conversation, message, compaction, run_boundary, compaction_diagnostics
    monkeypatch.setattr(sqlite, 'DB_PATH', tmp_path / 'incident.sqlite')
    monkeypatch.setattr(sqlite, '_local', threading.local())
    for module in (conversation, message, compaction, run_boundary, compaction_diagnostics):
        monkeypatch.setattr(module, '_schema_ready', False)
        module.init_schema()
    yield identity_env
    sqlite.get_conn().close()


@pytest.mark.parametrize('encrypted', [False, True])
def test_legacy_timestamp_full_save(env, encrypted):
    c = Conv(env, rounds(48), encrypted=encrypted)
    # Seed the old storage encoding, without touching any live data.
    with get_conn() as conn:
        for row in c.rows(True):
            meta = json.loads(row['metadata_json'] or '{}')
            if 'timestamp' in meta:
                meta['timestamp'] = '2026-11-20T01:02:03+00:00'
                conn.execute('UPDATE messages SET metadata_json=? WHERE conversation_id=? AND msg_id=?',
                             (json.dumps(meta), c.cid, row['msg_id']))
    assert c.compact().startswith('ok:')
    ids, (_, active) = c.ids(), c.state()
    merged = c.env.db.load_meta(c.cid, owner_id=UID)
    merged['messages'] = c.reloaded()
    with c.scope():
        save_merged_conversation(env.r, c.key, merged)
    assert c.ids() == ids, f"changed IDs: {sum(a != b for a, b in zip(c.ids(), ids))}"
    assert c.ensure(c.reloaded())['active_context_summary_id'] == active.id


@pytest.mark.parametrize('encrypted', [False, True])
def test_runtime_view_cannot_clear_persistent_summary(env, encrypted):
    c = Conv(env, rounds(8), encrypted=encrypted)
    assert c.compact().startswith('ok:')
    before = c.state()
    runtime = c.reloaded()[4:]
    try:
        c.ensure(runtime)
    except stable.ProjectionFailure:
        pass
    assert c.state() == before


@pytest.mark.parametrize('tail_edit', [False, True])
@pytest.mark.parametrize('encrypted', [False, True])
@pytest.mark.parametrize('version', [2, 3])
def test_fork_keeps_trust_origin_and_valid_prefix(env, tail_edit, encrypted, version):
    c = Conv(env, rounds(8), encrypted=encrypted)
    assert c.compact().startswith('ok:')
    state, active = c.state()
    trusted = copy.deepcopy(state)
    if version == 2:
        from agent.conversation_system import compress
        messages = c.reloaded()
        with c.scope():
            prepared = context_policy._prepared({'messages': messages, 'encrypted': encrypted})
        trusted = stable.initial_state(*compress.context_policy_config(), prepared, active,
                                       format_metadata=context_policy.format_message_metadata,
                                       window_usable=200_000)
    marker = {'source_verified': False, 'trusted_by': 'user', 'summary_id': active.id}
    trusted['legacy_summary_trust'] = marker
    trusted['reason'] = 'user_trusted_legacy_summary'
    assert persistence.compare_and_swap(UID, c.cid, state['projection_id'], trusted)
    if tail_edit:
        from agent.conversation_system.store import replace_conversation_message
        tail = {**c.reloaded()[-1], 'content': 'tail changed'}
        tail.pop('content_ciphertext', None)
        with c.scope():
            replace_conversation_message(env.r, c.key, len(c.ids()) - 1, tail)
    child = fork_conversation(env.r, UID, c.cid, new_title_plain='synthetic child',
                              k_parent=c.k, k_child=os.urandom(32) if encrypted else None, k_child_blob_b64='synthetic',
                              new_title_ciphertext='synthetic', wrapped_parent_kconv_b64='synthetic')
    child_state, child_active = persistence.load(UID, child['id'])
    assert child_active is not None and child_active.id != active.id
    assert child_active.summary_text == active.summary_text
    assert child_state['legacy_summary_trust'] == marker
    assert child_state['reason'] == 'user_trusted_legacy_summary'


@pytest.mark.parametrize('timestamp,same', [
    ('2026-11-20T01:02:03Z', True),
    ('2026-11-20T09:02:03+08:00', True),
    ('2026-11-19T17:02:03-08:00', True),
    ('2026-11-20T01:02:03.000000+00:00', True),
    ('2026-11-20T01:02:03.000001Z', False),
    ('2026-11-20T01:02:04Z', False),
    ('2026-11-20T01:02:03+08:00', False),
    ('invalid', False),
    (None, False),
])
@pytest.mark.parametrize('encrypted', [False, True])
def test_timestamp_identity_is_instant_not_spelling(env, timestamp, same, encrypted):
    c = Conv(env, rounds(1), encrypted=encrypted)
    ids = c.ids()
    messages = c.reloaded()
    messages[0]['metadata']['timestamp'] = timestamp
    with c.scope():
        save_merged_conversation(env.r, c.key, {
            **env.db.load_meta(c.cid, owner_id=UID), 'messages': messages})
    assert (c.ids()[0] == ids[0]) is same
    assert c.ids()[1:] == ids[1:]


@pytest.mark.parametrize('field,value,index,changed', [
    ('role', 'system', 0, True), ('content', 'edited', 0, True),
    ('tool_calls', [{'id': 'different-call', 'type': 'function', 'function': {'name': 'other', 'arguments': '{}'}}], 1, True), ('tool_call_id', 'new-call', 2, True),
    ('reasoning_content', 'new reasoning', 1, True), ('isMeta', True, 0, True),
    ('metadata', {'device_id': 'new-device'}, 0, True),
    ('metadata', {'flops_attachments': [{'url': 'synthetic'}]}, 0, True),
    ('metadata', {'responses_history': {'id': 'synthetic'}}, 1, True),
    ('metadata', {'reasoning_kind': 'new-kind'}, 1, True),
    ('metadata', {'audio': 'synthetic'}, 1, False),
    ('run_id', 'new-run', 1, False), ('arrival', 'injection', 0, False),
    ('reasoning_seconds', 9, 1, False),
])
@pytest.mark.parametrize('encrypted', [False, True])
def test_full_save_preserves_only_semantically_equal_messages(env, field, value, index, changed, encrypted):
    c = Conv(env, rounds(2), encrypted=encrypted)
    ids = c.ids()
    messages = c.reloaded()
    messages[index][field] = value
    messages[index].pop(field + '_ciphertext', None)
    with c.scope():
        save_merged_conversation(env.r, c.key, {
            **env.db.load_meta(c.cid, owner_id=UID), 'messages': messages})
    assert (c.ids()[index] != ids[index]) is changed
    assert c.ids()[:index] == ids[:index] and c.ids()[index+1:] == ids[index+1:]


def test_reconciliation_retries_when_canonical_history_changes_before_cas(env, monkeypatch):
    from agent.conversation_system.store import replace_conversation_message
    c = Conv(env, rounds(8))
    assert c.compact().startswith('ok:')
    stale = c.reloaded()
    replace_conversation_message(env.r, c.key, len(stale)-1, {**stale[-1], 'content': 'tail edit'})
    real_cas = persistence.compare_and_swap
    outcomes = []

    def race(*args, **kwargs):
        if not outcomes:
            first = c.reloaded()[0]
            replace_conversation_message(env.r, c.key, 0, {**first, 'content': 'prefix edit'})
        result = real_cas(*args, **kwargs)
        outcomes.append(result)
        return result

    monkeypatch.setattr(persistence, 'compare_and_swap', race)
    try:
        c.ensure(stale)
    except stable.ProjectionFailure:
        pass
    assert outcomes[0] is False and outcomes[-1] is True
    state, active = c.state()
    assert active is None and state['reason'] == 'summarized_history_rewritten'


@pytest.mark.parametrize('position', ['prefix', 'boundary', 'tail'])
@pytest.mark.parametrize('encrypted', [False, True])
def test_fork_retains_covered_empty_message_and_summary(env, position, encrypted):
    # Choose the boundary using the same policy, then put an empty message at
    # a known slot before compression. Fork only trims it outside coverage.
    c = Conv(env, rounds(8), encrypted=encrypted)
    assert c.compact().startswith('ok:')
    state, _ = c.state()
    index = {'prefix': 0, 'boundary': state['tail_start'] - 1, 'tail': len(c.ids())-1}[position]
    from agent.conversation_system.store import replace_conversation_message
    message = c.reloaded()[index]
    message = {**message, 'role': 'user', 'content': ''}
    message.pop('content_ciphertext', None)
    with c.scope():
        replace_conversation_message(env.r, c.key, index, message)
    # Certify this synthetic history before testing prefix retention.
    c.ensure(c.reloaded())
    if position != 'tail':
        assert c.compact().startswith('ok:')
    before = c.state()
    child = fork_conversation(env.r, UID, c.cid, new_title_plain='synthetic child',
                             k_parent=c.k, k_child=os.urandom(32) if encrypted else None,
                             k_child_blob_b64='synthetic', new_title_ciphertext='synthetic',
                             wrapped_parent_kconv_b64='synthetic')
    _, active = persistence.load(UID, child['id'])
    assert active is not None and active.id != before[1].id
    assert active.summary_text == before[1].summary_text
    assert c.state() == before


@pytest.mark.parametrize('encrypted', [False, True])
def test_formal_continue_api_summary_reload_project_and_edit(env, monkeypatch, encrypted):
    import asyncio
    import base64
    import server
    from agent.conversation_system.data import hybrid_store
    from agent.crypto_system.crypto_context import set_active_kconv, clear_active_kconv
    from flops_agent.crypto.transport import encrypt_with_transport_pub
    from agent.conversation_system.store import replace_conversation_message

    monkeypatch.setattr(server, 'redis_client_user', env.r)
    c = Conv(env, rounds(8), encrypted=encrypted)
    assert c.compact().startswith('ok:')
    source = c.state()
    child_key = os.urandom(32)
    body = {'new_title': 'synthetic child'}
    if encrypted:
        wire = lambda key: base64.b64encode(encrypt_with_transport_pub(server.TRANSPORT_KEY, key)).decode()
        body = dict(k_parent_wire=wire(c.k), k_child_wire=wire(child_key),
                    k_child_blob='synthetic', new_title_ciphertext='synthetic', wrapped_parent_kconv='synthetic')
    import httpx
    monkeypatch.setitem(server.app.dependency_overrides, server.get_current_user_id, lambda: UID)
    monkeypatch.setattr(server.app.state, 'redis_user', env.r, raising=False)

    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://synthetic') as client:
            response = await client.post(f'/api/conversations/{c.cid}/continue', json=body)
            assert response.status_code == 200, response.text
            return response.json()

    child = asyncio.run(request())
    cid = child['id']
    token = set_active_kconv(child_key) if encrypted else None
    try:
        current = hybrid_store.load_merged_conversation(None, UID, cid)
        current['messages'].append({'role': 'user', 'content': 'continue after fork'})
        save_merged_conversation(env.r, f'conversation:{UID}:{cid}', current)
        current = hybrid_store.load_merged_conversation(None, UID, cid)
        context_policy.ensure(UID, cid, current, None)
        projection = context_policy.project(current, fixed_overhead_tokens=0, format_metadata=lambda _: '')
        assert projection.tail_start == source[1].covers_exclusive_end
        assert any('Synthetic identity-invariant summary' in str(m.get('content')) for m in projection.messages)
        assert any(m.get('content') == 'continue after fork' for m in projection.messages)
        edited = {**current['messages'][0], 'content': 'actual prefix edit', '_content_is_replacement': True}
        edited.pop('content_ciphertext', None)
        replace_conversation_message(env.r, f'conversation:{UID}:{cid}', 0, edited)
        current = hybrid_store.load_merged_conversation(None, UID, cid)
        context_policy.ensure(UID, cid, current, None)
        assert current['active_context_summary_id'] is None
        assert c.state() == source
    finally:
        if token is not None:
            clear_active_kconv(token)


@pytest.mark.parametrize('invalid', ['legacy-version', 'active-pointer', 'coverage'])
def test_fork_rejects_unverified_or_inconsistent_summary(env, invalid):
    from agent.conversation_system.fork import _verified_fork_compaction
    from dataclasses import asdict
    c = Conv(env, rounds(8))
    assert c.compact().startswith('ok:')
    state, active = c.state()
    meta = {stable.STATE_KEY: copy.deepcopy(state), 'active_context_summary_id': active.id}
    records = [asdict(active)]
    if invalid == 'legacy-version':
        meta[stable.STATE_KEY]['history_digest_version'] = 1
    elif invalid == 'active-pointer':
        meta[stable.STATE_KEY]['active_summary_id'] = 'different-summary'
    else:
        records[0]['covers_exclusive_end'] += 1
    assert _verified_fork_compaction(meta, c.reloaded(), records) == []


@pytest.mark.parametrize('zone', ['UTC', 'Asia/Shanghai', 'America/Los_Angeles'])
def test_time_comparison_does_not_depend_on_host_zone(monkeypatch, zone):
    from agent.conversation_system.message_semantics import compare_stored
    monkeypatch.setenv('TZ', zone)
    old = {'role': 'user', 'content': 'same', 'metadata': {'timestamp': '2026-11-20T01:02:03+00:00'}}
    for timestamp in ('2026-11-20T01:02:03Z', '2026-11-20T09:02:03+08:00'):
        assert compare_stored({**old, 'metadata': {'timestamp': timestamp}}, old, None).same
    assert not compare_stored({**old, 'metadata': {'timestamp': '2026-11-20T01:02:03+08:00'}}, old, None).same
