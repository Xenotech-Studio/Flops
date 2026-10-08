import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation, useParams } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSlug from 'rehype-slug';
import PublicHeader from '../components/PublicHeader.jsx';
import { DOC_GROUPS, DOC_PAGES } from '../content/docs/index.js';
import remarkDocsCallouts, { normalizeDocsContainers } from '../utils/remarkDocsCallouts.js';
import './Docs.css';

function lastDocHref(section) {
  try {
    const href = sessionStorage.getItem(`flops.docs.last.${section}`);
    if (DOC_PAGES.some((page) => page.section === section && page.href === href)) return href;
  } catch { /* 存储不可用时仍可从区域首页进入。 */ }
  return section === 'build' ? '/docs/build' : '/docs';
}

function DocsSidebar({ activeSlug, groups, section }) {
  const [open, setOpen] = useState(false);

  return (
    <aside className="docs-sidebar">
      <nav className="docs-area-switch" aria-label="切换文档区域">
        <Link className="docs-area-link" to={section === 'use' ? '/docs' : lastDocHref('use')} aria-current={section === 'use' ? 'page' : undefined}>使用 Flops</Link>
        <Link className="docs-area-link" to={section === 'build' ? '/docs/build' : lastDocHref('build')} aria-current={section === 'build' ? 'page' : undefined}>构建与接入</Link>
      </nav>
      <button type="button" className="docs-menu-toggle" aria-expanded={open} aria-controls="docs-navigation" onClick={() => setOpen(!open)}>
        文档目录 <span aria-hidden="true">{open ? '−' : '+'}</span>
      </button>
      <nav id="docs-navigation" className={`docs-navigation${open ? ' is-open' : ''}`} aria-label="文档目录">
        {groups.map((group) => (
          <div className="docs-nav-group" key={group.title}>
            <p className="docs-nav-group-title">{group.title}</p>
            <ul>
              {group.pages.map((page) => (
                <li key={page.slug}>
                  <Link
                    to={page.href}
                    className={`docs-nav-link${page.slug === activeSlug ? ' is-active' : ''}`}
                    aria-current={page.slug === activeSlug ? 'page' : undefined}
                    onClick={() => setOpen(false)}
                  >
                    {page.title}
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </nav>
    </aside>
  );
}

function MarkdownLink({ href = '', children, title }) {
  if ((href.startsWith('/') && !href.startsWith('//')) || href.startsWith('#')) {
    return <Link to={href} title={title}>{children}</Link>;
  }
  return <a href={href} title={title} target="_blank" rel="noreferrer">{children}</a>;
}

function MarkdownHeading({ level, id, children }) {
  const Tag = `h${level}`;
  return (
    <Tag id={id}>
      {children}
      {id ? <a className="docs-heading-anchor" href={`#${id}`} aria-label="本节链接">#</a> : null}
    </Tag>
  );
}

const markdownComponents = {
  a: MarkdownLink,
  h2: (props) => <MarkdownHeading level={2} {...props} />,
  h3: (props) => <MarkdownHeading level={3} {...props} />,
  h4: (props) => <MarkdownHeading level={4} {...props} />,
  h5: (props) => <MarkdownHeading level={5} {...props} />,
  h6: (props) => <MarkdownHeading level={6} {...props} />,
  table: ({ children }) => (
    <div className="docs-table-scroll" role="region" aria-label="表格，可横向滚动" tabIndex={0}>
      <table>{children}</table>
    </div>
  ),
  pre: ({ children }) => <pre tabIndex={0} aria-label="代码块，可横向滚动">{children}</pre>,
};

export default function Docs({ section = 'use' }) {
  const { slug = section === 'use' ? 'quick-start' : undefined } = useParams();
  const { pathname, hash } = useLocation();
  const pageRef = useRef(null);
  const groups = DOC_GROUPS.filter((group) => group.section === section);
  const pages = DOC_PAGES.filter((page) => page.section === section);
  const index = pages.findIndex((page) => page.slug === slug);
  const doc = pages[index];
  const previous = pages[index - 1];
  const next = pages[index + 1];
  const isBuildHome = section === 'build' && !slug;
  const homeHref = section === 'build' ? '/docs/build' : '/docs';
  const homeLabel = section === 'build' ? '返回构建与接入首页' : '返回文档首页';
  const pageTitle = doc?.title || (isBuildHome ? '构建与接入' : '文档不存在');
  const markdown = useMemo(() => doc ? normalizeDocsContainers(doc.markdown) : '', [doc]);

  useEffect(() => {
    if (doc?.href !== pathname) return;
    try {
      sessionStorage.setItem(`flops.docs.last.${section}`, pathname);
    } catch { /* 不阻塞文档阅读，也不依赖 localStorage。 */ }
  }, [doc, pathname, section]);

  useEffect(() => {
    const originalTitle = document.title;
    document.title = `${pageTitle} · Flops 文档`;
    return () => { document.title = originalTitle; };
  }, [pageTitle]);

  useEffect(() => {
    if (hash) {
      let id = hash.slice(1);
      try { id = decodeURIComponent(id); } catch { /* 保留无法解码的原始锚点。 */ }
      const target = document.getElementById(id);
      if (target && pageRef.current?.contains(target)) {
        target.scrollIntoView({ block: 'start' });
        return;
      }
    }
    pageRef.current?.scrollTo({ top: 0 });
  }, [pathname, hash]);

  return (
    <div className="docs-page" ref={pageRef}>
      <PublicHeader />
      <div className="docs-layout">
        <DocsSidebar key={pathname} activeSlug={slug} groups={groups} section={section} />
        <main className="docs-main">
          <nav className="docs-breadcrumb" aria-label="文档位置">
            <Link to={homeHref}>{homeLabel}</Link>
            {doc ? <span> / {doc.group}</span> : null}
          </nav>
          {pathname === '/docs' || pathname === '/docs/' ? (
            <nav className="docs-routes" aria-label="选择文档路线">
              <Link className="docs-route-card" to="/docs/quick-start">
                <span><strong>我要用 Flops</strong><span>从快速开始，跑通使用流程。</span></span>
                <span aria-hidden="true">→</span>
              </Link>
              <Link className="docs-route-card" to="/docs/build/cobrowser-web-api">
                <span><strong>我要让网页或工具接进来</strong><span>从公开 API 规范开始接入。</span></span>
                <span aria-hidden="true">→</span>
              </Link>
            </nav>
          ) : null}
          {isBuildHome ? (
            <article className="docs-markdown">
              <h1>构建与接入</h1>
              <p>面向网页作者与集成开发者，了解如何让网页和工具接入 Flops。</p>
              <ul>
                {pages.map((page) => <li key={page.slug}><Link to={page.href}>{page.title}</Link></li>)}
              </ul>
            </article>
          ) : doc ? (
            <>
              <article className="docs-markdown">
                <ReactMarkdown
                  remarkPlugins={[remarkGfm, remarkDocsCallouts]}
                  rehypePlugins={[[rehypeSlug, { prefix: 'docs-' }]]}
                  components={markdownComponents}
                >
                  {markdown}
                </ReactMarkdown>
              </article>
              <nav className="docs-pagination" aria-label="文档翻页">
                {previous ? (
                  <Link to={previous.href} rel="prev"><span>上一篇</span>{previous.title}</Link>
                ) : <span />}
                {next ? (
                  <Link to={next.href} rel="next"><span>下一篇</span>{next.title}</Link>
                ) : null}
              </nav>
            </>
          ) : (
            <article className="docs-markdown">
              <h1>文档不存在</h1>
              <p>请从左侧目录选择一篇文档，或<Link to={homeHref}>{homeLabel}</Link>。</p>
            </article>
          )}
        </main>
      </div>
    </div>
  );
}
