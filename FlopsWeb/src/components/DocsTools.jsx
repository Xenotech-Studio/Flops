import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Copy, Search, X } from 'lucide-react';
import { searchDocs } from './docsSearchModel.js';
import {
  computeOutlinePreviewLayout,
  isOutlineItemTruncated,
  isOutlineItemVisible,
} from './docsOutlineLayout.js';

export function CopyMarkdown({ url, lang = 'en' }) {
  const [status, setStatus] = useState('idle');
  useEffect(() => {
    if (status !== 'copied' && status !== 'failed') return;
    const timer = setTimeout(() => setStatus('idle'), 2500);
    return () => clearTimeout(timer);
  }, [status]);
  async function copy() {
    setStatus('copying');
    try {
      const response = await fetch(url);
      if (!response.ok || response.headers.get('content-type')?.includes('text/html')) throw new Error('Markdown unavailable');
      await navigator.clipboard.writeText(await response.text());
      setStatus('copied');
    } catch {
      setStatus('failed');
    }
  }
  return (
    <button type="button" className="docs-copy" onClick={copy} disabled={status === 'copying'}>
      <Copy size={14} aria-hidden="true" />
      <span aria-live="polite">{lang === 'en' ? { copied: 'Copied', failed: 'Copy failed', copying: 'Copying…', idle: 'Copy Markdown' }[status] : { copied: '已复制', failed: '复制失败', copying: '复制中…', idle: '复制本页 Markdown' }[status]}</span>
    </button>
  );
}

