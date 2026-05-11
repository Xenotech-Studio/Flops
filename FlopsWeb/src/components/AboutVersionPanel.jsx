import { useEffect, useMemo, useState } from 'react';
// FlopsWeb 顶层 changelog.json：与 vite.config.js / package.json 一起，跟前端代码（src/）保持一层目录区分
import webChangelog from '../../changelog.json';
import AboutVersionHistoryModal from './AboutVersionHistoryModal.jsx';
import ServerHotReloadAction from './ServerHotReloadAction.jsx';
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

/** 一行 bullet 的硬上限（总数）；超过时优先从尾部砍「所基于版本」的内容（见 mergeChanges） */
const MAX_VISIBLE_CHANGES = 5;

/** 把领先的新版本与所基于版本的 changes 合并展示，先新后旧，整体截断到 MAX_VISIBLE_CHANGES。
 * 每条带 isNew 标记，用来在 UI 里把 bullet 区分为「+」（新增）/「•」（已发布基线）。
 * 因为新版本永远在前、合并后整体 slice(0, 5)，溢出时被砍掉的总是「所基于版本」尾部的旧条目，
 * 跟 feedback_changelog_brevity 里「单版本 ≤5 条」的硬上限协同。 */
function mergeChanges(newEntry, baseEntry) {
  const wrap = (arr, isNew) =>
    (Array.isArray(arr) ? arr : []).map((t) => ({ text: t, isNew }));
  return [...wrap(newEntry?.changes, true), ...wrap(baseEntry?.changes, false)].slice(
    0,
    MAX_VISIBLE_CHANGES,
  );
}

/** SVG bullet marker：圆点 / 加号共用同一 viewBox，几何中心同点位、视觉面积相近。
 * 用 SVG 而不是 `•` / `+` 字符是因为字符的视觉中心受字体度量影响、跨字号难对齐到行中央；
 * SVG 在固定 12×12 的 box 里画出来，行内通过 `align-items: center` 与文字行高居中对齐，位置零飘动。 */
function ChangeMarker({ isNew }) {
  if (isNew) {
    // 加号：短粗款——两条 5px 长的线、stroke=2.2，视觉上更接近圆点的份量；过长过细会显得纤弱
    return (
      <svg
        className="about-version-panel__entry-change-marker"
        width="12"
        height="12"
        viewBox="0 0 12 12"
        aria-hidden
        focusable="false"
      >
        <line x1="6" y1="4" x2="6" y2="8" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" />
        <line x1="4" y1="6" x2="8" y2="6" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" />
      </svg>
    );
  }
  // 圆点：r=2.2 → 直径 4.4，面积 ≈15px²，与加号两条 7×1.6 线视觉份量接近
  return (
    <svg
      className="about-version-panel__entry-change-marker"
      width="12"
      height="12"
      viewBox="0 0 12 12"
      aria-hidden
      focusable="false"
    >
      <circle cx="6" cy="6" r="2.2" fill="currentColor" />
    </svg>
  );
}

/** 仅显示最新 1 条 changelog 条目（紧凑版）；条目末尾跟一颗 "查看历史版本 ›" link button。
 * `ahead`：当 changelog 顶条还没打 tag 时为 true，版本号尾部追加 "+" 并把基础版本的 bullet 也合进来。
 * `label`：与版本号合并成同一行的段落标签（例如 "网页端" "服务器端"）。
 * `currentVersion`：上次 tag 的版本号；领先态下显示 `${currentVersion} +`，与头部 `Web v… +` 保持一致语义
 *   （加号永远贴在 tag 版本上，表示"该 tag 之后又有未打 tag 的进展"）。 */
function LatestEntry({ entries, emptyText, onViewHistory, ahead, label, currentVersion }) {
  const list = Array.isArray(entries) ? entries : [];
  const latest = list[0] || null;
  if (!latest) {
    return (
      <div className="about-version-panel__entry">
        {label ? (
          <div className="about-version-panel__entry-head">
            <span className="about-version-panel__entry-label">{label}</span>
          </div>
        ) : null}
        <div className="about-version-panel__empty">{emptyText}</div>
      </div>
    );
  }
  const baseEntry = ahead && list.length > 1 ? list[1] : null;
  // 统一形态：每条 { text, isNew }，方便后续给新增条目换 bullet 为「+」
  const visibleChanges = ahead
    ? mergeChanges(latest, baseEntry)
    : (Array.isArray(latest.changes) ? latest.changes : [])
        .slice(0, MAX_VISIBLE_CHANGES)
        .map((t) => ({ text: t, isNew: false }));
  // 领先态：版本号渲染 tag（currentVersion）而非 changelog 顶条；与面板顶部 `Web v… +` 一致。
  // 缺 currentVersion 时退回 latest.version，避免显示空字符串。
  const displayVersion = ahead && currentVersion ? currentVersion : latest.version;
  return (
    <div className="about-version-panel__entry">
      <div className="about-version-panel__entry-head">
        {label ? <span className="about-version-panel__entry-label">{label}</span> : null}
        <span
          className="about-version-panel__entry-version"
          title={
            ahead
              ? `当前 tag：v${currentVersion || '?'}；changelog 顶条已是 v${latest.version}（未打 tag）`
              : undefined
          }
        >
          {displayVersion}{ahead ? ' +' : ''}
        </span>
        <span className="about-version-panel__entry-date">{latest.date || ''}</span>
      </div>
      <ul className="about-version-panel__entry-changes">
        {visibleChanges.map((c, i) => (
          <li key={i}>
            <ChangeMarker isNew={c.isNew} />
            <span
              className="about-version-panel__entry-change-text"
              title={typeof c.text === 'string' ? c.text : undefined}
            >
              {c.text}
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
      { id: 'web', label: '网页端', entries: webChangelog, currentVersion: WEB_VERSION },
      {
        id: 'server',
        label: '服务器端',
        entries: serverEntries,
        loading: serverLoading,
        error: serverError,
        currentVersion: serverInfo?.server_version || '',
        // 仅超管渲染（组件内部判定 ADMIN_USER_IDS，非超管自动 null）。
        // variant=link 让按钮跟版本号同行右对齐时不喧宾夺主。
        topRightSlot: <ServerHotReloadAction variant="link" />,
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
              Web v{WEB_VERSION}{webAhead ? ' +' : ''}
            </span>
            <span aria-hidden>·</span>
            <span title={serverAhead ? `当前 tag：v${serverInfo?.server_version}；changelog 顶条已是 v${serverEntries[0]?.version}（未打 tag）` : undefined}>
              Server v{serverInfo?.server_version || (serverLoading ? '…' : '?')}{serverAhead ? ' +' : ''}
            </span>
          </div>
        </div>
      </header>

      <section className="about-version-panel__section">
        <LatestEntry
          label="网页端"
          entries={webChangelog}
          emptyText="暂无更新记录"
          onViewHistory={() => openHistory('web')}
          ahead={webAhead}
          currentVersion={WEB_VERSION}
        />
      </section>

      <section className="about-version-panel__section">
        {serverError ? (
          <div className="about-version-panel__error">读取服务器版本失败：{serverError}</div>
        ) : (
          <LatestEntry
            label="服务器端"
            entries={serverEntries}
            emptyText={serverLoading ? '加载中…' : '暂无更新记录'}
            onViewHistory={() => openHistory('server')}
            ahead={serverAhead}
            currentVersion={serverInfo?.server_version || ''}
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
