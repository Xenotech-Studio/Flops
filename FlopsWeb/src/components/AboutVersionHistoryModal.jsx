import { useEffect, useState } from 'react';
import './AboutVersionHistoryModal.css';

function ChangelogTimeline({ entries, emptyText }) {
  const list = Array.isArray(entries) ? entries : [];
  if (!list.length) {
    return <div className="about-version-history-modal__empty">{emptyText}</div>;
  }
  return (
    <ul className="about-version-history-modal__entries">
      {list.map((entry) => (
        <li key={entry.version} className="about-version-history-modal__entry">
          <div className="about-version-history-modal__entry-head">
            <span className="about-version-history-modal__entry-version">{entry.version}</span>
            <span className="about-version-history-modal__entry-date">{entry.date || ''}</span>
          </div>
          <ul className="about-version-history-modal__entry-changes">
            {(entry.changes || []).map((c, i) => (
              <li key={i}>{c}</li>
            ))}
          </ul>
        </li>
      ))}
    </ul>
  );
}

/**
 * 完整版本历史 modal：通用 tabs 数组驱动，每个 tab 渲染一份按年分组的 changelog 时间线。
 *
 * @param {object} props
 * @param {boolean} props.open
 * @param {() => void} props.onClose
 * @param {string} [props.initialTab] — 打开时默认聚焦的 tab id（默认取 tabs[0].id）
 * @param {Array<{
 *   id: string,
 *   label: string,
 *   entries: Array,
 *   loading?: boolean,
 *   error?: string,
 *   emptyText?: string,    // 自定义空状态文案（覆盖默认「暂无更新记录」）
 *   note?: React.ReactNode // 列表上方附加说明（例如「Mobile v0.x.y · 暂无 changelog」）
 * }>} props.tabs
 */
export default function AboutVersionHistoryModal({ open, onClose, initialTab, tabs }) {
  const safeTabs = Array.isArray(tabs) ? tabs : [];
  const fallbackId = safeTabs[0]?.id || '';
  const [activeId, setActiveId] = useState(initialTab || fallbackId);

  useEffect(() => {
    if (open) setActiveId(initialTab || fallbackId);
  }, [open, initialTab, fallbackId]);

  useEffect(() => {
    if (!open) return undefined;
    // capture 阶段 + stopImmediatePropagation：ESC 只关 history modal，
    // 不会再冒泡 / 由后续 listener 把外层「设置」弹窗也一起关掉
    const onKey = (e) => {
      if (e.key !== 'Escape') return;
      e.stopPropagation();
      e.stopImmediatePropagation();
      onClose();
    };
    document.addEventListener('keydown', onKey, true);
    return () => document.removeEventListener('keydown', onKey, true);
  }, [open, onClose]);

  if (!open) return null;

  const active = safeTabs.find((t) => t.id === activeId) || safeTabs[0] || null;

  return (
    <div
      className="about-version-history-modal-backdrop"
      role="presentation"
      onClick={onClose}
    >
      <div
        className="about-version-history-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="about-version-history-modal-title"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="about-version-history-modal__header">
          <h2 id="about-version-history-modal-title">完整版本历史</h2>
          <button
            type="button"
            className="about-version-history-modal__close"
            onClick={onClose}
            aria-label="关闭"
          >
            ×
          </button>
        </div>

        <div className="about-version-history-modal__tabs" role="tablist">
          {safeTabs.map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={activeId === t.id}
              className={`about-version-history-modal__tab${activeId === t.id ? ' is-active' : ''}`}
              onClick={() => setActiveId(t.id)}
            >
              {t.label}
            </button>
          ))}
        </div>

        <div className="about-version-history-modal__body">
          {active ? (
            active.error ? (
              <div className="about-version-history-modal__error">读取失败：{active.error}</div>
            ) : (
              <>
                {active.note ? (
                  <div className="about-version-history-modal__note">{active.note}</div>
                ) : null}
                <ChangelogTimeline
                  entries={active.entries}
                  emptyText={
                    active.emptyText || (active.loading ? '加载中…' : '暂无更新记录')
                  }
                />
              </>
            )
          ) : (
            <div className="about-version-history-modal__empty">暂无内容</div>
          )}
        </div>
      </div>
    </div>
  );
}
