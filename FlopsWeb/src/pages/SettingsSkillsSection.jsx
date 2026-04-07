import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Search,
  Loader2,
  Package,
  Sparkles,
  X,
  ChevronLeft,
  Download,
  Monitor,
  ChevronDown,
  ChevronUp,
} from 'lucide-react';

const API_SEARCH = '/api/skill-registry/search';
const API_HOT = '/api/skill-registry/hot';
const API_DETAIL = '/api/skill-registry/detail';
const API_INSTALL = '/api/skill-registry/install-to-executor';
const API_DEVICES = '/api/local_executor/devices';

const SORT_OPTIONS = [
  { value: 'trending', label: '趋势' },
  { value: 'newest', label: '最新' },
  { value: 'downloads', label: '下载' },
  { value: 'rating', label: '评分' },
  { value: 'installs', label: '近期安装' },
  { value: 'installsAllTime', label: '总安装' },
];

function pickSlugFromHotItem(item) {
  if (!item || typeof item !== 'object') return '';
  return String(item.slug || item.skill_slug || item.skillSlug || '').trim();
}

function pickSlugFromSearchEntry(entry) {
  if (!entry || typeof entry !== 'object') return '';
  return String(entry.slug || entry.skill_slug || entry.skillSlug || '').trim();
}

/** @param {unknown} raw */
function normalizeWorkspaceSkills(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const slug = String(item.skill_slug ?? '').trim();
    if (!slug) continue;
    out.push({
      skill_slug: slug,
      skill_md_relative: String(item.skill_md_relative ?? '').trim(),
      description: String(item.description ?? '').trim(),
    });
  }
  out.sort((a, b) => a.skill_slug.localeCompare(b.skill_slug, 'en'));
  return out;
}

function parseDetailPayload(data) {
  if (!data || typeof data !== 'object') return null;
  const skill = data.skill;
  const slug = String(data.skill_slug || skill?.slug || '').trim();
  if (!slug) return null;
  const title =
    (skill && typeof skill === 'object' && (skill.displayName || skill.name)) || slug;
  const subtitle =
    (skill && typeof skill === 'object' && (skill.summary || skill.description)) || '';
  const ver =
    skill && typeof skill === 'object' && skill.latestVersion && typeof skill.latestVersion === 'object'
      ? String(skill.latestVersion.version || '').trim()
      : '';
  return { slug, title: String(title), subtitle: String(subtitle), version: ver, skill, versions: data.versions };
}

