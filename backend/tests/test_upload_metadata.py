"""真实 multipart/Redis/客户端构造函数；仅 COS 网络与 FlowDoc API 打桩。"""
import asyncio
import json
from pathlib import Path
import subprocess
from unittest.mock import AsyncMock
from urllib.parse import quote
import uuid

from fastapi import FastAPI
import httpx
import pytest
import redis

from infra import redis_clients, upload_metadata
from infra.flow_upload.http import register_upload_routes
from infra.flow_upload.http import stream
from agent.conversation_system.message_normalize import (
    _extract_flops_attachments_from_raw_message as extract,
    _format_flops_attachment_is_meta_content as hint,
    with_user_attachment_context,
)

ROOT = Path(__file__).resolve().parents[2]
BODY = b'original image bytes'
NAME = '示意图'  # 故意无扩展名，证明 MIME 不是猜出来的。
MIME = 'image/png'


@pytest.fixture
def registry(monkeypatch, request):
    client = redis.Redis(unix_socket_path=request.config._flops_test_redis_socket, decode_responses=True)
    monkeypatch.setattr(redis_clients, 'redis_client_user', client)
    return client


def make_upload(monkeypatch, registry, *, fail_cos=False, fail_record=False):
    app = FastAPI()
    url = 'https://test-bucket.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/test/' + uuid.uuid4().hex + '_2610161055_' + quote(NAME)

    def store_bytes(body, **kwargs):
        assert body == BODY
        assert kwargs['content_type'] == MIME
        assert not upload_metadata.get_upload_metadata(url)
        if fail_cos:
            raise RuntimeError('COS unavailable')
        return url

    def store_stream(q, **kwargs):
        data = bytearray()
        while True:
            kind, value = q.get(timeout=5)
            if kind == 'end':
                break
            assert kind == 'data'
            data.extend(value)
        return store_bytes(bytes(data), **kwargs)

    def strategy(ctx):
        assert ctx.safe_name == NAME
        return 'CHAT_FILES/test', '76760648_2610161055_' + ctx.safe_name

    def on_uploaded(*args):
        if fail_record:
            raise RuntimeError('metadata unavailable')
        upload_metadata.save_upload_metadata(*args)

    monkeypatch.setattr(stream, 'bytes_to_cos_url', store_bytes)
    monkeypatch.setattr(stream, 'multipart_upload_from_chunk_queue', store_stream)
    store = register_upload_routes(app, redis_for_progress=registry,
        auth_resolver=lambda _: 'upload-test', auth_resolver_optional=lambda _: 'upload-test',
        object_key_strategy=strategy, on_uploaded=on_uploaded, max_bytes=1024)
    return app, url, store


def post(app, pid=None):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url='http://test') as c:
            return await c.post('/api/file_to_url', params={'progress_id': pid} if pid else {},
                data={'folder': ''}, files={'file': (NAME, BODY, MIME)})
    return asyncio.run(run())


def js_call(path, expression, arg):
    script = r'''
const fs = require('fs'); const vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8').replace(/^import .*;\n/gm, '').replace(/^export /gm, '');
const ctx = {arg: JSON.parse(process.argv[3])}; vm.createContext(ctx);
vm.runInContext(source + '\nresult = ' + process.argv[2], ctx);
process.stdout.write(JSON.stringify(ctx.result));
'''
    return json.loads(subprocess.check_output(['node', '-e', script, str(ROOT / path), expression, json.dumps(arg)], text=True))


