"""Shared wire contract. No store/server imports and no real user data."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
SPEC = importlib.util.spec_from_file_location('flowdoc_visual_wire_under_test', ROOT / 'backend/agent/tools/flowdoc/visual_materialize.py')
assert SPEC and SPEC.loader
wire = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wire)
# Both JS and Python consume this exact fixture in the shared editor submodule.
CASES = json.loads((ROOT / 'FlopsWeb/src/flowdoc-editor-core/__fixtures__/protocol/markdown-wire.json').read_text())


@pytest.mark.parametrize('sample', CASES, ids=lambda sample: sample['name'])
def test_shared_contract(sample):
    calls = []

    def resolver(vid):
        calls.append(vid)
        return {'mode': 'svg', 'code': '<svg/>', 'rev': 'test', 'png': 'https://example.invalid/test.png'}

    output, errors = wire.materialize(sample['markdown'], resolver)
    if sample.get('error'):
        assert errors[0]['code'] == sample['error']
        assert output == sample['markdown']
        assert not calls
    else:
        assert not errors
        assert calls == sample['ids']
        assert wire.find_shorthand_ids(sample['markdown']) == sample['ids']
        if calls:
            assert '<svg/>' in output
            assert not wire.find_shorthand_ids(output)
        else:
            assert output == sample['markdown']


@pytest.mark.parametrize('record', [{}, {'mode': 'svg', 'code': ''}, {'mode': 'bad', 'code': '<svg/>'}])
def test_empty_or_invalid_store_records_fail(record):
    text = '```flowdoc-visual id=vis_test\n```'
    output, errors = wire.materialize(text, lambda _: record)
    assert output == text
    assert errors[0]['code'] == 'unresolved-visual'


def test_missing_or_forbidden_reference_never_produces_partial_output():
    text = '```flowdoc-visual id=vis_ok\n```\n\n```flowdoc-visual id=vis_missing\n```'

    def resolver(vid):
        if vid == 'vis_missing':
            raise ValueError('not found or forbidden')
        return {'mode': 'svg', 'code': '<svg/>'}

    output, errors = wire.materialize(text, resolver)
    assert output == text
    assert errors[0]['visual_id'] == 'vis_missing'
    assert '引用无法解析' in wire.format_errors(errors)
    assert '文档未做任何修改' not in wire.format_errors(errors)


def test_materialized_body_with_fences_round_trips_and_stays_self_contained():
    code = '<script>\n```\n1. a\n2. b\n</script>'
    output, errors = wire.materialize('```flowdoc-visual id=vis_test\n```', lambda _: {'mode': 'html', 'code': code})
    assert not errors
    assert output.startswith('````flowdoc-visual html')
    blocks, errors = wire._scan_fences(output)
    assert not errors
    assert blocks[0]['body'] == code
    assert wire.materialize(output, lambda _: pytest.fail('complete source must not query the store')) == (output, [])


def test_crlf_multiple_references_and_layout_overrides():
    text = '> ```flowdoc-visual id=vis_test title=Here w=480\r\n> ```\r\n\r\nTail'
    output, errors = wire.materialize(text, lambda _: {'mode': 'svg', 'code': '<svg/>', 'title': 'Store title'})
    assert not errors
    assert 'title=Here' in output and 'w=480' in output
    assert '> <svg/>' in output
    assert output.endswith('\r\n\r\nTail')


def test_reference_inserted_inside_an_existing_code_example_is_never_resolved():
    # Tools now materialize this complete candidate, never the isolated new_string.
    base = '````markdown\nPLACEHOLDER\n````\n\nTail'
    candidate = base.replace('PLACEHOLDER', '```flowdoc-visual id=vis_test\n```')
    output, errors = wire.materialize(candidate, lambda _: pytest.fail('example must be opaque'))
    assert output == candidate
    assert not errors


def test_misplaced_reference_has_copyable_correction():
    _, errors = wire.materialize('```flowdoc-visual\nid=vis_test\n```', lambda _: pytest.fail('no lookup'))
    assert errors[0]['suggested_markdown'] == '```flowdoc-visual id=vis_test\n```'
    assert errors[0]['suggested_markdown'] in wire.format_errors(errors)
