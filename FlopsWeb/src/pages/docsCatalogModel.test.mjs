import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { languagePath } from '../utils/publicLanguage.js';
import {
  DOC_GROUP_LABELS_EN,
  DOC_SECTION_LABELS_EN,
  buildLocalizedDocsCatalog,
  mergeLocalizedDocIndex,
} from './docsCatalogModel.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function legacyBuildLocalizedDocsCatalog({
  docPages,
  enPages,
  docGroups,
  enGroups,
  lang,
  groupLabels = DOC_GROUP_LABELS_EN,
}) {
  const en = lang === 'en';
  const allPages = docPages.map((page) => {
    const translated = en && enPages.find((candidate) => candidate.slug === page.slug);
    return { ...(translated || page), href: languagePath(page.href, lang), untranslated: en && !translated };
  });
  const allGroups = docGroups.map((group) => ({
    ...group,
    title: en
      ? enGroups.find((candidate) =>
        candidate.pages.some((page) => group.pages.some((other) => other.slug === page.slug)),
      )?.title || groupLabels[group.title] || group.title
      : group.title,
    pages: group.pages.map((page) => allPages.find((candidate) => candidate.slug === page.slug)),
  }));
  return { allPages, allGroups };
}

function legacyMergeLocalizedDocIndex(chinese, english, lang, sectionLabels = DOC_SECTION_LABELS_EN) {
  const en = lang === 'en';
  return chinese.map((page) => {
    const translated = en && english.find((candidate) => candidate.slug === page.slug);
    return {
      ...(translated || page),
      canonical_url: languagePath(page.canonical_url, lang),
      section_url: languagePath(page.section_url, lang),
      section_title: en ? sectionLabels[page.section] || page.section_title : page.section_title,
    };
  });
}

function makeRng(seed) {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(1664525, state) + 1013904223) >>> 0;
    return state / 0x100000000;
  };
}

test('matches legacy output on actual repository docs/_meta.json and docs-en/_meta.json', () => {
  const zhMeta = JSON.parse(
    fs.readFileSync(path.resolve(__dirname, '../content/docs/_meta.json'), 'utf8'),
  );
  const enMeta = JSON.parse(
    fs.readFileSync(path.resolve(__dirname, '../content/docs-en/_meta.json'), 'utf8'),
  );
  const docGroups = zhMeta.groups;
  const enGroups = enMeta.groups;
  const docPages = docGroups.flatMap((g) => g.pages.map((p) => ({ ...p, group: g.title })));
  const enPages = enGroups.flatMap((g) => g.pages.map((p) => ({ ...p, group: g.title })));

  for (const lang of ['zh', 'en']) {
    const args = { docPages, enPages, docGroups, enGroups, lang };
    assert.deepEqual(buildLocalizedDocsCatalog(args), legacyBuildLocalizedDocsCatalog(args));
  }
});

test('preserves first-match semantics on duplicate slugs, multi-group overlap, falsy titles, and missing pages', () => {
  const docGroups = [
    {
      section: 'use',
      title: '参考',
      pages: [
        { slug: 'second', href: '/docs/second', title: 'ZH Second' },
        { slug: 'first', href: '/docs/first', title: 'ZH First' },
        { slug: 'missing-in-all', href: '/docs/missing', title: 'Missing' },
      ],
    },
    {
      section: 'build',
      title: '概览',
      pages: [{ slug: 'falsy-group-hit', href: '/docs/falsy', title: 'ZH Falsy' }],
    },
    {
      section: 'build',
      title: '空组',
      pages: [],
    },
  ];
  const docPages = [
    { slug: 'first', href: '/docs/first', title: 'ZH First A', section: 'use' },
    { slug: 'first', href: '/docs/first-dup', title: 'ZH First B', section: 'use' },
    { slug: 'second', href: '/docs/second', title: 'ZH Second', section: 'use' },
    { slug: 'falsy-group-hit', href: '/docs/falsy', title: 'ZH Falsy', section: 'build' },
  ];
  const enGroups = [
    { section: 'build', title: '', pages: [{ slug: 'falsy-group-hit' }] },
    { section: 'use', title: 'First EN Group', pages: [{ slug: 'first' }] },
    { section: 'use', title: 'Second EN Group', pages: [{ slug: 'second' }, { slug: 'first' }] },
    { section: 'build', title: 'Later Non-Empty Group', pages: [{ slug: 'falsy-group-hit' }] },
  ];
  const enPages = [
    { slug: 'first', href: '/docs/first', title: 'EN First Winner', section: 'use' },
    { slug: 'first', href: '/docs/first', title: 'EN First Shadowed', section: 'use' },
  ];

  for (const lang of ['en', 'zh']) {
    const args = { docPages, enPages, docGroups, enGroups, lang };
    const actual = buildLocalizedDocsCatalog(args);
    const expected = legacyBuildLocalizedDocsCatalog(args);
    assert.deepEqual(actual, expected);
    if (lang === 'en') {
      // group[0] has ['second', 'first']; EN_GROUPS[1] ('First EN Group') precedes EN_GROUPS[2] ('Second EN Group')
      assert.equal(actual.allGroups[0].title, 'First EN Group');
      // group[1] hits EN_GROUPS[0] whose title is '' -> falls back to groupLabels['概览'] ('Overview'), NOT EN_GROUPS[3]
      assert.equal(actual.allGroups[1].title, 'Overview');
      assert.equal(actual.allGroups[0].pages[2], undefined);
      assert.equal(actual.allPages[0].title, 'EN First Winner');
      assert.equal(actual.allPages[2].untranslated, true);
    }
  }
});

