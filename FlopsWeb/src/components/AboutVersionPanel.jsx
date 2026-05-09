import { useEffect, useMemo, useState } from 'react';
// FlopsWeb 顶层 changelog.json：与 vite.config.js / package.json 一起，跟前端代码（src/）保持一层目录区分
import webChangelog from '../../changelog.json';
import AboutVersionHistoryModal from './AboutVersionHistoryModal.jsx';
import './AboutVersionPanel.css';

/* vite 在 vite.config.js 通过 define: { __WEB_VERSION__: ... } 注入；运行时直接读字符串。 */
const WEB_VERSION = (() => {
  try {
    // eslint-disable-next-line no-undef
    return typeof __WEB_VERSION__ === 'string' ? __WEB_VERSION__ : 'dev';
  } catch {
    return 'dev';
  }
})();

/**
 * Web/Server 的版本号始终是上次 tag 的版本（version.txt / package.json#version），
 * 但 changelog 可以领先打 tag——commit 之后随时更新，留待下次 tag 一并 bump。
 *
 * 这个 helper 判断「changelog 头条版本 > 当前 version」，是的话面板里在版本号后面加 `+`，
 * 表示「v0.1.0 之后又有未打 tag 的进展」。语义类似 git describe 的 `v0.1.0+N`，但不暴露 N 本身。
 *
 * 比较是分量整数比较；非数字段当作 0；空串/缺失视为 -∞，永远小于任何具体版本号。
 */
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

function isChangelogAhead(entries, currentVersion) {
  const top = Array.isArray(entries) && entries.length > 0 ? entries[0] : null;
  if (!top || !top.version) return false;
  return compareSemver(top.version, currentVersion) > 0;
}

/** 仅显示最新 1 条 changelog 条目（紧凑版）；条目末尾跟一颗「查看历史版本 ›」link button */
function LatestEntry({ entries, emptyText, onViewHistory }) {
  const latest = Array.isArray(entries) && entries.length > 0 ? entries[0] : null;
  if (!latest) {
    return <div className="about-version-panel__empty">{emptyText}</div>;
  }
  return (
    <div className="about-version-panel__entry">
      <div className="about-version-panel__entry-head">
        <span className="about-version-panel__entry-version">{latest.version}</span>
        <span className="about-version-panel__entry-date">{latest.date || ''}</span>
      </div>
      <ul className="about-version-panel__entry-changes">
        {(latest.changes || []).map((c, i) => (
          <li key={i}>
            <span
              className="about-version-panel__entry-change-text"
              title={typeof c === 'string' ? c : undefined}
            >
              {c}
            </span>
          </li>
        ))}
      </ul>
      {typeof onViewHistory === 'function' ? (
        <div className="about-version-panel__entry-foot">
          <button
            type="button"
            className="about-version-panel__history-link"
            onClick={onViewHistory}
          >
            查看历史版本
            <span className="about-version-panel__history-link-chevron" aria-hidden>›</span>
          </button>
        </div>
      ) : null}
    </div>
  );
}

