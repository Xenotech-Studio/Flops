import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation, useParams } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSlug from 'rehype-slug';
import { DOC_GROUPS, DOC_PAGES } from '../content/docs/index.js';
import remarkDocsCallouts, { normalizeDocsContainers } from '../utils/remarkDocsCallouts.js';
import './Docs.css';

function DocsSidebar({ activeSlug }) {
  const [open, setOpen] = useState(false);

  return (
    <aside className="docs-sidebar">
      <button type="button" className="docs-menu-toggle" aria-expanded={open} aria-controls="docs-navigation" onClick={() => setOpen(!open)}>
        文档目录 <span aria-hidden="true">{open ? '−' : '+'}</span>
      </button>
      <nav id="docs-navigation" className={`docs-navigation${open ? ' is-open' : ''}`} aria-label="文档目录">
        {DOC_GROUPS.map((group) => (
          <div className="docs-nav-group" key={group.title}>
            <p className="docs-nav-group-title">{group.title}</p>
            <ul>
              {group.pages.map((page) => (
                <li key={page.slug}>
                  <Link
                    to={`/docs/${page.slug}`}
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

export default function Docs() {
  const { slug = 'quick-start' } = useParams();
  const { pathname, hash } = useLocation();
  const pageRef = useRef(null);
  const index = DOC_PAGES.findIndex((page) => page.slug === slug);
  const doc = DOC_PAGES[index];
  const previous = DOC_PAGES[index - 1];
  const next = DOC_PAGES[index + 1];
  const markdown = useMemo(() => doc ? normalizeDocsContainers(doc.markdown) : '', [doc]);

  useEffect(() => {
    const originalTitle = document.title;
    document.title = `${doc?.title || '文档不存在'} · Flops 文档`;
    return () => { document.title = originalTitle; };
  }, [doc]);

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
      <header className="docs-header">
        <div className="docs-header-inner">
          <Link className="docs-brand" to="/intro">Flops</Link>
          <span className="docs-header-label">文档</span>
          <nav className="docs-header-links" aria-label="产品导航">
            <Link to="/intro">产品介绍</Link>
            <Link to="/login">登录</Link>
          </nav>
        </div>
      </header>
      <div className="docs-layout">
        <DocsSidebar key={pathname} activeSlug={slug} />
        <main className="docs-main">
          <nav className="docs-breadcrumb" aria-label="文档位置">
            <Link to="/docs">返回文档首页</Link>
            {doc ? <span> / {doc.group}</span> : null}
          </nav>
          {doc ? (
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
                  <Link to={`/docs/${previous.slug}`} rel="prev"><span>上一篇</span>{previous.title}</Link>
                ) : <span />}
                {next ? (
                  <Link to={`/docs/${next.slug}`} rel="next"><span>下一篇</span>{next.title}</Link>
                ) : null}
              </nav>
            </>
          ) : (
            <article className="docs-markdown">
              <h1>文档不存在</h1>
              <p>请从左侧目录选择一篇文档，或<Link to="/docs">返回文档首页</Link>。</p>
            </article>
          )}
        </main>
      </div>
    </div>
  );
}
