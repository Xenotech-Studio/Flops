"""Fork display budgets use isolated child histories, never parent request totals."""
import asyncio
import json

import pytest

from test_fork_checkpoints import env, _fork_fixture, _three_checkpoints
from test_context_boundary_consistency import Conv, UID, MODEL, rounds, env as boundary_env
from agent.conversation_system import context_usage as cu, fork_usage
from agent.conversation_system.data import hybrid_store
from agent.crypto_system.crypto_context import get_active_kconv


def initialize(env, child, key, model=MODEL):
    asyncio.run(fork_usage.initialize_fork_usage(
        runtime=env.rt, redis=env.r, user_id=UID, conversation_id=child['id'],
        model_id=model, child_key=key))
    assert get_active_kconv() is None
    conv = hybrid_store.load_merged_conversation(env.r, UID, child['id'])
    return conv, cu.context_usage_for_api(conv, user_id=UID, conversation_id=child['id'], selected_model_id=model)


@pytest.mark.parametrize('encrypted', [False, True])
@pytest.mark.parametrize('checkpoint', [False, True])
def test_child_estimate_real_overhead_and_projection(env, encrypted, checkpoint):
    source = Conv(env, rounds(12), encrypted=encrypted)
    if checkpoint:
        assert source.compact().startswith('ok:')
    env.db.patch_meta(source.cid, {'bound_agent_id': 'default',
        'context_usage_snapshot': {'current_tokens': 9999999, 'model_id': 'old'},
        'context_projection_snapshot': {'total_projection_tokens': 9999999}}, owner_id=UID)
    before = source.state()
    child, key = _fork_fixture(env, source)
    assert 'context_usage_snapshot' not in child['meta']
    assert 'context_projection_snapshot' not in child['meta']
    conv, usage = initialize(env, child, key)
    assert usage['basis'] == 'wire_estimate'
    assert 0 < usage['current_tokens'] < 9999999
    assert usage['last_input'] is None
    assert usage['run_id'] == '' and usage['request_id'] == ''
    assert usage['model_id'] == MODEL
    assert usage['history_boundary']['message_count'] == child['message_count']
    assert conv[cu.SNAPSHOT_KEY]['anchor'] is None
    assert source.state() == before
    # Numeric store never retains system/history/keys; encrypted responses stay encrypted.
    assert 'synthetic question' not in json.dumps(conv[cu.SNAPSHOT_KEY])
    if encrypted:
        assert 'synthetic question' not in json.dumps(conv['messages'])
    switched = cu.context_usage_for_api(conv, user_id=UID, conversation_id=child['id'], selected_model_id='other')
    assert switched['current_tokens'] is None


def test_configuration_changes_and_first_new_turn_invalidate_preview(env, monkeypatch):
    source = Conv(env, rounds(2))
    env.db.patch_meta(source.cid, {'bound_agent_id': 'default'}, owner_id=UID)
    child, key = _fork_fixture(env, source)
    conv, usage = initialize(env, child, key)
    assert usage['current_tokens'] > 0
    with monkeypatch.context() as m:
        m.setattr(cu, 'model_context_window_info', lambda _: {'tokens': 12345})
        assert cu.context_usage_for_api(conv, user_id=UID, conversation_id=child['id'],
                                        selected_model_id=MODEL)['current_tokens'] is None
    session = env.rt.load_session_sync(child['id'], owner_id=UID)
    session.append({'role': 'user', 'content': 'isolated followup'})
    from flops_agent.seams.database import sync_session
    sync_session(env.db, session)
    conv = hybrid_store.load_merged_conversation(env.r, UID, child['id'])
    assert cu.context_usage_for_api(conv, user_id=UID, conversation_id=child['id'],
                                    selected_model_id=MODEL)['current_tokens'] is None
    # The ordinary runner snapshot replaces the fork guard on first observation.
    wire = [{'role': 'user', 'content': 'new wire'}]
    obs = cu.observe_wire(wire, [], model_id=MODEL, run_id='new', request_id='new', step=1, meta=conv)
    snap = cu.build_snapshot(user_id=UID, conversation_id=child['id'], model_id=MODEL,
        run_id='new', request_id='new', step=1, meta=conv, messages=conv['messages'],
        wire=wire, tools=[], anchor=cu.anchor_with_usage(obs, {'input_tokens': 321}))
    result = cu.context_usage_for_api(conv, user_id=UID, conversation_id=child['id'], selected_model_id=MODEL, snapshot=snap)
    assert result['current_tokens'] == 321 and result['basis'] == 'input_usage_plus_estimate'


