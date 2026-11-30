// Run from either repository root or FlopsWeb with its development dependencies installed.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const { transformSync } = require('esbuild');

const origin = 'https://shop.example.test';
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
    assert.match(withLink(origin + '/result'), /打开站点结果页/);
    for (const url of ['https://foreign.test/result', 'javascript:alert(1)', 'https://@shop.example.test/result']) {
      assert.doesNotMatch(withLink(url), /打开站点结果页/);
    }
    assert.match(render({ ...event, notification: undefined }), /网站任务等待已登记/);
    assert.match(render({ ...event, phase: 'terminal', state: 'succeeded',
      notification: { title: '网站完成', subtitle: '完成副文案' } }), /Flops · 网站任务成功 · 来源/);
  }
  console.log(`PASS ${client} receipt cards render site copy as text with fixed provenance`);
}
