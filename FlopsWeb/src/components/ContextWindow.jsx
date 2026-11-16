import { useId, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import './ModelCapabilityIcons.css';

const SOURCE_LABELS = {
  node: '节点上报',
  admin: '管理员设置',
  manual: '本地配置表',
  litellm: 'LiteLLM 配置表',
  default: '默认值',
};

function formatContextWindow(tokens) {
  if (tokens >= 1_000_000) return `${Number((tokens / 1_000_000).toFixed(1))}M`;
  if (tokens >= 1_000) return `${Number((tokens / 1_000).toFixed(1))}K`;
  return String(tokens);
}

function formatContextQueryTime(queriedAt, now = new Date()) {
  if (typeof queriedAt !== 'number' || !Number.isFinite(queriedAt) || queriedAt <= 0) return '时间未记录';
  const date = new Date(queriedAt * 1000);
  if (!Number.isFinite(date.getTime())) return '时间未记录';
  const pad = value => String(value).padStart(2, '0');
  const year = date.getFullYear() === now.getFullYear() ? '' : `${pad(date.getFullYear() % 100)}-`;
  return `${year}${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function contextWindowSourceText(info) {
  if (info.source === 'platform_query') return `平台查询 · ${formatContextQueryTime(info.queried_at)}\n供应商目录 · 共享回退值`;
  if (info.source === 'provider') return `官方查询 · ${formatContextQueryTime(info.queried_at)}`;
  if (info.source === 'admin' || info.source === 'node') return SOURCE_LABELS[info.source];
  return `估算 · ${SOURCE_LABELS[info.source] || '来源未记录'}`;
}

function ContextWindowTooltip({ anchorRef, id, text }) {
  const tipRef = useRef(null);
  useLayoutEffect(() => {
    const place = () => {
      const anchor = anchorRef.current;
      const tip = tipRef.current;
      if (!anchor || !tip) return;
      const rect = anchor.getBoundingClientRect();
      const box = tip.getBoundingClientRect();
      const width = window.innerWidth;
      const height = window.innerHeight;
      const x = Math.max(8, Math.min(rect.left + rect.width / 2 - box.width / 2, width - box.width - 8));
      const above = rect.top - box.height - 6;
      const y = Math.max(8, Math.min(above >= 8 ? above : rect.bottom + 6, height - box.height - 8));
      tip.style.left = `${x}px`;
      tip.style.top = `${y}px`;
      tip.style.visibility = rect.bottom > 0 && rect.top < height && rect.right > 0 && rect.left < width ? 'visible' : 'hidden';
    };
    place();
    window.addEventListener('resize', place);
    window.addEventListener('scroll', place, true);
    return () => {
      window.removeEventListener('resize', place);
      window.removeEventListener('scroll', place, true);
    };
  }, [anchorRef, text]);
  return createPortal(
    <div
      ref={tipRef}
      id={id}
      className="cap-icon-tooltip context-window-tooltip"
      style={{ left: 0, top: 0, visibility: 'hidden' }}
      role="tooltip"
    >
      {text}
    </div>,
    document.body,
  );
}

export function ContextWindowQueryTime({ queriedAt }) {
  return <span>{formatContextQueryTime(queriedAt)}</span>;
}

export default function ContextWindow({ info, defaultInfo }) {
  const anchorRef = useRef(null);
  const tooltipId = useId();
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  // Missing model entries use the server's default, never a model-name heuristic.
  const windowInfo = Number.isInteger(info?.tokens) && info.tokens > 0 ? info : defaultInfo;
  if (!Number.isInteger(windowInfo?.tokens) || windowInfo.tokens <= 0) return null;
  const { tokens, is_fallback: isFallback } = windowInfo;
  const label = `上下文窗口 ${tokens.toLocaleString('zh-CN')} tokens`;
  const text = `${label}\n${contextWindowSourceText(windowInfo)}`;
  const open = hovered || focused;
  return (
    <>
      <span
        ref={anchorRef}
        className={`allowlist-context-window${isFallback ? ' is-fallback' : ''}`}
        tabIndex={0}
        aria-label={label}
        aria-describedby={open ? tooltipId : undefined}
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        onKeyDown={event => {
          if (event.key === 'Escape') {
            setHovered(false);
            setFocused(false);
          }
        }}
      >
        {formatContextWindow(tokens)}
      </span>
      {open && typeof document !== 'undefined'
        ? <ContextWindowTooltip anchorRef={anchorRef} id={tooltipId} text={text} />
        : null}
    </>
  );
}
