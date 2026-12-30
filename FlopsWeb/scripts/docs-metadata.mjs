import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSlug from 'rehype-slug';
import remarkDocsCallouts, { normalizeDocsContainers } from '../src/utils/remarkDocsCallouts.js';
import { splitDocsTabs } from '../src/utils/docsTabs.js';

function textOf(node) {
  if (node.type === 'text') return node.value;
  return (node.children || []).map(textOf).join('');
}

// 复用 Docs.jsx 已有的渲染依赖与插件顺序，不用正则猜测 Markdown 标题或锚点。
export function describeMarkdown(source) {
  const cleanSource = source.replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n');
  const markdown = normalizeDocsContainers(cleanSource);
  const headings = [];
  let paragraph = '';
  function collectMetadata() {
    return function visit(node) {
      if (node.type === 'element') {
        if (node.tagName === 'h2' || node.tagName === 'h3') {
          headings.push({ level: Number(node.tagName[1]), text: textOf(node), id: node.properties.id });
        }
        // 提示框自动生成的标题不是正文首段。
        if (!paragraph && node.tagName === 'p' && !node.properties.className?.includes('docs-callout-title')) {
          paragraph = textOf(node).replace(/\s+/g, ' ').trim();
        }
      }
      node.children?.forEach(visit);
    };
  }
  for (const segment of splitDocsTabs(cleanSource)) {
    if (segment.type !== 'markdown') continue;
    ReactMarkdown({
      children: normalizeDocsContainers(segment.content),
      remarkPlugins: [remarkGfm, remarkDocsCallouts],
      rehypePlugins: [[rehypeSlug, { prefix: 'docs-' }], collectMetadata],
    });
  }
  const characters = Array.from(paragraph);
  const summary = characters.slice(0, 200).join('') + (characters.length > 200 ? '…' : '');
  return { markdown, summary, headings };
}

export function publicDocument(doc, section, lang = 'zh') {
  const { markdown, summary, headings } = describeMarkdown(doc.markdown);
  const status = '本次构建读取的仓库内容';
  const header = {
    canonical: doc.href, section: doc.section, title: doc.title, group: doc.group,
    status, source: doc.source, overview: doc.overview,
  };
  // JSON 字符串是合法的 YAML 双引号标量，可安全表达引号、冒号和换行。
  const frontmatter = Object.entries(header).map(([key, value]) => `${key}: ${JSON.stringify(value)}`).join('\n');
  return {
    markdown: `---\n${frontmatter}\n---\n\n${markdown}${markdown.endsWith('\n') ? '' : '\n'}`,
    entry: {
      slug: doc.slug, title: doc.title, summary, section: doc.section,
      section_title: section.title, section_url: section.href, section_order: section.order,
      kind: section.kind, status,
      canonical_url: doc.href, markdown_url: `/docs-source/${lang === 'en' ? 'en/' : ''}${doc.slug}.md`,
      source: doc.source, group: doc.group, overview: doc.overview, headings,
    },
  };
}
