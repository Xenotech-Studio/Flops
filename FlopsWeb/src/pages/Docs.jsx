import { Children, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { Link, useLocation, useParams } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import rehypeSlug from 'rehype-slug';
import PublicHeader from '../components/PublicHeader.jsx';
import PublicDrawer from '../components/PublicDrawer.jsx';
import { CopyMarkdown, DocsOutline, DocsSearch } from '../components/DocsTools.jsx';
import { List, Menu, Search } from 'lucide-react';
import { DOC_GROUPS, DOC_PAGES } from '../content/docs/index.js';
import { DOC_GROUPS as EN_GROUPS, DOC_PAGES as EN_PAGES } from '../content/docs-en/index.js';
import remarkDocsCallouts, { normalizeDocsContainers } from '../utils/remarkDocsCallouts.js';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import './Docs.css';
import useLang from '../hooks/useLang.js';
import { languagePath } from '../utils/publicLanguage.js';

function DocsNavigation({ activeSlug, groups, lang, onNavigate }) {
  return (
      <nav className="docs-navigation" aria-label={lang === 'en' ? 'Contents' : '文档目录'}>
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
                    onClick={onNavigate}
                  >
                    {page.title}
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </nav>
  );
}

function MarkdownLink({ href = '', children, title }) {
  const { lang } = useLang();
  if (/^\/(?:en\/|cn\/)?(?:docs|intro|download|login|register)(?:\/|$)/.test(href)) href = languagePath(href, lang);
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

// Keep Markdown portable: light SVGs are the fallback outside the themed Docs UI.
const themedDocsImage = /^\/docs-img\/(?:system-structure|usage-cross-device)(?:-en)?-light\.svg$/;

// The preference context only recomputes on mode changes; subscribe to OS changes
// as well so system mode follows the live document theme without a reload.
function subscribeSystemTheme(onChange) {
  const media = window.matchMedia('(prefers-color-scheme: dark)');
  media.addEventListener('change', onChange);
  return () => media.removeEventListener('change', onChange);
}
const systemIsDark = () => window.matchMedia('(prefers-color-scheme: dark)').matches;
const serverIsDark = () => false;

function MarkdownImage({ src, alt, title }) {
  const { en } = useLang();
  const { colorThemeMode, resolvedColorTheme } = useDisplaySettings();
  const prefersDark = useSyncExternalStore(subscribeSystemTheme, systemIsDark, serverIsDark);
  const currentTheme = colorThemeMode === 'system' ? (prefersDark ? 'dark' : 'light') : resolvedColorTheme;
  const themedSrc = themedDocsImage.test(src) && currentTheme === 'dark'
    ? src.replace('-light.svg', '-dark.svg') : src;
  if (themedDocsImage.test(src)) {
    const label = en ? 'Open full-size image' : '查看大图';
    return <a className="docs-image-link" href={themedSrc} target="_blank" rel="noreferrer" aria-label={`${label}: ${alt}`}>
      <img src={themedSrc} alt={alt} title={title} />
      <span className="docs-image-action" aria-hidden="true">{label} ↗</span>
    </a>;
  }
  return <img src={themedSrc} alt={alt} title={title} />;
}

function MarkdownParagraph({ node, children }) {
  const content = node.children.filter((child) => child.type !== 'text' || child.value.trim());
  if (content.length === 2 && content[0].tagName === 'img'
    && themedDocsImage.test(content[0].properties.src) && content[1].tagName === 'em') {
    const [image, caption] = Children.toArray(children).filter((child) => typeof child !== 'string' || child.trim());
    return <figure className="docs-system-figure">{image}<figcaption>{caption}</figcaption></figure>;
  }
  return <p>{children}</p>;
}

const markdownComponents = {
  img: MarkdownImage,
  p: MarkdownParagraph,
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
  const { lang } = useLang();
  const en = lang === 'en';
  const base = en ? '/docs' : '/cn/docs';
  const allPages = DOC_PAGES.map((page) => {
    const translated = en && EN_PAGES.find((candidate) => candidate.slug === page.slug);
    return { ...(translated || page), href: languagePath(page.href, lang), untranslated: en && !translated };
  });
  const groupLabels = { '参考': 'Reference', '概览': 'Overview', '架构说明': 'Architecture', '资源节点': 'Resource Nodes', '产品动态': 'Product Updates' };
  const allGroups = DOC_GROUPS.map((group) => ({
    ...group,
    title: en ? EN_GROUPS.find((candidate) => candidate.pages.some((page) => group.pages.some((other) => other.slug === page.slug)))?.title || groupLabels[group.title] || group.title : group.title,
    pages: group.pages.map((page) => allPages.find((candidate) => candidate.slug === page.slug)),
  }));
  const t = (zh, english) => en ? english : zh;
  const { slug: singleSlug, area: routeArea, '*': nestedSlug } = useParams();
  const routeSlug = singleSlug || nestedSlug?.replace(/\/$/, '');
  const { pathname, hash } = useLocation();
  const pageRef = useRef(null);
  const areaRef = useRef(null);
  const [docIndex, setDocIndex] = useState([]);
  const [indexFailed, setIndexFailed] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [drawer, setDrawer] = useState(null);
  const closeDrawer = useCallback(() => setDrawer(null), []);
  const sections = useMemo(() => [...new Map(docIndex.map((page) => [page.section, {
    id: page.section, title: page.section_title, href: page.section_url, order: page.section_order,
  }])).values()].sort((a, b) => a.order - b.order), [docIndex]);
  const sectionHome = sections.find((area) => area.href === pathname.replace(/\/$/, ''));
  const section = routeArea
    ? sections.find((area) => area.href === `${base}/${routeArea}`)?.id
    : sectionHome?.id || routeSection;
  const currentSection = sections.find((area) => area.id === section);
  const isSectionHome = section !== 'use' && (!routeSlug || Boolean(sectionHome));
  const groups = allGroups.filter((group) => group.section === section);
  const pages = allPages.filter((page) => page.section === section);
  const homeDoc = isSectionHome ? pages.find((page) => page.overview) || (pages.length === 1 ? pages[0] : undefined) : undefined;
  const slug = isSectionHome ? homeDoc?.slug : routeSlug || pages.find((page) => page.overview)?.slug;
  const index = pages.findIndex((page) => page.slug === slug && (!routeArea || page.href === pathname.replace(/\/$/, '')));
  const doc = pages[index];
  const ancestors = doc ? doc.slug.split('/').slice(0, -1).map((_, i, parts) =>
    pages.find((page) => page.slug === parts.slice(0, i + 1).join('/'))).filter(Boolean) : [];
  const pageMetadata = docIndex.find((page) => page.slug === doc?.slug && page.section === section);
  const previous = pages[index - 1];
  const next = pages[index + 1];
  const homeHref = currentSection?.href || base;
  const homeLabel = en ? 'Back to documentation' : section !== 'use' && currentSection ? `返回${currentSection.title}首页` : '返回文档首页';
  const pageTitle = doc?.title || (isSectionHome ? currentSection?.title || t('文档', 'Docs') : t('文档不存在', 'Page not found'));
  const markdown = normalizeDocsContainers(doc?.markdown || '');

  useEffect(() => {
    const controller = new AbortController();
    const readIndex = async (url) => {
      const response = await fetch(url, { signal: controller.signal });
      if (!response.ok) throw new Error('Index unavailable');
      const data = await response.json();
      if (!Array.isArray(data) || data.some((page) => !page.section_title || !page.section_url || !Array.isArray(page.headings))) throw new Error('Invalid index');
      return data;
    };
    Promise.all([readIndex('/docs-index.json'), en ? readIndex('/docs-index-en.json') : Promise.resolve([])]).then(([chinese, english]) => {
      const sectionLabels = { use: 'User Guide', build: 'Developers', contribute: 'Contribute', changelog: "What's New" };
      setDocIndex(chinese.map((page) => {
        const translated = en && english.find((candidate) => candidate.slug === page.slug);
        return {
          ...(translated || page),
          canonical_url: languagePath(page.canonical_url, lang),
          section_url: languagePath(page.section_url, lang),
          section_title: en ? sectionLabels[page.section] || page.section_title : page.section_title,
        };
      }));
      setIndexFailed(false);
    }).catch(() => { if (!controller.signal.aborted) setIndexFailed(true); });
    return () => controller.abort();
  }, [en, lang]);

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
    document.title = `${pageTitle} · Flops ${en ? 'Docs' : '文档'}`;
    return () => { document.title = originalTitle; };
  }, [pageTitle, en]);

  useEffect(() => {
    const meta = document.querySelector('meta[name="description"]');
    if (!meta) return;
    const originalDescription = meta.content;
    meta.content = pageMetadata?.summary || pageTitle;
    return () => { meta.content = originalDescription; };
  }, [pageMetadata?.summary, pageTitle]);

  useEffect(() => {
    const origin = 'https://flops.xenotech.studio';
    const path = pathname.replace(/\/$/, '');
    const zhPage = DOC_PAGES.find((page) => page.slug === doc?.slug);
    const enPage = EN_PAGES.find((page) => page.slug === doc?.slug);
    const home = path === base || isSectionHome;
    const links = [];
    const add = (rel, href, hreflang) => {
      const link = document.createElement('link');
      link.rel = rel;
      link.href = origin + href;
      if (hreflang) link.hreflang = hreflang;
      document.head.appendChild(link);
      links.push(link);
    };
    add('canonical', path);
    if (home || zhPage) {
      add('alternate', home ? languagePath(path, 'zh') : languagePath(zhPage.href, 'zh'), 'zh-CN');
    }
    // Only advertise real translations as language alternatives.
    if (enPage) add('alternate', home ? languagePath(path, 'en') : languagePath(enPage.href, 'en'), 'en');
    if (doc?.slug) add('alternate', languagePath(path, 'en'), 'x-default');
    return () => {
      links.forEach((link) => link.remove());
    };
  }, [en, pathname, doc?.slug, base, isSectionHome]);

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
          <nav className="docs-sections" aria-label={t('文档区域', 'Documentation sections')}>
            {sections.map((area) => <Link key={area.id} to={area.href} aria-current={area.id === section ? 'page' : undefined}>{area.title}</Link>)}
            {!sections.length ? <span className="docs-index-status" role="status">{indexFailed ? t('文档索引暂不可用', 'Documentation index unavailable') : t('加载文档索引…', 'Loading documentation…')}</span> : null}
          </nav>
          <div className="docs-mobile-controls">
            <button type="button" className="docs-contents-trigger" aria-label={`${t('文档目录', 'Contents')}: ${currentSection?.title || t('文档', 'Docs')}`} aria-haspopup="dialog" aria-controls="docs-mobile-navigation" aria-expanded={drawer === 'contents'} onClick={() => setDrawer('contents')}>
              <Menu size={16} aria-hidden="true" /><span>{currentSection?.title || t('文档', 'Docs')}</span>
            </button>
            <button type="button" className="docs-outline-trigger" aria-haspopup="dialog" aria-controls="docs-mobile-outline" aria-expanded={drawer === 'outline'} onClick={() => setDrawer('outline')} disabled={!pageMetadata?.headings.length}>
              <List size={16} aria-hidden="true" /><span>{t('本页目录', 'On this page')}</span>
            </button>
          </div>
          <button type="button" className="docs-search-trigger" aria-label={t('搜索文档', 'Search docs')} onClick={() => setSearchOpen(true)} disabled={!docIndex.length} aria-keyshortcuts="Meta+K Control+K">
            <Search size={14} aria-hidden="true" /><span>{t('搜索文档', 'Search docs')}</span><kbd>⌘K</kbd>
          </button>
        </div>
      </div>
      <div className="docs-layout">
        <aside className="docs-sidebar"><DocsNavigation activeSlug={slug} groups={groups} lang={lang} /></aside>
        <main className="docs-main">
          <nav className="docs-breadcrumb" aria-label={t('文档位置', 'Breadcrumb')}>
            <Link to={homeHref}>{ancestors.length ? currentSection?.title : homeLabel}</Link>
            {ancestors.length ? <>
              {ancestors.map((parent) => <span key={parent.slug}> / <Link to={parent.href}>{parent.title}</Link></span>)}
              <span aria-current="page"> / {doc.title}</span>
            </> : doc ? <span> / {doc.group}</span> : null}
          </nav>
          {doc?.untranslated ? <div className="docs-translation-notice" role="note" lang="en">This page isn't translated yet — showing the Chinese version.</div> : null}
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
                <CopyMarkdown key={`${lang}-${doc.slug}`} lang={lang} url={pageMetadata?.markdown_url || `/docs-source/${en && !doc.untranslated ? 'en/' : ''}${doc.slug}.md`} />
                <article className="docs-markdown" lang={doc.untranslated || !en ? 'zh-CN' : 'en'}>
                <ReactMarkdown
                  skipHtml
                  remarkPlugins={[remarkGfm, remarkDocsCallouts]}
                  rehypePlugins={[[rehypeSlug, { prefix: 'docs-' }]]}
                  components={markdownComponents}
                >
                  {markdown}
                </ReactMarkdown>
                </article>
              </div>
              <nav className="docs-pagination" aria-label={t('文档翻页', 'Pagination')}>
                {previous ? (
                  <Link to={previous.href} rel="prev"><span>{t('上一篇', 'Previous')}</span>{previous.title}</Link>
                ) : <span />}
                {next && !doc.noNext ? (
                  <Link to={next.href} rel="next"><span>{t('下一篇', 'Next')}</span>{next.title}</Link>
                ) : null}
              </nav>
            </>
          ) : (
            <article className="docs-markdown">
              <h1>{t('文档不存在', 'Page not found')}</h1>
              <p>{en ? <>This documentation page could not be found. <Link to={languagePath('/docs', 'zh')}>Browse Chinese documentation</Link> or <Link to={homeHref}>browse English documentation</Link>.</> : <>请从左侧目录选择一篇文档，或<Link to={homeHref}>{homeLabel}</Link>。</>}</p>
            </article>
          )}
        </main>
        {pageMetadata?.headings.length ? <DocsOutline key={doc.slug} headings={pageMetadata.headings} lang={lang} scrollRef={pageRef} /> : null}
      </div>
      {drawer ? <PublicDrawer id={drawer === 'contents' ? 'docs-mobile-navigation' : 'docs-mobile-outline'} title={drawer === 'contents' ? t('文档目录', 'Contents') : t('本页目录', 'On this page')} closeLabel={t('关闭目录', 'Close contents')} onClose={closeDrawer}>
        {drawer === 'contents' ? <>
          <nav className="docs-drawer-sections" aria-label={t('文档区域', 'Documentation sections')}>
            {sections.map((area) => <Link key={area.id} to={area.href} aria-current={area.id === section ? 'page' : undefined} onClick={closeDrawer}>{area.title}</Link>)}
          </nav>
          <DocsNavigation activeSlug={slug} groups={groups} lang={lang} onNavigate={closeDrawer} />
        </> : pageMetadata?.headings.length ? <DocsOutline className="docs-mobile-outline" headings={pageMetadata.headings} lang={lang} scrollRef={pageRef} onNavigate={closeDrawer} /> : null}
      </PublicDrawer> : null}
      {searchOpen ? <DocsSearch lang={lang} pages={docIndex} section={section} onClose={() => setSearchOpen(false)} /> : null}
    </div>
  );
}
