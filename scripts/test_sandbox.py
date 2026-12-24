"""Disposable databases shared by pytest and standalone golden harnesses.

This prevents accidental access to application databases; it is not an OS
security boundary for hostile Python code. Never fall back to configured Redis.
"""
from __future__ import annotations

import atexit
import _sqlite3
import inspect
import os
from multiprocessing.util import get_temp_dir
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import ModuleType
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

_guard_root = None
_guard_socket = None
_extra_redis_sockets: set[str] = set()
_audit_installed = False
_patches = []


def _check_sqlite_path(database):
    if _guard_root is None:
        return
    name = os.fsdecode(database)
    if name in ('', ':memory:'):
        return
    if name.startswith('file:'):
        uri = urlsplit(name)
        if uri.netloc not in ('', 'localhost'):
            raise RuntimeError('test SQLite cannot use an external database URI')
        name = unquote(uri.path)
        if name == ':memory:':
            return
    path = Path(name).resolve()
    if not path.is_relative_to(_guard_root):
        raise RuntimeError(f'test SQLite must stay inside {_guard_root}: {path}')
    if path.exists() and path.stat().st_nlink > 1:
        raise RuntimeError('test SQLite cannot open a hard-linked database')


def _sqlite_authorizer(action, arg1, arg2, database, trigger):
    if action == sqlite3.SQLITE_ATTACH:
        try:
            _check_sqlite_path(arg1)
        except (RuntimeError, TypeError, ValueError):
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _audit(event, args):
    if _guard_root is None:
        return
    if event == 'sqlite3.connect':
        _check_sqlite_path(args[0])


