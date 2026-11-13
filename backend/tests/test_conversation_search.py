"""Run the real list route in an isolated app, without server startup or secrets."""
import ast
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, cast
from unittest.mock import Mock

import pytest
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.testclient import TestClient


@pytest.fixture
def search_api():
    app = FastAPI()
    rows = [
        {"id": "a", "user_id": "u", "title": "ALPHA plan", "updated_at": "2026-01-01", "flowtask_project_id": "p"},
        {"id": "b", "user_id": "u", "title": "Beta", "updated_at": "2026-01-04", "preview": "alpha"},
        {"id": "c", "user_id": "u", "title": "Alpha 中文", "updated_at": "2026-01-03"},
        {"id": "d", "user_id": "u", "title": "[encrypted title]", "encrypted": True},
        {"id": "e", "user_id": "u", "title": "Straße"},
    ]
    store = SimpleNamespace(
        list_user_conversation_cards=Mock(return_value=rows),
        list_conversation_id_updated_pairs=Mock(return_value=[("a", 123.0, 2), ("d", 456.0, 0)]),
        list_conversation_cards_by_ids=Mock(side_effect=lambda uid, ids: [r for r in rows if r["user_id"] == uid and r["id"] in ids]),
        list_user_conversations_slice=Mock(return_value=rows[:2]),
        count_user_conversations=Mock(return_value=len(rows)),
        list_user_conversations=Mock(return_value=rows),
    )
    ns = dict(globals(), app=app, get_current_user_id=lambda: "u", hybrid_store=store,
              _flatten_conv_meta_for_api=lambda row: row,
              _slim_client_context_for_conversation_list=lambda value: value,
              _chat_v2_run_is_live=lambda value: False,
              _inbox_snapshot_conv_pairs=lambda *a, **kw: [],
              running_bg_task_ids_by_conversation=lambda *a: {},
              _cloud_background_projection=lambda *a: {},
              redis_client_user=None, _json_dumps_bytes=lambda value: json.dumps(value).encode(),
              logger=logging.getLogger(__name__))
    tree = ast.parse((Path(__file__).resolve().parents[2] / "server.py").read_text())
    fns = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name in {"get_conversations", "get_conversation_index", "post_conversations_by_ids", "_load_conversation_list"}]
    exec(compile(ast.Module(body=fns, type_ignores=[]), "server.py", "exec"), ns)
    with TestClient(app) as client:
        yield client, store


@pytest.mark.parametrize("query,ids", [(" aLpHa ", ["c", "a"]), ("中文", ["c"]),
                                        ("STRASSE", ["e"]), ("absent", []), ("encrypted", [])])
def test_title_matching(search_api, query, ids):
    client, store = search_api
    response = client.get('/api/conversations', params={"query": query, "mode": "simple"})
    assert response.status_code == 200
    assert [row['id'] for row in response.json()] == ids
    store.list_user_conversation_cards.assert_called_once_with("u")
    store.list_user_conversations_slice.assert_not_called()


def test_filter_before_paging_and_combine_project(search_api):
    client, _ = search_api
    page = client.get('/api/conversations', params={"query": "alpha", "limit": 1}).json()
    assert [row['id'] for row in page['conversations']] == ['c']
    assert page['total'] == 2 and page['has_more'] is True
    page = client.get('/api/conversations', params={"query": "alpha", "limit": 1, "offset": 1}).json()
    assert [row['id'] for row in page['conversations']] == ['a']
    assert page['total'] == 2 and page['has_more'] is False
    rows = client.get('/api/conversations', params={"query": "alpha", "flowtask_project_id": "p"}).json()
    assert [row['id'] for row in rows] == ['a']


def test_empty_search_preserves_legacy_and_sql_paging(search_api):
    client, store = search_api
    assert len(client.get('/api/conversations').json()) == 5
    assert len(client.get('/api/conversations', params={"query": "  "}).json()) == 5
    page = client.get('/api/conversations', params={"query": "  ", "limit": 1}).json()
    assert page['total'] == 5
    store.list_user_conversations_slice.assert_called_once_with("u", 2, 0)


def test_fallback_and_invalid_mode(search_api):
    client, store = search_api
    store.list_user_conversation_cards.side_effect = ValueError('invalid meta')
    assert len(client.get('/api/conversations', params={"query": "alpha"}).json()) == 2
    assert client.get('/api/conversations', params={"query": "alpha", "mode": "semantic"}).status_code == 400


def test_freshness_index_is_minimal(search_api):
    client, store = search_api
    response = client.get('/api/conversations/index')
    assert response.status_code == 200
    assert response.json() == [{"id": "a", "updated_at": 123.0, "title_rev": 2}, {"id": "d", "updated_at": 456.0, "title_rev": 0}]
    store.list_conversation_id_updated_pairs.assert_called_once_with("u")
    store.list_user_conversation_cards.assert_not_called()


