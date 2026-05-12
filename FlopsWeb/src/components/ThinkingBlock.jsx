import { useState, useEffect, useRef } from 'react';

import './ThinkingBlock.css';

export default function ThinkingBlock({ block }) {
  const content = typeof block?.content === 'string' ? block.content : '';
  const closed = !!block?.closed;
  // 流式时默认展开；结束后默认折叠
  const [open, setOpen] = useState(!closed);
  const prevClosedRef = useRef(closed);

  useEffect(() => {
    if (!prevClosedRef.current && closed) {
      setOpen(false);
    }
    prevClosedRef.current = closed;
  }, [closed]);

  const seconds = (() => {
    if (!block?.startedAt) return null;
    const end = block.endedAt || (closed ? Date.now() : null);
    if (!end) return null;
    const s = Math.max(0, Math.round((end - block.startedAt) / 100) / 10);
    return s;
  })();

  const label = closed
    ? seconds != null
      ? `思考完成 · ${seconds}s`
      : '思考完成'
    : '思考中…';

  return (
    <div className={`thinking-block ${open ? 'open' : 'closed'} ${closed ? 'done' : 'live'}`}>
      <button
        type="button"
        className="thinking-block-toggle"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
      >
        <span className="thinking-block-icon" aria-hidden="true">
          {closed ? '💭' : '🤔'}
        </span>
        <span className="thinking-block-label">{label}</span>
        <span className="thinking-block-caret" aria-hidden="true">
          {open ? '▾' : '▸'}
        </span>
      </button>
      {open && content && <div className="thinking-block-body">{content}</div>}
    </div>
  );
}
