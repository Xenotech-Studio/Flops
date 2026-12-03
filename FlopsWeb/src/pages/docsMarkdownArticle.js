import { createElement, memo, useMemo } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSlug from 'rehype-slug';
import remarkDocsCallouts, { normalizeDocsContainers } from '../utils/remarkDocsCallouts.js';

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
  const markdown = useMemo(
    () => normalizeDocsContainers(rawMarkdown || ''),
    [rawMarkdown],
  );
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
});
