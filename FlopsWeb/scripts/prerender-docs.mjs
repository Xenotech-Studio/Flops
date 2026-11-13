// Build-only static Markdown rendering. Uses the same parser/plugins as Docs.jsx;
// the existing createRoot entry replaces this fallback when JavaScript loads.
import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createElement as h } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSlug from 'rehype-slug';
import remarkDocsCallouts from '../src/utils/remarkDocsCallouts.js';
import { describeMarkdown } from './docs-metadata.mjs';
import { languagePath } from '../src/utils/publicLanguage.js';

const root = fileURLToPath(new URL('../', import.meta.url));
const origin = 'https://flops.xenotech.studio';
const escape = (value) => String(value).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const template = await readFile(join(root, 'dist/index.html'), 'utf8');
if (!template.includes('<div id="root"></div>')) throw new Error('Missing Vite root placeholder');
const collections = await Promise.all(['zh', 'en'].map(async (lang) => {
  const dir = `src/content/${lang === 'en' ? 'docs-en' : 'docs'}`;
  const { groups } = JSON.parse(await readFile(join(root, dir, '_meta.json'), 'utf8'));
  const pages = await Promise.all(groups.flatMap((group) => group.pages).map(async (page) => ({
    ...page, href: languagePath(page.href, lang), lang, ...describeMarkdown(await readFile(join(root, dir, `${page.slug}.md`), 'utf8')),
  })));
  return { lang, pages };
}));
const chinese = collections.find((collection) => collection.lang === 'zh');
const english = collections.find((collection) => collection.lang === 'en');
english.pages = chinese.pages.map((page) => english.pages.find((candidate) => candidate.slug === page.slug) || {
  ...page, lang: 'en', href: languagePath(page.href, 'en'), untranslated: true,
});
const pages = collections.flatMap(({ pages }) => pages);
const routes = collections.flatMap(({ lang, pages }) => {
  const homes = [...new Set(pages.map((page) => page.section))].map((section) => {
    const members = pages.filter((page) => page.section === section);
    const home = members.find((page) => page.overview) || (members.length === 1 ? members[0] : null);
    if (!home) throw new Error(`Missing ${lang}/${section} overview; add a section landing renderer`);
    return { ...home, href: home.href.slice(0, -home.slug.length - 1), home: true };
  });
  return [...homes, ...pages];
});
function alternatives(page) {
  return collections.flatMap(({ lang, pages }) => {
    const peer = pages.find((candidate) => candidate.slug === page.slug);
    if (!peer || peer.untranslated) return [];
    const href = page.home ? peer.href.slice(0, -peer.slug.length - 1) : peer.href;
    return lang === 'en' ? [['en', href]] : [['zh-CN', href]];
  }).concat([['x-default', languagePath(page.href, 'en')]]);
}
let bytes = 0;
for (const page of routes) {
  if (!/^\/(cn\/)?docs(?:\/[\w-]+)*$/.test(page.href)) throw new Error(`Unsafe route: ${page.href}`);
  const title = `${page.title} · Flops ${page.lang === 'en' ? 'Docs' : '文档'}`;
  const links = alternatives(page).map(([lang, href]) => `<link data-docs-static rel="alternate" hreflang="${lang}" href="${origin}${escape(href)}">`).join('\n');
  const navigation = pages.filter((other) => other.lang === page.lang).map((other) => h('li', { key: other.href }, h('a', { href: other.href }, other.title)));
  const body = renderToStaticMarkup(h('div', { className: 'docs-page' },
    h('header', null, h('a', { href: languagePath('/intro', page.lang) }, 'Flops')),
    h('div', { className: 'docs-layout' },
      h('aside', { className: 'docs-sidebar' }, h('nav', { 'aria-label': page.lang === 'en' ? 'Contents' : '文档目录' }, h('ul', null, navigation))),
      h('main', { className: 'docs-main' },
        page.untranslated ? h('div', { className: 'docs-translation-notice', role: 'note', lang: 'en' }, "This page isn't translated yet — showing the Chinese version.") : null,
        h('article', { className: 'docs-markdown', lang: page.untranslated || page.lang === 'zh' ? 'zh-CN' : 'en' }, h(ReactMarkdown, {
        skipHtml: true, remarkPlugins: [remarkGfm, remarkDocsCallouts], rehypePlugins: [[rehypeSlug, { prefix: 'docs-' }]], children: page.markdown, components: { a: ({ href, children }) => h('a', { href: /^\/(?:en\/|cn\/)?(?:docs|intro|download|login|register)(?:\/|$)/.test(href || '') ? languagePath(href, page.lang) : href }, children) },
      }))))));
  const html = template.replace(/<html lang="[^"]*"/, `<html lang="${page.lang === 'en' ? 'en' : 'zh-CN'}"`)
    .replace(/<title>[\s\S]*?<\/title>/, () => `<title>${escape(title)}</title>`)
    .replace(/<meta name="description" content="[^"]*"\s*\/?\s*>/, () => `<meta name="description" content="${escape(page.summary)}" />`)
    .replace('</head>', `<link data-docs-static rel="canonical" href="${origin}${escape(page.href)}">\n${links}\n</head>`)
    .replace('<div id="root"></div>', () => `<div id="root">${body}</div>`);
  const output = join(root, 'dist', page.href, 'index.html');
  await mkdir(dirname(output), { recursive: true });
  await writeFile(output, html);
  bytes += Buffer.byteLength(html);
}
// Keep old links usable without the application bundle; the same aliases drive AppRoutes.
let redirectCount = 0;
for (const page of pages) {
  for (const alias of page.redirects || []) {
    const paths = [languagePath(alias, page.lang)];
    if (page.lang === 'en') paths.push(`/en${languagePath(alias, 'en')}`);
    for (const from of paths) {
      if (!/^\/(?:cn\/|en\/)?docs(?:\/[\w-]+)*$/.test(from)) throw new Error(`Unsafe redirect: ${from}`);
      const target = escape(page.href);
      const html = `<!doctype html><html lang="${page.lang === 'en' ? 'en' : 'zh-CN'}"><head><meta charset="utf-8"><title>${escape(page.title)}</title><link rel="canonical" href="${origin}${target}"><script>location.replace(${JSON.stringify(page.href)} + location.search + location.hash)</script><meta http-equiv="refresh" content="0;url=${target}"></head><body><a href="${target}">${escape(page.title)}</a></body></html>`;
      const output = join(root, 'dist', from, 'index.html');
      await mkdir(dirname(output), { recursive: true });
      await writeFile(output, html);
      redirectCount++;
    }
  }
}
const markdownLink = (label, path) => `- [${label.replace(/[\[\]]/g, '')}](${origin}${path})`;
const llms = [
  '# Flops', '', '> Flops is a personal AI steward that plans and executes work across your devices and cloud services.', '',
  'Flops 是以你为中心的 AI 管家，协调设备与云端，安排、执行并汇报工作。', '',
  'Documentation pages contain full HTML without JavaScript. Agents can fetch raw Markdown directly: Chinese `/docs-source/<slug>.md`, English `/docs-source/en/<slug>.md`. The JSON indexes provide titles, summaries, canonical URLs and Markdown URLs.',
  '文档页面无需 JavaScript 即可读取正文；也可通过下方索引中的 markdown_url 直接获取对应语言的原始 Markdown。', '',
  ...collections.flatMap(({ lang, pages }) => [lang === 'en' ? '## English documentation' : '## 中文文档', '',
    markdownLink(lang === 'en' ? 'Documentation home' : '文档首页', lang === 'en' ? '/docs' : '/cn/docs'),
    ...pages.map((page) => markdownLink(page.title + (page.untranslated ? ' (Chinese; translation pending)' : ''), page.href)), '']),
  '## Machine-readable sources', '',
  `${markdownLink('Chinese document index', '/docs-index.json')}: Chinese metadata and raw Markdown URLs.`,
  `${markdownLink('English document index', '/docs-index-en.json')}: English metadata and raw Markdown URLs.`,
  ...pages.filter((page) => !page.untranslated).map((page) => `${markdownLink(`${page.lang === 'en' ? 'EN' : '中文'}: ${page.title} (Markdown)`, `/docs-source/${page.lang === 'en' ? 'en/' : ''}${page.slug}.md`)}: Full source text.`), '',
].join('\n');
const sitemapPages = [
  ...['/', '/intro', '/download', '/login', '/register'].flatMap((path) => ['en', 'zh'].map((lang) => ({ href: languagePath(path, lang), alternatives: [['en', path], ['x-default', path], ['zh-CN', languagePath(path, 'zh')]] }))),
  ...routes.map((page) => ({ href: page.href, alternatives: alternatives(page) })),
];
const sitemap = `<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">\n${sitemapPages.map((page) => `  <url>\n    <loc>${origin}${escape(page.href)}</loc>\n${page.alternatives.map(([lang, href]) => `    <xhtml:link rel="alternate" hreflang="${lang}" href="${origin}${escape(href)}" />`).join('\n')}\n  </url>`).join('\n')}\n</urlset>\n`;
for (const dir of ['public', 'dist']) {
  await writeFile(join(root, dir, 'llms.txt'), llms);
  await writeFile(join(root, dir, 'sitemap.xml'), sitemap);
}
console.log(`Prerendered ${routes.length} documentation HTML files (${bytes} bytes) and ${redirectCount} redirects; llms.txt ${Buffer.byteLength(llms)} bytes; sitemap.xml ${Buffer.byteLength(sitemap)} bytes (${sitemapPages.length} URLs).`);
