import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Copy, Search, X } from 'lucide-react';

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
    <aside className={`docs-outline ${className}`}>
      <nav aria-label={lang === 'en' ? 'On this page' : '本页目录'}>
        <p>{lang === 'en' ? 'On this page' : '本页目录'}</p>
        <ul>{headings.map((heading) => (
          <li key={heading.id} data-level={heading.level}>
            <a href={`#${encodeURIComponent(heading.id)}`} aria-current={active === heading.id ? 'location' : undefined} onClick={(event) => jump(event, heading.id)}>{heading.text}</a>
          </li>
        ))}</ul>
      </nav>
    </aside>
  );
}

function matchScore(text, query) {
  const value = text.normalize('NFKC').toLowerCase().replace(/\s+/g, '');
  const exact = value.indexOf(query);
  if (exact >= 0) return 100 - Math.min(exact, 50);
  let cursor = 0;
  let first = -1;
  for (const character of query) {
    const index = value.indexOf(character, cursor);
    if (index < 0) return 0;
    if (first < 0) first = index;
    cursor = index + character.length;
  }
  return Math.max(1, 40 - (cursor - first) - Math.min(first, 20));
}

export function DocsSearch({ pages, section, onClose, lang = 'en' }) {
  const dialogRef = useRef(null);
  const inputRef = useRef(null);
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState(0);
  const navigate = useNavigate();
  const tokens = query.normalize('NFKC').toLowerCase().trim().split(/\s+/).filter(Boolean);
  const results = pages.map((page) => {
    const scores = tokens.map((token) => Math.max(
      matchScore(page.title, token) * 3,
      matchScore(page.summary, token) * 0.5,
      ...page.headings.map((heading) => matchScore(heading.text, token) * 0.9),
    ));
    return { page, score: scores.some((score) => !score) ? -1 : scores.reduce((sum, score) => sum + score, 0) + (page.section === section ? 12 : 0) };
  }).filter(({ score }) => score >= 0).sort((a, b) => b.score - a.score).slice(0, 8);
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
