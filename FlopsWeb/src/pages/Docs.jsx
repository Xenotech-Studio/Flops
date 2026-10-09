import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation, useParams } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSlug from 'rehype-slug';
import PublicHeader from '../components/PublicHeader.jsx';
import { CopyMarkdown, DocsOutline, DocsSearch } from '../components/DocsTools.jsx';
import { Search } from 'lucide-react';
import { DOC_GROUPS, DOC_PAGES } from '../content/docs/index.js';
import remarkDocsCallouts, { normalizeDocsContainers } from '../utils/remarkDocsCallouts.js';
import './Docs.css';

function DocsSidebar({ activeSlug, groups }) {
  const [open, setOpen] = useState(false);

  return (
    <aside className="docs-sidebar">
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
                    {group.pages.some((child) => child.slug.startsWith(`${page.slug}/`)) ? '总述' : page.title}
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

export default function Docs({ section: routeSection = 'use' }) {
  const { slug: singleSlug, area: routeArea, '*': nestedSlug } = useParams();
  const routeSlug = singleSlug || nestedSlug?.replace(/\/$/, '');
  const { pathname, hash } = useLocation();
  const pageRef = useRef(null);
  const areaRef = useRef(null);
  const [docIndex, setDocIndex] = useState([]);
  const [indexFailed, setIndexFailed] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const sections = useMemo(() => [...new Map(docIndex.map((page) => [page.section, {
    id: page.section, title: page.section_title, href: page.section_url, order: page.section_order,
  }])).values()].sort((a, b) => a.order - b.order), [docIndex]);
  const sectionHome = sections.find((area) => area.href === pathname.replace(/\/$/, ''));
  const section = routeArea
    ? sections.find((area) => area.href === `/docs/${routeArea}`)?.id
    : sectionHome?.id || routeSection;
  const currentSection = sections.find((area) => area.id === section);
  const isSectionHome = section !== 'use' && (!routeSlug || Boolean(sectionHome));
  const groups = DOC_GROUPS.filter((group) => group.section === section);
  const pages = DOC_PAGES.filter((page) => page.section === section);
  const homeDoc = isSectionHome ? pages.find((page) => page.overview) || (pages.length === 1 ? pages[0] : undefined) : undefined;
  const slug = isSectionHome ? homeDoc?.slug : routeSlug || (section === 'use' ? 'quick-start' : undefined);
  const index = pages.findIndex((page) => page.slug === slug && (!routeArea || page.href === pathname.replace(/\/$/, '')));
  const doc = pages[index];
  const ancestors = doc ? doc.slug.split('/').slice(0, -1).map((_, i, parts) =>
    pages.find((page) => page.slug === parts.slice(0, i + 1).join('/'))).filter(Boolean) : [];
  const pageMetadata = docIndex.find((page) => page.slug === doc?.slug && page.section === section);
  const previous = pages[index - 1];
  const next = pages[index + 1];
  const homeHref = currentSection?.href || '/docs';
  const homeLabel = section !== 'use' && currentSection ? `返回${currentSection.title}首页` : '返回文档首页';
  const pageTitle = doc?.title || (isSectionHome ? currentSection?.title || '文档' : '文档不存在');
  const markdown = normalizeDocsContainers(doc?.markdown || '');

  useEffect(() => {
    const controller = new AbortController();
    fetch('/docs-index.json', { signal: controller.signal }).then(async (response) => {
      if (!response.ok) throw new Error('Index unavailable');
      const data = await response.json();
      if (!Array.isArray(data) || data.some((page) => !page.section_title || !page.section_url || !Array.isArray(page.headings))) throw new Error('Invalid index');
      setDocIndex(data);
    }).catch(() => { if (!controller.signal.aborted) setIndexFailed(true); });
    return () => controller.abort();
  }, []);

  useLayoutEffect(() => {
    const page = pageRef.current;
    const area = areaRef.current;
    const measure = () => page.style.setProperty('--docs-area-height', `${area.getBoundingClientRect().height}px`);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(area);
    return () => { observer.disconnect(); page.style.removeProperty('--docs-area-height'); };
  }, []);

  useEffect(() => {
    const onKeyDown = (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k' && docIndex.length) {
        event.preventDefault();
        setSearchOpen((open) => !open);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [docIndex]);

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
  }, [pathname, hash, doc?.slug]);

  return (
    <div className="docs-page" ref={pageRef}>
      <PublicHeader />
      <div className="docs-area-bar" ref={areaRef}>
        <div className="docs-area-inner">
          <nav aria-label="文档区域">
            {sections.map((area) => <Link key={area.id} to={area.href} aria-current={area.id === section ? 'page' : undefined}>{area.title}</Link>)}
            {!sections.length ? <span className="docs-index-status" role="status">{indexFailed ? '文档索引暂不可用' : '加载文档索引…'}</span> : null}
          </nav>
          <button type="button" className="docs-search-trigger" aria-label="搜索文档" onClick={() => setSearchOpen(true)} disabled={!docIndex.length} aria-keyshortcuts="Meta+K Control+K">
            <Search size={14} aria-hidden="true" /><span>搜索文档</span><kbd>⌘K</kbd>
          </button>
        </div>
      </div>
      <div className="docs-layout">
        <DocsSidebar key={pathname} activeSlug={slug} groups={groups} />
        <main className="docs-main">
          <nav className="docs-breadcrumb" aria-label="文档位置">
            <Link to={homeHref}>{ancestors.length ? currentSection?.title : homeLabel}</Link>
            {ancestors.length ? <>
              {ancestors.map((parent) => <span key={parent.slug}> / <Link to={parent.href}>{parent.title}</Link></span>)}
              <span aria-current="page"> / {doc.title}</span>
            </> : doc ? <span> / {doc.group}</span> : null}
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
          {isSectionHome && !doc ? (
            <article className="docs-markdown">
              <h1>{currentSection?.title || '文档'}</h1>
              <p>{section === 'build' ? '面向网页作者与集成开发者，了解如何让网页和工具接入 Flops。' : '从下面选择一篇文档。'}</p>
              <ul>
                {pages.map((page) => <li key={page.slug}><Link to={page.href}>{page.title}</Link></li>)}
              </ul>
            </article>
          ) : doc ? (
            <>
              <div className="docs-article">
                <CopyMarkdown key={doc.slug} url={pageMetadata?.markdown_url || `/docs-source/${doc.slug}.md`} />
                <article className="docs-markdown">
                <ReactMarkdown
                  remarkPlugins={[remarkGfm, remarkDocsCallouts]}
                  rehypePlugins={[[rehypeSlug, { prefix: 'docs-' }]]}
                  components={markdownComponents}
                >
                  {markdown}
                </ReactMarkdown>
                </article>
              </div>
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
        {pageMetadata?.headings.length ? <DocsOutline key={doc.slug} headings={pageMetadata.headings} scrollRef={pageRef} /> : null}
      </div>
      {searchOpen ? <DocsSearch pages={docIndex} section={section} onClose={() => setSearchOpen(false)} /> : null}
    </div>
  );
}