@pytest.mark.parametrize('streaming', [False, True])
def test_upload_to_web_desktop_hint_and_preview(monkeypatch, registry, streaming):
    app, url, store = make_upload(monkeypatch, registry)
    pid = uuid.uuid4().hex if streaming else None
    response = post(app, pid)
    assert response.status_code == 200, response.text
    assert response.json()['url'] == url
    assert upload_metadata.get_upload_metadata(url + '?signed=test') == {'filename': NAME, 'mime_type': MIME}
    if pid:
        assert store.get_state(pid)['done'] is True
    items = [{'url': url, 'filename': NAME, 'mimeType': MIME, 'kind': 'image'},
             {'url': 'https://test.myqcloud.com/prefix.pdf', 'filename': '说明.pdf', 'mimeType': 'application/pdf', 'kind': 'file'}]
    messages = [js_call(f'{client}/src/utils/chatImageAttachments.js', 'buildChatOutboundMessage("请查看", arg)', items)
                for client in ('FlopsWeb', 'FlopsDesktop')]
    assert messages[0] == messages[1]
    assert [x['type'] for x in messages[0]] == ['text', 'image_url', 'flops_attachment']
    rows = [extract(message) for message in messages]
    assert rows[0] == rows[1] == [{'url': url, 'filename': NAME, 'mime_type': MIME},
        {'url': items[1]['url'], 'filename': '说明.pdf', 'mime_type': 'application/pdf'}]
    assert hint(rows[0]).encode() == hint(rows[1]).encode()
    assert f'1. {NAME} MIME={MIME}\n   URL: {url}' in hint(rows[0])
    # 旧 Web 显式块不能覆盖上传记录；顺序不影响结果。
    twin = {'type': 'flops_attachment', 'url': url, 'filename': 'wrong', 'mime_type': 'image/jpeg'}
    assert extract([twin, *messages[0]]) == extract([*messages[0], twin]) == rows[0]
    projected = with_user_attachment_context([{'role': 'user', 'content': messages[0]}])
    assert projected[0]['metadata']['flops_attachments'] == rows[0]
    assert projected[1]['isMeta'] and projected[1]['content'] == hint(rows[0])
    preview = js_call('FlopsWeb/src/flops-chat-ui/userMessageMedia.js',
        'extractUserMessageImages(arg.content, arg.metadata)', projected[0])
    assert preview[0]['filename'] == NAME and preview[0]['mimeType'] == MIME


@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('failure', ['cos', 'record'])
def test_failed_upload_not_reported_as_success(monkeypatch, registry, streaming, failure):
    app, url, store = make_upload(monkeypatch, registry, fail_cos=failure == 'cos', fail_record=failure == 'record')
    pid = uuid.uuid4().hex if streaming else None
    assert post(app, pid).status_code >= 500
    assert not upload_metadata.get_upload_metadata(url)
    if pid:
        state = store.get_state(pid)
        assert state['done'] and state['error']


def test_missing_record_preserves_fallback_and_pdf(registry):
    url = 'https://test.myqcloud.com/123_image.png'
    assert extract([{'type': 'image_url', 'image_url': {'url': url}}]) == [
        {'url': url, 'filename': '123_image.png', 'mime_type': 'image/png'}]
    upload_metadata.save_upload_metadata(url, NAME, MIME)
    assert registry.ttl(upload_metadata._key(url)) == -1
    pdf = {'type': 'flops_attachment', 'url': url, 'filename': 'explicit.pdf', 'mime_type': 'application/pdf'}
    assert extract([pdf]) == [{k: v for k, v in pdf.items() if k != 'type'}]


def test_flowdoc_uses_original_image_name_but_respects_override(monkeypatch, registry):
    from agent.tools.flowdoc import tools
    url = 'https://test-bucket.cos.ap-guangzhou.myqcloud.com/CHAT_FILES/test/123_image.png'
    upload_metadata.save_upload_metadata(url, '示意图.png', MIME)
    monkeypatch.setattr(tools, 'get_item', AsyncMock(return_value={'type': 'document'}))
    copied = []
    def copy(_key, **kwargs):
        copied.append(kwargs)
        return {'url': 'https://test.myqcloud.com/copied', 'mime_type': MIME, 'size_bytes': 20}
    monkeypatch.setattr(tools, 'copy_object_to_cos_url', copy)
    for filename, expected in [(None, '示意图.png'), ('另存.png', '另存.png')]:
        result = asyncio.run(tools._copy_url_to_doc_attachments(doc_id='test-doc', source_url=url,
            base_url='http://test', auth_header='test', filename=filename))
        assert result['success'] and result['filename'] == expected
        assert copied[-1]['object_name'].endswith('_' + expected)
