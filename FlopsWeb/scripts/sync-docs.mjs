import { mkdir, readFile, readdir, unlink, writeFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';

// 相对脚本定位，独立运行时不依赖当前工作目录。只读取公开用户文档。
const sourceDir = fileURLToPath(new URL('../../docs/userdoc/', import.meta.url));
const outputDir = fileURLToPath(new URL('../src/content/docs/', import.meta.url));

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
  if (!title?.trim() || !group?.trim()) throw new Error(`${filename}: title / group 不能为空`);
  if (!/^-?\d+$/.test(rawOrder || '') || !Number.isSafeInteger(Number(rawOrder))) {
    throw new Error(`${filename}: order 必须是整数`);
  }
  return {
    slug: filename.slice(0, -3), title, group, order: Number(rawOrder),
    // frontmatter 只用于导航，正文保持原样，不进入渲染。
    markdown: source.slice(match[0].length),
  };
}

async function syncDocs() {
  const entries = await readdir(sourceDir, { withFileTypes: true });
  const filenames = entries.filter((entry) => entry.isFile() && entry.name.endsWith('.md')).map((entry) => entry.name);
  if (!filenames.length) throw new Error('docs/userdoc 中没有 Markdown 文档');
  // 先读完并校验全部源文件，再更新生成物；错误时保留上次成功生成的内容。
  const docs = await Promise.all(filenames.map(async (filename) => parseDocument(filename, await readFile(join(sourceDir, filename), 'utf8'))));
  docs.sort((a, b) => a.order - b.order || a.slug.localeCompare(b.slug, 'en'));
  const groups = new Map();
  for (const { markdown: _markdown, ...page } of docs) {
    // 分组按最小 order 首次出现的顺序排列，组名完全来自 frontmatter。
    if (!groups.has(page.group)) groups.set(page.group, { title: page.group, pages: [] });
    groups.get(page.group).pages.push(page);
  }

  await mkdir(outputDir, { recursive: true });
  const generated = await readdir(outputDir);
  const currentFiles = new Set(filenames);
  for (const filename of generated) {
    if (filename.endsWith('.md') && !currentFiles.has(filename)) await unlink(join(outputDir, filename));
  }
  for (const doc of docs) await writeFile(join(outputDir, `${doc.slug}.md`), doc.markdown);
  await writeFile(join(outputDir, '_meta.json'), `${JSON.stringify({ groups: [...groups.values()] }, null, 2)}\n`);
  console.log(`已同步 ${docs.length} 篇用户文档、${groups.size} 个分组（docs/userdoc → src/content/docs）。`);
}

syncDocs().catch((error) => {
  console.error(`同步用户文档失败：${error.message}`);
  process.exitCode = 1;
});
