"""Real frontend codecs + HTTP/WS auth/routing, with synthetic accounts and a mock executor.

No real device or user files are accessed. File bytes are confined to tmp_path;
FileStreams is the real executor transport. The terminal peer never starts a shell.
"""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlencode

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'backend'))
from agent.tools.cocoder_identity import encode_identity, decode_identity, normalize_slot


def frontend_slot(device, path):
    code = """
import {normalizeCocoderSlot} from './FlopsDesktop/src/cocoder-ui-core/lib/cocoderIdentity.js';
import {rootFromId} from './FlopsDesktop/src/cocoder-ui-core/lib/cocoderFs.js';
import {parseTerminalKey} from './FlopsDesktop/src/cocoder-ui-core/lib/cocoderTerminal.js';
const [d,p]=JSON.parse(process.argv[1]);const root=d+':'+p,term='term:'+d+':abcdef123456';
const slot=normalizeCocoderSlot({project_ids:[root],active_project_id:root,
open_files:[root,'git:'+root,'lens:'+root,'lensp:'+root,term+'||name: || 名'],
active_file:'git:'+root,preview_file:root,active_term:term});
console.log(JSON.stringify({slot,root:rootFromId(slot.project_ids[0]),term:parseTerminalKey(slot.active_term)}));
"""
    return json.loads(subprocess.check_output(['node', '--input-type=module', '-e', code, json.dumps([device, path])], cwd=ROOT, text=True))


@pytest.mark.parametrize('path', ['/mock/a:b', r'C:\mock\a:b', '/mock/@shared:x:y'])
def test_frontend_restore_matches_workspace_snapshot(path):
    from agent.tools.cocoder_workspace import cocoder_workspace_state_from_bucket
    device = 'same@shared:synthetic-owner'
    ui = frontend_slot(device, path)
    slot = ui['slot']
    assert normalize_slot(slot) == slot
    assert normalize_slot({'expanded_keys':['same@shared\0synthetic-owner:'+path]})['expanded_keys'] == [device+'\0'+path]
    assert ui['root']['deviceId'] == device and ui['root']['path'] == path
    state = cocoder_workspace_state_from_bucket({'active_mode': 'cocoder', 'cocoder': slot})
    assert state['roots'] == [{'device_id': device, 'path': path, 'active': True}]
    assert state['git_tabs'][0]['device_id'] == device
    assert state['lens_tabs'][0]['path'] == path
    assert state['terminals'][0]['term_id'] == 'abcdef123456'
    assert state['terminals'][0]['active']
    for d in ['own', device, 'same@shared:other', 'x@shared:用户:team', '~cc1~raw', 'raw@shared', 'pref', '%3A']:
        assert decode_identity(encode_identity(d, path)) == (d, path)


