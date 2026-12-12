/** 合成密钥/消息，真实后端信封 → Core 或 Web 解密 → 实际气泡 SSR；无需服务/生产数据库。 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { build } from 'esbuild';
import { decryptMessageLocal } from '../src/flops-chat-ui/crypto/conv.js';
import { buildConversationRef } from '../src/flops-chat-ui/conversationReferences.js';
import { rawMessagesToLocal as webMessages } from '../src/utils/messageTransform.js';
import { rawMessagesToLocal as desktopMessages } from '../../FlopsDesktop/src/utils/messageTransform.js';

const web = fileURLToPath(new URL('..', import.meta.url));
const root = path.dirname(web);
const wire = JSON.parse(execFileSync('python', ['-c', `
import json
from scripts.test_sandbox import TestSandbox
with TestSandbox():
  from agent.conversation_system.message_crypto import encrypt_message_for_storage
  from python_core.client.srp_client import decrypt_message_local
  key = b'r' * 32
  plain = {"role": "user", "content": "读 @标题[1]", "metadata": {"flops_refs": [{
    "key": "ref", "kind": "flowdoc_selection", "title": "标题[1]", "mention_text": "@标题[1]",
    "content_md": "摘录快照", "source": {"doc_id": "private"}}]}}
  stored = encrypt_message_for_storage(plain, key, encrypt_refs=True)
  assert 'flops_refs' not in stored['metadata']
  print(json.dumps(dict(plain=plain, stored=stored, core=decrypt_message_local(stored, key),
    locked=decrypt_message_local(stored, None))))
`], { encoding: 'utf8', env: { ...process.env, PYTHONPATH: [root, path.join(root, 'backend'),
  path.join(root, 'backend/flops_agent/src'), path.join(root, 'FlopsDesktop')].join(path.delimiter) } }));

const bundled = await build({ stdin: { contents: `
  import React from 'react';
  import { renderToStaticMarkup } from 'react-dom/server';
  import Content from './src/flops-chat-ui/UserMessageContent.jsx';
  import Row from './src/flops-chat-ui/UserMessageBubbleRow.jsx';
  export const content = props => renderToStaticMarkup(React.createElement(Content, props));
  export const row = props => renderToStaticMarkup(React.createElement(Row, props));
`, resolveDir: web, loader: 'jsx' }, bundle: true, format: 'cjs', platform: 'node',
  external: ['react', 'react-dom', 'react-dom/server', 'react/jsx-runtime'], alias: { '@': path.join(web, 'src') },
  write: false, loader: { '.css': 'empty' }, plugins: [{ name: 'unused-image-preview', setup(builder) {
    builder.onResolve({ filter: /^@\/flowdoc-editor-core\/AttachmentPreviewModal.jsx$/ }, () => ({ path: 'image-preview', namespace: 'stub' }));
    builder.onLoad({ filter: /.*/, namespace: 'stub' }, () => ({ contents: 'export default () => null;' }));
  } }] });
const module = { exports: {} };
new Function('require', 'module', 'exports', bundled.outputFiles[0].text)(createRequire(import.meta.url), module, module.exports);

test('actual history pills are identical for legacy, Core-decoded and Web-decoded messages', () => {
  const webView = decryptMessageLocal(wire.stored, new Uint8Array(32).fill(114));
  assert.deepEqual(webView, wire.plain);
  assert.deepEqual(wire.core, wire.plain);
  const expected = module.exports.content(wire.plain);
  assert.match(expected, /ref-chip--inline/);
  assert.match(expected, /标题\[1\]/);
  assert.equal(module.exports.content(webView), expected);
  assert.equal(module.exports.content(wire.core), expected);
  for (const transform of [webMessages, desktopMessages]) {
    for (const view of [wire.plain, wire.core, webView]) {
      const local = transform([{ role: 'system', content: 'Message metadata (not user speech): sent_at=now; device_id=d' }, view]);
      assert.deepEqual(local[0].metadata.flops_refs, wire.plain.metadata.flops_refs);
      assert.equal(local[0].metadata.timestamp, 'now');
      assert.equal(module.exports.content(local[0]), expected);
    }
  }
});

test('both conversation kinds render as pointer chips with generic encrypted labels', () => {
  const target = { id: 'target', title: 'private title', encrypted: true };
  for (const anchor of [null, { message_role: 'user', msg_id: 'u' }, { message_role: 'assistant', run_id: 'r' }]) {
    const ref = buildConversationRef(target, anchor);
    const html = module.exports.content({ content: `read ${ref.mention_text}`, metadata: { flops_refs: [ref] } });
    assert.match(html, /ref-chip--pointer/);
    assert.doesNotMatch(html, /点击查看/);
    assert.doesNotMatch(html, /ref-chip__sub/);
    assert.match(html, /lucide-message/);
    assert.doesNotMatch(html, /private title|target_k_conv_wire/);
  }
});

test('locked bubble displays error and blocks edit/copy without leaking ciphertext', () => {
  const html = module.exports.row({ ...wire.locked, content: '正文仍可读', editingActive: false });
  assert.match(html, /引用尚未解锁或解密失败/);
  assert.match(html, /正文仍可读/);
  assert.equal((html.match(/disabled=""/g) || []).length, 2);
  assert.equal(html.includes(wire.stored.metadata.flops_refs_ciphertext), false);
  assert.doesNotMatch(html, /ref-chip--inline/);
  for (const transform of [webMessages, desktopMessages]) {
    const local = transform([{ role: 'system', content: 'Message metadata (not user speech): sent_at=now' }, wire.locked]);
    assert.equal(local[0].metadata.flops_refs_decryption_error, 'missing_key');
    assert.equal(local[0].metadata.flops_refs_ciphertext, wire.stored.metadata.flops_refs_ciphertext);
  }
});
