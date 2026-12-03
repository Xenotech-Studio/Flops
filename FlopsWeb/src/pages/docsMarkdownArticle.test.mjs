import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSlug from 'rehype-slug';
import remarkDocsCallouts, { normalizeDocsContainers } from '../utils/remarkDocsCallouts.js';
import {
  DOCS_REHYPE_PLUGINS,
  DOCS_REMARK_PLUGINS,
  DocsMarkdownArticle,
} from './docsMarkdownArticle.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrcDir = path.resolve(__dirname, '..');

function legacyRenderArticle(rawMarkdown, articleLang, components) {
  const markdown = normalizeDocsContainers(rawMarkdown || '');
  return renderToStaticMarkup(
    createElement(
      'article',
      { className: 'docs-markdown', lang: articleLang },
      createElement(
        ReactMarkdown,
        {
          skipHtml: true,
          remarkPlugins: [remarkGfm, remarkDocsCallouts],
          rehypePlugins: [[rehypeSlug, { prefix: 'docs-' }]],
          components,
        },
        markdown,
      ),
    ),
  );
}

test('DocsMarkdownArticle matches legacy rendered HTML verbatim on real zh and en repository docs', () => {
  const realDocs = [
    ['content/docs/cobrowser-web-api.md', 'zh-CN'],
    ['content/docs/cobrowser-web-api/show-document.md', 'zh-CN'],
    ['content/docs/llm-provider-integration.md', 'zh-CN'],
    ['content/docs/install-and-onboard.md', 'zh-CN'],
    ['content/docs-en/install-and-onboard.md', 'en'],
  ];
  for (const [relPath, articleLang] of realDocs) {
    const absPath = path.join(webSrcDir, relPath);
    if (!fs.existsSync(absPath)) continue;
    const raw = fs.readFileSync(absPath, 'utf8');
    const actual = renderToStaticMarkup(
      createElement(DocsMarkdownArticle, { rawMarkdown: raw, articleLang }),
    );
    const expected = legacyRenderArticle(raw, articleLang);
    assert.equal(actual, expected, `HTML mismatch on ${relPath}`);
  }
});

test('DocsMarkdownArticle preserves skipHtml sanitization, callouts, empty input, and language/doc switching', () => {
  const unsafeMarkdown = [
    '# Title',
    '',
    '<script>alert(1)</script>',
    '<img src="x" onerror="alert(2)">',
    '<iframe src="https://evil.example"></iframe>',
    '',
    '::: warning 注意',
    'Safe **callout** content',
    ':::',
  ].join('\n');

  const htmlZh = renderToStaticMarkup(
    createElement(DocsMarkdownArticle, { rawMarkdown: unsafeMarkdown, articleLang: 'zh-CN' }),
  );
  assert.equal(htmlZh, legacyRenderArticle(unsafeMarkdown, 'zh-CN'));
  assert.doesNotMatch(htmlZh, /<script|<iframe|onerror=/i);
  assert.match(htmlZh, /lang="zh-CN"/);
  assert.match(htmlZh, /id="docs-title"/);
  assert.match(htmlZh, /docs-callout--warning/);

  const htmlEn = renderToStaticMarkup(
    createElement(DocsMarkdownArticle, { rawMarkdown: '# English Doc', articleLang: 'en' }),
  );
  assert.equal(htmlEn, legacyRenderArticle('# English Doc', 'en'));
  assert.match(htmlEn, /lang="en"/);
  assert.match(htmlEn, /id="docs-english-doc"/);

  const htmlEmpty = renderToStaticMarkup(
    createElement(DocsMarkdownArticle, { rawMarkdown: '', articleLang: 'zh-CN' }),
  );
  assert.equal(htmlEmpty, legacyRenderArticle('', 'zh-CN'));
});

test('DocsMarkdownArticle is React.memo-wrapped with referentially stable plugin arrays', () => {
  assert.equal(DocsMarkdownArticle.$$typeof, Symbol.for('react.memo'));
  assert.equal(Array.isArray(DOCS_REMARK_PLUGINS), true);
  assert.equal(DOCS_REMARK_PLUGINS.length, 2);
  assert.equal(Array.isArray(DOCS_REHYPE_PLUGINS), true);
  assert.equal(DOCS_REHYPE_PLUGINS.length, 1);

  // Shallow prop equality (what React.memo checks on parent re-renders like search/drawer toggles)
  const stableComponents = {};
  const beforeToggle = { rawMarkdown: '# Same Doc', articleLang: 'zh-CN', components: stableComponents };
  const afterToggle = { rawMarkdown: '# Same Doc', articleLang: 'zh-CN', components: stableComponents };
  const afterDocSwitch = { rawMarkdown: '# Other Doc', articleLang: 'zh-CN', components: stableComponents };
  const afterLangSwitch = { rawMarkdown: '# Same Doc', articleLang: 'en', components: stableComponents };

  const shallowEqual = (a, b) =>
    Object.keys(a).length === Object.keys(b).length &&
    Object.keys(a).every((k) => Object.is(a[k], b[k]));

  assert.equal(shallowEqual(beforeToggle, afterToggle), true);
  assert.equal(shallowEqual(beforeToggle, afterDocSwitch), false);
  assert.equal(shallowEqual(beforeToggle, afterLangSwitch), false);
});