def test_encrypted_agent_without_key_remains_unknown(env):
    source = Conv(env, rounds(2), encrypted=True)
    env.db.patch_meta(source.cid, {'bound_agent_id': 'locked'}, owner_id=UID)
    env.r.set(f'agent:{UID}:locked', json.dumps({'encrypted': True, 'soul_ciphertext': 'opaque'}))
    child, key = _fork_fixture(env, source)
    conv, usage = initialize(env, child, key)
    assert usage['current_tokens'] is None
    assert cu.SNAPSHOT_KEY not in conv


def test_unmaterialized_media_stays_unknown(env, monkeypatch):
    source = Conv(env, [{'role': 'user', 'content': [
        {'type': 'text', 'text': 'isolated image'},
        {'type': 'image_url', 'image_url': {'url': 'https://invalid.example/fixture.png'}}]}])
    env.db.patch_meta(source.cid, {'bound_agent_id': 'default'}, owner_id=UID)
    # A vision model retains the image; no network image loader is invoked.
    monkeypatch.setattr(cu, 'strip_image_url_parts_for_nonvision_model', lambda wire, model: wire)
    child, key = _fork_fixture(env, source)
    _, usage = initialize(env, child, key)
    assert usage['basis'] == 'unknown' and usage['current_tokens'] is None
    assert usage['reason'] == 'final_wire_unavailable'


@pytest.mark.parametrize('encrypted', [False, True])
def test_summary_fallback_estimate_excludes_parent_future(env, encrypted, monkeypatch):
    source, archives = _three_checkpoints(env, encrypted)
    env.db.patch_meta(source.cid, {'bound_agent_id': 'default'}, owner_id=UID)
    from agent.conversation_system import fork
    read = fork._read_source_messages_and_compactions
    def earlier(*args, **kwargs):
        messages, compactions = read(*args, **kwargs)
        return messages[:archives[1].covers_exclusive_end], compactions
    monkeypatch.setattr(fork, '_read_source_messages_and_compactions', earlier)
    child, key = _fork_fixture(env, source)
    conv, usage = initialize(env, child, key)
    assert usage['basis'] == 'wire_estimate'
    summary_id = conv['active_context_summary_id']
    assert summary_id and summary_id != archives[1].id
    assert usage['history_boundary']['summary_id'] == summary_id
    assert [record['summary_text'] for record in conv['context_summaries']] == [archives[1].summary_text]
    assert len(conv['messages']) == archives[1].covers_exclusive_end


@pytest.mark.parametrize('change', ['history', 'model', 'agent', 'active', 'configuration', 'identity'])
def test_readonly_preview_rejects_concurrent_change(env, monkeypatch, change):
    source = Conv(env, rounds(2))
    env.db.patch_meta(source.cid, {'bound_agent_id': 'default'}, owner_id=UID)
    env.r.set(f'agent:{UID}:default', json.dumps({'soul': 'Synthetic nonempty persona'}))
    child, key = _fork_fixture(env, source)
    original = cu.build_snapshot
    def change_after_projection(**kwargs):
        snapshot = original(**kwargs)
        if change == 'history':
            session = env.rt.load_session_sync(child['id'], owner_id=UID)
            session.append({'role': 'user', 'content': 'isolated racing append'})
            from flops_agent.seams.database import sync_session
            sync_session(env.db, session)
        elif change == 'identity':
            env.r.set(f'agent:{UID}:default', json.dumps({'soul': 'Concurrent persona change'}))
        elif change == 'configuration':
            monkeypatch.setattr(cu, 'fork_configuration', lambda _: 'changed')
        else:
            field = {'model': 'model', 'agent': 'bound_agent_id', 'active': 'active_chat_v2_run_id'}[change]
            env.db.patch_meta(child['id'], {field: 'changed'}, owner_id=UID)
        return snapshot
    monkeypatch.setattr(cu, 'build_snapshot', change_after_projection)
    result = asyncio.run(fork_usage.initialize_fork_usage(
        runtime=env.rt, redis=env.r, user_id=UID, conversation_id=child['id'],
        model_id=MODEL, child_key=key, persist=False))
    assert result is None
    assert not hybrid_store.load_conversation_meta(env.r, UID, child['id']).get(cu.SNAPSHOT_KEY)


