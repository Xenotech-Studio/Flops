import { useEffect, useRef, useState } from 'react';
import { withClientInstanceHeader } from '../utils/clientInstance.js';
import './FlowtaskCreateProjectModal.css';

/**
 * 在某 FlowTask 项目下创建子文件夹的弹窗。
 * 调用 POST /api/flowtask/projects/{projectId}/folders。
 *
 * @param {object} props
 * @param {boolean} props.open
 * @param {string|null} props.projectId            目标项目 id
 * @param {string} [props.projectName]              用于标题展示
 * @param {() => void} props.onClose
 * @param {(folder: { id: string, name: string, project_id: string }) => void} props.onCreated
 * @param {() => Record<string,string>} props.getAuthHeaders
 */
export default function FlowtaskCreateFolderModal({
  open,
  projectId,
  projectName,
  onClose,
  onCreated,
  getAuthHeaders,
}) {
  const [name, setName] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);
  const inputRef = useRef(null);

  useEffect(() => {
    if (!open) return undefined;
    setName('');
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
      if (e.key === 'Escape' && !submitting) onClose?.();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, onClose, submitting]);

  if (!open || !projectId) return null;

  const handleSubmit = async (e) => {
    e?.preventDefault?.();
    const trimmed = name.trim();
    if (!trimmed) {
      setError('文件夹名称不能为空');
      inputRef.current?.focus();
      return;
    }
    try {
      setSubmitting(true);
      setError(null);
      const res = await fetch(
        `/api/flowtask/projects/${encodeURIComponent(projectId)}/folders`,
        {
          method: 'POST',
          headers: withClientInstanceHeader({
            ...(getAuthHeaders ? getAuthHeaders() : {}),
            'Content-Type': 'application/json',
          }),
          body: JSON.stringify({ name: trimmed }),
        },
      );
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
      const folder = data?.folder || data;
      onCreated?.(folder);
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
        aria-labelledby="flowtask-create-folder-modal-title"
        onClick={(e) => e.stopPropagation()}
        onSubmit={handleSubmit}
      >
        <div className="flowtask-create-project-modal-header">
          <h2 id="flowtask-create-folder-modal-title">新建文件夹</h2>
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
            将在项目「{projectName || projectId}」下创建一个文件夹用于归类对话。文件夹仅在 Flops 内可见。
          </p>

          <label className="flowtask-create-project-field">
            <span className="flowtask-create-project-field-label">名称</span>
            <input
              ref={inputRef}
              type="text"
              className="flowtask-create-project-field-input"
              placeholder="例如：竞品调研、需求评审…"
              maxLength={80}
              value={name}
              onChange={(e) => setName(e.target.value)}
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
            {submitting ? '创建中…' : '创建文件夹'}
          </button>
        </div>
      </form>
    </div>
  );
}
