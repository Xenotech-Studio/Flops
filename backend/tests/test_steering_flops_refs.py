"""Real chat, queue, steering, replay and history with a synthetic model."""

import asyncio
import base64
import json

import httpx
import pytest
from flops_agent.crypto.aes import aes_gcm_decrypt, aes_gcm_encrypt
from agent.conversation_system.message_crypto import decrypt_message_for_use
from flops_agent.entities.contracts import TextStreamChunk, FinishStreamChunk
from test_protected_recommendation_normal_send import _setup_test_server, _parse_sse_frames


@pytest.mark.parametrize('encrypted', [False, True])
def test_live_preoutput_steering_and_subscribe_replay(monkeypatch, encrypted):
    uid = f'synthetic-steering-refs-{encrypted}'
    key = b't' * 32 if encrypted else None
    refs = [
        {'key': title, 'kind': 'browser_tab_full', 'title': title, 'mention_text': '@' + title,
         'source': {'window_id': f'test-device:{title}', 'url': f'https://example.test/{title}'}}
        for title in ('First', 'Second')
    ]

    async def exercise():
        opened, all_delivered, replay_attached = asyncio.Event(), asyncio.Event(), asyncio.Event()
        prompts = []

        class Model:
            async def acompletion(self, **request):
                prompt = json.dumps(request.get('messages', []), ensure_ascii=False)
                prompts.append(prompt)

                async def stream():
                    opened.set()
                    await all_delivered.wait()
                    yield TextStreamChunk('Synthetic reply')
                    yield FinishStreamChunk('stop', {})
                return stream()

        server, backing = _setup_test_server(monkeypatch, uid, Model())
        subscribe = server._chat_v2_subscribe_stream
        subscriptions = 0

        async def observe_subscription(*args, **kwargs):
            nonlocal subscriptions
            subscriptions += 1
            if subscriptions == 2:
                replay_attached.set()
            async for frame in subscribe(*args, **kwargs):
                yield frame

        monkeypatch.setattr(server, '_chat_v2_subscribe_stream', observe_subscription)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://testserver') as client:
            enc = {'encrypted': True, 'k_conv_blob': base64.b64encode(
                aes_gcm_encrypt(key, b'u' * 32),
            ).decode('ascii')} if key else {}
            conv = await client.post('/api/conversations', json=enc)
            conv.raise_for_status()
            cid = conv.json()['id']
            api = f'/api/conversations/{cid}'
            wire = {'k_conv_wire': server._wrap_kconv_wire(key)} if key else {}
            chat = asyncio.create_task(client.post(f'{api}/chat_v2', json={
                'message': 'Ordinary @First', 'client_msg_id': 'seed', 'flops_refs': refs[:1], **wire,
            }))
            try:
                await asyncio.wait_for(opened.wait(), 15)
                run_id = json.loads(backing.get(f'conversation:{uid}:{cid}'))['active_chat_v2_run_id']
                expected = [('Read @First', refs[:1]), ('', refs[:1]), ('@First @Second', refs), ('plain sentinel', [])]
                for i, (content, selected) in enumerate(expected):
                    identity = f'steer-{i}'
                    accepted = await client.post(f'{api}/send_queue', json={
                        'message': content, 'client_msg_id': identity, 'flops_refs': selected, **wire,
                    })
                    accepted.raise_for_status()
                    (await client.post(f'{api}/send_queue/{identity}/inject')).raise_for_status()
                async def wait_for_model():
                    while not any('plain sentinel' in prompt for prompt in prompts):
                        await asyncio.sleep(.02)
                await asyncio.wait_for(wait_for_model(), 15)
                assert 'local_browser_read(window_id=' in prompts[-1]
                assert 'test-device:Second' in prompts[-1]
                assert 'Ordinary @First' in prompts[0]
                replay = asyncio.create_task(client.post(f'{api}/chat_v2', json={
                    'subscribe_only': True, 'run_id': run_id, 'replay_from': 0, **wire,
                }))
                await asyncio.wait_for(replay_attached.wait(), 15)
            finally:
                all_delivered.set()
                live = await asyncio.wait_for(chat, 20)
            reattached = await asyncio.wait_for(replay, 20)
            for response in (live, reattached):
                response.raise_for_status()
                frames = _parse_sse_frames(response.text)
                if key:
                    assert 'plain sentinel' not in response.text
                    assert 'test-device:Second' not in response.text
                    frames = [
                        json.loads(aes_gcm_decrypt(base64.b64decode(frame['ciphertext']), key))
                        if frame.get('type') == 'encrypted_chunk' else frame
                        for frame in frames
                    ]
                injections = [frame for frame in frames if frame.get('type') == 'user_injection']
                assert [f['client_msg_id'] for f in injections] == [f'steer-{i}' for i in range(4)]
                assert [f['content'] for f in injections] == [content for content, _ in expected]
                assert [len(f['metadata'].get('flops_refs', [])) for f in injections] == [1, 1, 2, 0]

            history = await client.get(api, params={'mark_read': False})
            history.raise_for_status()
            if key:
                assert 'plain sentinel' not in history.text
                assert 'test-device:Second' not in history.text
            messages = history.json()['messages']
            if key:
                messages = [decrypt_message_for_use(message, key) for message in messages]
            saved = [message for message in messages if message.get('arrival') == 'injection']
            assert [message['content'] for message in saved] == [content for content, _ in expected]
            assert [
                [ref['source']['url'] for ref in message['metadata'].get('flops_refs', [])]
                for message in saved
            ] == [[ref['source']['url'] for ref in selected] for _, selected in expected]
            assert any(
                message.get('isMeta') and 'test-device:Second' in message['content']
                for message in messages
            )

    asyncio.run(exercise())