test('mergeLocalizedDocIndex matches legacy across zh/en, duplicates, and missing translations', () => {
  const chinese = [
    { slug: 'a', section: 'use', section_title: '使用指南', canonical_url: '/docs/a', section_url: '/docs', title: 'A中' },
    { slug: 'b', section: 'custom', section_title: '自定义', canonical_url: '/cn/docs/b', section_url: '/cn/docs/custom', title: 'B中' },
    { slug: 'a', section: 'use', section_title: '使用指南', canonical_url: '/docs/a2', section_url: '/docs', title: 'A中2' },
  ];
  const english = [
    { slug: 'a', section: 'use', section_title: 'User', canonical_url: '/docs/a-en', section_url: '/docs', title: 'A EN 1' },
    { slug: 'a', section: 'use', section_title: 'User', canonical_url: '/docs/a-en2', section_url: '/docs', title: 'A EN 2' },
  ];
  for (const lang of ['en', 'zh']) {
    assert.deepEqual(
      mergeLocalizedDocIndex(chinese, english, lang),
      legacyMergeLocalizedDocIndex(chinese, english, lang),
    );
  }
});

test('seeded differential fuzz parity (80 trials)', () => {
  const sections = ['use', 'build', 'contribute', 'changelog', 'other'];
  const zhTitles = ['参考', '概览', '架构说明', '资源节点', '产品动态', '其他组'];
  for (let seed = 1; seed <= 80; seed += 1) {
    const rand = makeRng(seed * 7919);
    const nSlugs = 1 + Math.floor(rand() * 25);
    const slugs = Array.from({ length: nSlugs }, (_, i) => `s-${i}`);

    const nGroups = 1 + Math.floor(rand() * 8);
    const docGroups = Array.from({ length: nGroups }, (_, gi) => {
      const k = Math.floor(rand() * 8);
      const pages = Array.from({ length: k }, () => {
        const slug = slugs[Math.floor(rand() * slugs.length)];
        return { slug, href: `/docs/${slug}`, title: `ZH-${slug}` };
      });
      return {
        section: sections[Math.floor(rand() * sections.length)],
        title: zhTitles[Math.floor(rand() * zhTitles.length)],
        pages,
      };
    });

    const docPages = docGroups.flatMap((g) => g.pages.map((p) => ({ ...p, section: g.section, group: g.title })));
    const enGroups = Array.from({ length: Math.floor(rand() * 8) }, (_, gi) => {
      const k = Math.floor(rand() * 6);
      return {
        section: sections[Math.floor(rand() * sections.length)],
        title: rand() < 0.2 ? '' : `EN-Group-${gi}`,
        pages: Array.from({ length: k }, () => ({
          slug: slugs[Math.floor(rand() * slugs.length)],
        })),
      };
    });
    const enPages = Array.from({ length: Math.floor(rand() * (nSlugs + 4)) }, (_, i) => {
      const slug = slugs[Math.floor(rand() * slugs.length)];
      return { slug, href: `/docs/${slug}`, title: `EN-${slug}-${i}`, section: 'use' };
    });

    for (const lang of ['en', 'zh']) {
      const args = { docPages, enPages, docGroups, enGroups, lang };
      assert.deepEqual(buildLocalizedDocsCatalog(args), legacyBuildLocalizedDocsCatalog(args));
    }

    const zhIdx = docPages.map((p, i) => ({
      slug: p.slug,
      section: p.section,
      section_title: `ZHSec-${i}`,
      canonical_url: `/docs/${p.slug}`,
      section_url: `/docs/${p.section}`,
      title: p.title,
    }));
    const enIdx = enPages.map((p, i) => ({
      slug: p.slug,
      section: p.section,
      section_title: `ENSec-${i}`,
      canonical_url: `/docs/${p.slug}`,
      section_url: `/docs/${p.section}`,
      title: p.title,
    }));
    for (const lang of ['en', 'zh']) {
      assert.deepEqual(
        mergeLocalizedDocIndex(zhIdx, enIdx, lang),
        legacyMergeLocalizedDocIndex(zhIdx, enIdx, lang),
      );
    }
  }
});
