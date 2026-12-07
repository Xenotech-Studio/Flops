// Run from either repository root or FlopsWeb with its development dependencies installed.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createCipheriv, createDecipheriv, randomBytes } = require('node:crypto');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const { transformSync } = require('esbuild');

const origin = 'https://shop.example.test';
const targetUrl = new URL('/_dev/browser-test/target.html', origin).href;
const key = Buffer.alloc(32, 83);
const nonce = randomBytes(12);
const cipher = createCipheriv('aes-256-gcm', key, nonce);
const ciphertext = Buffer.concat([nonce, cipher.update(JSON.stringify({
  conversationId: 'fixture-original', origin, phase: 'terminal', id: 'fixture-wait',
  notification: { title: '加密回执标题', subtitle: '加密副文案' },
})), cipher.final(), cipher.getAuthTag()]).toString('base64');
const fixtureCrypto = {
  getCachedKConv: id => id === 'fixture-original' ? key : null,
  base64ToBytes: value => Buffer.from(value, 'base64'),
  aesGcmDecrypt: (value, k) => {
    const d = createDecipheriv('aes-256-gcm', k, value.subarray(0, 12));
    d.setAuthTag(value.subarray(-16));
    return Buffer.concat([d.update(value.subarray(12, -16)), d.final()]);
  },
};
const event = {
  kind: 'external_wait', phase: 'registered', origin, status: 'running',
  notification: { title: '<script>网站标题</script>', subtitle: '**站点副文案**', agentText: 'agent-only' },
};

for (const client of ['FlopsDesktop', 'FlopsWeb']) {
  const file = path.resolve(__dirname, '../..', client, 'src/components/TaskEventCard.jsx');
  const { code } = transformSync(fs.readFileSync(file, 'utf8'), { loader: 'jsx', jsx: 'automatic', format: 'cjs' });
  const exports = {};
  const load = name => {
    if (name === 'react') return { ...React, useState: initial => React.useState(initial === false ? true : initial) };
    if (name.endsWith('/crypto/index.js')) return fixtureCrypto;
    if (name.startsWith('..')) return { formatMessageTime: () => '', parseWechatSender: () => ({}) };
    return require(name);
  };
  const mod = { exports };
  new Function('require', 'module', 'exports', code)(load, mod, exports);
  const Card = mod.exports.default;
  for (const variant of ['trigger', 'injection']) {
    const render = taskEvent => renderToStaticMarkup(React.createElement(Card, { taskEvent, variant }));
    const html = render(event);
    assert.match(html, /&lt;script&gt;网站标题&lt;\/script&gt;/);
    assert.match(html, /\*\*站点副文案\*\*/);
    assert.match(html, /Flops · 网站任务等待已登记 · 来源 https:\/\/shop\.example\.test/);
    assert.doesNotMatch(html, /agent-only/);
    const withLink = url => render({ ...event, notification: { ...event.notification, url } });
    assert.match(withLink(targetUrl), /打开站点结果页/);
    for (const url of ['https://foreign.test/result', 'javascript:alert(1)', 'https://@shop.example.test/result']) {
      assert.doesNotMatch(withLink(url), /打开站点结果页/);
    }
    assert.match(render({ ...event, notification: undefined }), /网站任务等待已登记/);
    assert.match(render({ ...event, phase: 'terminal', state: 'succeeded',
      notification: { title: '网站完成', subtitle: '完成副文案' } }), /Flops · 网站任务成功 · 来源/);
  }
  if (client === 'FlopsWeb') {
    const secured = { kind: 'external_wait', phase: 'terminal', origin, state: 'succeeded',
      notification_ciphertext: ciphertext, notification_conversation_id: 'fixture-original',
      notification_binding_id: 'fixture-wait' };
    const render = (conversationId, conversationLocked) => renderToStaticMarkup(
      React.createElement(Card, { taskEvent: secured, variant: 'trigger', conversationId, conversationLocked }));
    assert.match(render('fixture-original', false), /加密回执标题/);
    assert.doesNotMatch(render('fixture-original', true), /加密回执标题/);
    assert.doesNotMatch(render('fixture-other', false), /加密回执标题/);
    // Also verify backend HPKE sealed receipt opens via core_projection and fails closed on revocation
    const sealedCore = {
      kind: 'external_wait', phase: 'terminal', origin, state: 'succeeded',
      notification_sealed: { v: 1, alg: 'HPKE-X25519-HKDF-SHA256-AES256GCM', pubkey: 'A'.repeat(43), enc: 'B'.repeat(43), ciphertext: 'C'.repeat(40) },
      notification_key_ciphertext: 'AAAA',
      notification_conversation_id: 'fixture-original',
      core_projection: { v: 1, state: 'opened', notification: { title: '后端密封完成', subtitle: '动态摘要' }, run_status: null },
    };
    const renderSealed = (ev, conversationLocked = false) => renderToStaticMarkup(
      React.createElement(Card, { taskEvent: ev, variant: 'trigger', conversationId: 'fixture-original', conversationLocked }),
    );
    assert.match(renderSealed(sealedCore, false), /后端密封完成/);
    assert.doesNotMatch(renderSealed(sealedCore, true), /后端密封完成/);
    assert.doesNotMatch(renderSealed({ ...sealedCore, protected_run_status: 'notification_revoked' }, false), /后端密封完成/);
  }
  console.log(`PASS ${client} receipt cards render site copy as text with fixed provenance`);
}
