"""Use disposable sentinels to prove tests cannot open outside databases."""
import _sqlite3
import asyncio
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap

import pytest
import redis
import redis.asyncio as async_redis

REPO = Path(__file__).resolve().parents[2]


def clean_environment():
    env = dict(os.environ)
    for key in ('FLOPS_TESTING', 'FLOPS_TEST_ROOT', 'FLOPS_TEST_REDIS_SOCKET', 'FLOPS_SQLITE_PATH'):
        env.pop(key, None)
    env['PYTHONPATH'] = os.pathsep.join([str(REPO), str(REPO / 'backend')])
    return env


@pytest.fixture
def outside_database():
    directory = Path(tempfile.mkdtemp(prefix='flops-sentinel-', dir='/tmp'))
    path = directory / 'keep.sqlite'
    # This independent process only creates our new disposable sentinel.
    result = subprocess.run([sys.executable, '-c',
        "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
        "c.execute('PRAGMA journal_mode=WAL'); "
        "c.execute('CREATE TABLE messages(content TEXT)'); "
        "c.execute(\"INSERT INTO messages VALUES ('must survive')\"); c.commit()", str(path)],
        env=clean_environment(), capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    before = path.read_bytes()
    try:
        yield path
        assert path.read_bytes() == before
    finally:
        shutil.rmtree(directory)


@pytest.mark.parametrize('connect', [sqlite3.connect, sqlite3.dbapi2.connect, _sqlite3.connect, sqlite3.Connection])
def test_direct_sqlite_connections_cannot_open_outside_database(outside_database, connect):
    with pytest.raises(RuntimeError, match='inside'):
        connect(outside_database)


def test_sqlite_uri_symlink_and_hardlink_cannot_bypass_isolation(outside_database, tmp_path):
    with pytest.raises(RuntimeError, match='inside'):
        sqlite3.connect(outside_database.as_uri() + '?mode=rw', uri=True)
    symlink = tmp_path / 'symlink.sqlite'
    symlink.symlink_to(outside_database)
    with pytest.raises(RuntimeError, match='inside'):
        sqlite3.connect(symlink)
    hardlink = tmp_path / 'hardlink.sqlite'
    os.link(outside_database, hardlink)
    with pytest.raises(RuntimeError, match='hard-linked'):
        sqlite3.connect(hardlink)


@pytest.mark.parametrize('connect', [sqlite3.connect, sqlite3.Connection])
def test_attach_cannot_reach_outside_database(outside_database, connect):
    conn = connect(':memory:')
    try:
        with pytest.raises(sqlite3.DatabaseError, match='authorized'):
            conn.execute('ATTACH DATABASE ? AS outside', (str(outside_database),))
    finally:
        conn.close()


def test_subprocess_inherits_sqlite_and_redis_guards(outside_database):
    code = """
        import os, sqlite3, sys, redis
        try:
            sqlite3.connect(sys.argv[1])
        except RuntimeError:
            pass
        else:
            raise AssertionError('child escaped SQLite isolation')
        r=redis.Redis(host='localhost',port=6379,db=7)
        assert r.connection_pool.connection_kwargs['path']==os.environ['FLOPS_TEST_REDIS_SOCKET']
        assert r.config_get('port')['port']=='0'
        r.close()
    """
    result = subprocess.run([sys.executable, '-c', textwrap.dedent(code), str(outside_database)],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_subprocess_aborts_when_guard_bootstrap_fails(tmp_path):
    env = dict(os.environ, FLOPS_TEST_ROOT=str(tmp_path / 'missing'))
    result = subprocess.run([sys.executable, '-c', "raise AssertionError('must not run')"],
                            env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 70
    assert 'Cannot install test database isolation' in result.stderr


def test_redis_raw_transport_and_async_clients_cannot_escape(pytestconfig):
    with pytest.raises(RuntimeError, match='external Redis'):
        redis.connection.Connection(host='127.0.0.1', port=1).connect()

    async def run():
        client = async_redis.Redis(host='localhost', port=6379, db=7)
        try:
            assert client.connection_pool.connection_kwargs['path'] == pytestconfig._flops_test_redis_socket
            assert await client.ping()
        finally:
            await client.aclose()
        with pytest.raises(redis.ConnectionError, match='external Redis'):
            await async_redis.connection.Connection(host='127.0.0.1', port=1).connect()
        with pytest.raises(RuntimeError, match='external Redis'):
            async_redis.Redis.from_url('redis://localhost:6379/7')
    asyncio.run(run())


def test_cached_application_path_fails_closed_after_test_start(outside_database):
    env = clean_environment()
    env['FLOPS_SQLITE_PATH'] = str(outside_database)
    code = """
        import infra.sqlite as storage
        from scripts.test_sandbox import TestSandbox
        with TestSandbox():
            try:
                storage.get_conn()
            except RuntimeError as exc:
                assert 'isolated SQLite path' in str(exc)
            else:
                raise AssertionError('cached database path escaped isolation')
    """
    result = subprocess.run([sys.executable, '-c', textwrap.dedent(code)],
                            env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('change_path', [False, True])
def test_connection_opened_before_test_start_cannot_be_reused(outside_database, change_path):
    env = clean_environment()
    env['FLOPS_SQLITE_PATH'] = str(outside_database)
    code = """
        import os,sys
        from pathlib import Path
        import infra.sqlite as storage
        connection=storage.get_conn()
        from scripts.test_sandbox import TestSandbox
        try:
            with TestSandbox():
                if sys.argv[1]=='True':
                    storage.DB_PATH=Path(os.environ['FLOPS_SQLITE_PATH'])
                try:
                    storage.get_conn()
                except RuntimeError as exc:
                    assert 'isolated SQLite path' in str(exc)
                else:
                    raise AssertionError('cached connection escaped isolation')
        finally:
            connection.close()
    """
    result = subprocess.run([sys.executable, '-c', textwrap.dedent(code), str(change_path)],
                            env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_missing_redis_never_falls_back_to_application_server():
    code = """
        from unittest.mock import patch
        from scripts.test_sandbox import TestSandbox
        with patch('scripts.test_sandbox.shutil.which', return_value=None):
            try:
                with TestSandbox():
                    raise AssertionError('unsafe fallback')
            except RuntimeError as exc:
                assert 'refusing' in str(exc)
    """
    result = subprocess.run([sys.executable, '-c', textwrap.dedent(code)],
                            env=clean_environment(), capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_collection_order_and_inherited_database_setting_are_isolated(outside_database):
    env = clean_environment()
    env['FLOPS_SQLITE_PATH'] = str(outside_database)
    # Import the application database before collecting the analytics module,
    # recreating the original failure's ordering without touching real data.
    code = """
        import os, pytest
        class EarlyImport:
            @pytest.hookimpl(tryfirst=True)
            def pytest_collection(self, session):
                import infra.sqlite as storage
                assert str(storage.DB_PATH).startswith(os.environ['FLOPS_TEST_ROOT']+'/')
                storage.get_conn()
        raise SystemExit(pytest.main([
            'backend/tests/test_admin_llm_analytics.py',
            '-k', 'not test_admin_api_passes_the_authenticated_users_timezone',
            '-q',
        ], plugins=[EarlyImport()]))
    """
    result = subprocess.run([sys.executable, '-c', textwrap.dedent(code)], cwd=REPO,
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
