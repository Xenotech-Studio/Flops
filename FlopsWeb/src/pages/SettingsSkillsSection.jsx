import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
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
  Github,
  Trash2,
} from 'lucide-react';

const API_SEARCH = '/api/skill-registry/search';
const API_HOT = '/api/skill-registry/hot';
const API_DETAIL = '/api/skill-registry/detail';
const API_INSTALL = '/api/skill-registry/install-to-executor';
const API_UNINSTALL = '/api/skill-registry/uninstall-from-executor';
const API_DEVICES = '/api/local_executor/devices';

const SORT_OPTIONS = [
  { value: 'trending', label: '趋势' },
  { value: 'newest', label: '最新' },
  { value: 'downloads', label: '下载' },
  { value: 'rating', label: '评分' },
  { value: 'installs', label: '近期安装' },
  { value: 'installsAllTime', label: '总安装' },
];

/**
 * 与服务端 `registry` 参数一致；`disabled` 为 true 时仅展示占位，不可选。
 */
const SKILL_REGISTRY_OPTIONS = [
  { value: 'clawhub', label: 'ClawHub' },
  { value: 'skillhub', label: 'SkillHub', disabled: true, soonLabel: '敬请期待' },
];

function pickSlugFromHotItem(item) {
  if (!item || typeof item !== 'object') return '';
  return String(item.slug || item.skill_slug || item.skillSlug || '').trim();
}

function pickSlugFromSearchEntry(entry) {
  if (!entry || typeof entry !== 'object') return '';
  return String(entry.slug || entry.skill_slug || entry.skillSlug || '').trim();
}

/** @param {unknown} ss */
function formatSkillSourceLabel(ss) {
  if (!ss || typeof ss !== 'object') return { label: '未知来源', sub: '' };
  const src = String(ss.source || '').toLowerCase();
  if (src === 'github') {
    const u = String(ss.github?.url || '').trim();
    const ref = String(ss.github?.ref || '').trim();
    const sub = [u, ref ? `@${ref}` : ''].filter(Boolean).join(' ').trim();
    return { label: 'GitHub', sub };
  }
  if (src === 'clawhub') {
    const slug = String(ss.clawhub?.slug || '').trim();
    const ver = String(ss.clawhub?.version || '').trim();
    const parts = [slug ? `slug: ${slug}` : '', ver ? ver : ''].filter(Boolean);
    return { label: 'ClawHub', sub: parts.join(' · ') };
  }
  return { label: '未知来源', sub: '' };
}

/**
 * 从「已安装」进入且带有本机上下文时：仅当 flops-skill-source.json 标明 clawhub 才请求 ClawHub 详情。
 * GitHub、未知来源、缺少/无效 JSON 均不请求，避免 slug 与目录碰巧同名造成误判。
 */
function shouldFetchClawhubDetailForLocalContext(localCtx) {
  if (!localCtx || typeof localCtx !== 'object') return true;
  const src = String(localCtx.skill_source?.source || '').trim().toLowerCase();
  return src === 'clawhub';
}