def test_shared_restored_identity_through_http_file_stream_git_terminal_and_revoke(tmp_path, monkeypatch):
    import test_executor_sharing as fixture
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from redis import Redis
    from agent.tools import file_stream
    sys.path.insert(0, str(ROOT / 'FlopsDesktop'))
    from python_core.executor.file_stream import FileStreams
    s, r, xs = fixture.server, fixture.r, fixture.xs
    owner, guest, did = fixture._ids()
    other = owner + '_other'
    caps = ['executor.files.read', 'executor.files.write', 'executor.files.list', 'executor.files.read_stream.v1', 'executor.git.query.v1', 'executor.terminal']
    for o in (owner, other):
        fixture._register(o, did, caps=caps)
        xs.grant(r, o, did, guest)
    token = 'synthetic_' + guest
    r.set('access_token_lookup:' + token, guest)
    r.set(f'access_token:{guest}:{token}', '1')
    pub = xs.compose_shared_id(owner, did)
    path = tmp_path / 'file:synthetic.txt';path.write_text('synthetic bytes')
    ui = frontend_slot(pub, str(tmp_path))
    root, term = ui['root'], ui['term']
    seen = []
    bridge = file_stream.FileBridge()
    monkeypatch.setattr(s, '_file_bridge', bridge)
    class Peer:
        manager = None
        async def send_json(self, msg):
            seen.append(msg)
            if msg['type'].startswith('file_'):
                if self.manager is None:
                    loop = asyncio.get_running_loop()
                    def resolve(p):
                        candidate = Path(p).resolve()
                        assert candidate.is_relative_to(tmp_path.resolve())
                        return candidate
                    self.manager = FileStreams(resolve, lambda frame: loop.call_soon_threadsafe(bridge.receive, self, frame))
                self.manager.handle(msg)
            elif msg['type'] == 'run_tool':
                args = msg['arguments'];assert args.get('device_id', did) == did
                result = {'ok': True, 'base_path': str(tmp_path), 'entries': [], 'content': path.read_text(), 'results': []}
                s._executor_link.receive({'type': 'result', 'task_id': msg['task_id'], 'result': result})
            elif msg['type'] == 'term_open':
                await s._terminal_forward_to_client(owner, did, {'type':'term_ready','term_id':msg['term_id']})
    peer = Peer()
    monkeypatch.setitem(s._executor_ws_connections, (owner, did), peer)
    app = FastAPI()
    app.state.redis_user = Redis(db=7)
    monkeypatch.setattr(s.app.state, "redis_user", app.state.redis_user, raising=False)
    wanted = {'/api/local_executor/devices','/api/cocoder/list_dirs','/api/cocoder/read_file','/api/cocoder/stat_file','/api/cocoder/git_query','/api/ws/terminal'}
    app.router.routes.extend(route for route in s.app.routes if getattr(route, 'path', None) in wanted)
    app.include_router(bridge.router(s.get_current_user_id, s._cocoder_file_peer))
    try:
        with TestClient(app) as client:
            client.headers['Authorization'] = 'Bearer ' + token
            devices = client.get('/api/local_executor/devices').json()['devices']
            assert next(d for d in devices if d['device_id'] == root['deviceId'])['online']
            assert len([d for d in devices if d.get('raw_device_id') == did]) == 2
            for endpoint, body in [('list_dirs',{'paths':[root['path']]}), ('read_file',{'path':str(path)}), ('stat_file',{'path':str(path)}), ('git_query',{'repo_path':root['path'],'cmds':[{'args':['status','--porcelain']}]} )]:
                response=client.post('/api/cocoder/'+endpoint,json={'device_id':root['deviceId'],**body})
                assert response.status_code == 200 and response.json()['ok'], response.text
            stream='/api/cocoder/file_stream?'+urlencode({'device_id':pub,'path':str(path)})
            assert client.get(stream).content == b'synthetic bytes'
            query=urlencode({'access_token':token,'device_id':term['deviceId'],'term_id':term['termId'],'attach_only':'1'})
            with client.websocket_connect('/api/ws/terminal?'+query) as ws:
                assert ws.receive_json()['type'] == 'term_ready'
            xs.revoke(r, owner, did, guest)
            assert client.post('/api/cocoder/list_dirs',json={'device_id':pub,'paths':[str(tmp_path)]}).status_code == 400
            assert client.get(stream).status_code == 400
            with client.websocket_connect('/api/ws/terminal?'+query) as ws:
                assert ws.receive_json()['type'] == 'term_error'
            assert xs.is_granted(r, other, did, guest)
    finally:
        if peer.manager: peer.manager.close()


def test_agent_terminal_projection_reuses_legacy_shared_tab_and_closes_it():
    from agent.llm_system.cocoder_layout import apply_cocoder_layout_after_terminal_open as opened
    from agent.llm_system.cocoder_layout import apply_cocoder_layout_after_terminal_close as closed
    device, term = 'device@shared:synthetic-owner', 'abcdef123456'
    legacy = f'term:{device}:{term}'
    conversation = {'cowriter_layout': {'active_mode':'cocoder', 'cocoder': {
        'project_ids':[f'{device}:C:\\mock'], 'open_files':[legacy+'||old name'], 'active_term':legacy}}}
    result = {'ok':True,'device_id':device,'term_id':term}
    assert opened(conversation,'synthetic-conv','local_terminal_open',{},result,user_id='',redis_client=None) is None
    event = closed(conversation,'synthetic-conv','local_terminal_close',{'device_id':device,'term_id':term},result,user_id='',redis_client=None)
    assert event['layout']['cocoder']['open_files'] == []
    assert event['layout']['cocoder']['active_term'] is None
