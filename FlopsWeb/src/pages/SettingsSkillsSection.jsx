import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation } from 'react-router-dom';
import {
  matchInstalledSkillTarget,
  parseWebSkillManageSearch,
} from '../flops-chat-ui/slashSkills.js';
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
  Globe,
  Cloud,
  CloudOff,
  ArrowUpFromLine,
  CheckCircle2,
  AlertCircle,
  Star,
} from 'lucide-react';
import { buildInstalledSkillEntries } from './settingsSkillsModel.js';

const API_SEARCH = '/api/skill-registry/search';
const API_HOT = '/api/skill-registry/hot';
const API_DETAIL = '/api/skill-registry/detail';
const API_INSTALL = '/api/skill-registry/install-to-executor';
const API_UNINSTALL = '/api/skill-registry/uninstall-from-executor';
const API_TRANSFER_GLOBAL = '/api/skill-registry/transfer-to-global';
const API_DEVICES = '/api/local_executor/devices';
const API_GLOBAL_SKILLS = '/api/global-skills';
const API_INSTALL_GLOBAL = '/api/global-skills/install-from-flopshub';
const API_DELETE_GLOBAL = (slug) => `/api/global-skills/${encodeURIComponent(slug)}`;

const SORT_OPTIONS = [
  { value: 'trending', label: '趋势' },
  { value: 'newest', label: '最新' },
  { value: 'downloads', label: '下载' },
  { value: 'rating', label: '评分' },
  { value: 'installs', label: '近期安装' },
  { value: 'installsAllTime', label: '总安装' },
];

const SKILL_REGISTRY_OPTIONS = [
  { value: 'clawhub', label: 'ClawHub' },
  { value: 'flopshub', label: 'FlopsHub', badge: '第一方' },
  { value: 'skillhub', label: 'SkillHub', disabled: true, soonLabel: '敬请期待' },
];

/* ── helpers ── */

function pickSlug(item) {
  if (!item || typeof item !== 'object') return '';
  return String(item.slug || item.skill_slug || item.skillSlug || '').trim();
}

function formatSkillSourceLabel(ss) {
  if (!ss || typeof ss !== 'object') return { label: '未知来源', sub: '' };
  const src = String(ss.source || '').toLowerCase();
  if (src === 'github') {
    const u = String(ss.github?.url || '').trim();
    const ref = String(ss.github?.ref || '').trim();
    return { label: 'GitHub', sub: [u, ref ? `@${ref}` : ''].filter(Boolean).join(' ').trim() };
  }
  if (src === 'clawhub') {
    const slug = String(ss.clawhub?.slug || '').trim();
    const ver = String(ss.clawhub?.version || '').trim();
    return { label: 'ClawHub', sub: [slug ? `slug: ${slug}` : '', ver].filter(Boolean).join(' · ') };
  }
  if (src === 'flopshub') {
    const slug = String(ss.flopshub?.slug || ss.slug || '').trim();
    const ver = String(ss.flopshub?.version || ss.version || '').trim();
    return { label: 'FlopsHub', sub: [slug, ver].filter(Boolean).join(' · ') };
  }
  if (src === 'transfer') return { label: '从本地转移', sub: '' };
  return { label: '未知来源', sub: '' };
}

function shouldFetchClawhubDetail(localCtx) {
  if (!localCtx || typeof localCtx !== 'object') return true;
  const src = String(localCtx.skill_source?.source || '').trim().toLowerCase();
  return src === 'clawhub';
}

function parseDetailPayload(data, registry) {
  if (!data || typeof data !== 'object') return null;
  const skill = data.skill;
  const slug = String(data.skill_slug || skill?.slug || '').trim();
  if (!slug) return null;
  // FlopsHub returns skill.name + skill.description
  const title = String(skill?.displayName || skill?.name || slug);
  const subtitle = String(skill?.summary || skill?.description || '');
  // ClawHub uses latestVersion.version, FlopsHub uses version directly
  const ver = skill?.version
    ? String(skill.version)
    : skill?.latestVersion?.version
    ? String(skill.latestVersion.version)
    : '';
  const isPurePrompt = skill?.is_pure_prompt;
  const purityReasoning = skill?.purity_reasoning || '';
  const purityConfidence = skill?.purity_confidence || '';
  return { slug, title, subtitle, version: ver, skill, versions: data.versions, isPurePrompt, purityReasoning, purityConfidence };
}

/* ── Purity Badge ── */
function PurityBadge({ isPure, confidence }) {
  if (isPure === undefined || isPure === null) return null;
  return (
    <span
      className={`skills-hub-purity-badge ${isPure ? 'skills-hub-purity-badge--pure' : 'skills-hub-purity-badge--local'}`}
      title={`纯提示词：${isPure ? '是' : '否'} · 置信度：${confidence || '—'}`}
    >
      {isPure ? (
        <>
          <Cloud size={12} aria-hidden />
          纯提示词
        </>
      ) : (
        <>
          <CloudOff size={12} aria-hidden />
          需本地执行
        </>
      )}
    </span>
  );
}

/* ─────────────────────────────── Main Component ────────────────────────────── */

