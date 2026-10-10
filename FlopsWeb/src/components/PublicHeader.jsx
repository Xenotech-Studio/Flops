import { useLayoutEffect, useRef } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import './PublicHeader.css';
import ThemeToggleButton from './ThemeToggleButton.jsx';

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
      if (current < 40 || header.querySelector(':focus-visible')) {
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
          <Link className="public-header-link" to="/docs" aria-current={pathname === '/docs' || pathname.startsWith('/docs/') ? 'page' : undefined}>文档</Link>
          <Link className="public-header-link" to="/download">下载</Link>
          <a className="public-header-link" href="https://flops-agent.xenotech.studio" target="_blank" rel="noreferrer">框架</a>
          <Link className="public-header-entry" to={user ? '/' : '/login'}>{user ? '进入应用' : '登录 / 进入'}</Link>
          <ThemeToggleButton />
        </nav>
      </div>
    </header>
  );
}
