"""File channel integration without importing production server configuration."""
import ast
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tracemalloc
import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'FlopsDesktop'))
from python_core.executor.file_stream import FileStreams
spec = importlib.util.spec_from_file_location('file_bridge_test', ROOT / 'backend/agent/tools/file_stream.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
@pytest.fixture
def anyio_backend(): return 'asyncio'

def setup(tmp_path):
    path = tmp_path / 'data'
    bridge = module.FileBridge()
    loop = asyncio.get_running_loop()
    class Peer:
        async def send_json(self, msg): manager.handle(msg)
    peer = Peer()
    def wire_send(frame):
        wire = json.dumps(frame)
        loop.call_soon_threadsafe(lambda: bridge.receive(peer, json.loads(wire)))
    manager = FileStreams(lambda p: path, wire_send)
    async def auth(request: Request): return request.headers.get('x-user', 'alice')
    async def get_peer(user, device, write):
        assert user == 'alice' and device == 'gpu'
        return peer
    app = FastAPI()
    app.include_router(bridge.router(auth, get_peer))
    return path, bridge, manager, peer, app


def server_cors_options():
    """Use the production middleware settings without importing server side effects."""
    tree = ast.parse((ROOT / 'server.py').read_text())
    call, = [node for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and node.func.attr == 'add_middleware' and node.args
             and isinstance(node.args[0], ast.Name) and node.args[0].id == 'CORSMiddleware']
    return {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}


@pytest.mark.anyio
@pytest.mark.parametrize('origin', [None, 'app://flops', 'https://client.example'])
async def test_file_headers_survive_global_cors(tmp_path, origin):
    path, bridge, manager, peer, app = setup(tmp_path)
    path.write_bytes(b'hello\n')
    app.add_middleware(CORSMiddleware, **server_cors_options())
    endpoint = '/api/cocoder/file_stream?device_id=gpu&path=data'
    required = {'etag', 'content-range', 'content-length', 'x-file-version', 'x-file-size',
                'x-file-request-id', 'x-file-id', 'x-file-session', 'x-file-max-edit-bytes'}
    headers = {'Origin': origin} if origin else {}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test', headers=headers) as client:
            for method, extra, status in [('HEAD', {}, 200), ('GET', {}, 200),
                                          ('GET', {'Range': 'bytes=1-3'}, 206)]:
                res = await client.request(method, endpoint, headers=extra)
                assert res.status_code == status
                exposed = {name.strip().lower() for name in res.headers['access-control-expose-headers'].split(',')}
                assert required <= exposed
                assert res.headers['x-file-size'] == '6'
                for name in required - {'content-range'}:
                    assert res.headers[name]
                if origin:
                    assert 'x-flops-input-id' in exposed
                    assert res.headers['access-control-allow-origin'] in ('*', origin)
                if status == 206:
                    assert res.headers['content-range'] == 'bytes 1-3/6'
                    assert res.content == b'ell'
            if origin:
                invalid = await client.get(endpoint, headers={'Range': 'bytes=6-'})
                assert invalid.status_code == 416
                assert invalid.headers['content-range'] == 'bytes */6'
                assert 'content-range' in invalid.headers['access-control-expose-headers'].lower()
    finally:
        manager.close()

@pytest.mark.anyio
async def test_end_to_end_read_range_save_and_conflict(tmp_path):
    path, bridge, manager, peer, app = setup(tmp_path)
    raw = b'\xef\xbb\xbf' + ('图像🙂\r\n' * 100000).encode()
    path.write_bytes(raw)
    endpoint = '/api/cocoder/file_stream?device_id=gpu&path=data'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        stat = await client.head(endpoint)
        assert stat.status_code == 200 and int(stat.headers['content-length']) == len(raw)
        res = await client.get(endpoint, headers={'X-File-Version':stat.headers['x-file-version']})
        assert res.content == raw
        receipt = await client.get('/api/cocoder/file_stream/result/' + res.headers['x-file-request-id'])
        meta = receipt.json()
        assert meta['complete'] and meta['bytes_sent'] == len(raw)
        hidden = await client.get('/api/cocoder/file_stream/result/' + res.headers['x-file-request-id'], headers={'x-user':'bob'})
        assert hidden.status_code == 404
        tail = await client.get(endpoint, headers={'Range':'bytes=-13'})
        assert tail.status_code == 206 and tail.content == raw[-13:]
        invalid = await client.get(endpoint, headers={'Range':f'bytes={len(raw)}-'})
        assert invalid.status_code == 416 and invalid.headers['content-range'] == f'bytes */{len(raw)}'
        conditional = {'X-File-Version':meta['version'], 'X-File-Sha256':meta['sha256']}
        save = await client.put(endpoint, headers=conditional, content=raw)
        assert save.status_code == 200 and path.read_bytes() == raw
        modified = b'changed\r\n'
        save = await client.put(endpoint, headers=conditional, content=modified)
        assert save.status_code == 200 and path.read_bytes() == modified
        stale = await client.put(endpoint, headers=conditional, content=b'overwrite')
        assert stale.status_code == 412 and path.read_bytes() == modified
    assert not bridge.active
    manager.close()

@pytest.mark.anyio
async def test_slow_http_consumer_bounds_and_disconnect(tmp_path):
    path, bridge, manager, peer, app = setup(tmp_path)
    with path.open('wb') as f: f.truncate(1024**3)
    disconnect = asyncio.Event()
    first_body = asyncio.Event()
    async def receive():
        await disconnect.wait()
        return {'type':'http.disconnect'}
    async def send(message):
        if message['type'] == 'http.response.body' and message.get('body'):
            first_body.set()
            await asyncio.Event().wait()
    scope = {'type':'http', 'asgi':{'version':'3.0','spec_version':'2.3'}, 'http_version':'1.1',
             'method':'GET', 'scheme':'http', 'path':'/api/cocoder/file_stream',
             'raw_path':b'/api/cocoder/file_stream', 'query_string':b'device_id=gpu&path=data',
             'root_path':'', 'headers':[], 'client':('test',1), 'server':('test',80)}
    tracemalloc.start()
    task = asyncio.create_task(app(scope,receive,send))
    await asyncio.wait_for(first_body.wait(),2)
    await asyncio.sleep(.2)
    transfer = next(iter(manager.active.values()))
    assert transfer.sent_sequence == 3
    assert next(iter(bridge.active.values())).queue.qsize() <= 4
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 4 * 1024 * 1024
    started = asyncio.get_running_loop().time()
    disconnect.set()
    await asyncio.wait_for(task,1)
    while manager.active and asyncio.get_running_loop().time()-started < 1:
        await asyncio.sleep(.01)
    assert not manager.active and not bridge.active
    manager.close()

@pytest.mark.anyio
async def test_invalid_stream_and_peer_isolation(tmp_path):
    _, bridge, manager, peer, _ = setup(tmp_path)
    transfer = module.Transfer(peer, 'alice', 'r')
    bridge.active['r'] = transfer
    bridge.receive(object(), {'request_id':'r','type':'file_end','complete':True})
    assert transfer.queue.empty()
    bridge.disconnect(peer)
    with pytest.raises(Exception): await transfer.next()
    await bridge.close(transfer)
    manager.close()

@pytest.mark.anyio
async def test_bad_terminal_digest_never_completes_http(tmp_path):
    path, bridge, manager, peer, app = setup(tmp_path)
    path.write_bytes(b'abc')
    original = manager.send
    def corrupt(frame):
        if frame['type'] == 'file_end': frame['sha256'] = '0' * 64
        original(frame)
    manager.send = corrupt
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        with pytest.raises(Exception):
            await client.get('/api/cocoder/file_stream?device_id=gpu&path=data')
    assert not bridge.completed and not bridge.active
    manager.close()

@pytest.mark.anyio
async def test_large_edit_negotiation_and_guarded_save(tmp_path):
    path, bridge, manager, peer, app = setup(tmp_path)
    raw = b'x' * (17 * 1024 * 1024)
    path.write_bytes(raw)
    endpoint = '/api/cocoder/file_stream?device_id=gpu&path=data'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        head = await client.head(endpoint)
        assert int(head.headers['x-file-max-edit-bytes']) == 64 * 1024 * 1024
        assert head.headers['x-file-id'] and head.headers['x-file-session']
        import hashlib
        conditional = {'X-File-Version':head.headers['x-file-version'], 'X-File-Sha256':hashlib.sha256(raw).hexdigest()}
        original = path.stat().st_mtime_ns
        save = await client.put(endpoint, headers=conditional, content=raw)
        assert save.status_code == 200 and path.read_bytes() == raw
        assert path.stat().st_mtime_ns == original
        changed = raw[:-1] + b'y'
        save = await client.put(endpoint, headers=conditional, content=changed)
        assert save.status_code == 200 and path.read_bytes() == changed
        stale = await client.put(endpoint, headers=conditional, content=raw)
        assert stale.status_code == 412 and path.read_bytes() == changed
    manager.close()

@pytest.mark.anyio
async def test_old_core_metadata_negotiates_16mib(tmp_path):
    path, bridge, manager, peer, app = setup(tmp_path)
    path.write_bytes(b'old')
    original = manager.metadata
    def old_metadata(path, st):
        meta = original(path, st)
        del meta['max_edit_bytes']
        return meta
    manager.metadata = old_metadata
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        head = await client.head('/api/cocoder/file_stream?device_id=gpu&path=data')
        assert head.status_code == 200
        assert int(head.headers['x-file-max-edit-bytes']) == 16 * 1024 * 1024
    manager.close()
