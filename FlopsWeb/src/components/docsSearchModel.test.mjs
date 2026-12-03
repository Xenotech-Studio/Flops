import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { searchDocs } from './docsSearchModel.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function legacyMatchScore(text, query) {
  const value = text.normalize('NFKC').toLowerCase().replace(/\s+/g, '');
  const exact = value.indexOf(query);
  if (exact >= 0) return 100 - Math.min(exact, 50);
  let cursor = 0;
  let first = -1;
  for (const character of query) {
    const index = value.indexOf(character, cursor);
    if (index < 0) return 0;
    if (first < 0) first = index;
    cursor = index + character.length;
  }
  return Math.max(1, 40 - (cursor - first) - Math.min(first, 20));
}

function legacySearchDocs(pages, query, section, limit = 8) {
  const tokens = query.normalize('NFKC').toLowerCase().trim().split(/\s+/).filter(Boolean);
  return pages
    .map((page) => {
      const scores = tokens.map((token) =>
        Math.max(
          legacyMatchScore(page.title, token) * 3,
          legacyMatchScore(page.summary, token) * 0.5,
          ...page.headings.map((heading) => legacyMatchScore(heading.text, token) * 0.9),
        ),
      );
      return {
        page,
        score: scores.some((score) => !score)
          ? -1
          : scores.reduce((sum, score) => sum + score, 0) + (page.section === section ? 12 : 0),
      };
    })
    .filter(({ score }) => score >= 0)
    .sort((a, b) => b.score - a.score)
    .slice(0, limit);
}

function makeRng(seed) {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(1664525, state) + 1013904223) >>> 0;
    return state / 0x100000000;
  };
}

test('matches legacy searchDocs on actual docs-index.json and docs-index-en.json across empty, single, multi-token, and Unicode queries', () => {
  const zhIndex = JSON.parse(
    fs.readFileSync(path.resolve(__dirname, '../../public/docs-index.json'), 'utf8'),
  );
  const enIndex = JSON.parse(
    fs.readFileSync(path.resolve(__dirname, '../../public/docs-index-en.json'), 'utf8'),
  );

  const queries = [
    '',
    '   ',
    '\u3000', // full-width space
    'a',
    'api',
    'ＡＰＩ', // full-width ASCII NFKC
    'web api',
    'cobrowser web api',
    '资源 节点',
    '安装 快速 开始',
    'flps', // fuzzy subsequence
    'zzzz-no-such-term',
    'api zzzz-miss',
  ];

  for (const pages of [zhIndex, enIndex]) {
    for (const section of ['use', 'build', 'contribute', 'changelog', 'unknown']) {
      for (const q of queries) {
        assert.deepEqual(searchDocs(pages, q, section), legacySearchDocs(pages, q, section));
      }
    }
  }
});

test('handles NFKC ligatures, NFD/NFC, emoji surrogate pairs, empty headings, language switch, and lazy empty-query skip', () => {
  let getterCalls = 0;
  const lazyPages = [
    {
      slug: 'a',
      section: 'use',
      get title() {
        getterCalls += 1;
        return 'ﬁle caf\u00e9 🚀 Guide';
      },
      summary: 'A\u3000B² summary',
      headings: [],
    },
    {
      slug: 'b',
      section: 'build',
      title: 'file cafe\u0301 guide',
      summary: 'AB2 detail',
      headings: [{ text: '🚀 Rocket Launch' }, { text: 'API Reference' }],
    },
  ];

  // Empty query must NOT normalize or read title/summary/headings at all
  const emptyRes = searchDocs(lazyPages, '   ', 'build');
  assert.equal(getterCalls, 0);
  assert.equal(emptyRes.length, 2);
  assert.equal(emptyRes[0].page.slug, 'b');
  assert.equal(emptyRes[0].score, 12);
  assert.equal(emptyRes[1].page.slug, 'a');
  assert.equal(emptyRes[1].score, 0);

  // First non-empty query builds index once; subsequent queries reuse WeakMap cache
  const r1 = searchDocs(lazyPages, 'file cafe 🚀', 'use');
  assert.equal(getterCalls, 1);
  const r2 = searchDocs(lazyPages, 'ab2', 'build');
  assert.equal(getterCalls, 1);

  const plainPages = [
    {
      slug: 'a',
      section: 'use',
      title: 'ﬁle caf\u00e9 🚀 Guide',
      summary: 'A\u3000B² summary',
      headings: [],
    },
    {
      slug: 'b',
      section: 'build',
      title: 'file cafe\u0301 guide',
      summary: 'AB2 detail',
      headings: [{ text: '🚀 Rocket Launch' }, { text: 'API Reference' }],
    },
  ];
  assert.deepEqual(
    r1.map((x) => ({ slug: x.page.slug, score: x.score })),
    legacySearchDocs(plainPages, 'file cafe 🚀', 'use').map((x) => ({ slug: x.page.slug, score: x.score })),
  );
  assert.deepEqual(
    r2.map((x) => ({ slug: x.page.slug, score: x.score })),
    legacySearchDocs(plainPages, 'ab2', 'build').map((x) => ({ slug: x.page.slug, score: x.score })),
  );

  // Language switch supplies a new array reference -> reflects new language content cleanly
  const switchedPages = [
    { slug: 'a', section: 'use', title: '中文标题', summary: '中文摘要', headings: [{ text: '小节一' }] },
  ];
  assert.deepEqual(
    searchDocs(switchedPages, '中文', 'use'),
    legacySearchDocs(switchedPages, '中文', 'use'),
  );
});

test('seeded differential fuzz parity across 80 synthetic doc indexes and queries', () => {
  const words = [
    'Flops', 'API', 'ＡＰＩ', 'Guide', 'Cowriter', 'FlowTask', 'Node', '安装', '部署', '文档',
    '资源', '节点', 'caf\u00e9', 'cafe\u0301', 'ﬁlter', '🚀', 'x²', 'CLI', 'WebSocket',
  ];
  const sections = ['use', 'build', 'contribute', 'changelog'];

  for (let seed = 1; seed <= 80; seed += 1) {
    const rand = makeRng(seed * 3266489917);
    const nPages = 1 + Math.floor(rand() * 25);
    const pages = Array.from({ length: nPages }, (_, pi) => {
      const nh = Math.floor(rand() * 8);
      return {
        slug: `p-${pi}`,
        section: sections[Math.floor(rand() * sections.length)],
        title: `${words[Math.floor(rand() * words.length)]} ${words[Math.floor(rand() * words.length)]}`,
        summary: `${words[Math.floor(rand() * words.length)]} ${words[Math.floor(rand() * words.length)]} ${words[Math.floor(rand() * words.length)]}`,
        headings: Array.from({ length: nh }, () => ({
          text: `${words[Math.floor(rand() * words.length)]} ${words[Math.floor(rand() * words.length)]}`,
        })),
      };
    });

    for (let qi = 0; qi < 5; qi += 1) {
      const nTok = Math.floor(rand() * 4);
      const q = Array.from({ length: nTok }, () => {
        const w = words[Math.floor(rand() * words.length)];
        return rand() < 0.35 ? w.slice(0, Math.max(1, Math.floor(w.length / 2))) : w;
      }).join(rand() < 0.3 ? '  \u3000 ' : ' ');
      const sec = sections[Math.floor(rand() * sections.length)];
      assert.deepEqual(searchDocs(pages, q, sec), legacySearchDocs(pages, q, sec));
    }
  }
});