export function DocsOutline({ headings, scrollRef, lang = 'en', className = '', onNavigate }) {
  const [active, setActive] = useState(headings[0]?.id);
  const [preview, setPreview] = useState(null);
  const outlineRef = useRef(null);
  const expandedRef = useRef(null);
  const sourceLinkRef = useRef(null);
  const isMobileOutline = className.split(/\s+/).includes('docs-mobile-outline');

  useEffect(() => {
    const root = scrollRef.current;
    const elements = headings.map(({ id }) => document.getElementById(id)).filter((element) => element && root.contains(element));
    let frame;
    const update = () => {
      // 与标题锚点留白保持一致，站点头收起后仍能选中刚跳到的小节。
      const line = root.getBoundingClientRect().top + (elements[0] ? parseFloat(getComputedStyle(elements[0]).scrollMarginTop) : 120) + 8;
      let current = elements[0];
      for (const element of elements) {
        if (element.getBoundingClientRect().top <= line) current = element;
      }
      if (root.scrollTop + root.clientHeight >= root.scrollHeight - 2) current = elements.at(-1);
      if (current) setActive(current.id);
    };
    const schedule = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(update);
    };
    const observer = new IntersectionObserver(update, { root, rootMargin: '-120px 0px 0px 0px', threshold: [0, 1] });
    elements.forEach((element) => observer.observe(element));
    // 补齐长段落内滚动，以及站点头收起时吸顶高度变化的情况。
    root.addEventListener('scroll', schedule, { passive: true });
    window.addEventListener('resize', schedule);
    schedule();
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
      root.removeEventListener('scroll', schedule);
      window.removeEventListener('resize', schedule);
    };
  }, [headings, scrollRef]);

  const openPreview = useCallback((heading, element, trigger) => {
    if (isMobileOutline || !element || !isOutlineItemTruncated(element)) {
      if (trigger === 'hover') {
        setPreview((prev) => (prev?.trigger === 'hover' ? null : prev));
      }
      return;
    }
    const outline = outlineRef.current;
    if (!outline) return;
    const anchorRect = element.getBoundingClientRect();
    const outlineRect = outline.getBoundingClientRect();
    if (!isOutlineItemVisible(anchorRect, outlineRect)) return;
    sourceLinkRef.current = element;
    setPreview({
      id: heading.id,
      text: heading.text,
      href: `#${encodeURIComponent(heading.id)}`,
      level: heading.level,
      anchorRect: {
        left: anchorRect.left,
        top: anchorRect.top,
        width: anchorRect.width,
        height: anchorRect.height,
      },
      trigger,
    });
  }, [isMobileOutline]);

  const previewIsCurrent = preview ? active === preview.id : false;

  useLayoutEffect(() => {
    const el = expandedRef.current;
    if (!preview || !el) return;
    el.style.maxWidth = '';
    el.style.left = `${Math.round(preview.anchorRect.left)}px`;
    el.style.top = `${Math.round(preview.anchorRect.top - 1)}px`;
    el.style.minHeight = `${Math.round(preview.anchorRect.height + 2)}px`;
    delete el.dataset.clamped;

    const scrollRoot = scrollRef?.current;
    const viewportWidth = Math.min(
      window.innerWidth,
      scrollRoot?.clientWidth || window.innerWidth,
    );
    const naturalWidth = Math.ceil(el.getBoundingClientRect().width);
    let layout = computeOutlinePreviewLayout({
      anchorRect: preview.anchorRect,
      naturalWidth,
      viewportWidth,
    });

    if (layout.clamped) {
      el.dataset.clamped = 'true';
      const clampedWidth = Math.ceil(el.getBoundingClientRect().width);
      layout = computeOutlinePreviewLayout({
        anchorRect: preview.anchorRect,
        naturalWidth: clampedWidth,
        viewportWidth,
      });
    }

    el.style.left = `${layout.left}px`;
    el.style.top = `${layout.top}px`;
    el.style.minHeight = `${layout.minHeight}px`;
    el.style.maxWidth = `${layout.maxWidth}px`;
    el.style.visibility = 'visible';
  }, [preview, previewIsCurrent, scrollRef]);

  useEffect(() => {
    const el = expandedRef.current;
    const outline = outlineRef.current;
    if (!preview || !el || !outline) return;
    const onWheel = (event) => {
      const deltaY = event.deltaMode === 1
        ? event.deltaY * 16
        : event.deltaMode === 2
          ? event.deltaY * outline.clientHeight
          : event.deltaY;
      const maxScroll = outline.scrollHeight - outline.clientHeight;
      if (maxScroll > 0 && deltaY !== 0) {
        const canScrollDown = deltaY > 0 && outline.scrollTop < maxScroll;
        const canScrollUp = deltaY < 0 && outline.scrollTop > 0;
        if (canScrollDown || canScrollUp) {
          event.preventDefault();
          outline.scrollTop += deltaY;
        }
      }
      setPreview(null);
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, [preview]);

  useEffect(() => {
    if (!preview) return;
    const outline = outlineRef.current;
    const scrollRoot = scrollRef?.current;
    const syncOrDismiss = () => {
      if (preview.trigger === 'focus') {
        const source = sourceLinkRef.current;
        if (!source || document.activeElement !== source || !outline) {
          setPreview(null);
          return;
        }
        const anchorRect = source.getBoundingClientRect();
        const outlineRect = outline.getBoundingClientRect();
        if (!isOutlineItemVisible(anchorRect, outlineRect) || !isOutlineItemTruncated(source)) {
          setPreview(null);
          return;
        }
        setPreview((prev) => {
          if (!prev || prev.trigger !== 'focus' || prev.id !== preview.id) return prev;
          const nextRect = {
            left: anchorRect.left,
            top: anchorRect.top,
            width: anchorRect.width,
            height: anchorRect.height,
          };
          if (
            Math.abs(prev.anchorRect.left - nextRect.left) < 0.5
            && Math.abs(prev.anchorRect.top - nextRect.top) < 0.5
            && Math.abs(prev.anchorRect.width - nextRect.width) < 0.5
            && Math.abs(prev.anchorRect.height - nextRect.height) < 0.5
          ) {
            return prev;
          }
          return { ...prev, anchorRect: nextRect };
        });
        return;
      }
      setPreview(null);
    };
    outline?.addEventListener('scroll', syncOrDismiss, { passive: true });
    scrollRoot?.addEventListener('scroll', syncOrDismiss, { passive: true });
    window.addEventListener('resize', syncOrDismiss);
    return () => {
      outline?.removeEventListener('scroll', syncOrDismiss);
      scrollRoot?.removeEventListener('scroll', syncOrDismiss);
      window.removeEventListener('resize', syncOrDismiss);
    };
  }, [preview, scrollRef]);

  function jump(event, id) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const target = document.getElementById(id);
    if (!target) return;
    event.preventDefault();
    const url = new URL(window.location.href);
    url.hash = id;
    window.history.replaceState(window.history.state, '', url);
    target.scrollIntoView({ block: 'start', behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth' });
    onNavigate?.();
  }

  return (
    <aside className={`docs-outline ${className}`} ref={outlineRef}>
      <nav aria-label={lang === 'en' ? 'On this page' : '本页目录'}>
        <p>{lang === 'en' ? 'On this page' : '本页目录'}</p>
        <ul>{headings.map((heading) => (
          <li key={heading.id} data-level={heading.level}>
            <a
              href={`#${encodeURIComponent(heading.id)}`}
              aria-current={active === heading.id ? 'location' : undefined}
              onClick={(event) => {
                setPreview(null);
                jump(event, heading.id);
              }}
              onMouseEnter={(event) => openPreview(heading, event.currentTarget, 'hover')}
              onMouseLeave={(event) => {
                const related = event.relatedTarget instanceof Node ? event.relatedTarget : null;
                if (preview?.trigger === 'hover' && preview.id === heading.id && !expandedRef.current?.contains(related)) {
                  setPreview(null);
                }
              }}
              onFocus={(event) => {
                if (event.currentTarget.matches(':focus-visible')) {
                  openPreview(heading, event.currentTarget, 'focus');
                }
              }}
              onBlur={() => {
                setPreview((prev) => (prev?.trigger === 'focus' && prev.id === heading.id ? null : prev));
              }}
              onKeyDown={(event) => {
                if (event.key === 'Escape' && preview?.id === heading.id) {
                  setPreview(null);
                }
              }}
            >
              {heading.text}
            </a>
          </li>
        ))}</ul>
      </nav>
      {!isMobileOutline && preview ? (
        <a
          ref={expandedRef}
          className="docs-outline-expanded"
          href={preview.href}
          tabIndex={-1}
          aria-hidden="true"
          data-level={preview.level}
          data-current={previewIsCurrent ? 'true' : undefined}
          data-trigger={preview.trigger}
          style={{ visibility: 'hidden' }}
          onClick={(event) => {
            setPreview(null);
            jump(event, preview.id);
          }}
          onMouseLeave={(event) => {
            const related = event.relatedTarget instanceof Node ? event.relatedTarget : null;
            if (preview.trigger === 'hover' && !sourceLinkRef.current?.contains(related)) {
              setPreview(null);
            }
          }}
        >
          {preview.text}
        </a>
      ) : null}
    </aside>
  );
}

export function DocsSearch({ pages, section, onClose, lang = 'en' }) {
  const dialogRef = useRef(null);
  const inputRef = useRef(null);
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState(0);
  const navigate = useNavigate();
  const results = useMemo(() => searchDocs(pages, query, section), [pages, query, section]);
  const active = Math.min(selected, results.length - 1);

  useEffect(() => {
    const dialog = dialogRef.current;
    const opener = document.activeElement;
    const scroller = dialog.closest('.docs-page');
    const overflow = scroller.style.overflow;
    scroller.style.overflow = 'hidden';
    dialog.showModal();
    inputRef.current.focus();
    return () => {
      dialog.close();
      scroller.style.overflow = overflow;
      if (opener?.isConnected) opener.focus();
    };
  }, []);

  useEffect(() => {
    dialogRef.current.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' });
  }, [active, query]);

  function go(page) {
    onClose();
    navigate(page.canonical_url);
  }

  return (
    <dialog className="docs-search-dialog" ref={dialogRef} aria-label={lang === 'en' ? 'Search docs' : '搜索文档'} onCancel={(event) => { event.preventDefault(); onClose(); }} onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div className="docs-search-input-row">
        <Search size={18} aria-hidden="true" />
        <input ref={inputRef} role="combobox" aria-label={lang === 'en' ? 'Search docs' : '搜索文档'} aria-expanded="true" aria-autocomplete="list" aria-controls="docs-search-results" aria-activedescendant={active >= 0 ? `docs-search-result-${active}` : undefined} placeholder={lang === 'en' ? 'Search titles, summaries, and sections…' : '搜索标题、摘要和小节…'} value={query} onChange={(event) => { setQuery(event.target.value); setSelected(0); }} onKeyDown={(event) => {
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            if (results.length) setSelected((active + (event.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length);
          } else if (event.key === 'Enter' && results[active] && !event.nativeEvent.isComposing) {
            event.preventDefault();
            go(results[active].page);
          }
        }} />
        <button type="button" onClick={onClose} aria-label={lang === 'en' ? 'Close search' : '关闭搜索'}><X size={18} aria-hidden="true" /></button>
      </div>
      <ul id="docs-search-results" role="listbox" aria-label={lang === 'en' ? 'Search results' : '搜索结果'}>
        {results.map(({ page }, index) => (
          <li key={page.slug} id={`docs-search-result-${index}`} role="option" aria-selected={index === active} onMouseMove={() => setSelected(index)} onMouseDown={(event) => event.preventDefault()} onClick={() => go(page)}>
            <strong>{page.title}</strong><span>{page.summary}</span>
          </li>
        ))}
      </ul>
      {!results.length ? <p className="docs-search-empty" role="status">{lang === 'en' ? 'No matching documents' : '没有找到相关文档'}</p> : null}
      <div className="docs-search-help">{lang === 'en' ? '↑↓ Select · Enter Open · Esc Close' : '↑↓ 选择 · Enter 打开 · Esc 关闭'}</div>
    </dialog>
  );
}
