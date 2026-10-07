const markdownFiles = import.meta.glob('./*.md', { query: '?raw', import: 'default', eager: true });

export const DOC_GROUPS = [
  { title: '开始', pages: [
    { slug: 'quick-start', title: '快速开始' },
    { slug: 'concepts', title: '核心概念' },
  ] },
  { title: '部署', pages: [
    { slug: 'install', title: '安装与部署' },
    { slug: 'architecture', title: '架构说明' },
  ] },
  { title: '实践', pages: [
    { slug: 'cases', title: '使用案例' },
    { slug: 'tutorial', title: '上手 Tutorial' },
  ] },
  { title: '参考', pages: [
    { slug: 'faq', title: 'FAQ' },
    { slug: 'license', title: '许可证与贡献' },
  ] },
];

export const DOC_PAGES = DOC_GROUPS.flatMap((group) => group.pages.map((page) => ({
  ...page,
  group: group.title,
  markdown: markdownFiles[`./${page.slug}.md`],
})));
