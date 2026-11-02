import { mkdir, readFile, readdir, rmdir, unlink, writeFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';
import { publicDocument } from './docs-metadata.mjs';
import { languagePath } from '../src/utils/publicLanguage.js';

const publicOnly = process.env.FLOPS_DOCS_PUBLIC_ONLY === '1';

// 相对脚本定位；除 userdoc 外，仅聚合清单中明确允许公开的来源。
const repoRoot = fileURLToPath(new URL('../../', import.meta.url));
const sourceDir = join(repoRoot, 'docs/userdoc');
const outputDir = fileURLToPath(new URL('../src/content/docs/', import.meta.url));
const publicDir = fileURLToPath(new URL('../public/', import.meta.url));
const publicSourceDir = join(publicDir, 'docs-source');

function parseScalar(value) {
  const doubleQuoted = value.match(/^("(?:[^"\\]|\\.)*")(?:\s+#.*)?$/);
  if (doubleQuoted) return JSON.parse(doubleQuoted[1]);
  const singleQuoted = value.match(/^'((?:[^']|'')*)'(?:\s+#.*)?$/);
  if (singleQuoted) return singleQuoted[1].replace(/''/g, "'");
  // 当前元数据是单行标量；不支持的 YAML 写法直接报错，避免静默误解析。
  if (/^["'|>[\]{}&*!]/.test(value)) throw new Error('元数据请使用单行文本或整数');
  return value.replace(/\s+#.*$/, '').trim();
}

function parseDocument(filename, source) {
  const match = source.match(/^\uFEFF?---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/);
  if (!match) throw new Error(`${filename}: 缺少 frontmatter`);
  const fields = new Map();
  for (const line of match[1].split(/\r?\n/)) {
    if (!line.trim() || line.trimStart().startsWith('#')) continue;
    const field = line.match(/^([\w-]+):\s*(.*?)\s*$/);
    if (!field) throw new Error(`${filename}: frontmatter 必须是单行 key: value`);
    if (fields.has(field[1])) throw new Error(`${filename}: 重复字段 ${field[1]}`);
    try {
      fields.set(field[1], parseScalar(field[2]));
    } catch (error) {
      throw new Error(`${filename}: ${field[1]} ${error.message}`);
    }
  }
  const title = fields.get('title');
  const group = fields.get('group');
  const rawOrder = fields.get('order');
  const rawOverview = fields.get('overview');
  if (rawOverview !== undefined && !['true', 'false'].includes(rawOverview)) {
    throw new Error(`${filename}: overview 必须是 true 或 false`);
  }
  if (!title?.trim() || !group?.trim()) throw new Error(`${filename}: title / group 不能为空`);
  if (!/^-?\d+$/.test(rawOrder || '') || !Number.isSafeInteger(Number(rawOrder))) {
    throw new Error(`${filename}: order 必须是整数`);
  }
  return {
    slug: filename.slice(0, -3), section: fields.get('section') ?? 'use', title, group, order: Number(rawOrder),
    overview: rawOverview === 'true',
    source: `docs/userdoc/${filename}`,
    // frontmatter 只用于导航，正文保持原样，不进入渲染。
    markdown: source.slice(match[0].length),
  };
}

async function readListedDocument(entry) {
  if (!entry || typeof entry.source !== 'string' || !entry.source.trim() || isAbsolute(entry.source)) {
    throw new Error('清单 source 必须是相对仓库根的文件路径');
  }
  const path = resolve(repoRoot, entry.source);
  if (relative(repoRoot, path).split(/[\\/]/)[0] === '..') {
    throw new Error(`清单来源不能越出仓库：${entry.source}`);
  }
  let markdown;
  try {
    markdown = await readFile(path, 'utf8');
  } catch (error) {
    throw new Error(`无法读取清单来源 ${entry.source}：${error.message}；请确认文件存在、相关子模块已检出`);
  }
  const { slug, section, title, group, order } = entry;
  return { slug, section, title, group, order, overview: false, source: relative(repoRoot, path).split(sep).join('/'), markdown };
}

function validatePages(docs, sections) {
  const slugs = new Set();
  const overviews = new Set();
  const reserved = new Set([...sections.values()].filter((section) => section.href !== '/docs').map((section) => section.href.slice('/docs/'.length).toLowerCase()));
  for (const doc of docs) {
    if (typeof doc.slug !== 'string' || !/^[a-zA-Z0-9_-]+(?:\/[a-zA-Z0-9_-]+)*$/.test(doc.slug) || reserved.has(doc.slug.split('/')[0].toLowerCase())) {
      throw new Error(`无效 slug ${JSON.stringify(doc.slug)}：每段仅允许字母、数字、下划线或连字符，以 / 分隔，首段不能是区域保留名称`);
    }
    if (slugs.has(doc.slug)) throw new Error(`重复 slug：${doc.slug}（所有区域必须全局唯一）`);
    slugs.add(doc.slug);
    if (!sections.has(doc.section)) throw new Error(`${doc.slug}: section 必须在 docs-sections.json 中配置`);
    if (doc.overview) {
      if (overviews.has(doc.section)) throw new Error(`${doc.section}: 每个区域只能有一篇 overview`);
      overviews.add(doc.section);
    }
    if (!Number.isSafeInteger(doc.order)) throw new Error(`${doc.slug}: order 必须是整数`);
    if (typeof doc.title !== 'string' || !doc.title.trim() || typeof doc.group !== 'string' || !doc.group.trim()) {
      throw new Error(`${doc.slug}: title / group 不能为空`);
    }
    doc.href = `${sections.get(doc.section).href}/${doc.slug}`;
  }
}

async function cleanGenerated(dir, currentFiles, prefix = '') {
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const name = `${prefix}${entry.name}`;
    const path = join(dir, entry.name);
    if (entry.isDirectory()) {
      await cleanGenerated(path, currentFiles, `${name}/`);
      if (!(await readdir(path)).length) await rmdir(path);
    } else if (entry.isFile() && name.endsWith('.md') && !currentFiles.has(name)) {
      await unlink(path);
    }
  }
}

async function writeDocument(dir, slug, markdown) {
  const path = join(dir, `${slug}.md`);
  await mkdir(dirname(path), { recursive: true });
  await writeFile(path, markdown);
}

async function syncDocs() {
  const entries = await readdir(sourceDir, { withFileTypes: true });
  const filenames = entries.filter((entry) => entry.isFile() && entry.name.endsWith('.md')).map((entry) => entry.name);
  if (!filenames.length) throw new Error('docs/userdoc 中没有 Markdown 文档');
  // 先读完并校验全部源文件，再更新生成物；错误时保留上次成功生成的内容。
  const sources = JSON.parse(await readFile(new URL('./docs-sources.json', import.meta.url), 'utf8'));
  if (!Array.isArray(sources)) throw new Error('docs-sources.json 必须是来源数组');
  const definitions = JSON.parse(await readFile(new URL('./docs-sections.json', import.meta.url), 'utf8'));
  if (!Array.isArray(definitions)) throw new Error('docs-sections.json 必须是区域数组');
  const sections = new Map();
  const sectionHrefs = new Set();
  for (const section of definitions) {
    if (!section || typeof section.id !== 'string' || !/^[a-z][a-z0-9-]*$/.test(section.id) || sections.has(section.id)
      || typeof section.title !== 'string' || !section.title.trim() || !Number.isSafeInteger(section.order)
      || typeof section.href !== 'string' || sectionHrefs.has(section.href)
      || (section.id === 'use' ? section.href !== '/docs' : !/^\/docs\/[a-z][a-z0-9-]*$/.test(section.href))
      || !['use', 'contract'].includes(section.kind)) throw new Error('无效或重复的文档区域配置');
    sections.set(section.id, section);
    sectionHrefs.add(section.href);
  }
  const sourceDocs = await Promise.all([
    ...filenames.map(async (filename) => parseDocument(filename, await readFile(join(sourceDir, filename), 'utf8'))),
    ...sources.map(readListedDocument),
  ]);
  // _meta.json 是站点导航的权威清单；未列出的旧正文保留在磁盘。
  // 原有文档继续同步其来源，新正文直接维护在 content/docs 中。
  const metadata = JSON.parse(await readFile(join(outputDir, '_meta.json'), 'utf8'));
  const sourceBySlug = new Map(sourceDocs.map((doc) => [doc.slug, doc]));
  const docs = await Promise.all(metadata.groups.flatMap((group) => group.pages.map(async (page) => {
    const sourceDoc = sourceBySlug.get(page.slug);
    return {
      ...sourceDoc,
      ...page,
      group: group.title,
      section: group.section,
      source: sourceDoc?.source || `FlopsWeb/src/content/docs/${page.slug}.md`,
      markdown: !publicOnly && sourceDoc ? sourceDoc.markdown : await readFile(join(outputDir, `${page.slug}.md`), 'utf8'),
    };
  })));
  validatePages(docs, sections);
  const groups = metadata.groups;
  const englishDir = fileURLToPath(new URL('../src/content/docs-en/', import.meta.url));
  const englishMetadata = JSON.parse(await readFile(join(englishDir, '_meta.json'), 'utf8'));
  const englishSections = new Map([['use', { id: 'use', title: 'User Guide', href: '/docs', order: 1, kind: 'use' }]]);
  const englishDocs = await Promise.all(englishMetadata.groups.flatMap((group) => group.pages.map(async (page) => ({
    ...page, section: group.section, group: group.title,
    source: `FlopsWeb/src/content/docs-en/${page.slug}.md`,
    markdown: await readFile(join(englishDir, `${page.slug}.md`), 'utf8'),
  }))));
  validatePages(englishDocs, englishSections);
  const englishPublicDocs = englishDocs.map((doc) => publicDocument(doc, englishSections.get(doc.section), 'en'));

  // 公开出口与页面正文使用同一集合；解析失败时也不触碰上次成功的生成物。
  const publicDocs = docs.map((doc) => publicDocument({ ...doc, href: languagePath(doc.href, 'zh') }, { ...sections.get(doc.section), href: languagePath(sections.get(doc.section).href, 'zh') }));
  const currentFiles = new Set([...docs.map((doc) => `${doc.slug}.md`), ...englishDocs.map((doc) => `en/${doc.slug}.md`)]);
  for (const dir of [outputDir, publicSourceDir]) {
    await mkdir(dir, { recursive: true });
    if (dir === publicSourceDir) await cleanGenerated(dir, currentFiles);
  }
  if (!publicOnly) {
    for (const doc of docs) await writeDocument(outputDir, doc.slug, doc.markdown);
    await writeFile(join(outputDir, '_meta.json'), `${JSON.stringify({ groups }, null, 2)}\n`);
  }
  for (const doc of publicDocs) await writeDocument(publicSourceDir, doc.entry.slug, doc.markdown);
  await writeFile(join(publicDir, 'docs-index.json'), `${JSON.stringify(publicDocs.map((doc) => doc.entry), null, 2)}\n`);
  for (const doc of englishPublicDocs) await writeDocument(publicSourceDir, `en/${doc.entry.slug}`, doc.markdown);
  await writeFile(join(publicDir, 'docs-index-en.json'), `${JSON.stringify(englishPublicDocs.map((doc) => doc.entry), null, 2)}\n`);
  console.log(`English: ${englishPublicDocs.length} pages → docs-source/en and docs-index-en.json`);
  const counts = [...sections.values()].sort((a, b) => a.order - b.order)
    .map((section) => `${section.title} ${docs.filter((doc) => doc.section === section.id).length} 篇`);
  console.log(`已同步 ${counts.join(' / ')}（${groups.length} 个分组），已生成 ${publicDocs.length} 篇公开 Markdown 与 docs-index.json。`);
}

syncDocs().catch((error) => {
  console.error(`同步用户文档失败：${error.message}`);
  process.exitCode = 1;
});
