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
  if (readOnly) {
    return (
      <div className="agent-picker-row">
        <span className="model-value chat-agent-readonly-label">{displayLabel}</span>
      </div>
    );
  }

  return (
    <div className="agent-picker-row">
      <div className="model-select-wrap" ref={menuRef}>
        <button
          type="button"
          className="model-trigger"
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
          <div className="model-menu" role="listbox" aria-label="选择助手">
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
