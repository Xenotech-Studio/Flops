import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import './PublicHeader.css';
import useLang from '../hooks/useLang.js';
import { languagePath } from '../utils/publicLanguage.js';
import ThemeToggleButton from './ThemeToggleButton.jsx';
import { Menu } from 'lucide-react';
import PublicDrawer from './PublicDrawer.jsx';

export default function PublicHeader({ languageSwitch }) {
  const { lang, en, path, setLang } = useLang();
  const { user } = useAuthContext();
  const { pathname, hash } = useLocation();
  const headerRef = useRef(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const closeMenu = useCallback(() => setMenuOpen(false), []);

  useEffect(() => {
    const bare = languagePath(pathname, 'en').replace(/\/$/, '') || '/';
    const titles = { '/': ['Flops — 以你为中心的 AI 管家', 'Flops — Your personal AI steward'], '/intro': ['Flops — 以你为中心的 AI 管家', 'Flops — Your personal AI steward'], '/download': ['下载 · Flops', 'Downloads · Flops'], '/login': ['登录 · Flops', 'Log in · Flops'], '/register': ['注册 · Flops', 'Sign up · Flops'] };
    if (!titles[bare]) return;
    const meta = document.querySelector('meta[name="description"]');
    const oldDescription = meta?.content;
    if (meta) meta.content = en ? 'Flops is your personal AI steward: say what you need, and it plans, executes, and reports back. Sign in to the hosted instance or self-host.' : 'Flops 是以你为中心的 AI 管家：你说要什么，剩下它安排、执行、回报。官方实例登录就能用，也支持自托管。';
    const oldTitle = document.title;
    document.title = titles[bare][en ? 1 : 0];
    const links = [['canonical', languagePath(bare, lang)], ['alternate', bare, 'en'], ['alternate', bare, 'x-default'], ['alternate', languagePath(bare, 'zh'), 'zh-CN']].map(([rel, href, hreflang]) => {
      const link = document.createElement('link');
      link.rel = rel;
      link.href = 'https://flops.xenotech.studio' + href;
      if (hreflang) link.hreflang = hreflang;
      document.head.appendChild(link);
      return link;
    });
    return () => { document.title = oldTitle; if (meta) meta.content = oldDescription; links.forEach((link) => link.remove()); };
  }, [pathname, lang, en]);

  useLayoutEffect(() => {
    const header = headerRef.current;
    // Intro 和 Docs 各自滚动；window 的 scrollY 始终为 0。
    const scroller = header.parentElement;
    let collapsed = false;
    let down = 0;
    let up = 0;
    const scrollTop = () => Math.max(0, Math.min(scroller.scrollTop, scroller.scrollHeight - scroller.clientHeight));
    let previous = scrollTop();
    const mobileScroll = window.matchMedia('(max-width: 900px)');
    let headerHeight = 0;
    let rollbackStart = previous;
    let rollbackLow = previous;
    const wheelIdleMs = 200;
    let gesture = null;
    let touchMoving = false;
    let lastWheelAt = 0;
    let wheelTimer;

    const resetRollback = (current = scrollTop()) => {
      rollbackStart = rollbackLow = current;
    };
    const endGesture = () => {
      gesture = null;
      touchMoving = false;
      window.clearTimeout(wheelTimer);
      resetRollback();
    };

    const setCollapsed = (value) => {
      collapsed = value;
      header.classList.toggle('is-collapsed', value);
      scroller.style.setProperty('--public-header-offset', value ? '0px' : 'var(--public-header-height)');
    };
    const measure = () => {
      headerHeight = header.getBoundingClientRect().height;
      scroller.style.setProperty('--public-header-height', `${headerHeight}px`);
    };
    const reveal = () => {
      setCollapsed(false);
      down = up = 0;
      previous = scrollTop();
      rollbackStart = rollbackLow = previous;
    };
    const onScroll = () => {
      const current = scrollTop();
      const delta = current - previous;
      previous = current;
      // On mobile, only reaching the top bypasses the rollback threshold.
      const atTop = mobileScroll.matches ? current <= 1 : current < 40;
      if (atTop || header.querySelector(':focus-visible')) {
        reveal();
        return;
      }
      if (collapsed && mobileScroll.matches) {
        const activeTouch = gesture === 'touch' && touchMoving;
        const activeWheel = gesture === 'wheel' && performance.now() - lastWheelAt < wheelIdleMs;
        // Released touch inertia and separate adjustments must not accumulate a reveal.
        if (!activeTouch && !activeWheel) {
          resetRollback(current);
          return;
        }
        // Within this gesture, a 4px downward reversal starts the net rollback over.
        if (current - rollbackLow >= 4) {
          rollbackStart = rollbackLow = current;
        } else {
          rollbackStart = Math.max(rollbackStart, current);
          rollbackLow = Math.min(rollbackLow, current);
        }
        if (rollbackStart - current >= 72) reveal();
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
      } else if (!collapsed && down >= 24 && (mobileScroll.matches ? current >= headerHeight : current > 96)) {
        // The mobile toolbar can pin as soon as the header's own height has scrolled past.
        setCollapsed(true);
        down = up = 0;
        rollbackStart = rollbackLow = current;
      }
    };
    const onTouchStart = (event) => {
      if (!mobileScroll.matches) return;
      endGesture();
      if (event.touches.length === 1) gesture = 'touch';
    };
    const onTouchMove = () => {
      if (gesture === 'touch') touchMoving = true;
    };
    const onTouchEnd = () => {
      if (gesture !== 'touch') return;
      // Account for the last committed movement before discarding the gesture.
      onScroll();
      endGesture();
    };
    const onTouchCancel = () => {
      if (gesture === 'touch') endGesture();
    };
    const onWheel = (event) => {
      if (!mobileScroll.matches || event.ctrlKey || !event.deltaY) return;
      const now = performance.now();
      if (gesture !== 'wheel' || now - lastWheelAt >= wheelIdleMs) {
        endGesture();
        gesture = 'wheel';
        // A passive wheel callback can arrive after scrolling, before the scroll event.
        resetRollback(previous);
      }
      lastWheelAt = now;
      window.clearTimeout(wheelTimer);
      wheelTimer = window.setTimeout(endGesture, wheelIdleMs);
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
    scroller.addEventListener('touchstart', onTouchStart, { passive: true, capture: true });
    scroller.addEventListener('touchmove', onTouchMove, { passive: true, capture: true });
    scroller.addEventListener('wheel', onWheel, { passive: true, capture: true });
    window.addEventListener('touchend', onTouchEnd, { passive: true, capture: true });
    window.addEventListener('touchcancel', onTouchCancel, { passive: true, capture: true });
    window.addEventListener('blur', endGesture);
    scroller.addEventListener('click', onAnchorClick, true);
    header.addEventListener('focusin', reveal);
    return () => {
      observer.disconnect();
      endGesture();
      scroller.removeEventListener('scroll', onScroll);
      scroller.removeEventListener('touchstart', onTouchStart, true);
      scroller.removeEventListener('touchmove', onTouchMove, true);
      scroller.removeEventListener('wheel', onWheel, true);
      window.removeEventListener('touchend', onTouchEnd, true);
      window.removeEventListener('touchcancel', onTouchCancel, true);
      window.removeEventListener('blur', endGesture);
      scroller.removeEventListener('click', onAnchorClick, true);
      header.removeEventListener('focusin', reveal);
      scroller.style.removeProperty('--public-header-height');
      scroller.style.removeProperty('--public-header-offset');
    };
  }, [pathname, hash]);

  return (
    <header className="public-header" ref={headerRef}>
      <div className="public-header-inner">
        <Link className="public-header-brand" to={path('/intro')}>Flops</Link>
        <div className="public-header-mobile-controls">
          <ThemeToggleButton lang={lang} />
          <button type="button" className="public-menu-toggle" aria-haspopup="dialog" aria-controls="public-mobile-menu" aria-expanded={menuOpen} onClick={() => setMenuOpen(true)}>
            <Menu size={18} aria-hidden="true" />{en ? 'Menu' : '菜单'}
          </button>
        </div>
        <nav className="public-header-nav" aria-label={en ? 'Product navigation' : '产品导航'}>
          <Link className="public-header-link" to={path('/docs')} aria-current={pathname === path('/docs') || pathname.startsWith(path('/docs/')) ? 'page' : undefined}>{en ? 'Docs' : '文档'}</Link>
          <Link className="public-header-link" to={path('/download')}>{en ? 'Downloads' : '下载'}</Link>
          <a className="public-header-link" href="https://flops-agent.xenotech.studio" target="_blank" rel="noreferrer">{en ? 'Framework' : '框架'}</a>
          <Link className="public-header-entry" to={user ? '/' : path('/login')}>{user ? (en ? 'Open app' : '进入应用') : (en ? 'Log in / Enter' : '登录 / 进入')}</Link>
          <ThemeToggleButton lang={lang} />
          <div className="public-language-switch" role="group" aria-label="Language / 语言">
            {languageSwitch || <>{[['zh', '中文'], ['en', 'English']].map(([value, label]) =>
              <button key={value} type="button" lang={value === 'zh' ? 'zh-CN' : 'en'} aria-pressed={lang === value} onClick={() => setLang(value)}>{label}</button>
            )}</>}
          </div>
        </nav>
      </div>
      {menuOpen ? <PublicDrawer id="public-mobile-menu" className="public-mobile-menu" title={en ? 'Menu' : '菜单'} closeLabel={en ? 'Close menu' : '关闭菜单'} onClose={closeMenu} breakpoint={767}>
        <nav className="public-mobile-links" aria-label={en ? 'Product navigation' : '产品导航'}>
          <Link to={path('/docs')} onClick={closeMenu}>{en ? 'Docs' : '文档'}</Link>
          <Link to={path('/download')} onClick={closeMenu}>{en ? 'Downloads' : '下载'}</Link>
          <a href="https://flops-agent.xenotech.studio" target="_blank" rel="noreferrer" onClick={closeMenu}>{en ? 'Framework' : '框架'}</a>
          <Link className="public-header-entry" to={user ? '/' : path('/login')} onClick={closeMenu}>{user ? (en ? 'Open app' : '进入应用') : (en ? 'Log in / Enter' : '登录 / 进入')}</Link>
        </nav>
        <div className="public-mobile-preferences">
          <p>Language / 语言</p>
          <div className="public-language-switch" role="group" aria-label="Language / 语言">
            {languageSwitch || [['zh', '中文'], ['en', 'English']].map(([value, label]) =>
              <button key={value} type="button" lang={value === 'zh' ? 'zh-CN' : 'en'} aria-pressed={lang === value} onClick={() => { setLang(value); closeMenu(); }}>{label}</button>
            )}
          </div>
          <div className="public-mobile-theme"><span>{en ? 'Theme' : '主题'}</span><ThemeToggleButton lang={lang} /></div>
        </div>
      </PublicDrawer> : null}
    </header>
  );
}