/** 设置 → 关于 标签页内容：展示 web/server 当前版本号 + 最新 1 条更新；按钮打开完整历史 modal */
export default function AboutVersionPanel() {
  const [serverInfo, setServerInfo] = useState(null);
  const [serverLoading, setServerLoading] = useState(false);
  const [serverError, setServerError] = useState('');

  // 桌面 / 命令行 / Core 的版本与 changelog 来自 /api/about/components（聚合 desktop/cli/core 的 Redis 发行表，与管理员后台同源）
  const [components, setComponents] = useState(null);
  const [componentsLoading, setComponentsLoading] = useState(false);
  const [componentsError, setComponentsError] = useState('');

  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyTab, setHistoryTab] = useState('web');

  const openHistory = (which) => {
    setHistoryTab(which || 'web');
    setHistoryOpen(true);
  };

  useEffect(() => {
    let cancelled = false;
    setServerLoading(true);
    setServerError('');
    setComponentsLoading(true);
    setComponentsError('');
    const p1 = fetch('/api/server-info')
      .then(async (r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then((d) => {
        if (!cancelled) setServerInfo(d);
      })
      .catch((e) => {
        if (!cancelled) setServerError(e?.message || String(e));
      })
      .finally(() => {
        if (!cancelled) setServerLoading(false);
      });
    const p2 = fetch('/api/about/components')
      .then(async (r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then((d) => {
        if (!cancelled) setComponents(d);
      })
      .catch((e) => {
        if (!cancelled) setComponentsError(e?.message || String(e));
      })
      .finally(() => {
        if (!cancelled) setComponentsLoading(false);
      });
    // 仅用作清理保护，无需等结果
    void p1;
    void p2;
    return () => {
      cancelled = true;
    };
  }, []);

  const serverEntries = useMemo(
    () => (Array.isArray(serverInfo?.changelog) ? serverInfo.changelog : []),
    [serverInfo],
  );

  const desktopInfo = components?.desktop || null;
  const cliInfo = components?.cli || null;
  const coreInfo = components?.core || null;

  const webAhead = useMemo(() => isChangelogAhead(webChangelog, WEB_VERSION), []);
  const serverAhead = useMemo(
    () => isChangelogAhead(serverEntries, serverInfo?.server_version),
    [serverEntries, serverInfo],
  );

  const tabs = useMemo(
    () => [
      { id: 'web', label: '网页端', entries: webChangelog },
      {
        id: 'server',
        label: '服务器端',
        entries: serverEntries,
        loading: serverLoading,
        error: serverError,
      },
      {
        id: 'desktop',
        label: '桌面端',
        entries: Array.isArray(desktopInfo?.changelog) ? desktopInfo.changelog : [],
        loading: componentsLoading,
        error: componentsError,
        note: desktopInfo?.latest_version
          ? `当前发布版本：Desktop v${desktopInfo.latest_version}`
          : null,
      },
      {
        id: 'cli',
        label: '命令行',
        entries: Array.isArray(cliInfo?.changelog) ? cliInfo.changelog : [],
        loading: componentsLoading,
        error: componentsError,
        note: cliInfo?.latest_version ? `当前发布版本：CLI v${cliInfo.latest_version}` : null,
      },
      {
        id: 'core',
        label: 'Core',
        entries: Array.isArray(coreInfo?.changelog) ? coreInfo.changelog : [],
        loading: componentsLoading,
        error: componentsError,
        note: coreInfo?.latest_version ? `当前发布版本：Core v${coreInfo.latest_version}` : null,
      },
    ],
    [
      serverEntries,
      serverLoading,
      serverError,
      desktopInfo,
      cliInfo,
      coreInfo,
      componentsLoading,
      componentsError,
    ],
  );

  return (
    <div className="about-version-panel">
      <header className="about-version-panel__header">
        <img className="about-version-panel__logo" src="/favicon-128.png" alt="" draggable={false} />
        <div className="about-version-panel__title-block">
          <h3 className="about-version-panel__title">Flops</h3>
          <div className="about-version-panel__versions">
            <span title={webAhead ? `当前 tag：v${WEB_VERSION}；changelog 顶条已是 v${webChangelog?.[0]?.version}（未打 tag）` : undefined}>
              Web v{WEB_VERSION}{webAhead ? '+' : ''}
            </span>
            <span aria-hidden>·</span>
            <span title={serverAhead ? `当前 tag：v${serverInfo?.server_version}；changelog 顶条已是 v${serverEntries[0]?.version}（未打 tag）` : undefined}>
              Server v{serverInfo?.server_version || (serverLoading ? '…' : '?')}{serverAhead ? '+' : ''}
            </span>
          </div>
        </div>
      </header>

      <section className="about-version-panel__section">
        <h4 className="about-version-panel__section-title">网页端最新更新</h4>
        <LatestEntry
          entries={webChangelog}
          emptyText="暂无更新记录"
          onViewHistory={() => openHistory('web')}
        />
      </section>

      <section className="about-version-panel__section">
        <h4 className="about-version-panel__section-title">服务器端最新更新</h4>
        {serverError ? (
          <div className="about-version-panel__error">读取服务器版本失败：{serverError}</div>
        ) : (
          <LatestEntry
            entries={serverEntries}
            emptyText={serverLoading ? '加载中…' : '暂无更新记录'}
            onViewHistory={() => openHistory('server')}
          />
        )}
      </section>

      <AboutVersionHistoryModal
        open={historyOpen}
        onClose={() => setHistoryOpen(false)}
        initialTab={historyTab}
        tabs={tabs}
      />
    </div>
  );
}
