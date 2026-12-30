import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { nextTabIndex, splitDocsTabs } from './docsTabs.js';
import { normalizeDocsContainers } from './remarkDocsCallouts.js';
import { DocsMarkdownArticle } from '../pages/docsMarkdownArticle.js';

const SAMPLE_TABS = [
  '## 前置检查',
  '',
  ':::: tabs 基础环境检查',
  '::: tab Node.js',
  '```bash',
  'node -v',
  '```',
  '',
  '::: tip 提示',
  '保持各目录包管理器一致。',
  ':::',
  ':::',
  '::: tab Python',
  '```bash',
  'python3 --version',
  '```',
  ':::',
  '::::',
  '',
  '后续正文。',
].join('\n');

test('splitDocsTabs parses tab groups, nested callouts, and code fences safely', () => {
  const segments = splitDocsTabs(SAMPLE_TABS);
  assert.equal(segments.length, 3);
  assert.equal(segments[0].type, 'markdown');
  assert.equal(segments[1].type, 'tabs');
  assert.equal(segments[1].label, '基础环境检查');
  assert.equal(segments[1].items.length, 2);
  assert.equal(segments[1].items[0].title, 'Node.js');
  assert.match(segments[1].items[0].content, /::: tip 提示/);
  assert.equal(segments[1].items[1].title, 'Python');
  assert.equal(segments[2].type, 'markdown');
  assert.match(segments[2].content, /后续正文/);
});

test('splitDocsTabs ignores literal tab syntax inside fenced code blocks and unclosed blocks', () => {
  const fenced = ['```markdown', ':::: tabs 示例', '::: tab A', 'x', ':::', '::::', '```'].join('\n');
  const fencedSegments = splitDocsTabs(fenced);
  assert.equal(fencedSegments.length, 1);
  assert.equal(fencedSegments[0].type, 'markdown');

  const unclosed = [':::: tabs 未闭合', '::: tab A', '正文'].join('\n');
  const unclosedSegments = splitDocsTabs(unclosed);
  assert.equal(unclosedSegments.length, 1);
  assert.equal(unclosedSegments[0].type, 'markdown');
});

test('normalizeDocsContainers preserves :::: tabs while normalizing nested callouts', () => {
  const normalized = normalizeDocsContainers(SAMPLE_TABS);
  assert.match(normalized, /^:::: tabs 基础环境检查$/m);
  assert.match(normalized, /^::: tab Node\.js$/m);
  assert.match(normalized, /^> \[!TIP\] 提示$/m);
  assert.match(normalized, /^::::$/m);
});

test('DocsMarkdownArticle renders accessible tablist, tabpanels, and nested callout', () => {
  const html = renderToStaticMarkup(
    createElement(DocsMarkdownArticle, { rawMarkdown: SAMPLE_TABS, articleLang: 'zh-CN' }),
  );
  assert.match(html, /role="tablist" aria-label="基础环境检查"/);
  assert.match(
    html,
    /role="tab" id="docs-tabs-0-tab-0" class="docs-tabs-tab is-active" aria-selected="true" aria-controls="docs-tabs-0-panel-0" tabindex="0">Node\.js<\/button>/,
  );
  assert.match(
    html,
    /role="tab" id="docs-tabs-0-tab-1" class="docs-tabs-tab" aria-selected="false" aria-controls="docs-tabs-0-panel-1" tabindex="-1">Python<\/button>/,
  );
  assert.match(html, /role="tabpanel" id="docs-tabs-0-panel-0" class="docs-tabs-panel" aria-labelledby="docs-tabs-0-tab-0" tabindex="0">/);
  assert.match(html, /role="tabpanel" id="docs-tabs-0-panel-1" class="docs-tabs-panel" aria-labelledby="docs-tabs-0-tab-1" tabindex="0" hidden=""/);
  assert.match(html, /docs-callout--tip/);
  assert.doesNotMatch(html, /::::|::: tab/);
});

test('nextTabIndex implements WAI-ARIA horizontal tab keyboard navigation', () => {
  assert.equal(nextTabIndex(0, 'ArrowRight', 3), 1);
  assert.equal(nextTabIndex(2, 'ArrowRight', 3), 0);
  assert.equal(nextTabIndex(0, 'ArrowLeft', 3), 2);
  assert.equal(nextTabIndex(2, 'Home', 3), 0);
  assert.equal(nextTabIndex(0, 'End', 3), 2);
  assert.equal(nextTabIndex(0, 'Enter', 3), null);
});
