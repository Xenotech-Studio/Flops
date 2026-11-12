"""Pure transport regressions; real function bodies with browser IO replaced."""
import ast
import asyncio
import difflib
import json
import importlib.util
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, cast

import pytest
from urllib.parse import quote
from infra.device_attribution import current_origin_device_id


@pytest.fixture
def crawler():
    source = Path(__file__).parents[1] / 'agent/tools/flowdoc/crawler.py'
    tree = ast.parse(source.read_text())
    names = {'_edit_payload', '_first_error', 'crawl_import_to_doc', '_materialize_visuals'}
    selected = ast.Module(body=[n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names], type_ignores=[])
    scope = dict(Any=Any, Dict=Dict, List=List, Optional=Optional, Tuple=Tuple, difflib=difflib, json=json, cast=cast)
    scope.update(quote=quote, current_origin_device_id=current_origin_device_id)
    exec(compile(selected, str(source), 'exec'), scope)
    return scope


def apply_utf16(base, edits):
    raw = base.encode('utf-16-le')
    for edit in reversed(edits):
        raw = raw[:edit['start'] * 2] + edit['new_string'].encode('utf-16-le') + raw[edit['end'] * 2:]
    return raw.decode('utf-16-le')


@pytest.mark.parametrize('base,target', [
    ('😀 before\n\nKeep\n\nold', '😀 after\n\nKeep\n\nnew'),
    ('Start\n\nKeep\n\nEnd', '```js\n\nKeep\n\n```'),
    ('A\n\nB\n\nC', 'A\n\nC'),
    ('abc', '$& $` $\' 😀'),
])
def test_payload_offsets_are_javascript_utf16(crawler, base, target):
    payload = crawler['_edit_payload'](base, target)
    assert payload['base_markdown'] == base
    assert apply_utf16(base, payload['replacements']) == target


def test_disjoint_edits_do_not_authorize_the_unchanged_middle(crawler):
    base = 'Start\n\nKeep\n\nEnd'
    edits = crawler['_edit_payload'](base, '```js\n\nKeep\n\n```')['replacements']
    assert len(edits) == 2
    assert edits[0]['end'] <= base.index('Keep')
    assert edits[1]['start'] >= base.index('Keep') + len('Keep')


def test_full_edit_fallback_keeps_its_base_and_ranges(crawler):
    calls = []

    class Client:
        async def session(self, steps, **kwargs):
            calls.append(steps)
            return {'results': [{'ok': True, 'value': 'ok'}] * 5 + [{'ok': True, 'value': '[]'}] * 2 + [{'ok': True, 'value': ''}] * 2}

    crawler['_get_browser_client'] = Client
    crawler['_materialize_visuals'] = lambda texts, **kwargs: (texts, [])
    result = asyncio.run(crawler['crawl_import_to_doc']('http://unused.invalid', 'scratch', 'New\n\nKeep', '', edit_base_markdown='Old\n\nKeep'))
    assert result['success'] is True
    injection = calls[0][2]['js']
    assert 'window.__IMPORT_EDIT__ = ' in injection
    payload = json.loads(injection.split('window.__IMPORT_EDIT__ = ', 1)[1].split(';', 1)[0])
    assert apply_utf16(payload['base_markdown'], payload['replacements']) == 'New\n\nKeep'


def test_explicit_cross_block_scope_is_not_shrunk_to_only_changed_characters(crawler):
    base = 'Start\n\nKeep\n\nEnd'
    payload = crawler['_edit_payload'](base, '```js\n' + base + '\n```', [(0, len(base))])
    assert payload['allowed_ranges'] == [{'start': 0, 'end': len(base)}]
    assert apply_utf16(base, payload['replacements']) == '```js\n' + base + '\n```'


def test_large_repetitive_report_keeps_disjoint_changes(crawler):
    base = 'Before\n\n' + ('Evidence 中文 😀\n\n' * 2500) + 'After\n'
    target = 'New before\n\n' + ('Evidence 中文 😀\n\n' * 2500) + 'New after\n'
    payload = crawler['_edit_payload'](base, target)
    assert len(payload['replacements']) == 2
    assert apply_utf16(base, payload['replacements']) == target