export default function SettingsSkillsSection({ getAuthHeaders }) {
  const location = useLocation();
  const routeManageTarget = useMemo(
    () => parseWebSkillManageSearch(location.search),
    [location.search],
  );
  const [highlightedInstalledKey, setHighlightedInstalledKey] = useState('');
  const [highlightedGlobalKey, setHighlightedGlobalKey] = useState('');
  const handledSearchRef = useRef('');
  const installedCardRefs = useRef(new Map());
  const globalCardRefs = useRef(new Map());
  /* registry */
  const [registry, setRegistry] = useState('clawhub');
  const [registryMenuOpen, setRegistryMenuOpen] = useState(false);
  const registryMenuRef = useRef(null);

  /* discover / search */
  const [hotSort, setHotSort] = useState('trending');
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

  /* detail modal */
  const [detailOpen, setDetailOpen] = useState(false);
  const [detailSlug, setDetailSlug] = useState('');
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailErr, setDetailErr] = useState(null);
  const [detailRaw, setDetailRaw] = useState(null);
  const [includeVersions, setIncludeVersions] = useState(false);
  const [detailJsonOpen, setDetailJsonOpen] = useState(false);
  const [detailLocalContext, setDetailLocalContext] = useState(null);
  const [detailRegistry, setDetailRegistry] = useState('clawhub');

  /* install to executor */
  const [devices, setDevices] = useState([]);
  const [executorId, setExecutorId] = useState('');
  const [installLoading, setInstallLoading] = useState(false);
  const [installMsg, setInstallMsg] = useState(null);

  /* install global (from FlopsHub detail) */
  const [installGlobalLoading, setInstallGlobalLoading] = useState(false);
  const [installGlobalMsg, setInstallGlobalMsg] = useState(null);

  /* installed tab */
  const [installedActionMsg, setInstalledActionMsg] = useState(null);
  const [uninstallingKey, setUninstallingKey] = useState(null);

  /* transfer to global */
  const [transferringKey, setTransferringKey] = useState(null);
  const [transferMsgs, setTransferMsgs] = useState({});

  /* global skills tab */
  const [globalSkills, setGlobalSkills] = useState({ native_skills: [], global_skills: [] });
  const [globalLoading, setGlobalLoading] = useState(false);
  const [globalErr, setGlobalErr] = useState(null);
  const [deletingGlobalSlug, setDeletingGlobalSlug] = useState(null);
  const [globalActionMsg, setGlobalActionMsg] = useState(null);

  /* github modal */
  const [githubModalOpen, setGithubModalOpen] = useState(false);
  const [githubUrl, setGithubUrl] = useState('');
  const [githubRef, setGithubRef] = useState('');
  const [githubSkillSlug, setGithubSkillSlug] = useState('');
  const [githubOverwrite, setGithubOverwrite] = useState(false);
  const [githubInstallLoading, setGithubInstallLoading] = useState(false);
  const [githubInstallMsg, setGithubInstallMsg] = useState(null);
  const [githubModalAdvancedOpen, setGithubModalAdvancedOpen] = useState(false);

  /* ── loaders ── */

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
    } catch { /* ignore */ }
  }, [getAuthHeaders]);

  const loadGlobalSkills = useCallback(async () => {
    setGlobalLoading(true);
    setGlobalErr(null);
    try {
      const r = await fetch(API_GLOBAL_SKILLS, { headers: getAuthHeaders() });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d?.detail || d?.error || `HTTP ${r.status}`);
      setGlobalSkills({
        native_skills: Array.isArray(d.native_skills) ? d.native_skills : [],
        global_skills: Array.isArray(d.global_skills) ? d.global_skills : [],
      });
    } catch (e) {
      setGlobalErr(e?.message || String(e));
    } finally {
      setGlobalLoading(false);
    }
  }, [getAuthHeaders]);

  const loadHot = useCallback(async () => {
    setHotErr(null);
    setHotLoading(true);
    try {
      const u = `${API_HOT}?registry=${encodeURIComponent(registry)}&sort=${encodeURIComponent(hotSort)}&limit=${discoverLimit}`;
      const r = await fetch(u, { headers: getAuthHeaders() });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      if (!data.success) throw new Error(data.error || '请求失败');
      setHotItems(Array.isArray(data.items) ? data.items : []);
    } catch (e) {
      setHotErr(e?.message || String(e));
      setHotItems([]);
    } finally {
      setHotLoading(false);
    }
  }, [getAuthHeaders, registry, hotSort, discoverLimit]);

  useEffect(() => { void loadDevices(); }, [loadDevices]);

  useEffect(() => {
    if (mainTab === 'global') void loadGlobalSkills();
  }, [mainTab, loadGlobalSkills]);

  useEffect(() => {
    if (!routeManageTarget) return;
    setSearchActive(false);
    if (routeManageTarget.tab === 'global') {
      setMainTab('global');
    } else if (routeManageTarget.tab === 'installed') {
      setMainTab('installed');
    }
  }, [routeManageTarget]);

  useEffect(() => {
    if (!searchActive && mainTab === 'discover') void loadHot();
  }, [loadHot, searchActive, mainTab]);

  useEffect(() => {
    if (!registryMenuOpen) return;
    const onDoc = (e) => {
      if (registryMenuRef.current && !registryMenuRef.current.contains(e.target)) setRegistryMenuOpen(false);
    };
    document.addEventListener('mousedown', onDoc);
    return () => document.removeEventListener('mousedown', onDoc);
  }, [registryMenuOpen]);

  /* ── detail ── */

  const fetchDetailForSlug = useCallback(async (slug, versionsIncluded, reg) => {
    const s = String(slug || '').trim();
    if (!s) return;
    setDetailErr(null);
    setDetailLoading(true);
    setDetailRaw(null);
    try {
      const iv = versionsIncluded ? 'true' : 'false';
      const u = `${API_DETAIL}?registry=${encodeURIComponent(reg || registry)}&skill_slug=${encodeURIComponent(s)}&include_versions=${iv}`;
      const r = await fetch(u, { headers: getAuthHeaders() });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      if (!data.success) throw new Error(data.error || '请求失败');
      setDetailRaw(data);
    } catch (e) {
      setDetailErr(e?.message || String(e));
    } finally {
      setDetailLoading(false);
    }
  }, [getAuthHeaders, registry]);

  const openDetail = (slug, localCtx = null, reg = null) => {
    const s = String(slug || '').trim();
    if (!s) return;
    const ctx = localCtx && typeof localCtx === 'object' ? localCtx : null;
    const useReg = reg || registry;
    setDetailSlug(s);
    setDetailLocalContext(ctx);
    setDetailRegistry(useReg);
    setDetailOpen(true);
    setInstallMsg(null);
    setInstallGlobalMsg(null);
    setDetailJsonOpen(false);
    if (ctx && !shouldFetchClawhubDetail(ctx)) {
      setDetailLoading(false);
      setDetailErr(null);
      setDetailRaw(null);
      return;
    }
    void fetchDetailForSlug(s, includeVersions, useReg);
  };

  const closeDetail = () => {
    setDetailOpen(false);
    setDetailErr(null);
    setDetailRaw(null);
    setDetailJsonOpen(false);
    setDetailLocalContext(null);
    setInstallMsg(null);
    setInstallGlobalMsg(null);
  };

  /* ── install to executor ── */

  const doInstall = async () => {
    setInstallMsg(null);
    const slug = detailSlug.trim();
    if (!slug) { setInstallMsg({ ok: false, text: '请先选择技能' }); return; }
    const ex = executorId.trim();
    if (!ex) { setInstallMsg({ ok: false, text: '请选择在线执行端' }); return; }
    setInstallLoading(true);
    try {
      const body = { device_id: ex, registry: detailRegistry, skill_slug: slug };
      const r = await fetch(API_INSTALL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      if (data?.ok === false) throw new Error(data?.error || data?.detail || '安装失败');
      setInstallMsg({ ok: true, text: '安装已提交，执行端将下载并解压到 .flops/skills/。' });
      void loadDevices();
    } catch (e) {
      setInstallMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setInstallLoading(false);
    }
  };

  /* ── install global from FlopsHub ── */

  const doInstallGlobal = async () => {
    setInstallGlobalMsg(null);
    const slug = detailSlug.trim();
    if (!slug) { setInstallGlobalMsg({ ok: false, text: '无效的技能 slug' }); return; }
    setInstallGlobalLoading(true);
    try {
      const r = await fetch(API_INSTALL_GLOBAL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ skill_slug: slug }),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      setInstallGlobalMsg({ ok: true, text: `「${slug}」已全局安装，切换到「全局」标签查看。` });
      void loadGlobalSkills();
    } catch (e) {
      setInstallGlobalMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setInstallGlobalLoading(false);
    }
  };

  /* ── uninstall from executor ── */

  const installedEntryKey = (en) => `${en._device_id || ''}::${en.skill_slug || ''}::${en.skill_md_relative || ''}`;

  const doUninstall = async (en) => {
    if (uninstallingKey) return;
    const slug = String(en.skill_slug || '').trim();
    const did = String(en._device_id || '').trim();
    const mdRel = String(en.skill_md_relative || '').trim();
    if (!did) { setInstalledActionMsg({ ok: false, text: '缺少设备信息' }); return; }
    if (sharedDeviceIds.has(did) || did.includes('@shared:')) {
      setInstalledActionMsg({ ok: false, text: '共享执行端不允许卸载机主本地技能' });
      return;
    }
    if (!slug && !mdRel) { setInstalledActionMsg({ ok: false, text: '缺少技能标识' }); return; }
    if (!en._online) { setInstalledActionMsg({ ok: false, text: '执行端离线，无法卸载' }); return; }
    const label = slug || mdRel || '该技能';
    if (!window.confirm(`确认从「${en._device_name}」卸载「${label}」？将删除该设备工作区内对应技能文件夹（不可恢复）。`)) return;
    const k = installedEntryKey(en);
    setInstalledActionMsg(null);
    setUninstallingKey(k);
    try {
      const body = { device_id: did };
      if (slug) body.skill_slug = slug;
      if (mdRel) body.skill_md_relative = mdRel;
      const r = await fetch(API_UNINSTALL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      if (data?.ok === false) throw new Error(data?.error || data?.detail || '卸载失败');
      setInstalledActionMsg({ ok: true, text: '已卸载' });
      void loadDevices();
    } catch (e) {
      setInstalledActionMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setUninstallingKey(null);
    }
  };

  /* ── transfer to global ── */

  const doTransferToGlobal = async (en) => {
    const slug = String(en.skill_slug || '').trim();
    const did = String(en._device_id || '').trim();
    if (!en._online) { setInstalledActionMsg({ ok: false, text: '执行端离线，无法转移' }); return; }
    if (!slug || !did) { setInstalledActionMsg({ ok: false, text: '缺少技能或设备信息' }); return; }
    const k = installedEntryKey(en);
    setTransferringKey(k);
    setTransferMsgs((prev) => ({ ...prev, [k]: null }));
    try {
      const body = { device_id: did, skill_slug: slug };
      if (en.skill_md_relative) body.skills_relative_path = en.skill_md_relative;
      const r = await fetch(API_TRANSFER_GLOBAL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok && r.status !== 422) throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      if (data?.success === false || r.status === 422) {
        const reason = data?.purity_reasoning ? `\n原因：${data.purity_reasoning}` : '';
        const deps = Array.isArray(data?.detected_local_dependencies) && data.detected_local_dependencies.length
          ? `\n检测到：${data.detected_local_dependencies.join('、')}` : '';
        throw new Error(`无法转移为全局：该技能依赖本地工具。${reason}${deps}`);
      }
      setTransferMsgs((prev) => ({ ...prev, [k]: { ok: true, text: `「${slug}」已全局安装 ✓` } }));
      void loadGlobalSkills();
    } catch (e) {
      setTransferMsgs((prev) => ({ ...prev, [k]: { ok: false, text: e?.message || String(e) } }));
    } finally {
      setTransferringKey(null);
    }
  };

  /* ── delete global ── */

  const doDeleteGlobal = async (slug) => {
    if (!window.confirm(`确认卸载全局技能「${slug}」？`)) return;
    setDeletingGlobalSlug(slug);
    setGlobalActionMsg(null);
    try {
      const r = await fetch(API_DELETE_GLOBAL(slug), {
        method: 'DELETE',
        headers: getAuthHeaders(),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      setGlobalActionMsg({ ok: true, text: `「${slug}」已卸载` });
      void loadGlobalSkills();
    } catch (e) {
      setGlobalActionMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setDeletingGlobalSlug(null);
    }
  };

  /* ── github install ── */

  const doGitHubInstall = async () => {
    setGithubInstallMsg(null);
    const gh = githubUrl.trim();
    if (!gh) { setGithubInstallMsg({ ok: false, text: '请填写 GitHub 仓库 HTTPS 链接' }); return; }
    const ex = executorId.trim();
    if (!ex) { setGithubInstallMsg({ ok: false, text: '请选择在线执行端' }); return; }
    setGithubInstallLoading(true);
    try {
      const body = { device_id: ex, github_url: gh };
      if (githubRef.trim()) body.github_ref = githubRef.trim();
      if (githubSkillSlug.trim()) body.skill_slug = githubSkillSlug.trim();
      if (githubOverwrite) body.overwrite = true;
      const r = await fetch(API_INSTALL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
      if (data?.ok === false) throw new Error(data?.error || data?.detail || '安装失败');
      setGithubInstallMsg({ ok: true, text: '安装成功' });
      void loadDevices();
    } catch (e) {
      setGithubInstallMsg({ ok: false, text: e?.message || String(e) });
    } finally {
      setGithubInstallLoading(false);
    }
  };

  /* ── computed ── */

  const onlineDevices = devices.filter((d) => d?.online);
  const registryLabel = useMemo(
    () => SKILL_REGISTRY_OPTIONS.find((o) => o.value === registry)?.label ?? registry,
    [registry],
  );
  const installedEntries = useMemo(
    () => buildInstalledSkillEntries(devices),
    [devices],
  );
  const sharedDeviceIds = useMemo(() => {
    const set = new Set();
    for (const d of devices) {
      const did = String(d?.device_id || '').trim();
      if (did && (d?.shared || did.includes('@shared:'))) set.add(did);
    }
    return set;
  }, [devices]);

  useEffect(() => {
    if (!routeManageTarget || !routeManageTarget.slug) return;
    const searchSig = location.search || '';
    if (!searchSig || handledSearchRef.current === searchSig) return;
    if (routeManageTarget.tab === 'installed') {
      if (installedEntries.length === 0) return;
      const hit = installedEntries.find((en) => matchInstalledSkillTarget(en, routeManageTarget));
      handledSearchRef.current = searchSig;
      if (!hit) return;
      const ukey = installedEntryKey(hit);
      setHighlightedInstalledKey(ukey);
      requestAnimationFrame(() => {
        const node = installedCardRefs.current.get(ukey);
        node?.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
      });
      openDetail(hit.skill_slug, {
        skill_source: hit.skill_source,
        skill_md_relative: hit.skill_md_relative,
        _device_name: hit._device_name,
        _device_id: hit._device_id,
        _online: hit._online,
      });
      return;
    }
    if (routeManageTarget.tab === 'global') {
      if (globalLoading) return;
      const list =
        routeManageTarget.source === 'native'
          ? globalSkills.native_skills || []
          : globalSkills.global_skills || [];
      const slugLow = routeManageTarget.slug.toLowerCase();
      const hit = list.find((sk) => String(sk?.slug || '').trim().toLowerCase() === slugLow);
      if (!hit && (globalSkills.native_skills?.length || 0) + (globalSkills.global_skills?.length || 0) === 0) {
        return;
      }
      handledSearchRef.current = searchSig;
      if (!hit) return;
      const gkey = `${routeManageTarget.source}:${String(hit.slug || '').trim().toLowerCase()}`;
      setHighlightedGlobalKey(gkey);
      requestAnimationFrame(() => {
        const node = globalCardRefs.current.get(gkey);
        node?.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
      });
    }
  }, [routeManageTarget, location.search, installedEntries, globalSkills, globalLoading]);

  const detailParsed = useMemo(() => parseDetailPayload(detailRaw, detailRegistry), [detailRaw, detailRegistry]);
  const detailLocalSourceLabel = useMemo(() => formatSkillSourceLabel(detailLocalContext?.skill_source), [detailLocalContext]);
  const detailLocalSourceKind = useMemo(() => {
    if (!detailLocalContext) return null;
    const s = String(detailLocalContext.skill_source?.source || '').trim().toLowerCase();
    if (s === 'clawhub') return 'clawhub';
    if (s === 'github') return 'github';
    return 'unknown';
  }, [detailLocalContext]);
  const detailSkipClawhubFetch = useMemo(
    () => Boolean(detailLocalContext) && !shouldFetchClawhubDetail(detailLocalContext),
    [detailLocalContext],
  );

  /* ─────────────────── render ─────────────────── */

  return (
    <div className="skills-hub">
      {/* ── Hero ── */}
      <header className="skills-hub-hero">
        <div className="skills-hub-hero-icon" aria-hidden>
          <Sparkles size={22} strokeWidth={1.75} />
        </div>
        <div className="skills-hub-hero-text">
          <h2 className="skills-hub-title">技能管理</h2>
          <p className="skills-hub-lead">
            在「发现」浏览 registry 技能并安装到本地设备；纯提示词技能可转移为「全局」，任何设备上无需安装即可在对话中激活。
          </p>
        </div>
      </header>

      {/* ── Search toolbar ── */}
      <div className="skills-hub-search-wrap">
        <div className="skills-hub-search-toolbar">
          {/* Registry picker */}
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
            {registryMenuOpen && (
              <ul className="skills-hub-registry-menu" role="listbox">
                {SKILL_REGISTRY_OPTIONS.map((o) => (
                  <li key={o.value} role="presentation">
                    {o.disabled ? (
                      <div className="skills-hub-registry-option is-disabled" role="option" aria-disabled="true" aria-selected="false">
                        <span className="skills-hub-registry-option-row">
                          <span>{o.label}</span>
                          {o.soonLabel && <span className="skills-hub-registry-option-soon">{o.soonLabel}</span>}
                        </span>
                      </div>
                    ) : (
                      <button
                        type="button"
                        className={`skills-hub-registry-option ${registry === o.value ? 'is-selected' : ''}`}
                        role="option"
                        aria-selected={registry === o.value}
                        onClick={() => { setRegistry(o.value); setRegistryMenuOpen(false); }}
                      >
                        <span>{o.label}</span>
                        {o.badge && <span className="skills-hub-registry-option-badge">{o.badge}</span>}
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>

          {/* Search input */}
          <div className="skills-hub-search-bar">
            <Search className="skills-hub-search-icon" size={18} aria-hidden />
            <input
              type="search"
              className="skills-hub-search-input"
              value={searchQ}
              onChange={(e) => setSearchQ(e.target.value)}
              placeholder="描述你想做的事，例如：整理 PDF、写 pytest、对接 Notion…"
              onKeyDown={(e) => { if (e.key === 'Enter') void runSearch(); }}
              enterKeyHint="search"
            />
            <button type="button" className="skills-hub-search-btn" onClick={() => void runSearch()} disabled={searchLoading}>
              {searchLoading ? <Loader2 className="skills-hub-spin" size={18} /> : '搜索'}
            </button>
          </div>

          {/* GitHub install */}
          <button type="button" className="skills-hub-github-launch" onClick={() => openGithubModal()} title="从 GitHub 公开仓库安装技能">
            <Github size={18} aria-hidden />
            <span className="skills-hub-github-launch-text">GitHub 安装</span>
          </button>
        </div>
        {searchActive && (
          <button type="button" className="skills-hub-back-discover" onClick={leaveSearchMode}>
            <ChevronLeft size={16} />返回发现
          </button>
        )}
      </div>

      {/* ── Tabs / chips ── */}
      {!searchActive && (
        <section className="skills-hub-section">
          <div className="skills-hub-section-head">
            <h3 className="skills-hub-section-title">
              {mainTab === 'installed' ? <><Package size={18} strokeWidth={1.75} aria-hidden />已安装</> :
               mainTab === 'global' ? <><Globe size={18} strokeWidth={1.75} aria-hidden />全局技能</> :
               <><Sparkles size={18} strokeWidth={1.75} aria-hidden />发现</>}
            </h3>
            {mainTab === 'installed' && (
              <button type="button" className="skills-hub-text-btn" onClick={() => { setInstalledActionMsg(null); void loadDevices(); }}>刷新</button>
            )}
            {mainTab === 'global' && (
              <button type="button" className="skills-hub-text-btn" onClick={() => { setGlobalActionMsg(null); void loadGlobalSkills(); }}>刷新</button>
            )}
          </div>

          <div className="skills-hub-sort-chips" role="tablist" aria-label="浏览方式与排序">
            {/* Global tab */}
            <button type="button" role="tab" aria-selected={mainTab === 'global'}
              className={`skills-hub-chip skills-hub-chip--global ${mainTab === 'global' ? 'is-active' : ''}`}
              onClick={() => { setGlobalActionMsg(null); setMainTab('global'); }}>
              <Globe size={13} aria-hidden />全局
            </button>

            {/* Installed tab */}
            <button type="button" role="tab" aria-selected={mainTab === 'installed'}
              className={`skills-hub-chip ${mainTab === 'installed' ? 'is-active' : ''}`}
              onClick={() => { setInstalledActionMsg(null); setMainTab('installed'); }}>
              已安装
            </button>

            {/* Sort/discover chips */}
            {SORT_OPTIONS.map((o) => (
              <button key={o.value} type="button" role="tab"
                aria-selected={mainTab === 'discover' && hotSort === o.value}
                className={`skills-hub-chip ${mainTab === 'discover' && hotSort === o.value ? 'is-active' : ''}`}
                onClick={() => { setMainTab('discover'); setHotSort(o.value); }}>
                {o.label}
              </button>
            ))}
          </div>

          {/* ── Global skills panel ── */}
          {mainTab === 'global' && (
            <GlobalSkillsPanel
              globalSkills={globalSkills}
              globalLoading={globalLoading}
              globalErr={globalErr}
              globalActionMsg={globalActionMsg}
              deletingGlobalSlug={deletingGlobalSlug}
              highlightedGlobalKey={highlightedGlobalKey}
              globalCardRefs={globalCardRefs}
              onDelete={doDeleteGlobal}
              onRefresh={() => { setGlobalActionMsg(null); void loadGlobalSkills(); }}
            />
          )}

          {/* ── Installed panel ── */}
          {mainTab === 'installed' && (
            <InstalledPanel
              installedEntries={installedEntries}
              sharedDeviceIds={sharedDeviceIds}
              installedActionMsg={installedActionMsg}
              uninstallingKey={uninstallingKey}
              transferringKey={transferringKey}
              transferMsgs={transferMsgs}
              highlightedInstalledKey={highlightedInstalledKey}
              installedCardRefs={installedCardRefs}
              onUninstall={doUninstall}
              onTransfer={doTransferToGlobal}
              onOpenDetail={(en) => openDetail(en.skill_slug, {
                skill_source: en.skill_source,
                skill_md_relative: en.skill_md_relative,
                _device_name: en._device_name,
                _device_id: en._device_id,
                _online: en._online,
              })}
              installedEntryKey={installedEntryKey}
            />
          )}

          {/* ── Discover panel ── */}
          {mainTab === 'discover' && (
            <DiscoverPanel
              hotItems={hotItems}
              hotLoading={hotLoading}
              hotErr={hotErr}
              registry={registry}
              onOpenDetail={(slug) => openDetail(slug)}
            />
          )}
        </section>
      )}

      {/* ── Search results ── */}
      {searchActive && (
        <section className="skills-hub-section">
          <div className="skills-hub-section-head">
            <h3 className="skills-hub-section-title">
              <Search size={18} strokeWidth={1.75} aria-hidden />
              搜索结果{lastSearchLabel ? <span className="skills-hub-search-kw">「{lastSearchLabel}」</span> : null}
            </h3>
          </div>
          {searchErr && <div className="skills-hub-banner skills-hub-banner--error">{searchErr}</div>}
          {searchLoading ? (
            <div className="skills-hub-inline-loading"><Loader2 className="skills-hub-spin" size={20} />正在搜索…</div>
          ) : searchResults.length === 0 && !searchErr ? (
            <div className="skills-hub-empty skills-hub-empty--soft">没有找到匹配的技能，换个描述试试。</div>
          ) : (
            <div className="skills-hub-card-grid">
              {searchResults.map((en, idx) => {
                const slug = pickSlug(en);
                const name = en?.displayName || en?.name || slug;
                const sc = typeof en?.score === 'number' ? en.score.toFixed(3) : '';
                const isPure = en?.is_pure_prompt;
                return (
                  <button key={`${slug}-${idx}`} type="button" className="skills-hub-card" onClick={() => openDetail(slug)}>
                    <span className="skills-hub-card-slug">{slug}</span>
                    {name !== slug && <span className="skills-hub-card-name">{name}</span>}
                    {isPure !== undefined && <PurityBadge isPure={isPure} confidence={en?.purity_confidence} />}
                    {sc && <span className="skills-hub-card-score">相关度 {sc}</span>}
                  </button>
                );
              })}
            </div>
          )}
        </section>
      )}

      {/* ── Detail modal ── */}
      {detailOpen && (
        <div className="skills-hub-modal-root" role="presentation" onClick={(e) => { if (e.target === e.currentTarget) closeDetail(); }}>
          <div className="skills-hub-modal" role="dialog" aria-modal="true" aria-labelledby="skills-hub-detail-title">
            <div className="skills-hub-modal-head">
              <h3 id="skills-hub-detail-title" className="skills-hub-modal-title">
                {detailLoading ? '加载中…' :
                 detailParsed?.title || (detailSkipClawhubFetch && detailSlug ? `本机技能 · ${detailSlug}` : '') || detailSlug || '技能详情'}
              </h3>
              <button type="button" className="skills-hub-modal-close" onClick={closeDetail} aria-label="关闭"><X size={20} /></button>
            </div>
            <div className="skills-hub-modal-body">
              {/* Local context info */}
              {detailLocalContext && (
                <section className="skills-hub-detail-local" aria-label="本机已安装记录">
                  <h4 className="skills-hub-detail-local-title">本机记录</h4>
                  <p className="skills-hub-detail-local-line">
                    设备：<strong>{detailLocalContext._device_name || detailLocalContext._device_id || '—'}</strong>
                    {detailLocalContext._online === false && <span className="skills-hub-muted">（当前离线）</span>}
                  </p>
                  {detailLocalContext.skill_md_relative && (
                    <p className="skills-hub-detail-local-line">
                      路径：<code className="skills-hub-detail-local-code">{detailLocalContext.skill_md_relative}</code>
                    </p>
                  )}
                  <p className="skills-hub-detail-local-line">
                    来源：<strong>{detailLocalSourceLabel.label}</strong>
                    {detailLocalSourceLabel.sub && (
                      <span className="skills-hub-detail-local-sub" title={detailLocalSourceLabel.sub}>
                        {' '}{detailLocalSourceLabel.sub.length > 200 ? `${detailLocalSourceLabel.sub.slice(0, 200)}…` : detailLocalSourceLabel.sub}
                      </span>
                    )}
                  </p>
                  {detailSkipClawhubFetch && (
                    <div className="skills-hub-banner skills-hub-banner--info" role="status">
                      {detailLocalSourceKind === 'github'
                        ? '此技能通过 GitHub 安装，已跳过 registry 详情请求。'
                        : '未识别为 ClawHub 安装，已跳过详情请求。若需对照 ClawHub，请在「发现」搜索同名技能。'}
                    </div>
                  )}
                </section>
              )}

              {detailLoading && <div className="skills-hub-inline-loading"><Loader2 className="skills-hub-spin" size={22} />拉取详情…</div>}
              {detailErr && <div className="skills-hub-banner skills-hub-banner--error">{detailErr}</div>}

              {!detailLoading && detailParsed && (
                <>
                  <p className="skills-hub-detail-slug">slug：<code>{detailParsed.slug}</code></p>
                  {detailParsed.version && <p className="skills-hub-detail-meta">版本：<strong>{detailParsed.version}</strong></p>}
                  {detailParsed.subtitle && <p className="skills-hub-detail-summary">{detailParsed.subtitle}</p>}

                  {/* Purity info for FlopsHub */}
                  {detailRegistry === 'flopshub' && detailParsed.isPurePrompt !== undefined && (
                    <div className="skills-hub-purity-info">
                      <PurityBadge isPure={detailParsed.isPurePrompt} confidence={detailParsed.purityConfidence} />
                      {detailParsed.purityReasoning && (
                        <p className="skills-hub-purity-reasoning">{detailParsed.purityReasoning}</p>
                      )}
                    </div>
                  )}

                  {/* Include versions toggle (ClawHub) */}
                  {detailRegistry === 'clawhub' && (
                    <label className="skills-hub-check">
                      <input type="checkbox" checked={includeVersions} onChange={(e) => {
                        const c = e.target.checked;
                        setIncludeVersions(c);
                        if (detailSlug.trim()) void fetchDetailForSlug(detailSlug, c, detailRegistry);
                      }} />
                      <span>附带版本列表</span>
                    </label>
                  )}

                  {/* Install actions (not shown for local-context without registry fetch) */}
                  {!detailLocalContext && (
                    <div className="skills-hub-install-block">
                      {/* Install to global (FlopsHub pure-prompt only) */}
                      {detailRegistry === 'flopshub' && detailParsed.isPurePrompt === true && (
                        <div className="skills-hub-install-row skills-hub-install-row--global">
                          <button
                            type="button"
                            className="skills-hub-primary-btn skills-hub-primary-btn--global"
                            onClick={doInstallGlobal}
                            disabled={installGlobalLoading}
                          >
                            {installGlobalLoading ? <><Loader2 className="skills-hub-spin" size={16} />安装中…</> : <><Cloud size={16} />安装到全局</>}
                          </button>
                          <span className="skills-hub-install-hint">不需要执行端，任何设备均可激活</span>
                        </div>
                      )}
                      {installGlobalMsg && (
                        <p className={installGlobalMsg.ok ? 'skills-hub-install-ok' : 'skills-hub-banner skills-hub-banner--error'}>
                          {installGlobalMsg.text}
                        </p>
                      )}

                      {/* Install to executor */}
                      <div className="skills-hub-install-row">
                        <label className="skills-hub-field skills-hub-field--grow">
                          <span>安装到执行端</span>
                          <select value={executorId} onChange={(e) => setExecutorId(e.target.value)}>
                            <option value="">选择可用设备</option>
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
                          onClick={doInstall}
                          disabled={installLoading || !detailSlug.trim()}
                        >
                          {installLoading ? <><Loader2 className="skills-hub-spin" size={16} />安装中…</> : <><Download size={16} />安装此技能</>}
                        </button>
                      </div>
                      {installMsg && (
                        <p className={installMsg.ok ? 'skills-hub-install-ok' : 'skills-hub-banner skills-hub-banner--error'}>{installMsg.text}</p>
                      )}
                      <p className="skills-hub-install-hint">需要执行端具备安装能力并保持在线。</p>
                    </div>
                  )}

                  {/* Versions (ClawHub) */}
                  {Array.isArray(detailRaw?.versions) && detailRaw.versions.length > 0 && (
                    <details className="skills-hub-versions">
                      <summary>版本列表（{detailRaw.versions.length}）</summary>
                      <ul className="skills-hub-versions-list">
                        {detailRaw.versions.slice(0, 40).map((v, i) => (
                          <li key={i}>
                            <code>{String(v?.version ?? v?.id ?? i)}</code>
                            {v?.createdAt && <span className="skills-hub-muted"> · {String(v.createdAt)}</span>}
                          </li>
                        ))}
                      </ul>
                    </details>
                  )}

                  <button type="button" className="skills-hub-text-btn skills-hub-json-toggle" onClick={() => setDetailJsonOpen((v) => !v)}>
                    {detailJsonOpen ? '隐藏' : '查看'}原始 JSON
                  </button>
                  {detailJsonOpen && <pre className="skills-hub-json" tabIndex={0}>{JSON.stringify(detailRaw, null, 2)}</pre>}
                </>
              )}
            </div>
          </div>
        </div>
      )}

      {/* ── GitHub modal ── */}
      {githubModalOpen && (
        <div className="skills-hub-modal-root" role="presentation" onClick={(e) => { if (e.target === e.currentTarget) closeGithubModal(); }}>
          <div className="skills-hub-modal" role="dialog" aria-modal="true" aria-labelledby="skills-hub-github-modal-title">
            <div className="skills-hub-modal-head">
              <h3 id="skills-hub-github-modal-title" className="skills-hub-modal-title">从 GitHub 安装</h3>
              <button type="button" className="skills-hub-modal-close" onClick={closeGithubModal} aria-label="关闭"><X size={20} /></button>
            </div>
            <div className="skills-hub-modal-body">
              <p className="skills-hub-github-modal-hint">公开仓库 HTTPS 链接；仓库根目录须有 <code>SKILL.md</code>。</p>
              <label className="skills-hub-field">
                <span>仓库地址</span>
                <input type="url" value={githubUrl} onChange={(e) => setGithubUrl(e.target.value)} placeholder="https://github.com/owner/repo" />
              </label>
              <button type="button" className="skills-hub-github-advanced-toggle" onClick={() => setGithubModalAdvancedOpen((v) => !v)} aria-expanded={githubModalAdvancedOpen}>
                {githubModalAdvancedOpen ? <ChevronUp size={16} /> : <ChevronDown size={16} />}更多选项
              </button>
              {githubModalAdvancedOpen && (
                <div className="skills-hub-github-advanced-panel">
                  <label className="skills-hub-field">
                    <span>分支或 tag（可选）</span>
                    <input type="text" value={githubRef} onChange={(e) => setGithubRef(e.target.value)} placeholder="未在 URL 里写 /tree/… 时填写" />
                  </label>
                  <label className="skills-hub-field">
                    <span>安装目录名（可选）</span>
                    <input type="text" value={githubSkillSlug} onChange={(e) => setGithubSkillSlug(e.target.value)} placeholder="默认与仓库名相同" />
                  </label>
                  <label className="skills-hub-check">
                    <input type="checkbox" checked={githubOverwrite} onChange={(e) => setGithubOverwrite(e.target.checked)} />
                    <span>覆盖已存在目录</span>
                  </label>
                </div>
              )}
              <div className="skills-hub-install-row">
                <label className="skills-hub-field skills-hub-field--grow">
                  <span>安装到执行端</span>
                  <select value={executorId} onChange={(e) => setExecutorId(e.target.value)}>
                    <option value="">选择可用设备</option>
                    {onlineDevices.map((d) => (
                      <option key={d.device_id} value={d.device_id}>
                        {(d.device_name || d.device_id) + (d.workspace_root ? ` — ${d.workspace_root}` : '')}
                      </option>
                    ))}
                  </select>
                </label>
                <button type="button" className="skills-hub-primary-btn" onClick={doGitHubInstall} disabled={githubInstallLoading || !githubUrl.trim()}>
                  {githubInstallLoading ? <><Loader2 className="skills-hub-spin" size={16} />安装中…</> : <><Download size={16} />开始安装</>}
                </button>
              </div>
              {githubInstallMsg && (
                <p className={githubInstallMsg.ok ? 'skills-hub-install-ok' : 'skills-hub-banner skills-hub-banner--error'}>{githubInstallMsg.text}</p>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );

  /* ── inner functions (need closure) ── */
  function runSearch() {
    const q = searchQ.trim();
    if (!q) { setSearchErr('请输入搜索内容'); return; }
    setSearchErr(null);
    setSearchLoading(true);
    setSearchActive(true);
    setLastSearchLabel(q);
    (async () => {
      try {
        const u = `${API_SEARCH}?registry=${encodeURIComponent(registry)}&q=${encodeURIComponent(q)}&limit=30`;
        const r = await fetch(u, { headers: getAuthHeaders() });
        const data = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(data?.detail || data?.error || `HTTP ${r.status}`);
        if (!data.success) throw new Error(data.error || '请求失败');
        setSearchResults(Array.isArray(data.results) ? data.results : []);
      } catch (e) {
        setSearchErr(e?.message || String(e));
        setSearchResults([]);
      } finally {
        setSearchLoading(false);
      }
    })();
  }

  function leaveSearchMode() {
    setSearchActive(false);
    setSearchResults([]);
    setSearchErr(null);
    setLastSearchLabel('');
  }

  function openGithubModal() {
    setGithubInstallMsg(null);
    setGithubModalAdvancedOpen(false);
    setGithubModalOpen(true);
  }

  function closeGithubModal() {
    setGithubModalOpen(false);
  }
}

/* ─────────────────── Sub-panels ─────────────────── */

function GlobalSkillsPanel({ globalSkills, globalLoading, globalErr, globalActionMsg, deletingGlobalSlug, highlightedGlobalKey, globalCardRefs, onDelete, onRefresh }) {
  const { native_skills = [], global_skills = [] } = globalSkills;

  return (
    <>
      <p className="skills-hub-section-desc">
        <Globe size={13} aria-hidden style={{ verticalAlign: 'middle', marginRight: 4 }} />
        <strong>全局技能</strong>在任意设备的对话中均可通过 <code>invoke_skill</code> 激活，无需执行端。
        仅限<strong>纯提示词技能</strong>（不依赖本地脚本或工具）。
        内置技能由平台预装，不可卸载。
      </p>

      {globalActionMsg && (
        <div className={`skills-hub-banner ${globalActionMsg.ok ? 'skills-hub-banner--success' : 'skills-hub-banner--error'}`} role="status">
          {globalActionMsg.text}
        </div>
      )}

      {globalLoading && (
        <div className="skills-hub-inline-loading"><Loader2 className="skills-hub-spin" size={20} />加载中…</div>
      )}
      {globalErr && <div className="skills-hub-banner skills-hub-banner--error">{globalErr}</div>}

      {!globalLoading && !globalErr && (
        <>
          {/* Native skills */}
          <div className="skills-hub-global-section">
            <div className="skills-hub-global-section-head">
              <Star size={15} strokeWidth={1.75} aria-hidden />
              <span>内置技能</span>
              <span className="skills-hub-global-count">{native_skills.length}</span>
            </div>
            {native_skills.length === 0 ? (
              <div className="skills-hub-empty skills-hub-empty--soft skills-hub-empty--sm">暂无内置技能。</div>
            ) : (
              <div className="skills-hub-card-grid skills-hub-card-grid--global">
                {native_skills.map((sk) => {
                  const gkey = `native:${String(sk.slug || '').trim().toLowerCase()}`;
                  return (
                  <div
                    key={sk.slug}
                    ref={(el) => {
                      if (!globalCardRefs?.current) return;
                      if (el) globalCardRefs.current.set(gkey, el);
                      else globalCardRefs.current.delete(gkey);
                    }}
                    className={`skills-hub-card skills-hub-card--global skills-hub-card--native${highlightedGlobalKey === gkey ? ' is-highlighted' : ''}`}
                  >
                    <span className="skills-hub-card-slug">{sk.slug}</span>
                    <span className="skills-hub-card-badge skills-hub-card-badge--native">内置</span>
                    {sk.description && <span className="skills-hub-card-desc">{sk.description.slice(0, 120)}</span>}
                    <span className="skills-hub-card-hint">
                      <Cloud size={12} aria-hidden />对话中用 <code>invoke_skill</code> 激活
                    </span>
                  </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* User global skills */}
          <div className="skills-hub-global-section">
            <div className="skills-hub-global-section-head">
              <Cloud size={15} strokeWidth={1.75} aria-hidden />
              <span>我的全局技能</span>
              <span className="skills-hub-global-count">{global_skills.length}</span>
            </div>
            {global_skills.length === 0 ? (
              <div className="skills-hub-empty skills-hub-empty--soft skills-hub-empty--sm">
                暂无全局技能。在「已安装」列表中点「转移为全局」，或从 FlopsHub 直接「安装到全局」。
              </div>
            ) : (
              <div className="skills-hub-card-grid skills-hub-card-grid--global">
                {global_skills.map((sk) => {
                  const srcLabel = formatSkillSourceLabel(sk.source);
                  const isDeleting = deletingGlobalSlug === sk.slug;
                  const gkey = `global:${String(sk.slug || '').trim().toLowerCase()}`;
                  return (
                    <div
                      key={sk.slug}
                      ref={(el) => {
                        if (!globalCardRefs?.current) return;
                        if (el) globalCardRefs.current.set(gkey, el);
                        else globalCardRefs.current.delete(gkey);
                      }}
                      className={`skills-hub-card skills-hub-card--global${highlightedGlobalKey === gkey ? ' is-highlighted' : ''}`}
                    >
                      <div className="skills-hub-global-card-main">
                        <span className="skills-hub-card-slug">{sk.slug}</span>
                        <span className="skills-hub-card-source">
                          <span className="skills-hub-card-source-label">{srcLabel.label}</span>
                          {srcLabel.sub && <span className="skills-hub-card-source-sub" title={srcLabel.sub}>{srcLabel.sub.slice(0, 60)}</span>}
                        </span>
                        {sk.description && <span className="skills-hub-card-desc">{sk.description.slice(0, 120)}</span>}
                        {sk.installed_at && <span className="skills-hub-card-hint">安装于 {sk.installed_at.replace('T', ' ').replace('Z', '')}</span>}
                      </div>
                      <button
                        type="button"
                        className="skills-hub-uninstall-btn"
                        disabled={isDeleting}
                        onClick={() => onDelete(sk.slug)}
                        title="卸载此全局技能"
                      >
                        {isDeleting ? <Loader2 className="skills-hub-spin" size={16} aria-hidden /> : <Trash2 size={16} aria-hidden />}
                        <span>{isDeleting ? '卸载中…' : '卸载'}</span>
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </>
      )}
    </>
  );
}

function InstalledPanel({ installedEntries, sharedDeviceIds, installedActionMsg, uninstallingKey, transferringKey, transferMsgs, highlightedInstalledKey, installedCardRefs, onUninstall, onTransfer, onOpenDetail, installedEntryKey }) {
  return (
    <>
      <p className="skills-hub-section-desc">
        数据来自各执行端上报的 workspace_skills；来源取自各技能文件夹内 <code>flops-skill-source.json</code>。
        纯提示词技能可点「转移为全局」，无需执行端即可在任何设备激活。
      </p>
      {installedActionMsg && (
        <div className={`skills-hub-banner ${installedActionMsg.ok ? 'skills-hub-banner--success' : 'skills-hub-banner--error'}`} role="status">
          {installedActionMsg.text}
        </div>
      )}
      {installedEntries.length === 0 ? (
        <div className="skills-hub-empty skills-hub-empty--soft">
          暂无已记录技能。请保持 Flops 桌面执行端在线，或切换到「发现」安装。
        </div>
      ) : (
        <div className="skills-hub-card-grid skills-hub-card-grid--installed">
          {installedEntries.map((en) => {
            const ukey = installedEntryKey(en);
            const isUninstalling = uninstallingKey === ukey;
            const isTransferring = transferringKey === ukey;
            const transferMsg = transferMsgs[ukey];
            const srcLbl = formatSkillSourceLabel(en.skill_source);
            return (
              <div
                key={ukey}
                ref={(el) => {
                  if (!installedCardRefs?.current) return;
                  if (el) installedCardRefs.current.set(ukey, el);
                  else installedCardRefs.current.delete(ukey);
                }}
                className={`skills-hub-card skills-hub-card--installed skills-hub-installed-card${highlightedInstalledKey === ukey ? ' is-highlighted' : ''}`}
              >
                <button type="button" className="skills-hub-installed-card-main" onClick={() => onOpenDetail(en)}>
                  <span className="skills-hub-card-slug">{en.skill_slug}</span>
                  <span className="skills-hub-card-source">
                    <span className="skills-hub-card-source-label">{srcLbl.label}</span>
                    {srcLbl.sub && (
                      <span className="skills-hub-card-source-sub" title={srcLbl.sub}>
                        {srcLbl.sub.length > 72 ? `${srcLbl.sub.slice(0, 72)}…` : srcLbl.sub}
                      </span>
                    )}
                  </span>
                  {en.description && <span className="skills-hub-card-desc">{en.description.slice(0, 120)}</span>}
                  <span className="skills-hub-card-device"><Monitor size={12} aria-hidden />{en._device_name}{en._online ? '' : ' · 离线'}</span>
                </button>

                {transferMsg && (
                  <p className={`skills-hub-transfer-msg ${transferMsg.ok ? 'skills-hub-transfer-msg--ok' : 'skills-hub-transfer-msg--err'}`}>
                    {transferMsg.ok ? <CheckCircle2 size={13} aria-hidden /> : <AlertCircle size={13} aria-hidden />}
                    {transferMsg.text}
                  </p>
                )}

                <div className="skills-hub-installed-card-actions">
                  <button
                    type="button"
                    className="skills-hub-transfer-btn"
                    disabled={!en._online || isTransferring || isUninstalling}
                    title={en._online ? '评估后转移为云端全局技能（AI 会检查是否为纯提示词技能）' : '执行端离线'}
                    onClick={() => onTransfer(en)}
                  >
                    {isTransferring ? <Loader2 className="skills-hub-spin" size={15} aria-hidden /> : <ArrowUpFromLine size={15} aria-hidden />}
                    <span>{isTransferring ? '评估中…' : '转移为全局'}</span>
                  </button>
                  <button
                    type="button"
                    className="skills-hub-uninstall-btn"
                    disabled={
                      !en._online ||
                      sharedDeviceIds?.has(en._device_id) ||
                      String(en._device_id || '').includes('@shared:') ||
                      isUninstalling ||
                      isTransferring
                    }
                    title={
                      sharedDeviceIds?.has(en._device_id) || String(en._device_id || '').includes('@shared:')
                        ? '共享执行端不允许卸载机主本地技能'
                        : en._online
                          ? '从该设备工作区删除此技能文件夹'
                          : '执行端离线'
                    }
                    onClick={() => onUninstall(en)}
                  >
                    {isUninstalling ? <Loader2 className="skills-hub-spin" size={16} aria-hidden /> : <Trash2 size={16} aria-hidden />}
                    <span>{isUninstalling ? '卸载中…' : '卸载'}</span>
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </>
  );
}

function DiscoverPanel({ hotItems, hotLoading, hotErr, registry, onOpenDetail }) {
  if (hotErr) return <div className="skills-hub-banner skills-hub-banner--error">{hotErr}</div>;
  if (hotLoading && hotItems.length === 0) {
    return (
      <div className="skills-hub-skeleton-grid">
        {Array.from({ length: 8 }).map((_, i) => <div key={i} className="skills-hub-skeleton-card" />)}
      </div>
    );
  }
  if (hotItems.length === 0) {
    return <div className="skills-hub-empty skills-hub-empty--soft">当前排序下暂无条目。可切换上方排序，或使用顶部语义搜索。</div>;
  }
  return (
    <div className="skills-hub-card-grid">
      {hotItems.map((it) => {
        const slug = pickSlug(it);
        const ver = it?.latestVersion?.version ?? it?.version ?? '';
        const sum = String(it?.summary ?? it?.description ?? '').trim();
        const isPure = it?.is_pure_prompt;
        return (
          <button key={`${slug}-${it?.updatedAt ?? ''}`} type="button" className="skills-hub-card" onClick={() => onOpenDetail(slug)}>
            <span className="skills-hub-card-slug">{slug}</span>
            {ver && <span className="skills-hub-card-ver">v{ver}</span>}
            {isPure !== undefined && <PurityBadge isPure={isPure} confidence={it?.purity_confidence} />}
            {sum && <span className="skills-hub-card-desc">{sum.slice(0, 140)}</span>}
          </button>
        );
      })}
    </div>
  );
}
