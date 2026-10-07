import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkDocsCallouts, { normalizeDocsContainers } from './remarkDocsCallouts.js';

function render(markdown) {
  return renderToStaticMarkup(createElement(ReactMarkdown, {
    remarkPlugins: [remarkGfm, remarkDocsCallouts],
    children: normalizeDocsContainers(markdown),
  }));
}

test('callouts retain author placeholders and render rich Markdown', () => {
  const html = render([
    '::: warning 待作者补充',
    '1. **核对版本**',
    '2. [安装](/docs/install)',
    '',
    '| 项目 | 状态 |',
    '| --- | --- |',
    '| 文档 | 待确认 |',
    '',
    '```bash',
    'echo "ready"',
    '```',
    ':::',
  ].join('\n'));
  assert.match(html, /<aside class="docs-callout docs-callout--warning" aria-label="待作者补充">/);
  assert.match(html, /class="docs-callout-title">待作者补充/);
  assert.match(html, /<ol>/);
  assert.match(html, /<strong>核对版本<\/strong>/);
  assert.match(html, /href="\/docs\/install"/);
  assert.match(html, /<table>/);
  assert.match(html, /<pre><code class="language-bash">/);
  assert.doesNotMatch(html, /:::/);
});

test('literal containers inside backtick or tilde fences remain code', () => {
  for (const fence of ['```', '~~~~']) {
    const source = [fence + 'markdown', '::: danger 示例', '保留原文', ':::', fence].join('\n');
    assert.equal(normalizeDocsContainers(source), source);
    assert.doesNotMatch(render(source), /<aside/);
  }
});

test('code inside a callout cannot close it; ordinary blockquotes stay ordinary', () => {
  const html = render([
    '::: tip', '```text', ':::', '```', '', '仍在提示框里。', ':::', '', '> 普通引用',
  ].join('\n'));
  assert.match(html, /docs-callout--tip/);
  assert.match(html, /docs-callout-title">提示/);
  assert.match(html, /<pre><code class="language-text">:::/);
  assert.match(html, /仍在提示框里。<\/p>\n<\/aside>/);
  assert.match(html, /<blockquote>\n<p>普通引用<\/p>/);
});
