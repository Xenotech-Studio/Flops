"""Pure transport regressions; real function bodies with browser IO replaced."""
import ast
import asyncio
import difflib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

import pytest


@pytest.fixture
def crawler():
    source = Path(__file__).parents[1] / 'agent/tools/flowdoc/crawler.py'
    tree = ast.parse(source.read_text())
    names = {'_edit_payload', '_first_error', 'crawl_import_to_doc'}
    selected = ast.Module(body=[n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names], type_ignores=[])
    scope = dict(Any=Any, Dict=Dict, List=List, Optional=Optional, difflib=difflib, json=json, cast=cast)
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