/** @param {unknown} raw */
function normalizeWorkspaceSkills(raw) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const slug = String(item.skill_slug ?? '').trim();
    if (!slug) continue;
    const row = {
      skill_slug: slug,
      skill_md_relative: String(item.skill_md_relative ?? '').trim(),
      description: String(item.description ?? '').trim(),
    };
    const src = item.skill_source;
    if (src && typeof src === 'object' && !Array.isArray(src)) {
      row.skill_source = src;
    }
    out.push(row);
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
  const [registry, setRegistry] = useState('clawhub');
  const [registryMenuOpen, setRegistryMenuOpen] = useState(false);
  const registryMenuRef = useRef(null);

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
  /** 从「已安装」点进详情时带入：本机路径/设备/来源（与 ClawHub API 无关） */
  const [detailLocalContext, setDetailLocalContext] = useState(null);

  const [devices, setDevices] = useState([]);
  const [executorId, setExecutorId] = useState('');
  const [installLoading, setInstallLoading] = useState(false);
  const [installMsg, setInstallMsg] = useState(null);

  const [githubModalOpen, setGithubModalOpen] = useState(false);
  const [githubUrl, setGithubUrl] = useState('');
  const [githubRef, setGithubRef] = useState('');
  const [githubSkillSlug, setGithubSkillSlug] = useState('');
  const [githubOverwrite, setGithubOverwrite] = useState(false);

  const [installedActionMsg, setInstalledActionMsg] = useState(null);
  const [uninstallingKey, setUninstallingKey] = useState(null);
  const [githubInstallLoading, setGithubInstallLoading] = useState(false);
  const [githubInstallMsg, setGithubInstallMsg] = useState(null);
  const [githubModalAdvancedOpen, setGithubModalAdvancedOpen] = useState(false);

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

  useEffect(() => {
    if (!registryMenuOpen) return;
    const onDoc = (e) => {
      if (registryMenuRef.current && !registryMenuRef.current.contains(e.target)) {
        setRegistryMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', onDoc);
    return () => document.removeEventListener('mousedown', onDoc);
  }, [registryMenuOpen]);

  const loadHot = useCallback(async () => {
    setHotErr(null);
    setHotLoading(true);
    try {
      const u = `${API_HOT}?registry=${encodeURIComponent(registry)}&sort=${encodeURIComponent(hotSort)}&limit=${discoverLimit}`;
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
  }, [getAuthHeaders, registry, hotSort, discoverLimit]);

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
        const u = `${API_DETAIL}?registry=${encodeURIComponent(registry)}&skill_slug=${encodeURIComponent(s)}&include_versions=${iv}`;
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
    [getAuthHeaders, registry],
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
      const u = `${API_SEARCH}?registry=${encodeURIComponent(registry)}&q=${encodeURIComponent(q)}&limit=30`;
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

  const openDetail = (slug, localCtx = null) => {
    const s = String(slug || '').trim();
    if (!s) return;
    const ctx = localCtx && typeof localCtx === 'object' ? localCtx : null;
    setDetailSlug(s);
    setDetailLocalContext(ctx);
    setDetailOpen(true);
    setInstallMsg(null);
    setDetailJsonOpen(false);
    if (ctx && !shouldFetchClawhubDetailForLocalContext(ctx)) {
      setDetailLoading(false);
      setDetailErr(null);
      setDetailRaw(null);
      return;
    }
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
      const r = await fetch(API_INSTALL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      }
      if (data && data.ok === false) {
        throw new Error(data?.error || data?.detail || '安装失败');
      }
      setInstallMsg({ ok: true, text: '安装已提交，执行端将下载并解压到 .flops/skills/（默认；仍兼容 skills/）。' });
      void loadDevices();
    } catch (e) {
      setInstallMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setInstallLoading(false);
    }
  };

  const doGitHubInstall = async () => {
    setGithubInstallMsg(null);
    const gh = githubUrl.trim();
    if (!gh) {
      setGithubInstallMsg({ ok: false, text: '请填写 GitHub 仓库 HTTPS 链接（例如 https://github.com/owner/repo）' });
      return;
    }
    const ex = executorId.trim();
    if (!ex) {
      setGithubInstallMsg({ ok: false, text: '请选择在线执行端' });
      return;
    }
    setGithubInstallLoading(true);
    try {
      const body = { executor_id: ex, github_url: gh };
      if (githubRef.trim()) body.github_ref = githubRef.trim();
      if (githubSkillSlug.trim()) body.skill_slug = githubSkillSlug.trim();
      if (githubOverwrite) body.overwrite = true;
      const r = await fetch(API_INSTALL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      }
      if (data && data.ok === false) {
        throw new Error(data?.error || data?.detail || '安装失败');
      }
      setGithubInstallMsg({ ok: true, text: '安装成功' });
      void loadDevices();
    } catch (e) {
      setGithubInstallMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setGithubInstallLoading(false);
    }
  };

  const installedEntryKey = (en) =>
    `${en._device_id || ''}::${en.skill_slug || ''}::${en.skill_md_relative || ''}`;

  const doUninstall = async (en) => {
    const slug = String(en.skill_slug || '').trim();
    const did = String(en._device_id || '').trim();
    const mdRel = String(en.skill_md_relative || '').trim();
    if (!did) {
      setInstalledActionMsg({ ok: false, text: '缺少设备信息' });
      return;
    }
    if (!slug && !mdRel) {
      setInstalledActionMsg({ ok: false, text: '缺少技能标识' });
      return;
    }
    if (!en._online) {
      setInstalledActionMsg({ ok: false, text: '执行端离线，无法卸载' });
      return;
    }
    const label = slug || mdRel || '该技能';
    if (
      !window.confirm(
        `确认从「${en._device_name}」卸载「${label}」？将删除该设备工作区内对应技能文件夹（不可恢复）。`,
      )
    ) {
      return;
    }
    const k = installedEntryKey(en);
    setInstalledActionMsg(null);
    setUninstallingKey(k);
    try {
      const body = { executor_id: did };
      if (slug) body.skill_slug = slug;
      if (mdRel) body.skill_md_relative = mdRel;
      const r = await fetch(API_UNINSTALL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) {
        throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      }
      if (data && data.ok === false) {
        throw new Error(data?.error || data?.detail || '卸载失败');
      }
      setInstalledActionMsg({ ok: true, text: '已卸载' });
      void loadDevices();
    } catch (e) {
      setInstalledActionMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setUninstallingKey(null);
    }
  };

  const onlineDevices = devices.filter((d) => d?.online);

  const registryLabel = useMemo(
    () => SKILL_REGISTRY_OPTIONS.find((o) => o.value === registry)?.label ?? registry,
    [registry],
  );

  const closeGithubModal = () => {
    setGithubModalOpen(false);
  };

  const openGithubModal = () => {
    setGithubInstallMsg(null);
    setGithubModalAdvancedOpen(false);
    setGithubModalOpen(true);
  };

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

  const detailLocalSourceLabel = useMemo(
    () => formatSkillSourceLabel(detailLocalContext?.skill_source),
    [detailLocalContext],
  );

  /** 从本机 skill_source 解析：clawhub | github | unknown（无字段或非上述） */
  const detailLocalSourceKind = useMemo(() => {
    if (!detailLocalContext) return null;
    const s = String(detailLocalContext.skill_source?.source || '').trim().toLowerCase();
    if (s === 'clawhub') return 'clawhub';
    if (s === 'github') return 'github';
    return 'unknown';
  }, [detailLocalContext]);

  const detailSkipClawhubFetch = useMemo(
    () =>
      Boolean(detailLocalContext) && !shouldFetchClawhubDetailForLocalContext(detailLocalContext),
    [detailLocalContext],
  );

  const closeDetail = () => {
    setDetailOpen(false);
    setDetailErr(null);
    setDetailRaw(null);
    setDetailJsonOpen(false);
    setDetailLocalContext(null);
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
            选择来源后在下方搜索或浏览；也可点「GitHub 安装」从公开仓库安装（与 ClawHub 同源 COS 链路）。技能落在工作区 <code>.flops/skills/</code>（兼容 <code>skills/</code>）。对话里激活仍须在聊天中打开「Skills」工具包。
          </p>
        </div>
      </header>

      <div className="skills-hub-search-wrap">
        <div className="skills-hub-search-toolbar">
          <div className="skills-hub-registry-dropdown" ref={registryMenuRef}>
            <button
              type="button"
              className="skills-hub-registry-trigger"
              aria-expanded={registryMenuOpen}
              aria-haspopup="listbox"
              onClick={() => setRegistryMenuOpen((v) => !v)}
            >
              <span className="skills-hub-registry-trigger-inner">
                <span className="skills-hub-registry-trigger-label">来源</span>
                <span className="skills-hub-registry-trigger-value">{registryLabel}</span>
                <ChevronDown size={16} className={registryMenuOpen ? 'skills-hub-registry-chevron is-open' : 'skills-hub-registry-chevron'} aria-hidden />
              </span>
            </button>
            {registryMenuOpen ? (
              <ul className="skills-hub-registry-menu" role="listbox">
                {SKILL_REGISTRY_OPTIONS.map((o) => (
                  <li key={o.value} role="presentation">
                    {o.disabled ? (
                      <div
                        className="skills-hub-registry-option is-disabled"
                        role="option"
                        aria-disabled="true"
                        aria-selected="false"
                      >
                        <span className="skills-hub-registry-option-row">
                          <span>{o.label}</span>
                          {o.soonLabel ? (
                            <span className="skills-hub-registry-option-soon">{o.soonLabel}</span>
                          ) : null}
                        </span>
                      </div>
                    ) : (
                      <button
                        type="button"
                        className={`skills-hub-registry-option ${registry === o.value ? 'is-selected' : ''}`}
                        role="option"
                        aria-selected={registry === o.value}
                        onClick={() => {
                          setRegistry(o.value);
                          setRegistryMenuOpen(false);
                        }}
                      >
                        {o.label}
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            ) : null}
          </div>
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
          <button
            type="button"
            className="skills-hub-github-launch"
            onClick={() => openGithubModal()}
            title="从 GitHub 公开仓库安装技能"
          >
            <Github size={18} aria-hidden />
            <span className="skills-hub-github-launch-text">GitHub 安装</span>
          </button>
        </div>
        {searchActive ? (
          <button type="button" className="skills-hub-back-discover" onClick={leaveSearchMode}>
            <ChevronLeft size={16} />
            返回发现
          </button>
        ) : null}
      </div>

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
              <button
                type="button"
                className="skills-hub-text-btn"
                onClick={() => {
                  setInstalledActionMsg(null);
                  void loadDevices();
                }}
              >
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
              onClick={() => {
                setInstalledActionMsg(null);
                setMainTab('installed');
              }}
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
                数据来自各执行端上报的 workspace_skills（本机扫描 <code>.flops/skills/</code> 与 <code>skills/</code>）；来源取自技能目录内{' '}
                <code>flops-skill-source.json</code>（新安装写入），Redis 仅作缓存。无此文件或未识别的技能显示为「未知来源」。
              </p>
              {installedActionMsg ? (
                <div
                  className={
                    installedActionMsg.ok
                      ? 'skills-hub-banner skills-hub-banner--success'
                      : 'skills-hub-banner skills-hub-banner--error'
                  }
                  role="status"
                >
                  {installedActionMsg.text}
                </div>
              ) : null}
              {installedEntries.length === 0 ? (
                <div className="skills-hub-empty skills-hub-empty--soft">
                  暂无已记录技能。请保持 Flops 桌面执行端在线，或切换到「发现」与顶部搜索后安装。
                </div>
              ) : (
                <div className="skills-hub-card-grid skills-hub-card-grid--installed">
                  {installedEntries.map((en) => {
                    const ukey = installedEntryKey(en);
                    const busy = uninstallingKey === ukey;
                    const srcLbl = formatSkillSourceLabel(en.skill_source);
                    return (
                      <div
                        key={ukey}
                        className="skills-hub-card skills-hub-card--installed skills-hub-installed-card"
                      >
                        <button
                          type="button"
                          className="skills-hub-installed-card-main"
                          onClick={() =>
                            void openDetail(en.skill_slug, {
                              skill_source: en.skill_source,
                              skill_md_relative: en.skill_md_relative,
                              _device_name: en._device_name,
                              _device_id: en._device_id,
                              _online: en._online,
                            })
                          }
                        >
                          <span className="skills-hub-card-slug">{en.skill_slug}</span>
                          <span className="skills-hub-card-source">
                            <span className="skills-hub-card-source-label">{srcLbl.label}</span>
                            {srcLbl.sub ? (
                              <span className="skills-hub-card-source-sub" title={srcLbl.sub}>
                                {srcLbl.sub.length > 72 ? `${srcLbl.sub.slice(0, 72)}…` : srcLbl.sub}
                              </span>
                            ) : null}
                          </span>
                          {en.description ? (
                            <span className="skills-hub-card-desc">{en.description.slice(0, 120)}</span>
                          ) : null}
                          <span className="skills-hub-card-device">
                            <Monitor size={12} aria-hidden />
                            {en._device_name}
                            {en._online ? '' : ' · 离线'}
                          </span>
                        </button>
                        <div className="skills-hub-installed-card-actions">
                          <button
                            type="button"
                            className="skills-hub-uninstall-btn"
                            disabled={!en._online || busy}
                            title={en._online ? '从该设备工作区删除此技能文件夹' : '执行端离线，无法卸载'}
                            onClick={() => void doUninstall(en)}
                          >
                            {busy ? (
                              <Loader2 className="skills-hub-spin" size={16} aria-hidden />
                            ) : (
                              <Trash2 size={16} aria-hidden />
                            )}
                            <span>{busy ? '卸载中…' : '卸载'}</span>
                          </button>
                        </div>
                      </div>
                    );
                  })}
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
                {detailLoading
                  ? '加载中…'
                  : detailParsed?.title ||
                    (detailSkipClawhubFetch && detailSlug ? `本机技能 · ${detailSlug}` : '') ||
                    detailSlug ||
                    '技能详情'}
              </h3>
              <button type="button" className="skills-hub-modal-close" onClick={closeDetail} aria-label="关闭">
                <X size={20} />
              </button>
            </div>
            <div className="skills-hub-modal-body">
              {detailLocalContext ? (
                <section className="skills-hub-detail-local" aria-label="本机已安装记录">
                  <h4 className="skills-hub-detail-local-title">本机记录</h4>
                  <p className="skills-hub-detail-local-line">
                    设备：<strong>{detailLocalContext._device_name || detailLocalContext._device_id || '—'}</strong>
                    {detailLocalContext._online === false ? (
                      <span className="skills-hub-muted">（当前离线，信息可能为上次同步）</span>
                    ) : null}
                  </p>
                  {detailLocalContext.skill_md_relative ? (
                    <p className="skills-hub-detail-local-line">
                      路径：<code className="skills-hub-detail-local-code">{detailLocalContext.skill_md_relative}</code>
                    </p>
                  ) : null}
                  <p className="skills-hub-detail-local-line">
                    安装来源：<strong>{detailLocalSourceLabel.label}</strong>
                    {detailLocalSourceLabel.sub ? (
                      <>
                        {' '}
                        <span className="skills-hub-detail-local-sub" title={detailLocalSourceLabel.sub}>
                          {detailLocalSourceLabel.sub.length > 200
                            ? `${detailLocalSourceLabel.sub.slice(0, 200)}…`
                            : detailLocalSourceLabel.sub}
                        </span>
                      </>
                    ) : null}
                  </p>
                  <p className="skills-hub-detail-local-note">
                    来源以工作区内 <code>flops-skill-source.json</code> 为准。
                    {detailSkipClawhubFetch
                      ? detailLocalSourceKind === 'github'
                        ? ' 当前记录为 GitHub 安装，不会请求 ClawHub 详情。'
                        : ' 未标明 ClawHub 安装（含未知来源），不会请求 ClawHub 详情。'
                      : ' 已标明 ClawHub 安装，下方为目录查询结果。'}
                  </p>
                </section>
              ) : null}
              {detailSkipClawhubFetch && !detailLoading ? (
                <div className="skills-hub-banner skills-hub-banner--info" role="status">
                  {detailLocalSourceKind === 'github' ? (
                    <>
                      此技能通过 GitHub 安装，已跳过 ClawHub 详情请求。重装请用页面顶部「GitHub 安装」；卸载在「已安装」列表。
                    </>
                  ) : (
                    <>
                      未识别为 ClawHub 安装（含未知来源或缺少有效的{' '}
                      <code>flops-skill-source.json</code>
                      ），已跳过 ClawHub 详情请求，避免仅因 slug 同名误配目录信息。若需对照 ClawHub，请到「发现」搜索同名技能；重装可用「GitHub
                      安装」或 ClawHub 安装。
                    </>
                  )}
                </div>
              ) : null}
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

                  {!detailLocalContext ? (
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
                        <p
                          className={
                            installMsg.ok ? 'skills-hub-install-ok' : 'skills-hub-banner skills-hub-banner--error'
                          }
                        >
                          {installMsg.text}
                        </p>
                      ) : null}
                      <p className="skills-hub-install-hint">
                        需要执行端具备安装能力并保持在线。多设备时请在此选择目标机。
                      </p>
                    </div>
                  ) : null}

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

      {githubModalOpen ? (
        <div
          className="skills-hub-modal-root"
          role="presentation"
          onClick={(e) => {
            if (e.target === e.currentTarget) closeGithubModal();
          }}
        >
          <div
            className="skills-hub-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="skills-hub-github-modal-title"
          >
            <div className="skills-hub-modal-head">
              <h3 id="skills-hub-github-modal-title" className="skills-hub-modal-title">
                从 GitHub 安装
              </h3>
              <button type="button" className="skills-hub-modal-close" onClick={closeGithubModal} aria-label="关闭">
                <X size={20} />
              </button>
            </div>
            <div className="skills-hub-modal-body">
              <p className="skills-hub-github-modal-hint">
                公开仓库 HTTPS 链接；仓库根目录须有 <code>SKILL.md</code>。
              </p>
              <label className="skills-hub-field">
                <span>仓库地址</span>
                <input
                  type="url"
                  value={githubUrl}
                  onChange={(e) => setGithubUrl(e.target.value)}
                  placeholder="https://github.com/owner/repo"
                />
              </label>
              <button
                type="button"
                className="skills-hub-github-advanced-toggle"
                onClick={() => setGithubModalAdvancedOpen((v) => !v)}
                aria-expanded={githubModalAdvancedOpen}
              >
                {githubModalAdvancedOpen ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
                更多选项
              </button>
              {githubModalAdvancedOpen ? (
                <div className="skills-hub-github-advanced-panel">
                  <label className="skills-hub-field">
                    <span>分支或 tag（可选）</span>
                    <input
                      type="text"
                      value={githubRef}
                      onChange={(e) => setGithubRef(e.target.value)}
                      placeholder="未在 URL 里写 /tree/… 时填写"
                    />
                  </label>
                  <label className="skills-hub-field">
                    <span>安装目录名（可选）</span>
                    <input
                      type="text"
                      value={githubSkillSlug}
                      onChange={(e) => setGithubSkillSlug(e.target.value)}
                      placeholder="默认与仓库名相同"
                    />
                  </label>
                  <label className="skills-hub-check">
                    <input
                      type="checkbox"
                      checked={githubOverwrite}
                      onChange={(e) => setGithubOverwrite(e.target.checked)}
                    />
                    <span>覆盖已存在目录</span>
                  </label>
                </div>
              ) : null}
              <div className="skills-hub-install-row">
                <label className="skills-hub-field skills-hub-field--grow">
                  <span>安装到执行端</span>
                  <select value={executorId} onChange={(e) => setExecutorId(e.target.value)}>
                    <option value="">选择在线设备</option>
                    {onlineDevices.map((d) => (
                      <option key={d.device_id} value={d.device_id}>
                        {(d.device_name || d.device_id) + (d.workspace_root ? ` — ${d.workspace_root}` : '')}
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  type="button"
                  className="skills-hub-primary-btn"
                  onClick={() => void doGitHubInstall()}
                  disabled={githubInstallLoading || !githubUrl.trim()}
                >
                  {githubInstallLoading ? (
                    <>
                      <Loader2 className="skills-hub-spin" size={16} />
                      安装中…
                    </>
                  ) : (
                    <>
                      <Download size={16} />
                      开始安装
                    </>
                  )}
                </button>
              </div>
              {githubInstallMsg ? (
                <p
                  className={
                    githubInstallMsg.ok ? 'skills-hub-install-ok' : 'skills-hub-banner skills-hub-banner--error'
                  }
                >
                  {githubInstallMsg.text}
                </p>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
