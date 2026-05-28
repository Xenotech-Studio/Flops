import { useEffect, useRef, useState } from 'react';
import { withClientInstanceHeader } from '../utils/clientInstance.js';
import './FlowtaskCreateProjectModal.css';

/**
 * 创建 FlowTask 项目的弹窗。
 * 仅前端：调用 POST /api/flowtask/projects；成功后通过 onCreated(newProject) 通知调用方。
 *
 * @param {object} props
 * @param {boolean} props.open
 * @param {() => void} props.onClose
 * @param {(project: { id: string, name: string }) => void} props.onCreated
 * @param {() => Record<string,string>} props.getAuthHeaders
 */
export default function FlowtaskCreateProjectModal({ open, onClose, onCreated, getAuthHeaders }) {
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);
  const inputRef = useRef(null);

  useEffect(() => {
    if (!open) return undefined;
    setName('');
    setDescription('');
    setError(null);
    setSubmitting(false);
    const t = setTimeout(() => {
      inputRef.current?.focus();
    }, 30);
    return () => clearTimeout(t);
  }, [open]);

  useEffect(() => {
    if (!open) return undefined;
    const onKey = (e) => {
      if (e.key === 'Escape' && !submitting) onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose, submitting]);

  if (!open) return null;

  const handleSubmit = async (e) => {
    e?.preventDefault?.();
    const trimmed = name.trim();
    if (!trimmed) {
      setError('项目名称不能为空');
      inputRef.current?.focus();
      return;
    }
    try {
      setSubmitting(true);
      setError(null);
      const res = await fetch('/api/flowtask/projects', {
        method: 'POST',
        headers: withClientInstanceHeader({
          ...(getAuthHeaders ? getAuthHeaders() : {}),
          'Content-Type': 'application/json',
        }),
        body: JSON.stringify({ name: trimmed, description: description.trim() }),
      });
      if (!res.ok) {
        let detail = '';
        try {
          const j = await res.json();
          detail = j?.detail || j?.message || '';
        } catch {
          /* ignore */
        }
        throw new Error(detail || `HTTP ${res.status}`);
      }
      const data = await res.json();
      const proj = data?.project || data;
      onCreated?.(proj);
      onClose?.();
    } catch (err) {
      setError(err?.message || String(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      className="flowtask-create-project-modal-backdrop"
      role="presentation"
      onClick={() => {
        if (!submitting) onClose?.();
      }}
    >
      <form
        className="flowtask-create-project-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="flowtask-create-project-modal-title"
        onClick={(e) => e.stopPropagation()}
        onSubmit={handleSubmit}
      >
        <div className="flowtask-create-project-modal-header">
          <h2 id="flowtask-create-project-modal-title">新建项目</h2>
          <button
            type="button"
            className="flowtask-create-project-modal-close"
            onClick={() => !submitting && onClose?.()}
            aria-label="关闭"
            disabled={submitting}
          >
            ×
          </button>
        </div>

        <div className="flowtask-create-project-modal-body">
          <p className="flowtask-create-project-modal-hint">
            项目会在 FlowTask 中创建。FlowTask、FlowDoc、Flops 共用同一身份系统，无需再次授权。
          </p>

          <label className="flowtask-create-project-field">
            <span className="flowtask-create-project-field-label">名称</span>
            <input
              ref={inputRef}
              type="text"
              className="flowtask-create-project-field-input"
              placeholder="例如：客服流程改造"
              maxLength={120}
              value={name}
              onChange={(e) => setName(e.target.value)}
              disabled={submitting}
            />
          </label>

          <label className="flowtask-create-project-field">
            <span className="flowtask-create-project-field-label">描述（可选）</span>
            <textarea
              className="flowtask-create-project-field-input flowtask-create-project-field-textarea"
              placeholder="一句话描述这个项目"
              maxLength={400}
              rows={3}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              disabled={submitting}
            />
          </label>

          {error ? <div className="flowtask-create-project-modal-error">{error}</div> : null}
        </div>

        <div className="flowtask-create-project-modal-footer">
          <button
            type="button"
            className="flowtask-create-project-modal-btn flowtask-create-project-modal-btn--ghost"
            onClick={() => !submitting && onClose?.()}
            disabled={submitting}
          >
            取消
          </button>
          <button
            type="submit"
            className="flowtask-create-project-modal-btn flowtask-create-project-modal-btn--primary"
            disabled={submitting || !name.trim()}
          >
            {submitting ? '创建中…' : '创建项目'}
          </button>
        </div>
      </form>
    </div>
  );
}
