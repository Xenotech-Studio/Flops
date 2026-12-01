"""Exercise production schema, UPSERT and rename code against an isolated SQLite DB."""
import ast
import asyncio
from contextlib import contextmanager
from datetime import datetime
import json
import logging
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, cast
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


def load_functions(path, names, namespace):
    nodes = [node for node in ast.parse(path.read_text()).body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), namespace)


@pytest.fixture
def dao():
    conn = sqlite3.connect(':memory:', check_same_thread=False)
    conn.row_factory = sqlite3.Row

    @contextmanager
    def transaction():
        with conn:
            yield conn

    ns = dict(globals(), get_conn=lambda: conn, transaction=transaction, _now_ts=lambda: 100.0)
    load_functions(ROOT / 'backend/infra/sqlite.py', {'_ensure_columns'}, ns)
    path = ROOT / 'backend/agent/conversation_system/data/conversation.py'
    tree = ast.parse(path.read_text())
    # Only replace the connection provider; execute the real DAO and import-time migration.
    tree.body = [n for n in tree.body if not (isinstance(n, ast.ImportFrom) and n.module == 'infra.sqlite')]
    exec(compile(tree, str(path), 'exec'), ns)
    yield SimpleNamespace(**ns), conn, ns
    conn.close()


def test_old_database_migrates_idempotently_without_reordering(dao):
    api, conn, ns = dao
    conn.execute('DROP TABLE conversations')
    conn.execute(api._SCHEMA[0].replace('title_rev                  INTEGER NOT NULL DEFAULT 0,', ''))
    conn.execute("INSERT INTO conversations (id, user_id, title, created_at, updated_at) VALUES ('a', 'u', 'Old', 1, 2)")
    for _ in range(2):
        ns['_schema_ready'] = False
        api.init_schema()
    assert api.list_conversation_id_updated_pairs('u') == [('a', 2.0, 0)]
    api.save_conversation({**api.get_conversation('a'), 'title': 'New'})
    assert api.list_conversation_id_updated_pairs('u') == [('a', 2.0, 1)]


@pytest.mark.parametrize('change', [
    {'title': 'New'}, {'title_ciphertext': 'new ciphertext'},
    {'encrypted': True}, {'k_conv_blob': 'new wrapped key'},
    {'title': 'New', 'encrypted': True, 'title_ciphertext': 'ct', 'k_conv_blob': 'key'},
])
def test_title_or_encryption_change_increments_once_and_ignores_stale_revision(dao, change):
    api, _, _ = dao
    row = {'id': 'a', 'user_id': 'u', 'title': 'Old', 'created_at': 1, 'updated_at': 2}
    api.save_conversation(row)
    assert api.list_conversation_id_updated_pairs('u') == [('a', 2.0, 0)]
    api.save_conversation({**row, **change, 'title_rev': 99})
    assert api.list_conversation_id_updated_pairs('u') == [('a', 2.0, 1)]
    api.save_conversation({**row, **change, 'title_rev': 0, 'message_count': 4})
    assert api.list_conversation_id_updated_pairs('u') == [('a', 2.0, 1)]
    api.save_conversation({**row, **change, 'title': 'Next'})
    assert api.list_conversation_id_updated_pairs('u') == [('a', 2.0, 2)]


def test_rename_endpoint_through_root_patch_and_dual_write_preserves_activity(dao):
    from agent.conversation_system.store import _seal_pending_meta, _serialize_root_meta

    api, _, _ = dao
    row = {'id': 'a', 'user_id': 'u', 'title': 'Old', 'created_at': 1, 'updated_at': 2}
    api.save_conversation(row)
    redis = Mock()
    redis.get.return_value = json.dumps(row)
    redis.set.side_effect = lambda _key, value: setattr(redis.get, 'return_value', value)
    ns = dict(globals(), app=FastAPI(), get_current_user_id=lambda: 'u',
              redis_client_user=redis, _decode_redis=lambda value: value,
              parse_conversation_key=lambda key: ('u', 'a'), _hs=api,
              _serialize_root_meta=_serialize_root_meta, _seal_pending_meta=_seal_pending_meta,
              _hs_logger=logging.getLogger(__name__),
              hybrid_store=SimpleNamespace(
                  load_conversation_meta=lambda *_: api.get_conversation('a'),
                  list_conversation_id_updated_pairs=api.list_conversation_id_updated_pairs),
              _inbox_sse_notify_sidebar_refresh=AsyncMock())
    path = ROOT / 'backend/agent/conversation_system/store.py'
    constants = [n for n in ast.parse(path.read_text()).body if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id in {'_CONV_PROMOTED', '_CONV_DROP'} for t in n.targets)]
    exec(compile(ast.Module(body=constants, type_ignores=[]), str(path), 'exec'), ns)
    load_functions(path, {'patch_conversation_root_meta', '_hs_double_write_conv', '_parse_iso_or_pass'}, ns)
    load_functions(ROOT / 'server.py', {'post_conversation_title', 'get_conversation_index'}, ns)
    with TestClient(ns['app']) as client:
        assert client.post('/api/conversations/a/title', json={'title': 'New'}).status_code == 200
        assert api.list_conversation_id_updated_pairs('u') == [('a', 2.0, 1)]
        assert api.get_conversation('a')['title'] == 'New'
        assert client.get('/api/conversations/index').json() == [{'id': 'a', 'updated_at': 2.0, 'title_rev': 1}]
        assert client.post('/api/conversations/a/title', json={'title': 'New'}).status_code == 200
        assert api.list_conversation_id_updated_pairs('u') == [('a', 2.0, 1)]
