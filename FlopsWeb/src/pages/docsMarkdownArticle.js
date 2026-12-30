import { createElement, memo, useMemo } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSlug from 'rehype-slug';
import remarkDocsCallouts, { normalizeDocsContainers } from '../utils/remarkDocsCallouts.js';
import { DocsTabs, splitDocsTabs } from '../utils/docsTabs.js';

export const DOCS_REMARK_PLUGINS = [remarkGfm, remarkDocsCallouts];
export const DOCS_REHYPE_PLUGINS = [[rehypeSlug, { prefix: 'docs-' }]];

/**
 * Memoized documentation Markdown renderer.
 *
 * Keeps `normalizeDocsContainers` and the `ReactMarkdown` remark/rehype AST
 * pipeline from re-running when `Docs` re-renders for unrelated UI state such
 * as toggling the search dialog (`Cmd+K`), opening/closing the mobile drawer,
 * or finishing the background `docIndex` fetch. Descendant components that
 * read React Context (`useLang`, `useDisplaySettings`, `useSyncExternalStore`)
 * still update reactively on language or theme changes.
 */
export const DocsMarkdownArticle = memo(function DocsMarkdownArticle({
  rawMarkdown,
  articleLang,
  components,
}) {
  const segments = useMemo(
    () => splitDocsTabs(rawMarkdown || ''),
    [rawMarkdown],
  );
  if (segments.length === 1 && segments[0].type === 'markdown') {
    const markdown = normalizeDocsContainers(segments[0].content);
    return createElement(
      'article',
      { className: 'docs-markdown', lang: articleLang },
      createElement(
        ReactMarkdown,
        {
          skipHtml: true,
          remarkPlugins: DOCS_REMARK_PLUGINS,
          rehypePlugins: DOCS_REHYPE_PLUGINS,
          components,
        },
        markdown,
      ),
    );
  }
  let tabGroupIndex = 0;
  return createElement(
    'article',
    { className: 'docs-markdown', lang: articleLang },
    segments.map((segment, index) => {
      if (segment.type === 'tabs') {
        const groupId = String(tabGroupIndex++);
        return createElement(DocsTabs, {
          key: `tabs-${groupId}`,
          groupId,
          label: segment.label,
          items: segment.items,
          remarkPlugins: DOCS_REMARK_PLUGINS,
          rehypePlugins: DOCS_REHYPE_PLUGINS,
          components,
        });
      }
      return createElement(
        ReactMarkdown,
        {
          key: `md-${index}`,
          skipHtml: true,
          remarkPlugins: DOCS_REMARK_PLUGINS,
          rehypePlugins: DOCS_REHYPE_PLUGINS,
          components,
        },
        normalizeDocsContainers(segment.content),
      );
    }),
  );
});
