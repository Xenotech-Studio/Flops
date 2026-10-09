import metadata from './_meta.json';

const markdownFiles = import.meta.glob('./**/*.md', { query: '?raw', import: 'default', eager: true });

export const DOC_GROUPS = metadata.groups;

export const DOC_PAGES = DOC_GROUPS.flatMap((group) => group.pages.map((page) => ({
  ...page,
  group: group.title,
  markdown: markdownFiles[`./${page.slug}.md`],
})));
