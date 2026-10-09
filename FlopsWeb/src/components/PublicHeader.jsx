import { useEffect, useLayoutEffect, useRef } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import docsSections from '../../scripts/docs-sections.json';
import './PublicHeader.css';

const menuSections = [...docsSections].sort((a, b) => a.order - b.order);

function DocsMenu({ pathname }) {
  const menuRef = useRef(null);
  const inDocs = pathname === '/docs' || pathname.startsWith('/docs/');
  const currentSection = menuSections.filter((section) => pathname === section.href || pathname.startsWith(`${section.href}/`))
    .sort((a, b) => b.href.length - a.href.length)[0];

  useEffect(() => {
    const menu = menuRef.current;
    const onOutside = (event) => {
      if (!menu.contains(event.target)) menu.open = false;
    };
    const onEscape = (event) => {
      if (event.key !== 'Escape' || !menu.open) return;
      event.preventDefault();
      menu.open = false;
      if (menu.contains(document.activeElement)) menu.querySelector('summary').focus();
    };
    document.addEventListener('pointerdown', onOutside);
    document.addEventListener('keydown', onEscape);
    return () => {
      document.removeEventListener('pointerdown', onOutside);
      document.removeEventListener('keydown', onEscape);
    };
  }, []);

  return (
    <details className="public-header-docs" ref={menuRef} onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
    }}>
      <summary className="public-header-link" aria-current={inDocs ? 'page' : undefined} aria-controls="public-docs-menu">
        文档 <span aria-hidden="true">⌄</span>
      </summary>
      <div className="public-header-docs-menu" id="public-docs-menu" onClick={() => { menuRef.current.open = false; }}>
        {menuSections.map((section) => (
          <Link key={section.id} to={section.href} aria-current={currentSection?.id === section.id ? 'location' : undefined}>{section.title}</Link>
        ))}
      </div>
    </details>
  );
}

export default function PublicHeader() {
  const { user } = useAuthContext();
  const { pathname, hash } = useLocation();
  const headerRef = useRef(null);

  useLayoutEffect(() => {
    const header = headerRef.current;
    // Intro 和 Docs 各自滚动；window 的 scrollY 始终为 0。
    const scroller = header.parentElement;
    let collapsed = false;
    let down = 0;
    let up = 0;
    const scrollTop = () => Math.max(0, Math.min(scroller.scrollTop, scroller.scrollHeight - scroller.clientHeight));
    let previous = scrollTop();

    const setCollapsed = (value) => {
      collapsed = value;
      header.classList.toggle('is-collapsed', value);
      scroller.style.setProperty('--public-header-offset', value ? '0px' : 'var(--public-header-height)');
    };
    const measure = () => {
      scroller.style.setProperty('--public-header-height', `${header.getBoundingClientRect().height}px`);
    };
    const reveal = () => {
      setCollapsed(false);
      down = up = 0;
      previous = scrollTop();
    };
    const onScroll = () => {
      const current = scrollTop();
      const delta = current - previous;
      previous = current;
      if (current < 40 || header.querySelector(':focus-visible, .public-header-docs[open]')) {
        reveal();
        return;
      }
      if (delta > 0) {
        down += delta;
        up = 0;
      } else if (delta < 0) {
        up -= delta;
        down = 0;
      }
      if (collapsed && up > 8) {
        reveal();
      } else if (!collapsed && current > 96 && down >= 24) {
        setCollapsed(true);
        down = up = 0;
      }
    };
    const onAnchorClick = (event) => {
      const link = event.target.closest?.('a[href]');
      if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const url = new URL(link.href, window.location.href);
      if (url.origin === window.location.origin && url.pathname === pathname && url.hash) {
        // 在浏览器计算锚点滚动位置前，先预留展开后的真实高度。
        reveal();
      }
    };

    measure();
    reveal();
    if (hash) {
      let id = hash.slice(1);
      try { id = decodeURIComponent(id); } catch { /* 与 Docs 保持一致，保留原始锚点。 */ }
      const target = document.getElementById(id);
      if (target && scroller.contains(target)) {
        target.scrollIntoView({ block: 'start' });
        previous = scrollTop();
      }
    }
    const observer = new ResizeObserver(measure);
    observer.observe(header);
    scroller.addEventListener('scroll', onScroll, { passive: true });
    scroller.addEventListener('click', onAnchorClick, true);
    header.addEventListener('focusin', reveal);
    return () => {
      observer.disconnect();
      scroller.removeEventListener('scroll', onScroll);
      scroller.removeEventListener('click', onAnchorClick, true);
      header.removeEventListener('focusin', reveal);
      scroller.style.removeProperty('--public-header-height');
      scroller.style.removeProperty('--public-header-offset');
    };
  }, [pathname, hash]);

  return (
    <header className="public-header" ref={headerRef}>
      <div className="public-header-inner">
        <Link className="public-header-brand" to="/intro">Flops</Link>
        <nav className="public-header-nav" aria-label="产品导航">
          <DocsMenu key={pathname} pathname={pathname} />
          <Link className="public-header-link" to="/download">下载</Link>
          <a className="public-header-link" href="https://flops-agent.xenotech.studio" target="_blank" rel="noreferrer">框架</a>
          <Link className="public-header-entry" to={user ? '/' : '/login'}>{user ? '进入应用' : '登录 / 进入'}</Link>
        </nav>
      </div>
    </header>
  );
}