def test_post_ids_share_page_projection_and_skip_missing(search_api):
    client, store = search_api
    page = client.get('/api/conversations', params={"limit": 2}).json()['conversations']
    response = client.post('/api/conversations/by_ids', json={"ids": ["a", "b", "deleted", "foreign"]})
    assert response.status_code == 200
    assert response.json() == page
    store.list_conversation_cards_by_ids.assert_called_once_with("u", ["a", "b", "deleted", "foreign"])
    assert client.post('/api/conversations/by_ids', json={"ids": []}).json() == []


@pytest.mark.parametrize("other,value", [("limit", "1"), ("query", ""), ("offset", "0"), ("mode", "simple")])
def test_ids_reject_even_default_conflicting_params(search_api, other, value):
    client, store = search_api
    assert client.get('/api/conversations', params={"ids": "a", other: value}).status_code == 400
    store.list_conversation_cards_by_ids.assert_not_called()


@pytest.mark.parametrize("ids", ["", "a", "a,b", ','.join(['a'] * 501)])
def test_get_rejects_removed_ids_parameter(search_api, ids):
    client, store = search_api
    response = client.get('/api/conversations', params={"ids": ids})
    assert response.status_code == 400
    assert "POST /api/conversations/by_ids" in response.json()['detail']
    store.list_conversation_cards_by_ids.assert_not_called()
    store.list_user_conversation_cards.assert_not_called()
    parameters = client.get('/openapi.json').json()['paths']['/api/conversations']['get']['parameters']
    assert 'ids' not in {parameter['name'] for parameter in parameters}


def test_sqlite_index_and_owned_batch_share_exact_projection():
    import sqlite3
    conn = sqlite3.connect(':memory:')
    conn.execute('''CREATE TABLE conversations (
        id TEXT, user_id TEXT, title TEXT, title_ciphertext TEXT, encrypted INTEGER,
        k_conv_blob TEXT, model TEXT, message_count INTEGER, active_context_summary_id TEXT,
        forked_from_conv_id TEXT, forked_from_msg_id TEXT, lineage_root_id TEXT,
        created_at REAL, updated_at REAL, meta_json TEXT, title_rev INTEGER NOT NULL DEFAULT 0)''')
    for cid, uid in [('owned', 'u'), ('foreign', 'other')]:
        conn.execute('INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (cid, uid, 'title', 'cipher', 1, 'key', 'm', 2, None, None, None, None,
                      1.0, 2.0, json.dumps({'cowriter_layout': {'x': 1}, 'preview': 'p'}), 0))
    path = Path(__file__).resolve().parents[1] / 'agent/conversation_system/data/conversation.py'
    tree = ast.parse(path.read_text())
    names = {'list_user_conversation_cards', 'list_conversation_cards_by_ids',
             'list_conversation_id_updated_pairs', '_list_conversation_cards'}
    nodes = [n for n in tree.body if
             (isinstance(n, ast.FunctionDef) and n.name in names) or
             (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id.startswith('_CARD_')) or
             (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == '_CARD_BASE_COLUMNS' for t in n.targets))]
    ns = dict(globals(), get_conn=lambda: conn, _loads=json.loads,
              _require_nonempty_str=lambda *args: None)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), ns)
    statements = []
    conn.set_trace_callback(statements.append)
    assert ns['list_conversation_id_updated_pairs']('u') == [('owned', 2.0, 0)]
    assert statements == ["SELECT id, updated_at, title_rev FROM conversations WHERE user_id = 'u'"]
    cards = ns['list_conversation_cards_by_ids']('u', ['owned', 'foreign', 'deleted'])
    assert cards == ns['list_user_conversation_cards']('u')
    assert len(cards) == 1 and cards[0]['meta']['cowriter_layout'] == {'x': 1}
    assert ns['list_conversation_cards_by_ids']('u', []) == []
    conn.close()


def test_post_ids_matches_list_projection_and_skips_invalid_or_foreign(search_api):
    client, store = search_api
    store.list_user_conversation_cards.return_value.append(
        {"id": "foreign", "user_id": "other", "title": "Private"}
    )
    ids = ["a", "b", "deleted", "invalid UUID", "foreign", "d"]
    response = client.post('/api/conversations/by_ids', json={"ids": ids})
    assert response.status_code == 200
    assert {row['id'] for row in response.json()} == {"a", "b", "d"}
    store.list_user_conversation_cards.assert_not_called()
    assert response.json() == [row for row in client.get('/api/conversations').json()
                               if row['id'] in {"a", "b", "d"}]
    assert client.post('/api/conversations/by_ids', json={"ids": []}).json() == []


def test_post_ids_limit(search_api):
    client, store = search_api
    assert client.post('/api/conversations/by_ids', json={"ids": ['a'] * 500}).status_code == 200
    store.list_conversation_cards_by_ids.reset_mock()
    assert client.post('/api/conversations/by_ids', json={"ids": ['a'] * 501}).status_code == 400
    store.list_conversation_cards_by_ids.assert_not_called()
