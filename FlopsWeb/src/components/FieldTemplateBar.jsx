import { useCallback, useEffect, useId, useState } from 'react';

function LightbulbIcon({ className }) {
  return (
    <svg
      className={className}
      width="22"
      height="22"
      viewBox="0 0 24 24"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      aria-hidden="true"
    >
      <path
        d="M12 18v-5.25m0 0a6.01 6.01 0 0 0 1.5-.189m-1.5.189a6.01 6.01 0 0 1-1.5-.189m3.75 7.478a12.06 12.06 0 0 1-4.5 0m3.75 2.383a14.406 14.406 0 0 1-3 0M14.25 18v-.192c0-.983.658-1.823 1.508-2.316a7.5 7.5 0 1 0-7.517 0c.85.493 1.509 1.333 1.509 2.316V18"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

/**
 * 可选模板：右上角灯泡打开弹窗择一填入；不暗示必须选择。
 * @param {{ templates: Array<{ id: string, label: string, description?: string, content: string }>, onApply: (content: string) => void, hasExistingContent: boolean, disabled?: boolean, loading?: boolean, className?: string, modalTitle?: string, hintButtonLabel?: string }} props
 */
export default function FieldTemplateBar({
  templates,
  onApply,
  hasExistingContent,
  disabled = false,
  loading = false,
  className = '',
  modalTitle = '插入模板',
  hintButtonLabel = '从模板插入（可选）',
}) {
  const [open, setOpen] = useState(false);
  const titleId = useId();
  const descId = useId();

  const showTrigger = templates.length > 0 || loading;
  const triggerDisabled = disabled || (loading && templates.length === 0);

  const close = useCallback(() => setOpen(false), []);

  useEffect(() => {
    if (!open) return;
    const onKey = (e) => {
      if (e.key === 'Escape') close();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, close]);

  useEffect(() => {
    if (open && templates.length === 0 && !loading) close();
  }, [open, templates.length, loading, close]);

  const pick = (t) => {
    if (hasExistingContent && !window.confirm('将用模板替换当前编辑区内容，确定？')) return;
    onApply(t.content);
    setOpen(false);
  };

  if (!showTrigger) return null;

  return (
    <>
      <div className={`field-template-hint-wrap ${className}`.trim()}>
        <button
          type="button"
          className="field-template-hint-btn"
          onClick={() => {
            if (triggerDisabled) return;
            setOpen(true);
          }}
          disabled={triggerDisabled}
          aria-label={hintButtonLabel}
          title={loading && !templates.length ? '模板加载中…' : hintButtonLabel}
        >
          <LightbulbIcon className="field-template-hint-icon" />
        </button>
      </div>

      {open ? (
        <div
          className="field-template-modal-overlay"
          role="presentation"
          onClick={close}
        >
          <div
            className="field-template-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby={titleId}
            aria-describedby={descId}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="field-template-modal-header">
              <h4 className="field-template-modal-title" id={titleId}>
                {modalTitle}
              </h4>
              <button
                type="button"
                className="field-template-modal-close"
                onClick={close}
                aria-label="关闭"
              >
                ×
              </button>
            </div>
            <p className="field-template-modal-desc" id={descId}>
              以下为可选参考，点选后写入下方编辑区（不会自动保存）。
            </p>
            <ul className="field-template-modal-list">
              {templates.map((t) => (
                <li key={t.id}>
                  <button
                    type="button"
                    className="field-template-modal-item"
                    onClick={() => pick(t)}
                  >
                    <span className="field-template-modal-item-label">{t.label}</span>
                    {t.description ? (
                      <span className="field-template-modal-item-desc">{t.description}</span>
                    ) : null}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        </div>
      ) : null}
    </>
  );
}