def install_guards(root, socket_path):
    """Also called by sitecustomize in Python subprocesses before user imports."""
    global _guard_root, _guard_socket, _audit_installed
    if _guard_root is not None:
        return
    root = Path(root).resolve()
    socket_path = str(Path(socket_path).resolve())
    if not root.is_dir() or not Path(socket_path).is_relative_to(root):
        raise RuntimeError('invalid test database sandbox')
    _guard_root = root
    _guard_socket = socket_path
    if not _audit_installed:
        sys.addaudithook(_audit)
        _audit_installed = True

    import redis
    import redis.asyncio as async_redis

    def apply(target, name, replacement):
        p = patch.object(target, name, replacement)
        p.start()
        _patches.append(p)

    original_connect = sqlite3.connect
    original_connection = sqlite3.Connection

    class GuardedConnection(original_connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.set_authorizer(_sqlite_authorizer)

    def connect(*args, **kwargs):
        if len(args) < 6 and 'factory' not in kwargs:
            kwargs['factory'] = GuardedConnection
        connection = original_connect(*args, **kwargs)
        connection.set_authorizer(_sqlite_authorizer)
        return connection

    for module in (sqlite3, sqlite3.dbapi2, _sqlite3):
        apply(module, 'connect', connect)
        apply(module, 'Connection', GuardedConnection)

    def redirect(original):
        signature = inspect.signature(original)

        def init(self, *args, **kwargs):
            bound = signature.bind(self, *args, **kwargs)
            pool = bound.arguments.get('connection_pool')
            if pool is not None:
                if pool.connection_kwargs.get('path') not in {socket_path, *_extra_redis_sockets}:
                    raise RuntimeError('tests cannot use an external Redis connection pool')
            else:
                requested = bound.arguments.get('unix_socket_path')
                bound.arguments['unix_socket_path'] = requested if requested in _extra_redis_sockets else socket_path
            original(*bound.args, **bound.kwargs)
        return init

    def check_transport(connection):
        if getattr(connection, 'path', None) not in {socket_path, *_extra_redis_sockets}:
            raise RuntimeError('tests cannot connect to external Redis transports')

    def guard_transport(original):
        if inspect.iscoroutinefunction(original):
            async def connect(self, *args, **kwargs):
                check_transport(self)
                return await original(self, *args, **kwargs)
        else:
            def connect(self, *args, **kwargs):
                check_transport(self)
                return original(self, *args, **kwargs)
        return connect

    for module in (redis, async_redis):
        apply(module.Redis, '__init__', redirect(module.Redis.__init__))
        for cls in (module.connection.Connection, module.connection.UnixDomainSocketConnection):
            apply(cls, '_connect', guard_transport(cls._connect))


class TestSandbox:
    """Own the temporary directory, Redis process and test-only environment."""
    __test__ = False

    def __init__(self):
        self.work = None
        self.process = None
        self.log = None
        self.environ = None
        self.config_transport_key = None
        self.config_flowdoc_url = None
        self.config_module_added = False
        self.old_tempdir = tempfile.tempdir
        self.shared = False
        self.extra_redis: list[subprocess.Popen] = []

    def __enter__(self):
        if _guard_root is not None:
            self.shared = True
            self.root = _guard_root
            self.socket = _guard_socket
            return self
        binary = shutil.which('redis-server')
        if not binary:
            raise RuntimeError('redis-server is required; refusing to use configured databases')
        # Forkserver IPC lives until Python exits. Allocate its process-owned
        # directory before redirecting temporary files into this sandbox.
        get_temp_dir()
        # Keep the Unix socket path short even when inherited TMPDIR is long.
        self.work = tempfile.TemporaryDirectory(prefix='flops-tests-', dir='/tmp')
        self.root = Path(self.work.name).resolve()
        self.socket = str(self.root / 'redis.sock')
        self.log = (self.root / 'redis.log').open('w+')
        try:
            self.process = subprocess.Popen(
                [binary, '--port', '0', '--unixsocket', self.socket,
                 '--unixsocketperm', '700', '--dir', str(self.root), '--databases', '32',
                 '--save', '', '--appendonly', 'no'], stdout=self.log, stderr=subprocess.STDOUT,
            )
            import redis
            probe = redis.Redis(unix_socket_path=self.socket, socket_connect_timeout=1)
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        if probe.ping():
                            break
                    except redis.ConnectionError:
                        pass
                    if self.process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError('isolated Redis failed to start; refusing fallback')
                    time.sleep(.02)
            finally:
                probe.close()
            repo = Path(__file__).resolve().parents[1]
            # Product modules load both transport and dad2026 RSA keys at import
            # time. Tests must never depend on, or accidentally use, deployment
            # private keys, so generate disposable keypairs inside the sandbox.
            dad_key_dir = self.root / 'dad2026'
            dad_key_dir.mkdir(mode=0o700)
            dad_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            dad_priv_path = dad_key_dir / 'dad2026_priv.pem'
            dad_priv_path.write_bytes(
                dad_key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            )
            dad_priv_path.chmod(0o600)
            (dad_key_dir / 'dad2026_pub.pem').write_bytes(
                dad_key.public_key().public_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PublicFormat.SubjectPublicKeyInfo,
                )
            )
            values = {
                'FLOPS_TESTING': '1', 'FLOPS_TEST_ROOT': str(self.root),
                'FLOPS_TEST_REDIS_SOCKET': self.socket,
                'FLOPS_SQLITE_PATH': str(self.root / 'flops.sqlite'),
                'FLOPS_DAD2026_KEY_DIR': str(dad_key_dir),
                'TMPDIR': str(self.root),
                'PYTHONPATH': os.pathsep.join([str(repo / 'scripts/test_bootstrap'), str(repo), os.environ.get('PYTHONPATH', '')]),
            }
            self.environ = {key: os.environ.get(key) for key in values}
            os.environ.update(values)
            tempfile.tempdir = str(self.root)
            transport_key_path = self.root / 'transport-private.pem'
            transport_key_path.write_bytes(
                rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            )
            transport_key_path.chmod(0o600)
            try:
                import config
            except ModuleNotFoundError:
                config = ModuleType('config')
                sys.modules['config'] = config
                self.config_module_added = True
            self.config_transport_key = getattr(config, 'FLOPS_TRANSPORT_PRIVATE_KEY_PATH', None)
            config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = str(transport_key_path)
            self.config_flowdoc_url = getattr(config, 'FLOWDOC_API_BASE_URL', None)
            config.FLOWDOC_API_BASE_URL = ''
            install_guards(self.root, self.socket)
            atexit.register(self.close)
            return self
        except BaseException:
            self.close()
            raise

    def start_extra_redis(self, *, persistent: bool = False) -> str:
        """Start another owned instance for cross-database isolation checks."""
        if self.shared or self.work is None or self.root != _guard_root:
            raise RuntimeError("An owned database sandbox is required")
        binary = shutil.which("redis-server")
        if not binary:
            raise RuntimeError("redis-server is required")
        name = f"redis-extra-{len(self.extra_redis)}"
        socket_path = str(self.root / f"{name}.sock")
        data = self.root / name
        data.mkdir(mode=0o700)
        args = [binary, "--port", "0", "--unixsocket", socket_path, "--unixsocketperm", "700",
                "--dir", str(data), "--databases", "32", "--save", "",
                "--appendonly", "yes" if persistent else "no"]
        if persistent:
            acl_file = data / "users.acl"
            acl_file.touch(mode=0o600)
            args.extend(["--appendfsync", "always", "--aclfile", str(acl_file)])
        process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.extra_redis.append(process)
        _extra_redis_sockets.add(socket_path)
        self._wait_extra_redis(socket_path, process)
        return socket_path

    def crash_and_restart_extra_redis(self, socket_path: str) -> None:
        """Crash only the Redis child associated with this sandbox's socket."""
        if self.shared or socket_path not in _extra_redis_sockets:
            raise RuntimeError("An owned secondary Redis is required")
        for index, process in enumerate(self.extra_redis):
            args = process.args
            if args[args.index("--unixsocket") + 1] == socket_path:
                if process.poll() is not None:
                    raise RuntimeError("Secondary Redis is no longer running")
                process.kill()
                process.wait(timeout=5)
                restarted = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.extra_redis[index] = restarted
                self._wait_extra_redis(socket_path, restarted)
                return
        raise RuntimeError("Redis process is not owned by this sandbox")

    @staticmethod
    def _wait_extra_redis(socket_path: str, process: subprocess.Popen) -> None:
        import redis
        with redis.Redis(unix_socket_path=socket_path, socket_connect_timeout=1) as probe:
            deadline = time.monotonic() + 5
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    if probe.ping():
                        return
                except redis.ConnectionError:
                    time.sleep(.02)
        raise RuntimeError("Secondary isolated Redis failed to start")

    def close(self):
        global _guard_root, _guard_socket
        if self.shared:
            return
        for process in self.extra_redis:
            process.terminate()
            process.wait(timeout=5)
        self.extra_redis.clear()
        _extra_redis_sockets.clear()
        for p in reversed(_patches):
            p.stop()
        _patches.clear()
        _guard_root = None
        _guard_socket = None
        if self.environ is not None:
            import config
            if self.config_transport_key is None:
                config.__dict__.pop('FLOPS_TRANSPORT_PRIVATE_KEY_PATH', None)
            else:
                config.FLOPS_TRANSPORT_PRIVATE_KEY_PATH = self.config_transport_key
            self.config_transport_key = None
            if self.config_flowdoc_url is None:
                config.__dict__.pop('FLOWDOC_API_BASE_URL', None)
            else:
                config.FLOWDOC_API_BASE_URL = self.config_flowdoc_url
            self.config_flowdoc_url = None
            if self.config_module_added:
                sys.modules.pop('config', None)
                self.config_module_added = False
            for key, value in self.environ.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            self.environ = None
            tempfile.tempdir = self.old_tempdir
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
            self.process = None
        if self.log is not None:
            self.log.close()
            self.log = None
        if self.work is not None:
            self.work.cleanup()
            self.work = None

    def __exit__(self, *exc):
        self.close()
