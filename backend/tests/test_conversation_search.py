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
from fastapi import Depends, FastAPI, HTTPException, Query, Response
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
              redis_client_user=None, _json_dumps_bytes=lambda value: json.dumps(value).encode(),
              logger=logging.getLogger(__name__))
    tree = ast.parse((Path(__file__).resolve().parents[2] / "server.py").read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_conversations")
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "server.py", "exec"), ns)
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