export default function SettingsSkillsSection({ getAuthHeaders }) {
  const [registry] = useState('clawhub');
  const [clawhubSite, setClawhubSite] = useState('');
  const [advancedOpen, setAdvancedOpen] = useState(false);

  const [hotSort, setHotSort] = useState('trending');
  /** 非搜索态：已安装 vs 发现（热榜排序） */
  const [mainTab, setMainTab] = useState('discover');
  const [discoverLimit] = useState(12);
  const [hotLoading, setHotLoading] = useState(false);
  const [hotErr, setHotErr] = useState(null);
  const [hotItems, setHotItems] = useState([]);

  const [searchQ, setSearchQ] = useState('');
  const [searchActive, setSearchActive] = useState(false);
  const [lastSearchLabel, setLastSearchLabel] = useState('');
  const [searchLoading, setSearchLoading] = useState(false);
  const [searchErr, setSearchErr] = useState(null);
  const [searchResults, setSearchResults] = useState([]);

  const [detailOpen, setDetailOpen] = useState(false);
  const [detailSlug, setDetailSlug] = useState('');
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailErr, setDetailErr] = useState(null);
  const [detailRaw, setDetailRaw] = useState(null);
  const [includeVersions, setIncludeVersions] = useState(false);
  const [detailJsonOpen, setDetailJsonOpen] = useState(false);

  const [devices, setDevices] = useState([]);
  const [executorId, setExecutorId] = useState('');
  const [installLoading, setInstallLoading] = useState(false);
  const [installMsg, setInstallMsg] = useState(null);

  const loadDevices = useCallback(async () => {
    try {
      const r = await fetch(API_DEVICES, { headers: getAuthHeaders() });
      if (!r.ok) return;
      const d = await r.json();
      const list = Array.isArray(d?.devices) ? d.devices : [];
      setDevices(list);
      const online = list.filter((x) => x?.online);
      setExecutorId((prev) => {
        if (String(prev || '').trim()) return prev;
        if (online.length === 1) return String(online[0].device_id || '');
        return prev;
      });
    } catch {
      /* ignore */
    }
  }, [getAuthHeaders]);

  useEffect(() => {
    void loadDevices();
  }, [loadDevices]);

  const siteQs = () => {
    const s = clawhubSite.trim();
    return s ? `&clawhub_site=${encodeURIComponent(s)}` : '';
  };

  const loadHot = useCallback(async () => {
    setHotErr(null);
    setHotLoading(true);
    try {
      const u = `${API_HOT}?registry=${encodeURIComponent(registry)}&sort=${encodeURIComponent(hotSort)}&limit=${discoverLimit}${siteQs()}`;
      const r = await fetch(u, { headers: getAuthHeaders() });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      }
      if (!data.success) {
        throw new Error(data.error || '请求失败');
      }
      setHotItems(Array.isArray(data.items) ? data.items : []);
    } catch (e) {
      setHotErr(e?.message || String(e));
      setHotItems([]);
    } finally {
      setHotLoading(false);
    }
  }, [getAuthHeaders, registry, hotSort, discoverLimit, clawhubSite]);

  useEffect(() => {
    if (!searchActive && mainTab === 'discover') void loadHot();
  }, [loadHot, searchActive, mainTab]);

  const fetchDetailForSlug = useCallback(
    async (slug, versionsIncluded) => {
      const s = String(slug || '').trim();
      if (!s) return;
      setDetailErr(null);
      setDetailLoading(true);
      setDetailRaw(null);
      try {
        const iv = versionsIncluded ? 'true' : 'false';
        const siteParam = clawhubSite.trim() ? `&clawhub_site=${encodeURIComponent(clawhubSite.trim())}` : '';
        const u = `${API_DETAIL}?registry=${encodeURIComponent(registry)}&skill_slug=${encodeURIComponent(s)}&include_versions=${iv}${siteParam}`;
        const r = await fetch(u, { headers: getAuthHeaders() });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) {
          throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
        }
        if (!data.success) {
          throw new Error(data.error || '请求失败');
        }
        setDetailRaw(data);
      } catch (e) {
        setDetailErr(e?.message || String(e));
      } finally {
        setDetailLoading(false);
      }
    },
    [getAuthHeaders, registry, clawhubSite],
  );

  const runSearch = async () => {
    const q = searchQ.trim();
    if (!q) {
      setSearchErr('请输入搜索内容');
      return;
    }
    setSearchErr(null);
    setSearchLoading(true);
    setSearchActive(true);
    setLastSearchLabel(q);
    try {
      const u = `${API_SEARCH}?registry=${encodeURIComponent(registry)}&q=${encodeURIComponent(q)}&limit=30${siteQs()}`;
      const r = await fetch(u, { headers: getAuthHeaders() });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      }
      if (!data.success) {
        throw new Error(data.error || '请求失败');
      }
      setSearchResults(Array.isArray(data.results) ? data.results : []);
    } catch (e) {
      setSearchErr(e?.message || String(e));
      setSearchResults([]);
    } finally {
      setSearchLoading(false);
    }
  };

  const leaveSearchMode = () => {
    setSearchActive(false);
    setSearchResults([]);
    setSearchErr(null);
    setLastSearchLabel('');
  };

  const openDetail = (slug) => {
    const s = String(slug || '').trim();
    if (!s) return;
    setDetailSlug(s);
    setDetailOpen(true);
    setInstallMsg(null);
    setDetailJsonOpen(false);
    void fetchDetailForSlug(s, includeVersions);
  };

  const doInstall = async () => {
    setInstallMsg(null);
    const slug = detailSlug.trim();
    if (!slug) {
      setInstallMsg({ ok: false, text: '请先选择技能' });
      return;
    }
    const ex = executorId.trim();
    if (!ex) {
      setInstallMsg({ ok: false, text: '请选择在线执行端' });
      return;
    }
    setInstallLoading(true);
    try {
      const body = {
        executor_id: ex,
        registry,
        skill_slug: slug,
      };
      if (clawhubSite.trim()) body.clawhub_site = clawhubSite.trim();
      const r = await fetch(API_INSTALL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      }
      setInstallMsg({ ok: true, text: '安装已提交，执行端将下载并解压到 .flops/skills/（默认；仍兼容 skills/）。' });
      void loadDevices();
    } catch (e) {
      setInstallMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setInstallLoading(false);
    }
  };

  const onlineDevices = devices.filter((d) => d?.online);

  const installedEntries = useMemo(() => {
    const out = [];
    for (const d of devices) {
      const ws = normalizeWorkspaceSkills(d.workspace_skills);
      const dname = String(d.device_name || d.device_id || '').trim() || '设备';
      const did = String(d.device_id || '').trim();
      for (const sk of ws) {
        out.push({
          ...sk,
          _device_name: dname,
          _device_id: did,
          _online: Boolean(d.online),
        });
      }
    }
    out.sort((a, b) => a.skill_slug.localeCompare(b.skill_slug, 'en'));
    return out;
  }, [devices]);

  const detailParsed = useMemo(() => parseDetailPayload(detailRaw), [detailRaw]);

  const closeDetail = () => {
    setDetailOpen(false);
    setDetailErr(null);
    setDetailRaw(null);
    setDetailJsonOpen(false);
  };

  return (
    <div className="skills-hub">
      <header className="skills-hub-hero">
        <div className="skills-hub-hero-icon" aria-hidden>
          <Sparkles size={22} strokeWidth={1.75} />
        </div>
        <div className="skills-hub-hero-text">
          <h2 className="skills-hub-title">技能目录</h2>
          <p className="skills-hub-lead">
            从 ClawHub 发现技能、语义搜索，并在已连接的电脑上安装到工作区 <code>.flops/skills/</code>（默认；仍兼容 <code>skills/</code>）。对话里激活技能仍须在聊天中打开「Skills」工具包后操作。
          </p>
        </div>
      </header>

      <div className="skills-hub-search-wrap">
        <div className="skills-hub-search-bar">
          <Search className="skills-hub-search-icon" size={18} aria-hidden />
          <input
            type="search"
            className="skills-hub-search-input"
            value={searchQ}
            onChange={(e) => setSearchQ(e.target.value)}
            placeholder="用一句话描述你想做的事，例如：整理 PDF、写 pytest、对接 Notion…"
            onKeyDown={(e) => {
              if (e.key === 'Enter') void runSearch();
            }}
            enterKeyHint="search"
          />
          <button
            type="button"
            className="skills-hub-search-btn"
            onClick={() => void runSearch()}
            disabled={searchLoading}
          >
            {searchLoading ? <Loader2 className="skills-hub-spin" size={18} /> : '搜索'}
          </button>
        </div>
        {searchActive ? (
          <button type="button" className="skills-hub-back-discover" onClick={leaveSearchMode}>
            <ChevronLeft size={16} />
            返回发现
          </button>
        ) : null}
      </div>

      <button
        type="button"
        className="skills-hub-advanced-toggle"
        onClick={() => setAdvancedOpen((v) => !v)}
        aria-expanded={advancedOpen}
      >
        {advancedOpen ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
        高级：自定义 ClawHub 站点
      </button>
      {advancedOpen ? (
        <div className="skills-hub-advanced-panel">
          <label className="skills-hub-field">
            <span>clawhub_site（可选）</span>
            <input
              type="text"
              value={clawhubSite}
              onChange={(e) => setClawhubSite(e.target.value)}
              placeholder="默认 https://clawhub.ai"
            />
          </label>
        </div>
      ) : null}

      {!searchActive ? (
        <section className="skills-hub-section">
          <div className="skills-hub-section-head">
            <h3 className="skills-hub-section-title">
              {mainTab === 'installed' ? (
                <>
                  <Package size={18} strokeWidth={1.75} aria-hidden />
                  已安装
                </>
              ) : (
                <>
                  <Sparkles size={18} strokeWidth={1.75} aria-hidden />
                  发现
                </>
              )}
            </h3>
            {mainTab === 'installed' ? (
              <button type="button" className="skills-hub-text-btn" onClick={() => void loadDevices()}>
                刷新
              </button>
            ) : null}
          </div>
          <div className="skills-hub-sort-chips" role="tablist" aria-label="浏览方式与排序">
            <button
              type="button"
              role="tab"
              aria-selected={mainTab === 'installed'}
              className={`skills-hub-chip ${mainTab === 'installed' ? 'is-active' : ''}`}
              onClick={() => setMainTab('installed')}
            >
              已安装
            </button>
            {SORT_OPTIONS.map((o) => (
              <button
                key={o.value}
                type="button"
                role="tab"
                aria-selected={mainTab === 'discover' && hotSort === o.value}
                className={`skills-hub-chip ${mainTab === 'discover' && hotSort === o.value ? 'is-active' : ''}`}
                onClick={() => {
                  setMainTab('discover');
                  setHotSort(o.value);
                }}
              >
                {o.label}
              </button>
            ))}
          </div>
          {mainTab === 'installed' ? (
            <>
              <p className="skills-hub-section-desc">
                数据来自各执行端上报的 workspace_skills（本机扫描 <code>.flops/skills/</code> 与 <code>skills/</code>）；离线设备显示为上次同步。
              </p>
              {installedEntries.length === 0 ? (
                <div className="skills-hub-empty skills-hub-empty--soft">
                  暂无已记录技能。请保持 Flops 桌面执行端在线，或切换到「发现」与顶部搜索后安装。
                </div>
              ) : (
                <div className="skills-hub-card-grid skills-hub-card-grid--installed">
                  {installedEntries.map((en) => (
                    <button
                      key={`${en._device_id}-${en.skill_slug}`}
                      type="button"
                      className="skills-hub-card skills-hub-card--installed"
                      onClick={() => void openDetail(en.skill_slug)}
                    >
                      <span className="skills-hub-card-slug">{en.skill_slug}</span>
                      {en.description ? (
                        <span className="skills-hub-card-desc">{en.description.slice(0, 120)}</span>
                      ) : null}
                      <span className="skills-hub-card-device">
                        <Monitor size={12} aria-hidden />
                        {en._device_name}
                        {en._online ? '' : ' · 离线'}
                      </span>
                    </button>
                  ))}
                </div>
              )}
            </>
          ) : (
            <>
              {hotErr ? <div className="skills-hub-banner skills-hub-banner--error">{hotErr}</div> : null}
              {hotLoading && hotItems.length === 0 ? (
                <div className="skills-hub-skeleton-grid">
                  {Array.from({ length: 8 }).map((_, i) => (
                    <div key={i} className="skills-hub-skeleton-card" />
                  ))}
                </div>
              ) : hotItems.length === 0 ? (
                <div className="skills-hub-empty skills-hub-empty--soft">
                  当前排序下暂无条目。可切换上方排序，或使用顶部语义搜索。
                </div>
              ) : (
                <div className="skills-hub-card-grid">
                  {hotItems.map((it) => {
                    const slug = pickSlugFromHotItem(it);
                    const ver = it?.latestVersion?.version ?? '';
                    const sum = String(it?.summary ?? '').trim();
                    return (
                      <button
                        key={`${slug}-${it?.updatedAt ?? ''}`}
                        type="button"
                        className="skills-hub-card"
                        onClick={() => void openDetail(slug)}
                      >
                        <span className="skills-hub-card-slug">{slug}</span>
                        {ver ? <span className="skills-hub-card-ver">v{ver}</span> : null}
                        {sum ? <span className="skills-hub-card-desc">{sum.slice(0, 140)}</span> : null}
                      </button>
                    );
                  })}
                </div>
              )}
            </>
          )}
        </section>
      ) : (
        <section className="skills-hub-section">
          <div className="skills-hub-section-head">
            <h3 className="skills-hub-section-title">
              <Search size={18} strokeWidth={1.75} aria-hidden />
              搜索结果
              {lastSearchLabel ? (
                <span className="skills-hub-search-kw">「{lastSearchLabel}」</span>
              ) : null}
            </h3>
          </div>
          {searchErr ? <div className="skills-hub-banner skills-hub-banner--error">{searchErr}</div> : null}
          {searchLoading ? (
            <div className="skills-hub-inline-loading">
              <Loader2 className="skills-hub-spin" size={20} />
              正在搜索…
            </div>
          ) : searchResults.length === 0 && !searchErr ? (
            <div className="skills-hub-empty skills-hub-empty--soft">没有找到匹配的技能，换个描述试试。</div>
          ) : (
            <div className="skills-hub-card-grid">
              {searchResults.map((en, idx) => {
                const slug = pickSlugFromSearchEntry(en);
                const name = en?.displayName || slug;
                const sc = typeof en?.score === 'number' ? en.score.toFixed(3) : '';
                return (
                  <button
                    key={`${slug}-${idx}`}
                    type="button"
                    className="skills-hub-card"
                    onClick={() => void openDetail(slug)}
                  >
                    <span className="skills-hub-card-slug">{slug}</span>
                    {name !== slug ? <span className="skills-hub-card-name">{name}</span> : null}
                    {sc ? <span className="skills-hub-card-score">相关度 {sc}</span> : null}
                  </button>
                );
              })}
            </div>
          )}
        </section>
      )}

      {detailOpen ? (
        <div
          className="skills-hub-modal-root"
          role="presentation"
          onClick={(e) => {
            if (e.target === e.currentTarget) closeDetail();
          }}
        >
          <div
            className="skills-hub-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="skills-hub-detail-title"
          >
            <div className="skills-hub-modal-head">
              <h3 id="skills-hub-detail-title" className="skills-hub-modal-title">
                {detailLoading ? '加载中…' : detailParsed?.title || detailSlug || '技能详情'}
              </h3>
              <button type="button" className="skills-hub-modal-close" onClick={closeDetail} aria-label="关闭">
                <X size={20} />
              </button>
            </div>
            <div className="skills-hub-modal-body">
              {detailLoading ? (
                <div className="skills-hub-inline-loading">
                  <Loader2 className="skills-hub-spin" size={22} />
                  拉取详情…
                </div>
              ) : null}
              {detailErr ? <div className="skills-hub-banner skills-hub-banner--error">{detailErr}</div> : null}
              {!detailLoading && detailParsed ? (
                <>
                  <p className="skills-hub-detail-slug">slug：<code>{detailParsed.slug}</code></p>
                  {detailParsed.version ? (
                    <p className="skills-hub-detail-meta">最新版本：<strong>{detailParsed.version}</strong></p>
                  ) : null}
                  {detailParsed.subtitle ? (
                    <p className="skills-hub-detail-summary">{detailParsed.subtitle}</p>
                  ) : null}

                  <label className="skills-hub-check">
                    <input
                      type="checkbox"
                      checked={includeVersions}
                      onChange={(e) => {
                        const c = e.target.checked;
                        setIncludeVersions(c);
                        if (detailSlug.trim()) void fetchDetailForSlug(detailSlug, c);
                      }}
                    />
                    <span>附带版本列表（首页）</span>
                  </label>

                  <div className="skills-hub-install-block">
                    <div className="skills-hub-install-row">
                      <label className="skills-hub-field skills-hub-field--grow">
                        <span>安装到执行端</span>
                        <select value={executorId} onChange={(e) => setExecutorId(e.target.value)}>
                          <option value="">选择在线设备</option>
                          {onlineDevices.map((d) => (
                            <option key={d.device_id} value={d.device_id}>
                              {(d.device_name || d.device_id) +
                                (d.workspace_root ? ` — ${d.workspace_root}` : '')}
                            </option>
                          ))}
                        </select>
                      </label>
                      <button
                        type="button"
                        className="skills-hub-primary-btn"
                        onClick={() => void doInstall()}
                        disabled={installLoading || !detailSlug.trim()}
                      >
                        {installLoading ? (
                          <>
                            <Loader2 className="skills-hub-spin" size={16} />
                            安装中…
                          </>
                        ) : (
                          <>
                            <Download size={16} />
                            安装此技能
                          </>
                        )}
                      </button>
                    </div>
                    {installMsg ? (
                      <p className={installMsg.ok ? 'skills-hub-install-ok' : 'skills-hub-banner skills-hub-banner--error'}>
                        {installMsg.text}
                      </p>
                    ) : null}
                    <p className="skills-hub-install-hint">
                      需要执行端具备安装能力并保持在线。多设备时请在此选择目标机。
                    </p>
                  </div>

                  {Array.isArray(detailRaw?.versions) && detailRaw.versions.length > 0 ? (
                    <details className="skills-hub-versions">
                      <summary>版本列表（{detailRaw.versions.length}）</summary>
                      <ul className="skills-hub-versions-list">
                        {detailRaw.versions.slice(0, 40).map((v, i) => (
                          <li key={i}>
                            <code>{String(v?.version ?? v?.id ?? i)}</code>
                            {v?.createdAt ? (
                              <span className="skills-hub-muted"> · {String(v.createdAt)}</span>
                            ) : null}
                          </li>
                        ))}
                      </ul>
                    </details>
                  ) : null}

                  <button
                    type="button"
                    className="skills-hub-text-btn skills-hub-json-toggle"
                    onClick={() => setDetailJsonOpen((v) => !v)}
                  >
                    {detailJsonOpen ? '隐藏' : '查看'}原始 JSON
                  </button>
                  {detailJsonOpen ? (
                    <pre className="skills-hub-json" tabIndex={0}>
                      {JSON.stringify(detailRaw, null, 2)}
                    </pre>
                  ) : null}
                </>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
