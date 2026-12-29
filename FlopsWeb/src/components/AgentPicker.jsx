import { useLayoutEffect, useRef } from 'react';

/**
 * 与 ModelPicker 共用 composer 区样式：可选 agent（草稿新会话）或只读展示已绑定 agent。
 */
export default function AgentPicker({
  menuRef,
  isOpen,
  onOpenChange,
  readOnly,
  displayLabel,
  options,
  selectedAgentId,
  onSelect,
}) {
  const listRef = useRef(null);
  useLayoutEffect(() => {
    const menu = listRef.current;
    if (!isOpen || readOnly || !menu) return undefined;
    const clamp = () => {
      menu.style.transform = '';
      const rect = menu.getBoundingClientRect();
      const margin = 12;
      let shift = 0;
      if (rect.right > window.innerWidth - margin) {
        shift -= rect.right - (window.innerWidth - margin);
      }
      if (rect.left + shift < margin) {
        shift += margin - (rect.left + shift);
      }
      const rounded = Math.round(shift);
      menu.style.transform = rounded ? `translateX(${rounded}px)` : '';
    };
    clamp();
    window.addEventListener('resize', clamp);
    return () => window.removeEventListener('resize', clamp);
  }, [isOpen, readOnly, options]);

  if (readOnly) {
    return (
      <div className="agent-picker-row">
        <span className="model-value chat-agent-readonly-label" title={displayLabel || undefined}>
          {displayLabel}
        </span>
      </div>
    );
  }

  return (
    <div className="agent-picker-row">
      <div className="model-select-wrap" ref={menuRef}>
        <button
          type="button"
          className="model-trigger"
          title={displayLabel || undefined}
          onClick={() => onOpenChange(!isOpen)}
          aria-haspopup="listbox"
          aria-expanded={isOpen}
        >
          <span className="model-value">{displayLabel}</span>
          <svg
            viewBox="0 0 12 12"
            className={`model-chevron${isOpen ? ' is-open' : ''}`}
            aria-hidden="true"
          >
            <path d="M2.25 4.25L6 8L9.75 4.25" />
          </svg>
        </button>
        {isOpen ? (
          <div ref={listRef} className="model-menu" role="listbox" aria-label="选择助手">
            {options.map((opt) => (
              <button
                key={opt.value}
                type="button"
                className={`model-option${selectedAgentId === opt.value ? ' is-selected' : ''}`}
                onClick={() => onSelect(opt.value)}
              >
                <span className="model-option-label">{opt.label}</span>
              </button>
            ))}
          </div>
        ) : null}
      </div>
    </div>
  );
}