@pytest.mark.parametrize('text,rejected', [
    ('```flowdoc-visual html id=vis_test```', True),
    ('```flowdoc-visual\nid=vis_test\n```', True),
    ('````md\n```flowdoc-visual id=vis_test\n```\n````', False),
    ('```flowdoc-visual svg id=vis_deleted\n<svg/>\n```', False),
])
def test_real_materialization_gate_before_browser_io(crawler, monkeypatch, text, rejected):
    path = Path(__file__).parents[1] / 'agent/tools/flowdoc/visual_materialize.py'
    spec = importlib.util.spec_from_file_location('test_wire', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setitem(sys.modules, 'agent.tools.flowdoc.visual_materialize', module)
    calls = []

    class Client:
        async def session(self, steps, **kwargs):
            calls.append(steps)
            return {'results': [{'ok': True, 'value': 'ok'}] * 5 + [{'ok': True, 'value': '[]'}] * 2 + [{'ok': True, 'value': ''}] * 2}

    crawler['_get_browser_client'] = Client
    result = asyncio.run(crawler['crawl_import_to_doc']('http://unused.invalid', 'scratch', text, ''))
    assert result['success'] is not rejected
    assert bool(calls) is not rejected
    if rejected:
        assert result['body_unchanged'] is True
        assert result['validation_errors']
        if '\nid=' in text:
            assert result['validation_errors'][0]['suggested_markdown'] == '```flowdoc-visual id=vis_test\n```'
        else:
            assert 'invalid-fence-info' in result['error']


def test_edit_tool_materializes_complete_context_and_keeps_authorized_scope(crawler):
    source = Path(__file__).parents[1] / 'agent/tools/flowdoc/tools.py'
    tree = ast.parse(source.read_text())
    names = {'doc_edit_as_md_handler', '_splice_replacements'}
    selected = ast.Module(body=[n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names], type_ignores=[])
    base = '````md\nINSERT\n````\n\nTail\n'
    old, new = 'INSERT', '```flowdoc-visual id=vis_test\n```'
    start = base.index(old)
    calls = []

    async def export(*args, **kwargs):
        return {'success': True, 'markdown': base}

    async def write(*args, **kwargs):
        calls.append((args, kwargs))
        return {'success': True}

    crawler.update({
        '_parse_edit_spec_from_payload': lambda _: ({'mode': 'exact', 'old_string': old, 'new_string': new}, None),
        '_extract_access_token': lambda _: '',
        'crawl_export_doc': export,
        'crawl_import_to_doc': write,
        '_resolve_edit_spec_in_document': lambda *args, **kwargs: ([(start, start + len(old))], None, None),
        '_markdown_change_digest': lambda *args: {},
    })
    exec(compile(selected, str(source), 'exec'), crawler)
    result = asyncio.run(crawler['doc_edit_as_md_handler']('scratch', new, old_string=old, base_url='http://unused.invalid', auth_header=''))
    assert result['success'] is True
    args, kwargs = calls[0]
    assert args[2] == base.replace(old, new)
    assert kwargs['edit_base_markdown'] == base
    assert kwargs['edit_ranges'] == [(start, start + len(old))]
    assert kwargs['edit_focus'] == (old, new)
    assert 'edit_new_string' not in kwargs


def test_create_failure_reports_created_document_and_preserves_validation_details():
    source = Path(__file__).parents[1] / 'agent/tools/flowdoc/tools.py'
    tree = ast.parse(source.read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == 'doc_create_from_md_handler')
    async def create(*args, **kwargs):
        return {'id': 'scratch'}
    async def imported(*args, **kwargs):
        return {'success': False, 'error': 'bad reference', 'body_unchanged': True,
                'validation_errors': [{'code': 'misplaced-visual-reference', 'suggested_markdown': 'example'}]}
    scope = dict(Dict=Dict, Any=Any, create_document=create, crawl_import_to_doc=imported, _extract_access_token=lambda _: '')
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(source), 'exec'), scope)
    result = asyncio.run(scope[fn.name]('', 'test', 'bad input', base_url='unused', auth_header=''))
    assert result['success'] is False and result['document_created'] is True
    assert result['doc_id'] == 'scratch' and result['body_unchanged'] is True
    assert result['validation_errors'][0]['suggested_markdown'] == 'example'
    assert '文档已创建' in result['error']
