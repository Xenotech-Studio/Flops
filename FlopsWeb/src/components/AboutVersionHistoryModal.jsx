import { useEffect, useState } from 'react';
import './AboutVersionHistoryModal.css';

/** 与 AboutVersionPanel 的 compareSemver 同款：分量整数比较，不依赖 lib */
function compareSemver(a, b) {
  const sa = String(a || '').trim();
  const sb = String(b || '').trim();
  if (!sa && !sb) return 0;
  if (!sa) return -1;
  if (!sb) return 1;
  const pa = sa.split('.').map((s) => parseInt(s, 10) || 0);
  const pb = sb.split('.').map((s) => parseInt(s, 10) || 0);
  const n = Math.max(pa.length, pb.length);
  for (let i = 0; i < n; i++) {
    const x = pa[i] || 0;
    const y = pb[i] || 0;
    if (x !== y) return x < y ? -1 : 1;
  }
  return 0;
}

function ChangelogTimeline({ entries, emptyText, currentVersion, topRightSlot }) {
  const list = Array.isArray(entries) ? entries : [];
  if (!list.length) {
    return <div className="about-version-history-modal__empty">{emptyText}</div>;
  }
  return (
    <ul className="about-version-history-modal__entries">
      {list.map((entry, idx) => {
        // currentVersion 仅 web/server tab 提供（语义为"上次 tag 的版本"）；
        // 该条目版本 > currentVersion → 处于"未打 tag"的迭代中状态，标注 (迭代中)。
        // desktop/cli/core 不提供 currentVersion，永远不显示该标注（它们的 version 始终跟 tag 同步）。
        const isUnreleased =
          currentVersion && entry?.version
            ? compareSemver(entry.version, currentVersion) > 0
            : false;
        // topRightSlot 只挂在第一条（顶部最新版本）的 entry-head 右侧——比如
        // server tab 的"热重载服务器"按钮就借此跟版本号/日期同行右对齐。
        return (
          <li key={entry.version} className="about-version-history-modal__entry">
            <div className="about-version-history-modal__entry-head">
              <span className="about-version-history-modal__entry-version">
                {entry.version}
                {isUnreleased ? (
                  <span className="about-version-history-modal__entry-unreleased">（迭代中）</span>
                ) : null}
              </span>
              <span className="about-version-history-modal__entry-date">{entry.date || ''}</span>
              {idx === 0 && topRightSlot ? (
                <span className="about-version-history-modal__entry-top-right">{topRightSlot}</span>
              ) : null}
            </div>
            <ul className="about-version-history-modal__entry-changes">
              {(entry.changes || []).map((c, i) => (
                <li key={i}>{c}</li>
              ))}
            </ul>
          </li>
        );
      })}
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
 *   emptyText?: string,         // 自定义空状态文案（覆盖默认"暂无更新记录"）
 *   note?: React.ReactNode,     // 列表上方附加说明（例如"Mobile v0.x.y · 暂无 changelog"）
 *   currentVersion?: string,    // 仅 web/server 等"changelog 可领先 tag"的端提供：上次 tag 的版本号；
 *                               // 大于此值的 entries 会被标注为"（迭代中）"
 *   topRightSlot?: React.ReactNode,  // 顶条 entry-head 右侧的可选挂载点（例：server tab 的"热重载服务器"按钮）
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
                  currentVersion={active.currentVersion}
                  topRightSlot={active.topRightSlot}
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