def test_readonly_empty_identity_does_not_seed_or_write(env):
    source = Conv(env, rounds(2))
    env.db.patch_meta(source.cid, {'bound_agent_id': 'empty-preview'}, owner_id=UID)
    child, key = _fork_fixture(env, source)
    for record in (None, {'soul': ''}):
        if record is not None:
            env.r.set(f'agent:{UID}:empty-preview', json.dumps(record))
        before = env.r.get(f'agent:{UID}:empty-preview')
        result = asyncio.run(fork_usage.initialize_fork_usage(
            runtime=env.rt, redis=env.r, user_id=UID, conversation_id=child['id'],
            model_id=MODEL, child_key=key, persist=False))
        assert result is None
        assert env.r.get(f'agent:{UID}:empty-preview') == before


def test_partial_display_omits_all_nontext_payloads_without_changing_budget():
    import copy
    wire = [{'role': 'system', 'content': 'synthetic system'}, {'role': 'user', 'content': [
        {'type': 'text', 'text': 'synthetic retained text'},
        {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'A' * 90000}},
        {'type': 'input_audio', 'data': 'B' * 80000},
        {'type': 'unrecognized', 'payload': 'C' * 70000}]}]
    before = copy.deepcopy(wire)
    partial = cu.partial_display_estimate(wire, [])
    assert partial['kind'] == 'partial' and partial['source'] == 'text_tools_projection'
    assert partial['omitted'] == {'image': 1, 'audio': 1, 'other': 1}
    assert 0 < partial['tokens'] < 1000
    assert wire == before
    assert 'synthetic' not in json.dumps(partial) and 'base64' not in json.dumps(partial)
    wire[-1]['content'][1]['image_url']['url'] = 'https://invalid.example/image.png'
    assert cu.partial_display_estimate(wire, []) == partial
    assert cu.partial_display_estimate([{'role': 'user', 'content': [{'type': 'image_url'}]}], []) is None
    assert cu.partial_display_estimate([{'role': 'user', 'content': 'text'}], []) is None


def test_partial_estimate_has_same_scope_history_and_model_validation(env, monkeypatch):
    source = Conv(env, [{'role': 'user', 'content': [
        {'type': 'text', 'text': 'text'}, {'type': 'image_url', 'image_url': {'url': 'https://invalid.example/image'}}]}])
    env.db.patch_meta(source.cid, {'bound_agent_id': 'default'}, owner_id=UID)
    monkeypatch.setattr(cu, 'strip_image_url_parts_for_nonvision_model', lambda wire, model: wire)
    child, key = _fork_fixture(env, source)
    conv, usage = initialize(env, child, key)
    assert usage['basis'] == 'unknown' and usage['current_tokens'] is None
    assert usage['display_estimate']['tokens'] > 0
    assert usage['display_estimate']['omitted'] == {'image': 1}
    assert usage['last_input'] is None and conv[cu.SNAPSHOT_KEY]['anchor'] is None
    for uid, cid, model in [(UID, child['id'], 'other'), ('foreign', child['id'], MODEL), (UID, 'other', MODEL)]:
        invalid = cu.context_usage_for_api(conv, user_id=uid, conversation_id=cid, selected_model_id=model)
        assert invalid.get('display_estimate') is None
    conv['history_revision_seq'] = 42
    assert cu.context_usage_for_api(conv, user_id=UID, conversation_id=child['id'], selected_model_id=MODEL).get('display_estimate') is None
