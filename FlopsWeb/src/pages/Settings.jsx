import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import {
  ArrowUpDown,
  Bell,
  BrainCog,
  ChartColumn,
  Check,
  ChevronDown,
  ChevronRight,
  CircleHelp,
  Cpu,
  Github,
  GripVertical,
  Info,
  Monitor,
  Plus,
  SlidersHorizontal,
  X,
  Zap,
} from 'lucide-react';
import { SETTINGS_AGENT_MEMORY_HASH, settingsSectionHref } from '../constants/settingsNavigation.js';
import { FLOPS_MODELS_CONFIG_REFRESH_EVENT } from '../constants.js';
import {
  groupModelsByProvider,
  getAllowlistProviderKeyFromModelId,
  providerKeyLabel,
  marketIdOf,
} from '../utils/models.js';
import { useAuthContext } from '../userSystem/app/index.js';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import AccountMenu from '../components/AccountMenu';
import AboutVersionPanel from '../components/AboutVersionPanel.jsx';
import ModelCapabilityIcons from '../components/ModelCapabilityIcons.jsx';
import { DevicesSettingsPanel } from './Devices.jsx';
import FieldTemplateBar from '../components/FieldTemplateBar';
import UsageStatsPanel from '../components/UsageStatsPanel';
import { API_AGENT_FIELD_TEMPLATES } from '../constants/agentFieldTemplates.js';
import {
  USD_CNY_REFERENCE_NOTE,
  USD_TO_CNY_FIXED,
  USAGE_CURRENCY_USD,
  USAGE_CURRENCY_CNY,
  USAGE_CURRENCY_BOTH,
} from '../constants/pricingDisplay.js';
import {
  COLOR_THEME_DARK,
  COLOR_THEME_LIGHT,
  COLOR_THEME_SYSTEM,
} from '../utils/colorTheme.js';
import SettingsSkillsSection from './SettingsSkillsSection.jsx';
import GithubIntegrationPanel from './GithubIntegrationPanel.jsx';
import { getTransportPubkey } from '../userSystem/index.js';
// 客户端消息加密原语已从 userSystem 搬到 chat-ui(K_agent / AES primitive)。
import {
  base64ToBytes,
  deriveKAgentFromBlob,
  getCachedKAgent,
  setCachedKAgent,
  wrapKAgentForWire,
} from '../flops-chat-ui';
import './Settings.css';

/**
 * encrypted agent 在 /api/agentf GET/PUT 上需要带 X-Flops-K-Agent-Wire header，
 * server 端拿到后用 transport.priv 解出 K_agent 进 contextvar 才能解/加密
 * soul/memory/memory_recent/memory_days 等字段。
 *
 * 没缓存时优先 fetch /api/agent/profile 拿 k_agent_blob 再用本地 K_user 派生。
 * 不是 encrypted agent / 没 K_user / fetch 失败 → 返 null（不影响明文 agent 走老路径）。
 */
async function _buildKAgentWireHeader(agentId, baseHeaders) {
  const aid = String(agentId || '').trim();
  if (!aid) return null;
  let kAgent = getCachedKAgent(aid);
  if (!kAgent) {
    try {
      const profRes = await fetch(
        `/api/agent/profile?agent_id=${encodeURIComponent(aid)}`,
        { headers: baseHeaders },
      );
      if (!profRes.ok) return null;
      const prof = await profRes.json();
      if (!prof?.encrypted || !prof?.k_agent_blob) return null;
      const kUserStr = window.localStorage?.getItem('flops_kUser');
      if (!kUserStr) return null;
      const kUserBytes = base64ToBytes(kUserStr);
      kAgent = deriveKAgentFromBlob(prof.k_agent_blob, kUserBytes);
      setCachedKAgent(aid, kAgent);
    } catch {
      return null;
    }
  }
  if (!kAgent) return null;
  try {
    const pub = await getTransportPubkey();
    return wrapKAgentForWire(kAgent, pub);
  } catch {
    return null;
  }
}

async function _headersWithKAgent(baseHeaders, agentId) {
  const wire = await _buildKAgentWireHeader(agentId, baseHeaders);
  if (!wire) return baseHeaders;
  return { ...baseHeaders, 'X-Flops-K-Agent-Wire': wire };
}

const API_USAGE = '/api/user/usage-summary';
const API_AGENT_IDS = '/api/agentf/agent-ids';
const API_AGENT_ORDER = '/api/agentf/agent-order';
const API_AGENT_PROFILE = '/api/agent/profile';
const API_MODELS_CONFIG = '/api/models/config';
const API_MODELS_ALLOWLIST = '/api/models/allowlist';
const API_MODELS_PROVIDER_ALLOWLIST = '/api/models/provider_allowlist';
const API_MODELS_PROVIDER_KEY = '/api/models/provider_key';
const API_MODELS_PROVIDER_KEY_TEST = '/api/models/provider_key/test';
const API_SIWC_AUTHORIZE_URL = '/api/user/siwc/authorize-url';
const API_SIWC_EXCHANGE = '/api/user/siwc/exchange';
const API_SIWC_DISCONNECT = '/api/user/siwc/disconnect';
const API_PUSH_PREFS = '/api/push/apns/prefs';

/** 与 backend/common/push_apns.py 的 _PREFS_DEFAULTS 同步；服务端默认全开。 */
const NOTIFICATION_PREF_ROWS = [
  {
    key: 'need_confirm',
    label: '高危操作待确认',
    desc: '本地敏感命令需要你点击确认才能继续时',
  },
  {
    key: 'turn_done',
    label: '本轮完成',
    desc: '一轮 agent 跑完且耗时 ≥ 60 秒时（短轮次不打扰）',
  },
  {
    key: 'turn_failed',
    label: '本轮中断',
    desc: '一轮对话因错误或超时中断时',
  },
];
const AGENT_NAME_MAX = 64;
const AUTO_SAVE_PROFILE_MS = 450;

function normalizeFieldTemplatesFromApi(data, targetKey) {
  if (!data || typeof data !== 'object') return [];
  const by = data.by_target;
  if (!by || typeof by !== 'object') return [];
  const arr = by[targetKey];
  if (!Array.isArray(arr)) return [];
  return arr.filter(
    (t) =>
      t &&
      typeof t === 'object' &&
      typeof t.id === 'string' &&
      typeof t.label === 'string' &&
      typeof t.content === 'string',
  );
}

function agentfFileUrl(relativePath, forWrite = false) {
  const q = new URLSearchParams({ file: relativePath });
  if (!forWrite) q.set('meta', '1');
  return `/api/agentf?${q.toString()}`;
}

function localCalendarToday() {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function normalizeComparableText(v) {
  return String(v ?? '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
}

/** 顺序与合法 key 以服务端 `allowlist_provider_catalog` 为准 */
function normalizeAllowlistProviderKeys(arr, catalog) {
  const orderKeys = Array.isArray(catalog) ? catalog.map((e) => e && e.key).filter(Boolean) : [];
  const labelToKey = Object.fromEntries(
    (Array.isArray(catalog) ? catalog : [])
      .filter((e) => e && e.label)
      .map((e) => [String(e.label), e.key]),
  );
  const keySet = new Set(orderKeys);
  const seen = new Set();
  for (const x of Array.isArray(arr) ? arr : []) {
    const s = String(x).trim();
    if (!s) continue;
    let k = null;
    if (keySet.size) {
      if (keySet.has(s)) k = s;
      else if (keySet.has(s.toLowerCase())) k = s.toLowerCase();
      else k = labelToKey[s] || null;
    } else {
      k = s;
    }
    if (k && (!keySet.size || keySet.has(k)) && !seen.has(k)) seen.add(k);
  }
  if (seen.size === 0) {
    return orderKeys.length ? orderKeys.slice() : [];
  }
  return orderKeys.length ? orderKeys.filter((k) => seen.has(k)) : Array.from(seen);
}

function providerKeysFromConfigResponse(res) {
  const cat = res?.allowlist_provider_catalog;
  const raw = Array.isArray(res?.allowlist_provider_keys)
    ? res.allowlist_provider_keys
    : Array.isArray(res?.allowlist_provider_labels)
      ? res.allowlist_provider_labels
      : null;
  if (raw == null) {
    return normalizeAllowlistProviderKeys([], cat);
  }
  return normalizeAllowlistProviderKeys(raw, cat);
}

function notifyModelsConfigChanged() {
  try {
    window.dispatchEvent(new CustomEvent(FLOPS_MODELS_CONFIG_REFRESH_EVENT));
  } catch {
    /* ignore */
  }
}

function lastNDatesLocal(n) {
  const out = [];
  for (let i = 0; i < n; i++) {
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    d.setDate(d.getDate() - i);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    out.push(`${y}-${m}-${day}`);
  }
  return out;
}

function isValidAgentId(raw) {
  const s = String(raw || '').trim();
  if (!s || s.includes('/')) return false;
  return /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(s);
}

function soulFilePath(agentId) {
  return `${String(agentId || '').trim()}/SOUL.md`;
}

const soulAgentfUrl = (agentId, forWrite = false) => agentfFileUrl(soulFilePath(agentId), forWrite);

const SETTINGS_SECTIONS = [
  { id: 'prefs', label: '偏好设置', Icon: SlidersHorizontal },
  { id: 'notifications', label: '提醒', Icon: Bell },
  { id: 'models', label: '模型', Icon: Cpu },
  { id: 'usage', label: '用量统计', Icon: ChartColumn },
  { id: 'agents', label: '身份与记忆', Icon: BrainCog },
  { id: 'devices', label: '可用设备', Icon: Monitor },
  { id: 'skills', label: '技能管理', Icon: Zap },
  { id: 'integrations', label: '集成', Icon: Github },
  { id: 'about', label: '关于 Flops', Icon: Info },
];

const SETTINGS_SECTION_IDS = new Set(SETTINGS_SECTIONS.map((s) => s.id));
/** 身份与记忆 顶栏问号：自定义浮层说明 Agent 概念 */
const AGENTS_PAGE_HELP_HINT =
  'Agent 是独立的对话角色：各自拥有人设、说话风格与记忆等设定。你与助手的每一次对话都会与当前选中的 Agent 绑定。';
const LS_SETTINGS_ACTIVE_SECTION = 'flops.settings.activeSection';

function readStoredActiveSection() {
  try {
    const raw = localStorage.getItem(LS_SETTINGS_ACTIVE_SECTION);
    if (typeof raw === 'string' && SETTINGS_SECTION_IDS.has(raw)) return raw;
  } catch {
    /* private mode / quota */
  }
  return 'prefs';
}

/** 首屏：路径段 > hash 深链 > localStorage（与 URL 同步 effect 一致） */
function readInitialActiveSectionFromLocation() {
  if (typeof window === 'undefined') return 'prefs';
  try {
    const m = window.location.pathname.match(/^\/settings\/([^/]+)$/);
    if (m && SETTINGS_SECTION_IDS.has(m[1])) return m[1];
    const hash = (window.location.hash || '').replace(/^#/, '');
    if (hash === SETTINGS_AGENT_MEMORY_HASH) return 'agents';
  } catch {
    /* ignore */
  }
  return readStoredActiveSection();
}

const AGENT_FILE_TABS = [
  { id: 'basic', label: '基本与 SOUL' },
  { id: 'memory-long', label: '长期记忆' },
  { id: 'memory-recent', label: '近期记忆' },
  { id: 'memory-day', label: '每日记忆' },
  { id: 'other-actions', label: '其他操作' },
];

/** 与 FlowDoc 侧栏拖拽类似：持久化到 localStorage，键名带 flops 前缀以免与 FlowDoc 冲突 */
const LS_SETTINGS_SECTION_NAV_W = 'flops.settings.sectionNavWidth';
const LS_SETTINGS_AGENTS_RAIL_W = 'flops.settings.agentsRailWidth';
const SETTINGS_SECTION_NAV_W = { def: 180, min: 120, max: 420 };
const SETTINGS_AGENTS_RAIL_W = { def: 168, min: 120, max: 480 };

function readStoredPaneWidth(key, spec) {
  try {
    const raw = localStorage.getItem(key);
    if (raw == null || raw === '') return spec.def;
    const n = parseInt(raw, 10);
    if (!Number.isFinite(n)) return spec.def;
    return Math.max(spec.min, Math.min(spec.max, n));
  } catch {
    return spec.def;
  }
}

function formatMemoryDayTabLabel(iso) {
  const t = localCalendarToday();
  if (iso === t) return '今天';
  return iso.slice(5);
}

export default function Settings({ onClose }) {
  const location = useLocation();
  const navigate = useNavigate();
  const { user, authenticated, getAuthHeaders, logout } = useAuthContext();
  const {
    showTokenUsageInChat,
    setShowTokenUsageInChat,
    hideShortThinking,
    setHideShortThinking,
    usageCurrencyDisplay,
    setUsageCurrencyDisplay,
    colorThemeMode,
    setColorThemeMode,
    prefsLoaded,
  } = useDisplaySettings();
  const [usageSummary, setUsageSummary] = useState(null);
  const [usageErr, setUsageErr] = useState(null);
  const [usageLoading, setUsageLoading] = useState(true);
  // 「提醒」分区：服务端持久化（按用户）；UI 层乐观更新 + 失败回滚
  const [pushPrefs, setPushPrefs] = useState(null);
  const [pushPrefsLoading, setPushPrefsLoading] = useState(false);
  const [pushPrefsErr, setPushPrefsErr] = useState(null);
  /** 当前正在写入的 kind（同时只允许一个 PUT 在飞），用来给对应行加 disabled */
  const [pushPrefsBusyKey, setPushPrefsBusyKey] = useState(null);
  const [activeSection, setActiveSection] = useState(readInitialActiveSectionFromLocation);
  const activeSectionMeta = useMemo(
    () => SETTINGS_SECTIONS.find((s) => s.id === activeSection),
    [activeSection],
  );
  const [agentIds, setAgentIds] = useState([]);
  const [agentReorderMode, setAgentReorderMode] = useState(false);
  const [agentsLoading, setAgentsLoading] = useState(false);
  const [agentsErr, setAgentsErr] = useState(null);
  const [selectedAgentId, setSelectedAgentId] = useState(null);
  const [agentFileTab, setAgentFileTab] = useState('basic');

  const [soulText, setSoulText] = useState('');
  const [soulMax, setSoulMax] = useState(32000);
  const [soulLoading, setSoulLoading] = useState(false);
  const [agentSoulMemorySaving, setAgentSoulMemorySaving] = useState(false);
  const [soulErr, setSoulErr] = useState(null);
  const [soulOk, setSoulOk] = useState(false);

  const [displayName, setDisplayName] = useState('');
  const [callName, setCallName] = useState('');
  const [profileSaving, setProfileSaving] = useState(false);
  const [profileErr, setProfileErr] = useState(null);
  const [profileOk, setProfileOk] = useState(false);

  const [soulQuickTemplates, setSoulQuickTemplates] = useState([]);
  const [memoryLongTemplates, setMemoryLongTemplates] = useState([]);
  const [memoryRecentTemplates, setMemoryRecentTemplates] = useState([]);
  const [defaultNewAgentSoul, setDefaultNewAgentSoul] = useState('');
  const [fieldTemplatesLoading, setFieldTemplatesLoading] = useState(false);
  const [fieldTemplatesErr, setFieldTemplatesErr] = useState(null);

  const [memoryLongText, setMemoryLongText] = useState('');
  const [memoryLongMax, setMemoryLongMax] = useState(32000);
  const [memoryLongErr, setMemoryLongErr] = useState(null);
  const [memoryLongOk, setMemoryLongOk] = useState(false);

  const [memoryRecentText, setMemoryRecentText] = useState('');
  const [memoryRecentMax, setMemoryRecentMax] = useState(12000);
  const [memoryRecentErr, setMemoryRecentErr] = useState(null);
  const [memoryRecentOk, setMemoryRecentOk] = useState(false);

  const [memoryDayText, setMemoryDayText] = useState('');
  const [memoryDayMax, setMemoryDayMax] = useState(8000);
  const [memoryDayDate, setMemoryDayDate] = useState('');
  const [memoryDayErr, setMemoryDayErr] = useState(null);
  const [memoryDayOk, setMemoryDayOk] = useState(false);
  const [otherOpsErr, setOtherOpsErr] = useState(null);
  const [otherOpsOk, setOtherOpsOk] = useState(null);
  const [agentDeleteLoading, setAgentDeleteLoading] = useState(false);
  const [agentImportLoading, setAgentImportLoading] = useState(false);
  const importFileInputRef = useRef(null);
  const agentDragIdRef = useRef(null);

  const [modelConfigForSettings, setModelConfigForSettings] = useState(null);
  const [defaultModelSaving, setDefaultModelSaving] = useState(false);
  const [defaultModelError, setDefaultModelError] = useState('');
  const defaultModelBusy = useRef(false);
  const defaultModelOptions = Object.entries(modelConfigForSettings?.available_models || {});
  const defaultModel = modelConfigForSettings?.selected_model || '';

  async function handleDefaultModelChange(model) {
    if (!model || model === defaultModel || defaultModelBusy.current || modelAllowlistLoading) return;
    if (!defaultModelOptions.some(([, value]) => value === model)) return;
    defaultModelBusy.current = true;
    setDefaultModelSaving(true);
    setDefaultModelError('');
    try {
      // 不传 conversation_id：只修改用户默认模型。
      const response = await fetch('/api/models/select', {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ model }),
      });
      if (!response.ok) throw new Error((await response.text()) || `HTTP ${response.status}`);
      const result = await response.json();
      if (result?.ok === false) throw new Error(result.error || '保存失败');
      setModelConfigForSettings((prev) => ({ ...prev, ...result, selected_model: result.selected_model || model }));
      notifyModelsConfigChanged();
    } catch (error) {
      setDefaultModelError(`保存默认模型失败：${error?.message || String(error)}`);
    } finally {
      defaultModelBusy.current = false;
      setDefaultModelSaving(false);
    }
  }
  const [allowlistSelectedIds, setAllowlistSelectedIds] = useState([]);
  const [allowlistProviderKeys, setAllowlistProviderKeys] = useState(() => []);
  const [allowlistSaveError, setAllowlistSaveError] = useState('');
  const [allowlistProvidersExpanded, setAllowlistProvidersExpanded] = useState(() => ({}));
  const [modelAllowlistLoading, setModelAllowlistLoading] = useState(false);
  // BYOK：每供应商 API key 输入草稿 + 保存中状态
  const [providerKeyDrafts, setProviderKeyDrafts] = useState(() => ({}));
  const [providerKeySaving, setProviderKeySaving] = useState(() => ({}));
  // BYOK「添加订阅」：两步弹窗。step='pick'(选供应商,带搜索) → 'config'(填 token+测试+创建)；''=关闭
  const [addProviderStep, setAddProviderStep] = useState('');
  const [addProviderSearch, setAddProviderSearch] = useState('');
  const [addProviderType, setAddProviderType] = useState('');
  const [addProviderToken, setAddProviderToken] = useState('');
  const [addProviderTesting, setAddProviderTesting] = useState(false);
  const [addProviderTestResult, setAddProviderTestResult] = useState(null); // {ok, message} | null
  const [addProviderSaving, setAddProviderSaving] = useState(false);
  // ChatGPT 订阅（SIWC）：官方只允许本机回调，Web 版靠用户把地址栏 URL 粘回来换令牌
  const [siwcCallbackUrl, setSiwcCallbackUrl] = useState('');
  const [siwcBusy, setSiwcBusy] = useState(''); // '' | 'login' | 'exchange' | 'disconnect'
  const [siwcError, setSiwcError] = useState('');
  // 错误出自哪一步：换码失败要额外给一段"重新拿链接"的指引（授权码一次性）
  const [siwcErrorStep, setSiwcErrorStep] = useState(''); // '' | 'login' | 'exchange' | 'disconnect'
  const [siwcAuthOpened, setSiwcAuthOpened] = useState(false);
  // 网页粘贴流程是否展开：未连接时点"仍要在网页上配置"、已连接时点"重新登录"才展开
  const [siwcWebFlowOpen, setSiwcWebFlowOpen] = useState(false);

  const selectedAgentIdRef = useRef(null);
  const profileBaselineRef = useRef({ agentId: null, displayName: '', callName: '' });
  const soulBaselineRef = useRef({ agentId: null, text: '' });
  const memoryLongBaselineRef = useRef({ agentId: null, text: '' });
  const memoryRecentBaselineRef = useRef({ agentId: null, text: '' });
  const memoryDayBaselineRef = useRef({ agentId: null, date: '', text: '' });

  const [settingsSectionNavWidth, setSettingsSectionNavWidth] = useState(() =>
    readStoredPaneWidth(LS_SETTINGS_SECTION_NAV_W, SETTINGS_SECTION_NAV_W),
  );
  const [agentsRailWidth, setAgentsRailWidth] = useState(() =>
    readStoredPaneWidth(LS_SETTINGS_AGENTS_RAIL_W, SETTINGS_AGENTS_RAIL_W),
  );
  const settingsSectionNavWidthRef = useRef(settingsSectionNavWidth);
  const agentsRailWidthRef = useRef(agentsRailWidth);
  const [resizeTarget, setResizeTarget] = useState(null);
  const resizeStartXRef = useRef(0);
  const resizeStartWidthRef = useRef(0);

  const [agentsHelpTipOpen, setAgentsHelpTipOpen] = useState(false);
  const [agentsHelpTipCoords, setAgentsHelpTipCoords] = useState(null);
  const agentsHelpAnchorRef = useRef(null);
  const agentsHelpLeaveTimerRef = useRef(null);

  const openAgentsHelpTip = useCallback(() => {
    if (agentsHelpLeaveTimerRef.current != null) {
      window.clearTimeout(agentsHelpLeaveTimerRef.current);
      agentsHelpLeaveTimerRef.current = null;
    }
    setAgentsHelpTipOpen(true);
  }, []);

  const scheduleCloseAgentsHelpTip = useCallback(() => {
    agentsHelpLeaveTimerRef.current = window.setTimeout(() => {
      agentsHelpLeaveTimerRef.current = null;
      setAgentsHelpTipOpen(false);
      setAgentsHelpTipCoords(null);
    }, 200);
  }, []);

  useEffect(() => {
    return () => {
      if (agentsHelpLeaveTimerRef.current != null) {
        window.clearTimeout(agentsHelpLeaveTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (activeSection !== 'agents') {
      setAgentsHelpTipOpen(false);
      setAgentsHelpTipCoords(null);
    }
  }, [activeSection]);

  useLayoutEffect(() => {
    if (!agentsHelpTipOpen || !agentsHelpAnchorRef.current) {
      setAgentsHelpTipCoords(null);
      return;
    }
    const place = () => {
      const el = agentsHelpAnchorRef.current;
      if (!el) return;
      const r = el.getBoundingClientRect();
      const vw = window.innerWidth;
      const margin = 10;
      const maxW = Math.min(320, vw - margin * 2);
      let left = r.left;
      if (left + maxW > vw - margin) left = vw - margin - maxW;
      if (left < margin) left = margin;
      setAgentsHelpTipCoords({ top: r.bottom + 6, left, maxWidth: maxW });
    };
    place();
    window.addEventListener('resize', place);
    window.addEventListener('scroll', place, true);
    return () => {
      window.removeEventListener('resize', place);
      window.removeEventListener('scroll', place, true);
    };
  }, [agentsHelpTipOpen]);

  useEffect(() => {
    if (!agentsHelpTipOpen) return;
    const onKey = (e) => {
      if (e.key !== 'Escape') return;
      if (agentsHelpLeaveTimerRef.current != null) {
        window.clearTimeout(agentsHelpLeaveTimerRef.current);
        agentsHelpLeaveTimerRef.current = null;
      }
      setAgentsHelpTipOpen(false);
      setAgentsHelpTipCoords(null);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [agentsHelpTipOpen]);

  useEffect(() => {
    settingsSectionNavWidthRef.current = settingsSectionNavWidth;
  }, [settingsSectionNavWidth]);
  useEffect(() => {
    agentsRailWidthRef.current = agentsRailWidth;
  }, [agentsRailWidth]);

  useEffect(() => {
    if (!resizeTarget) return;
    const spec =
      resizeTarget === 'sectionNav'
        ? {
            min: SETTINGS_SECTION_NAV_W.min,
            max: SETTINGS_SECTION_NAV_W.max,
            key: LS_SETTINGS_SECTION_NAV_W,
            setW: setSettingsSectionNavWidth,
            refW: settingsSectionNavWidthRef,
          }
        : {
            min: SETTINGS_AGENTS_RAIL_W.min,
            max: SETTINGS_AGENTS_RAIL_W.max,
            key: LS_SETTINGS_AGENTS_RAIL_W,
            setW: setAgentsRailWidth,
            refW: agentsRailWidthRef,
          };

    const onMove = (e) => {
      const delta = e.clientX - resizeStartXRef.current;
      const next = Math.max(spec.min, Math.min(spec.max, resizeStartWidthRef.current + delta));
      spec.setW(next);
      spec.refW.current = next;
    };
    const onUp = () => {
      try {
        localStorage.setItem(spec.key, String(spec.refW.current));
      } catch {
        /* ignore quota / private mode */
      }
      setResizeTarget(null);
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };

    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', onUp);
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';

    return () => {
      document.removeEventListener('mousemove', onMove);
      document.removeEventListener('mouseup', onUp);
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    };
  }, [resizeTarget]);

  const startResizeSectionNav = useCallback((e) => {
    e.preventDefault();
    e.stopPropagation();
    resizeStartXRef.current = e.clientX;
    resizeStartWidthRef.current = settingsSectionNavWidthRef.current;
    setResizeTarget('sectionNav');
  }, []);

  const startResizeAgentsRail = useCallback((e) => {
    e.preventDefault();
    e.stopPropagation();
    resizeStartXRef.current = e.clientX;
    resizeStartWidthRef.current = agentsRailWidthRef.current;
    setResizeTarget('agentsRail');
  }, []);

  useEffect(() => {
    selectedAgentIdRef.current = selectedAgentId;
  }, [selectedAgentId]);

  const loadUsage = useCallback(async () => {
    setUsageLoading(true);
    setUsageErr(null);
    try {
      const r = await fetch(`${API_USAGE}?days=90`, { headers: getAuthHeaders() });
      if (!r.ok) {
        const t = await r.text();
        throw new Error(t || `HTTP ${r.status}`);
      }
      const data = await r.json();
      setUsageSummary(data);
    } catch (e) {
      setUsageErr(e?.message || String(e));
    } finally {
      setUsageLoading(false);
    }
  }, [getAuthHeaders]);

  useEffect(() => {
    loadUsage();
  }, [loadUsage]);

  const loadPushPrefs = useCallback(async () => {
    setPushPrefsLoading(true);
    setPushPrefsErr(null);
    try {
      const r = await fetch(API_PUSH_PREFS, { headers: getAuthHeaders() });
      if (!r.ok) {
        const t = await r.text();
        throw new Error(t || `HTTP ${r.status}`);
      }
      const data = await r.json();
      setPushPrefs(data && data.prefs ? data.prefs : null);
    } catch (e) {
      setPushPrefsErr(e?.message || String(e));
    } finally {
      setPushPrefsLoading(false);
    }
  }, [getAuthHeaders]);

  // 懒加载：只有进入「提醒」分区时才请求一次（首次 / 切换回来时若已有缓存就跳过）
  useEffect(() => {
    if (activeSection !== 'notifications') return;
    if (pushPrefs || pushPrefsLoading) return;
    loadPushPrefs();
  }, [activeSection, pushPrefs, pushPrefsLoading, loadPushPrefs]);

  const togglePushPref = useCallback(
    async (key, next) => {
      if (!pushPrefs || pushPrefsBusyKey) return;
      const previous = pushPrefs;
      setPushPrefs({ ...previous, [key]: next });
      setPushPrefsBusyKey(key);
      setPushPrefsErr(null);
      try {
        const r = await fetch(API_PUSH_PREFS, {
          method: 'PUT',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ prefs: { [key]: next } }),
        });
        if (!r.ok) {
          const t = await r.text();
          throw new Error(t || `HTTP ${r.status}`);
        }
        const data = await r.json();
        if (data && data.prefs) setPushPrefs(data.prefs);
      } catch (e) {
        setPushPrefs(previous);
        setPushPrefsErr(e?.message || String(e));
      } finally {
        setPushPrefsBusyKey(null);
      }
    },
    [pushPrefs, pushPrefsBusyKey, getAuthHeaders],
  );

  useEffect(() => {
    if (activeSection !== 'agents') setAgentReorderMode(false);
  }, [activeSection]);

  useEffect(() => {
    if (agentIds.length < 2) setAgentReorderMode(false);
  }, [agentIds.length]);

  const loadAgentIds = useCallback(async () => {
    setAgentsLoading(true);
    setAgentsErr(null);
    try {
      const r = await fetch(API_AGENT_IDS, { headers: getAuthHeaders() });
      if (!r.ok) {
        const t = await r.text();
        throw new Error(t || `HTTP ${r.status}`);
      }
      const data = await r.json();
      const ids = Array.isArray(data.agent_ids) ? data.agent_ids.map(String) : [];
      setAgentIds(ids);
      return ids;
    } catch (e) {
      setAgentsErr(e?.message || String(e));
      return [];
    } finally {
      setAgentsLoading(false);
    }
  }, [getAuthHeaders]);

  const handleAgentDragStart = useCallback((e, id) => {
    agentDragIdRef.current = id;
    e.dataTransfer.setData('text/plain', id);
    e.dataTransfer.effectAllowed = 'move';
  }, []);

  const handleAgentDragEnd = useCallback(() => {
    agentDragIdRef.current = null;
  }, []);

  const handleAgentRowDragOver = useCallback((e) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'move';
  }, []);

  const handleAgentRowDrop = useCallback(
    async (e, targetId) => {
      e.preventDefault();
      const fromId = (agentDragIdRef.current || e.dataTransfer.getData('text/plain') || '').trim();
      agentDragIdRef.current = null;
      if (!fromId || fromId === targetId) return;
      const from = agentIds.indexOf(fromId);
      const to = agentIds.indexOf(targetId);
      if (from < 0 || to < 0) return;
      const next = [...agentIds];
      const [item] = next.splice(from, 1);
      next.splice(to, 0, item);
      setAgentIds(next);
      setAgentsErr(null);
      try {
        const r = await fetch(API_AGENT_ORDER, {
          method: 'PUT',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ agent_ids: next }),
        });
        if (!r.ok) {
          const t = await r.text();
          throw new Error(t || `HTTP ${r.status}`);
        }
      } catch (err) {
        setAgentsErr(err?.message || String(err));
        void loadAgentIds();
      }
    },
    [agentIds, getAuthHeaders, loadAgentIds],
  );

  const loadFieldTemplates = useCallback(async () => {
    setFieldTemplatesLoading(true);
    setFieldTemplatesErr(null);
    try {
      const r = await fetch(API_AGENT_FIELD_TEMPLATES, { headers: getAuthHeaders() });
      if (!r.ok) {
        const t = await r.text();
        throw new Error(t || `HTTP ${r.status}`);
      }
      const data = await r.json();
      setSoulQuickTemplates(normalizeFieldTemplatesFromApi(data, 'soul'));
      setMemoryLongTemplates(normalizeFieldTemplatesFromApi(data, 'memory_long'));
      setMemoryRecentTemplates(normalizeFieldTemplatesFromApi(data, 'memory_recent'));
      const seed = data?.defaults?.new_agent_soul;
      if (typeof seed === 'string') setDefaultNewAgentSoul(seed);
    } catch (e) {
      setFieldTemplatesErr(e?.message || String(e));
      setSoulQuickTemplates([]);
    } finally {
      setFieldTemplatesLoading(false);
    }
  }, [getAuthHeaders]);

  useEffect(() => {
    if (activeSection !== 'agents') return;
    loadFieldTemplates();
  }, [activeSection, loadFieldTemplates]);

  useEffect(() => {
    if (activeSection !== 'agents') return;
    (async () => {
      const ids = await loadAgentIds();
      setSelectedAgentId((prev) => {
        if (prev && ids.includes(prev)) return prev;
        return ids[0] ?? null;
      });
    })();
  }, [activeSection, loadAgentIds]);

  useEffect(() => {
    if (activeSection !== 'models' || !authenticated) return;
    setAllowlistSaveError('');
    setModelAllowlistLoading(true);
    (async () => {
      try {
        const r = await fetch(API_MODELS_CONFIG, { headers: getAuthHeaders() });
        if (!r.ok) {
          const t = await r.text();
          throw new Error(t || `HTTP ${r.status}`);
        }
        const res = await r.json();
        const allModels = res?.all_models && typeof res.all_models === 'object' ? res.all_models : {};
        const ids = Array.isArray(res?.allowlist_ids) ? res.allowlist_ids : [];
        const prov = providerKeysFromConfigResponse(res);
        setAllowlistProviderKeys(prov);
        setModelConfigForSettings({
          ...res,
          all_models: allModels,
          allowlist_ids: ids,
          allowlist_provider_keys: prov,
          allowlist_provider_catalog: Array.isArray(res?.allowlist_provider_catalog)
            ? res.allowlist_provider_catalog
            : [],
          model_price_reference: res?.model_price_reference || {},
          // /models/config 新返回字段：能力画像 + 思考强度档（用于 allowlist 行右侧能力 icon）
          model_capabilities:
            res?.model_capabilities && typeof res.model_capabilities === 'object'
              ? res.model_capabilities
              : {},
          model_thinking_strengths:
            res?.model_thinking_strengths && typeof res.model_thinking_strengths === 'object'
              ? res.model_thinking_strengths
              : {},
          // BYOK key 状态 + 订阅信息（缺了这俩，刷新后已配置的供应商就不显示了）
          provider_key_status:
            res?.provider_key_status && typeof res.provider_key_status === 'object'
              ? res.provider_key_status
              : {},
          official_subscription:
            res?.official_subscription && typeof res.official_subscription === 'object'
              ? res.official_subscription
              : {},
        });
        setAllowlistSelectedIds(ids);
      } catch (e) {
        setModelConfigForSettings(null);
        setAllowlistSelectedIds([]);
        setAllowlistProviderKeys([]);
        setAllowlistSaveError(e?.message || String(e));
      } finally {
        setModelAllowlistLoading(false);
      }
    })();
  }, [activeSection, authenticated, getAuthHeaders]);

  useEffect(() => {
    const cat = modelConfigForSettings?.allowlist_provider_catalog;
    if (!Array.isArray(cat) || cat.length === 0) return;
    setAllowlistProvidersExpanded((prev) => {
      const next = { ...prev };
      for (const e of cat) {
        const key = e && e.key;
        if (!key || Object.prototype.hasOwnProperty.call(next, key)) continue;
        next[key] = key !== 'boundlessai';
      }
      return next;
    });
  }, [modelConfigForSettings?.allowlist_provider_catalog]);

  const handleAllowlistProviderToggle = useCallback((provider) => {
    setAllowlistProvidersExpanded((prev) => ({ ...prev, [provider]: !prev[provider] }));
  }, []);

  const handleAllowlistProviderKeyToggle = useCallback(
    async (providerKey, currentlyChecked) => {
      const prevProv = allowlistProviderKeys;
      const next = currentlyChecked
        ? prevProv.filter((p) => p !== providerKey)
        : [...prevProv, providerKey];
      if (next.length === 0) return;
      const cat = modelConfigForSettings?.allowlist_provider_catalog;
      const orderKeys = Array.isArray(cat) ? cat.map((e) => e && e.key).filter(Boolean) : [];
      const ordered = orderKeys.length ? orderKeys.filter((k) => next.includes(k)) : [...next];
      setAllowlistProviderKeys(ordered);
      setAllowlistSaveError('');
      try {
        const r = await fetch(API_MODELS_PROVIDER_ALLOWLIST, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ providers: ordered }),
        });
        if (!r.ok) {
          const t = await r.text();
          throw new Error(t || `HTTP ${r.status}`);
        }
        const res = await r.json();
        const prov = providerKeysFromConfigResponse(res);
        setAllowlistProviderKeys(prov);
        setModelConfigForSettings((prev) =>
          prev
            ? {
                ...prev,
                ...res,
                allowlist_provider_keys: prov,
                allowlist_provider_catalog: Array.isArray(res?.allowlist_provider_catalog)
                  ? res.allowlist_provider_catalog
                  : prev.allowlist_provider_catalog,
                allowlist_ids: res?.allowlist_ids ?? prev.allowlist_ids,
                all_models: res?.all_models ?? prev.all_models,
                model_price_reference: res?.model_price_reference ?? prev.model_price_reference,
              }
            : prev,
        );
        notifyModelsConfigChanged();
      } catch (e) {
        setAllowlistProviderKeys(prevProv);
        const msg = e?.message || String(e);
        setAllowlistSaveError(
          msg.includes('Not found') || msg.includes('404')
            ? '服务器未支持供应商 allowlist，请更新后再试。'
            : msg,
        );
      }
    },
    [allowlistProviderKeys, modelConfigForSettings, getAuthHeaders],
  );

  const handleAllowlistModelToggle = useCallback(
    async (modelId, currentlyChecked) => {
      const prevIds = allowlistSelectedIds;
      const nextIds = currentlyChecked ? prevIds.filter((id) => id !== modelId) : [...prevIds, modelId];
      if (nextIds.length === 0) return;
      setAllowlistSelectedIds(nextIds);
      setAllowlistSaveError('');
      try {
        const r = await fetch(API_MODELS_ALLOWLIST, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ model_ids: nextIds }),
        });
        if (!r.ok) {
          const t = await r.text();
          throw new Error(t || `HTTP ${r.status}`);
        }
        const res = await r.json();
        const prov =
          Array.isArray(res?.allowlist_provider_keys) || Array.isArray(res?.allowlist_provider_labels)
            ? providerKeysFromConfigResponse(res)
            : null;
        if (prov) setAllowlistProviderKeys(prov);
        setModelConfigForSettings((prev) =>
          prev
            ? {
                ...prev,
                ...res,
                allowlist_ids: res?.allowlist_ids ?? nextIds,
                all_models: res?.all_models ?? prev.all_models,
                model_price_reference: res?.model_price_reference ?? prev.model_price_reference,
                ...(prov ? { allowlist_provider_keys: prov } : {}),
                ...(Array.isArray(res?.allowlist_provider_catalog)
                  ? { allowlist_provider_catalog: res.allowlist_provider_catalog }
                  : {}),
              }
            : prev,
        );
        notifyModelsConfigChanged();
      } catch (e) {
        setAllowlistSelectedIds(prevIds);
        const msg = e?.message || String(e);
        setAllowlistSaveError(
          msg.includes('Not found') || msg.includes('404')
            ? '服务器未支持模型 allowlist 接口，请更新后再试。'
            : msg,
        );
      }
    },
    [allowlistSelectedIds, getAuthHeaders],
  );

  // BYOK：保存 / 清除某供应商的 API key。apiKey 为空串=清除。
  const handleSaveProviderKey = useCallback(
    async (providerKey, apiKey) => {
      setProviderKeySaving((prev) => ({ ...prev, [providerKey]: true }));
      setAllowlistSaveError('');
      try {
        const r = await fetch(API_MODELS_PROVIDER_KEY, {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ provider: providerKey, api_key: apiKey }),
        });
        if (!r.ok) {
          const t = await r.text();
          throw new Error(t || `HTTP ${r.status}`);
        }
        const res = await r.json();
        // key 变化会影响整张可用性，整体刷新 config
        setModelConfigForSettings(res);
        if (Array.isArray(res?.allowlist_ids)) setAllowlistSelectedIds(res.allowlist_ids);
        const prov = providerKeysFromConfigResponse(res);
        if (prov) setAllowlistProviderKeys(prov);
        setProviderKeyDrafts((prev) => ({ ...prev, [providerKey]: '' }));
        notifyModelsConfigChanged();
      } catch (e) {
        const msg = e?.message || String(e);
        setAllowlistSaveError(
          msg.includes('Not found') || msg.includes('404')
            ? '服务器未支持自配 API Key，请更新后再试。'
            : msg,
        );
      } finally {
        setProviderKeySaving((prev) => ({ ...prev, [providerKey]: false }));
      }
    },
    [getAuthHeaders],
  );

  // 第一步：打开「选供应商」弹窗
  const openAddProviderModal = useCallback(() => {
    setAddProviderSearch('');
    setAddProviderType('');
    setAddProviderToken('');
    setAddProviderTestResult(null);
    setAddProviderTesting(false);
    setAddProviderSaving(false);
    setAddProviderStep('pick');
  }, []);

  // 选中某供应商 → 进第二步「填 token，新建」
  const pickAddProvider = useCallback((pk) => {
    setAddProviderType(pk);
    setAddProviderToken('');
    setAddProviderTestResult(null);
    // ChatGPT 订阅没有 API key 可填，改走 OAuth 登录弹窗
    if (pk === 'siwc') {
      setSiwcCallbackUrl('');
      setSiwcError('');
      setSiwcErrorStep('');
      setSiwcAuthOpened(false);
      setSiwcWebFlowOpen(false);
      setAddProviderStep('siwc');
      return;
    }
    setAddProviderStep('new');
  }, []);

  // 点已配置卡片的「配置」→ 打开管理弹窗（更换 Key / 测试 / 删除）
  const openManageProvider = useCallback((pk) => {
    setAddProviderType(pk);
    setAddProviderToken('');
    setAddProviderTestResult(null);
    setAddProviderTesting(false);
    setAddProviderSaving(false);
    setAddProviderStep('manage');
  }, []);

  const closeAddProviderModal = useCallback(() => setAddProviderStep(''), []);

  // 测试 key 连通性（不落库）；token 为空时后端用已存的老 key 测
  const handleTestProviderKey = useCallback(async () => {
    const provider = addProviderType;
    const token = addProviderToken.trim();
    if (!provider) return;
    setAddProviderTesting(true);
    setAddProviderTestResult(null);
    try {
      const r = await fetch(API_MODELS_PROVIDER_KEY_TEST, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ provider, api_key: token }),
      });
      const res = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(res?.detail || `HTTP ${r.status}`);
      setAddProviderTestResult({ ok: !!res.ok, message: res.message || (res.ok ? '连接成功' : '连接失败') });
    } catch (e) {
      setAddProviderTestResult({ ok: false, message: e?.message || String(e) });
    } finally {
      setAddProviderTesting(false);
    }
  }, [addProviderType, addProviderToken, getAuthHeaders]);

  // 创建：保存 key（即创建该订阅），成功后关闭弹窗
  const handleCreateProvider = useCallback(async () => {
    const provider = addProviderType;
    const token = addProviderToken.trim();
    if (!provider || !token) return;
    setAddProviderSaving(true);
    try {
      await handleSaveProviderKey(provider, token);
      setAddProviderStep('');
    } finally {
      setAddProviderSaving(false);
    }
  }, [addProviderType, addProviderToken, handleSaveProviderKey]);

  // ── ChatGPT 订阅（Sign in with ChatGPT）────────────────────────────────────
  // 连接/断开后整张可用模型表都变（siwc/ 模型只对已登录用户可见），统一重拉 /models/config
  const reloadModelConfig = useCallback(async () => {
    const r = await fetch(API_MODELS_CONFIG, { headers: getAuthHeaders() });
    if (!r.ok) throw new Error((await r.text()) || `HTTP ${r.status}`);
    const res = await r.json();
    setModelConfigForSettings(res);
    if (Array.isArray(res?.allowlist_ids)) setAllowlistSelectedIds(res.allowlist_ids);
    const prov = providerKeysFromConfigResponse(res);
    if (prov) setAllowlistProviderKeys(prov);
    notifyModelsConfigChanged();
  }, [getAuthHeaders]);

  // 第一步：拿授权 URL 并新窗口打开（回调地址是本机 127.0.0.1:1455，页面打不开是正常的）
  const handleSiwcLogin = useCallback(async () => {
    setSiwcBusy('login');
    setSiwcError('');
    setSiwcErrorStep('');
    try {
      const r = await fetch(API_SIWC_AUTHORIZE_URL, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
      const res = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(res?.detail || `HTTP ${r.status}`);
      if (!res?.url) throw new Error('服务器没有返回授权地址');
      window.open(res.url, '_blank', 'noopener,noreferrer');
      setSiwcAuthOpened(true);
    } catch (e) {
      setSiwcError(e?.message || String(e));
      setSiwcErrorStep('login');
    } finally {
      setSiwcBusy('');
    }
  }, [getAuthHeaders]);

  // 第二步：把用户粘回的回调 URL 交给服务端换令牌
  const handleSiwcExchange = useCallback(async () => {
    const callbackUrl = siwcCallbackUrl.trim();
    if (!callbackUrl) return;
    setSiwcBusy('exchange');
    setSiwcError('');
    setSiwcErrorStep('');
    try {
      const r = await fetch(API_SIWC_EXCHANGE, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ callback_url: callbackUrl }),
      });
      const res = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(res?.detail || `HTTP ${r.status}`);
      setSiwcCallbackUrl('');
      setSiwcAuthOpened(false);
      // 换码成功 → 收起引导，弹窗回到"已连接"态（status 由 reloadModelConfig 驱动重渲染）
      setSiwcWebFlowOpen(false);
      await reloadModelConfig();
      if (res?.warning) setSiwcError(`已连接，但模型清单没拉到：${res.warning}`);
    } catch (e) {
      // 服务端已把 OpenAI 原始的 error / error_description 带进 detail，原样显示别再加工
      setSiwcError(e?.message || String(e));
      setSiwcErrorStep('exchange');
    } finally {
      setSiwcBusy('');
    }
  }, [siwcCallbackUrl, getAuthHeaders, reloadModelConfig]);

  const handleSiwcDisconnect = useCallback(async () => {
    setSiwcBusy('disconnect');
    setSiwcError('');
    setSiwcErrorStep('');
    try {
      const r = await fetch(API_SIWC_DISCONNECT, { method: 'POST', headers: getAuthHeaders() });
      if (!r.ok) throw new Error((await r.text()) || `HTTP ${r.status}`);
      setSiwcCallbackUrl('');
      setSiwcAuthOpened(false);
      setSiwcWebFlowOpen(false);
      await reloadModelConfig();
      setAddProviderStep('');
    } catch (e) {
      setSiwcError(e?.message || String(e));
      setSiwcErrorStep('disconnect');
    } finally {
      setSiwcBusy('');
    }
  }, [getAuthHeaders, reloadModelConfig]);

  const openSiwcModal = useCallback(() => {
    setAddProviderType('siwc');
    setSiwcCallbackUrl('');
    setSiwcError('');
    setSiwcErrorStep('');
    setSiwcAuthOpened(false);
    setSiwcWebFlowOpen(false);
    setAddProviderStep('siwc');
  }, []);

  const loadSoul = useCallback(
    async (agentId) => {
      if (!agentId) {
        setSoulText('');
        setDisplayName('');
        setCallName('');
        setMemoryLongText('');
        setMemoryRecentText('');
        setMemoryDayText('');
        setMemoryDayDate('');
        return;
      }
      setSoulLoading(true);
      setSoulErr(null);
      setMemoryLongErr(null);
      setMemoryRecentErr(null);
      setMemoryDayErr(null);
      const today = localCalendarToday();
      const baseHeaders = getAuthHeaders();
      // encrypted agent 必须带 X-Flops-K-Agent-Wire 才能解 soul/memory 等密文字段；
      // _headersWithKAgent 内部按需 fetch agent_profile 拿 k_agent_blob 并派生 K_agent。
      // 明文 agent / 没 K_user 时直接返 baseHeaders，0 侵入。
      const headers = await _headersWithKAgent(baseHeaders, agentId);
      try {
        const [r, pr, ml, mr, md] = await Promise.all([
          fetch(soulAgentfUrl(agentId, false), { headers }),
          fetch(`${API_AGENT_PROFILE}?agent_id=${encodeURIComponent(agentId)}`, { headers: baseHeaders }),
          fetch(agentfFileUrl(`${agentId}/MEMORY.md`), { headers }),
          fetch(agentfFileUrl(`${agentId}/MEMORY_RECENT.md`), { headers }),
          fetch(agentfFileUrl(`${agentId}/memory/${today}.md`), { headers }),
        ]);
        if (!r.ok) {
          const t = await r.text();
          throw new Error(t || `HTTP ${r.status}`);
        }
        const data = await r.json();
        const content = typeof data.content === 'string' ? data.content : '';
        setSoulMax(typeof data.max_chars === 'number' ? data.max_chars : 32000);
        let disp = '';
        let call = '';
        if (pr.ok) {
          const p = await pr.json();
          disp = typeof p.display_name === 'string' ? p.display_name : '';
          call = typeof p.call_name === 'string' ? p.call_name : '';
        }
        setSoulText(content);
        setDisplayName(disp);
        setCallName(call);
        profileBaselineRef.current = { agentId, displayName: disp, callName: call };
        soulBaselineRef.current = { agentId, text: content };

        let longContent = '';
        let longMax = 32000;
        if (ml.ok) {
          const j = await ml.json();
          longContent = typeof j.content === 'string' ? j.content : '';
          longMax = typeof j.max_chars === 'number' ? j.max_chars : longMax;
        }
        setMemoryLongText(longContent);
        setMemoryLongMax(longMax);
        memoryLongBaselineRef.current = { agentId, text: longContent };

        let recentContent = '';
        let recentMax = 12000;
        if (mr.ok) {
          const j = await mr.json();
          recentContent = typeof j.content === 'string' ? j.content : '';
          recentMax = typeof j.max_chars === 'number' ? j.max_chars : recentMax;
        }
        setMemoryRecentText(recentContent);
        setMemoryRecentMax(recentMax);
        memoryRecentBaselineRef.current = { agentId, text: recentContent };

        let dayContent = '';
        let dayMax = 8000;
        if (md.ok) {
          const j = await md.json();
          dayContent = typeof j.content === 'string' ? j.content : '';
          dayMax = typeof j.max_chars === 'number' ? j.max_chars : dayMax;
        }
        setMemoryDayText(dayContent);
        setMemoryDayMax(dayMax);
        setMemoryDayDate(today);
        memoryDayBaselineRef.current = { agentId, date: today, text: dayContent };
      } catch (e) {
        setSoulErr(e?.message || String(e));
      } finally {
        setSoulLoading(false);
      }
    },
    [getAuthHeaders],
  );

  useEffect(() => {
    if (activeSection !== 'agents' || !selectedAgentId) return;
    loadSoul(selectedAgentId);
  }, [activeSection, selectedAgentId, loadSoul]);

  /**
   * URL 优先：/settings/:section 决定顶层分区；非法段回退 prefs。
   * 仅 /settings 时用 localStorage（或记忆 hash）补全路径并 replace，不写多余历史。
   * 记忆锚点 hash 要求 Agents 时，若路径段不是 agents 则改到 /settings/agents。
   */
  useEffect(() => {
    const m = location.pathname.match(/^\/settings(?:\/([^/]+))?$/);
    if (!m) return;
    const seg = m[1] ?? null;
    const hashRaw = (location.hash || '').replace(/^#/, '');
    const memoryNav = hashRaw === SETTINGS_AGENT_MEMORY_HASH;
    const suffix = `${location.search}${location.hash}`;

    if (seg && !SETTINGS_SECTION_IDS.has(seg)) {
      navigate(`/settings/prefs${suffix}`, { replace: true });
      return;
    }

    if (!seg) {
      const fromStore = readStoredActiveSection();
      const target = memoryNav ? 'agents' : fromStore;
      navigate(`/settings/${target}${suffix}`, { replace: true });
      return;
    }

    if (memoryNav && seg !== 'agents') {
      navigate(`/settings/agents${suffix}`, { replace: true });
      return;
    }

    /* 分区与 URL 对齐；勿把 activeSection 放入依赖，避免与侧栏 navigate 竞态导致来回切 Tab 抖动 */
    setActiveSection(seg);
  }, [location.pathname, location.search, location.hash, navigate]);

  useEffect(() => {
    try {
      if (SETTINGS_SECTION_IDS.has(activeSection)) {
        localStorage.setItem(LS_SETTINGS_ACTIVE_SECTION, activeSection);
      }
    } catch {
      /* ignore */
    }
  }, [activeSection]);

  useEffect(() => {
    const hash = (location.hash || '').replace(/^#/, '');
    if (hash !== SETTINGS_AGENT_MEMORY_HASH) return;
    setAgentFileTab('memory-long');
    const params = new URLSearchParams(location.search);
    const agentParam = params.get('agent');
    if (agentParam && isValidAgentId(agentParam)) {
      setSelectedAgentId(agentParam);
    }
  }, [location.hash, location.search]);

  useEffect(() => {
    const hash = (location.hash || '').replace(/^#/, '');
    if (hash !== SETTINGS_AGENT_MEMORY_HASH) return;
    if (activeSection !== 'agents' || !selectedAgentId || agentsLoading) return;
    if (agentFileTab !== 'memory-long') return;
    const el = document.getElementById(SETTINGS_AGENT_MEMORY_HASH);
    if (!el) return;
    const tid = window.setTimeout(() => {
      el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 220);
    return () => clearTimeout(tid);
  }, [location.hash, activeSection, selectedAgentId, agentsLoading, agentFileTab, soulLoading]);

  useEffect(() => {
    if (!selectedAgentId || soulLoading) return;
    const b = profileBaselineRef.current;
    if (b.agentId !== selectedAgentId) return;
    if (displayName === b.displayName && callName === b.callName) return;
    if (displayName.length > AGENT_NAME_MAX || callName.length > AGENT_NAME_MAX) {
      setProfileErr(`名称每项最多 ${AGENT_NAME_MAX} 字`);
      return;
    }
    setProfileErr(null);
    const aid = selectedAgentId;
    const dn = displayName;
    const cn = callName;
    const t = setTimeout(async () => {
      if (selectedAgentIdRef.current !== aid) return;
      setProfileSaving(true);
      setProfileOk(false);
      try {
        const r = await fetch(API_AGENT_PROFILE, {
          method: 'PUT',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({
            agent_id: aid,
            display_name: dn,
            call_name: cn,
          }),
        });
        if (!r.ok) {
          const errText = await r.text();
          throw new Error(errText || `HTTP ${r.status}`);
        }
        const p = await r.json();
        const nextD = typeof p.display_name === 'string' ? p.display_name : '';
        const nextC = typeof p.call_name === 'string' ? p.call_name : '';
        if (selectedAgentIdRef.current !== aid) return;
        setDisplayName(nextD);
        setCallName(nextC);
        profileBaselineRef.current = { agentId: aid, displayName: nextD, callName: nextC };
        setProfileOk(true);
        setTimeout(() => setProfileOk(false), 1800);
      } catch (e) {
        if (selectedAgentIdRef.current === aid) {
          setProfileErr(e?.message || String(e));
        }
      } finally {
        if (selectedAgentIdRef.current === aid) {
          setProfileSaving(false);
        }
      }
    }, AUTO_SAVE_PROFILE_MS);
    return () => clearTimeout(t);
  }, [displayName, callName, selectedAgentId, soulLoading, getAuthHeaders]);

  const soulMemoryDirty = (() => {
    if (!selectedAgentId || soulLoading) return false;
    const sid = selectedAgentId;
    const sb = soulBaselineRef.current;
    if (sb.agentId === sid && normalizeComparableText(soulText) !== normalizeComparableText(sb.text)) return true;
    const lb = memoryLongBaselineRef.current;
    if (lb.agentId === sid && normalizeComparableText(memoryLongText) !== normalizeComparableText(lb.text)) return true;
    const rb = memoryRecentBaselineRef.current;
    if (rb.agentId === sid && normalizeComparableText(memoryRecentText) !== normalizeComparableText(rb.text)) return true;
    const db = memoryDayBaselineRef.current;
    if (
      memoryDayDate &&
      db.agentId === sid &&
      db.date === memoryDayDate &&
      normalizeComparableText(memoryDayText) !== normalizeComparableText(db.text)
    ) {
      return true;
    }
    return false;
  })();

  const soulMemoryOverLimit = useMemo(() => {
    if (soulText.length > soulMax) return true;
    if (memoryLongText.length > memoryLongMax) return true;
    if (memoryRecentText.length > memoryRecentMax) return true;
    if (memoryDayDate && memoryDayText.length > memoryDayMax) return true;
    return false;
  }, [
    soulText,
    soulMax,
    memoryLongText,
    memoryLongMax,
    memoryRecentText,
    memoryRecentMax,
    memoryDayText,
    memoryDayMax,
    memoryDayDate,
  ]);

  const saveSoulAndMemories = useCallback(async () => {
    if (!selectedAgentId || soulLoading) return;
    const sid = selectedAgentId;

    setSoulErr(null);
    setMemoryLongErr(null);
    setMemoryRecentErr(null);
    setMemoryDayErr(null);

    if (soulText.length > soulMax) {
      setSoulErr(`SOUL 超出上限（最多 ${soulMax} 字）`);
      return;
    }
    if (memoryLongText.length > memoryLongMax) {
      setMemoryLongErr(`超出上限（最多 ${memoryLongMax} 字）`);
      return;
    }
    if (memoryRecentText.length > memoryRecentMax) {
      setMemoryRecentErr(`超出上限（最多 ${memoryRecentMax} 字）`);
      return;
    }
    if (memoryDayDate && memoryDayText.length > memoryDayMax) {
      setMemoryDayErr(`超出上限（最多 ${memoryDayMax} 字）`);
      return;
    }

    const sb = soulBaselineRef.current;
    const lb = memoryLongBaselineRef.current;
    const rb = memoryRecentBaselineRef.current;
    const db = memoryDayBaselineRef.current;

    const dirtySoul =
      sb.agentId === sid && normalizeComparableText(soulText) !== normalizeComparableText(sb.text);
    const dirtyLong =
      lb.agentId === sid && normalizeComparableText(memoryLongText) !== normalizeComparableText(lb.text);
    const dirtyRecent =
      rb.agentId === sid && normalizeComparableText(memoryRecentText) !== normalizeComparableText(rb.text);
    const dirtyDay =
      Boolean(memoryDayDate) &&
      db.agentId === sid &&
      db.date === memoryDayDate &&
      normalizeComparableText(memoryDayText) !== normalizeComparableText(db.text);

    if (!dirtySoul && !dirtyLong && !dirtyRecent && !dirtyDay) return;

    setAgentSoulMemorySaving(true);
    setSoulOk(false);
    setMemoryLongOk(false);
    setMemoryRecentOk(false);
    setMemoryDayOk(false);

    const scheduleOkFade = () => {
      window.setTimeout(() => {
        setSoulOk(false);
        setMemoryLongOk(false);
        setMemoryRecentOk(false);
        setMemoryDayOk(false);
      }, 1800);
    };

    // 一次拿好 encrypted agent 的 K_agent header（_save_agent_record 写 encrypted=true
    // 时必须 K_agent 在 contextvar，否则 fail-loud → 500）。明文 agent 时返回 baseHeaders。
    const _baseHeaders = { ...getAuthHeaders(), 'Content-Type': 'application/json' };
    const writeHeaders = await _headersWithKAgent(_baseHeaders, sid);

    try {
      if (dirtySoul) {
        try {
          const r = await fetch(soulAgentfUrl(sid, true), {
            method: 'POST',
            headers: writeHeaders,
            body: JSON.stringify({ content: soulText }),
          });
          if (!r.ok) {
            const errText = await r.text();
            throw new Error(errText || `HTTP ${r.status}`);
          }
          const data = await r.json();
          const saved = typeof data.content === 'string' ? data.content : soulText;
          if (selectedAgentIdRef.current !== sid) return;
          setSoulText(saved);
          soulBaselineRef.current = { agentId: sid, text: saved };
          setSoulOk(true);
          const ids = await loadAgentIds();
          if (selectedAgentIdRef.current === sid && sid && !ids.includes(sid)) {
            setSelectedAgentId(ids[0] ?? null);
            return;
          }
        } catch (e) {
          if (selectedAgentIdRef.current === sid) {
            setSoulErr(e?.message || String(e));
          }
          return;
        }
      }

      if (dirtyLong) {
        try {
          const r = await fetch(agentfFileUrl(`${sid}/MEMORY.md`, true), {
            method: 'POST',
            headers: writeHeaders,
            body: JSON.stringify({ content: memoryLongText }),
          });
          if (!r.ok) {
            const errText = await r.text();
            throw new Error(errText || `HTTP ${r.status}`);
          }
          const data = await r.json();
          const saved = typeof data.content === 'string' ? data.content : memoryLongText;
          if (selectedAgentIdRef.current !== sid) return;
          setMemoryLongText(saved);
          memoryLongBaselineRef.current = { agentId: sid, text: saved };
          setMemoryLongOk(true);
        } catch (e) {
          if (selectedAgentIdRef.current === sid) {
            setMemoryLongErr(e?.message || String(e));
          }
          return;
        }
      }

      if (dirtyRecent) {
        try {
          const r = await fetch(agentfFileUrl(`${sid}/MEMORY_RECENT.md`, true), {
            method: 'POST',
            headers: writeHeaders,
            body: JSON.stringify({ content: memoryRecentText }),
          });
          if (!r.ok) {
            const errText = await r.text();
            throw new Error(errText || `HTTP ${r.status}`);
          }
          const data = await r.json();
          const saved = typeof data.content === 'string' ? data.content : memoryRecentText;
          if (selectedAgentIdRef.current !== sid) return;
          setMemoryRecentText(saved);
          memoryRecentBaselineRef.current = { agentId: sid, text: saved };
          setMemoryRecentOk(true);
        } catch (e) {
          if (selectedAgentIdRef.current === sid) {
            setMemoryRecentErr(e?.message || String(e));
          }
          return;
        }
      }

      if (dirtyDay && memoryDayDate) {
        try {
          const r = await fetch(agentfFileUrl(`${sid}/memory/${memoryDayDate}.md`, true), {
            method: 'POST',
            headers: writeHeaders,
            body: JSON.stringify({ content: memoryDayText }),
          });
          if (!r.ok) {
            const errText = await r.text();
            throw new Error(errText || `HTTP ${r.status}`);
          }
          const data = await r.json();
          const saved = typeof data.content === 'string' ? data.content : memoryDayText;
          if (selectedAgentIdRef.current !== sid) return;
          setMemoryDayText(saved);
          memoryDayBaselineRef.current = { agentId: sid, date: memoryDayDate, text: saved };
          setMemoryDayOk(true);
        } catch (e) {
          if (selectedAgentIdRef.current === sid) {
            setMemoryDayErr(e?.message || String(e));
          }
          return;
        }
      }

      // 某些情况下（例如隐藏 tab 的保存失败或并发编辑）按钮会继续显示，给出明确提示避免“已保存但还在”困惑。
      const sb2 = soulBaselineRef.current;
      const lb2 = memoryLongBaselineRef.current;
      const rb2 = memoryRecentBaselineRef.current;
      const db2 = memoryDayBaselineRef.current;
      const remaining = [];
      if (sb2.agentId === sid && normalizeComparableText(soulText) !== normalizeComparableText(sb2.text)) {
        remaining.push('SOUL');
      }
      if (lb2.agentId === sid && normalizeComparableText(memoryLongText) !== normalizeComparableText(lb2.text)) {
        remaining.push('长期记忆');
      }
      if (rb2.agentId === sid && normalizeComparableText(memoryRecentText) !== normalizeComparableText(rb2.text)) {
        remaining.push('近期记忆');
      }
      if (
        memoryDayDate &&
        db2.agentId === sid &&
        db2.date === memoryDayDate &&
        normalizeComparableText(memoryDayText) !== normalizeComparableText(db2.text)
      ) {
        remaining.push('每日记忆');
      }
      if (remaining.length) {
        setSoulErr(`仍有未保存项：${remaining.join('、')}。请再次点击保存；若反复出现，请切到对应 tab 查看错误。`);
      }

      scheduleOkFade();
    } finally {
      setAgentSoulMemorySaving(false);
    }
  }, [
    selectedAgentId,
    soulLoading,
    soulText,
    soulMax,
    memoryLongText,
    memoryLongMax,
    memoryRecentText,
    memoryRecentMax,
    memoryDayText,
    memoryDayMax,
    memoryDayDate,
    getAuthHeaders,
    loadAgentIds,
  ]);

  const discardSoulAndMemories = useCallback(() => {
    if (!selectedAgentId || soulLoading || !soulMemoryDirty) return;
    const sid = selectedAgentId;
    const sb = soulBaselineRef.current;
    const lb = memoryLongBaselineRef.current;
    const rb = memoryRecentBaselineRef.current;
    const db = memoryDayBaselineRef.current;

    setSoulErr(null);
    setMemoryLongErr(null);
    setMemoryRecentErr(null);
    setMemoryDayErr(null);
    setSoulOk(false);
    setMemoryLongOk(false);
    setMemoryRecentOk(false);
    setMemoryDayOk(false);

    if (sb.agentId === sid) setSoulText(sb.text);
    if (lb.agentId === sid) setMemoryLongText(lb.text);
    if (rb.agentId === sid) setMemoryRecentText(rb.text);
    if (memoryDayDate && db.agentId === sid && db.date === memoryDayDate) {
      setMemoryDayText(db.text);
    }
  }, [selectedAgentId, soulLoading, soulMemoryDirty, memoryDayDate]);

  const requestSelectAgent = useCallback(
    (id) => {
      if (id === selectedAgentId) {
        setAgentFileTab('basic');
        return;
      }
      if (
        soulMemoryDirty &&
        !window.confirm('SOUL 或记忆有未保存修改，切换 agent 将丢弃未保存内容，确定吗？')
      ) {
        return;
      }
      setSelectedAgentId(id);
      setAgentFileTab('basic');
    },
    [selectedAgentId, soulMemoryDirty],
  );

  const clearOtherOpsNoticeSoon = useCallback(() => {
    window.setTimeout(() => setOtherOpsOk(null), 1800);
  }, []);

  const buildAgentExportPayload = useCallback(() => {
    if (!selectedAgentId) return null;
    const sid = selectedAgentId;
    const out = {
      version: 1,
      exported_at: new Date().toISOString(),
      agent_id: sid,
      display_name: displayName,
      call_name: callName,
      soul: soulText,
      memory: memoryLongText,
      memory_recent: memoryRecentText,
      memory_days: {},
    };
    const db = memoryDayBaselineRef.current;
    if (
      db &&
      db.agentId === sid &&
      typeof db.date === 'string' &&
      db.date &&
      typeof db.text === 'string' &&
      db.text.trim()
    ) {
      out.memory_days[db.date] = db.text;
    }
    if (memoryDayDate && memoryDayText.trim()) {
      out.memory_days[memoryDayDate] = memoryDayText;
    }
    return out;
  }, [selectedAgentId, displayName, callName, soulText, memoryLongText, memoryRecentText, memoryDayDate, memoryDayText]);

  const handleExportAgentJson = useCallback(() => {
    setOtherOpsErr(null);
    setOtherOpsOk(null);
    const data = buildAgentExportPayload();
    if (!data) return;
    try {
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `agent-${data.agent_id || 'unknown'}-${new Date().toISOString().slice(0, 10)}.json`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      setOtherOpsOk('已导出 JSON');
      clearOtherOpsNoticeSoon();
    } catch (e) {
      setOtherOpsErr(e?.message || String(e));
    }
  }, [buildAgentExportPayload, clearOtherOpsNoticeSoon]);

  const handlePickImportJson = useCallback(() => {
    setOtherOpsErr(null);
    setOtherOpsOk(null);
    if (importFileInputRef.current) {
      importFileInputRef.current.value = '';
      importFileInputRef.current.click();
    }
  }, []);

  const handleImportJsonFile = useCallback(
    async (event) => {
      if (!selectedAgentId) return;
      const file = event?.target?.files?.[0];
      if (!file) return;
      setOtherOpsErr(null);
      setOtherOpsOk(null);
      setAgentImportLoading(true);
      try {
        const text = await file.text();
        const payload = JSON.parse(text);
        if (!payload || typeof payload !== 'object') {
          throw new Error('JSON 格式不正确');
        }

        const nextDisplayName = typeof payload.display_name === 'string' ? payload.display_name : '';
        const nextCallName = typeof payload.call_name === 'string' ? payload.call_name : '';
        const nextSoul = typeof payload.soul === 'string' ? payload.soul : '';
        const nextMemory = typeof payload.memory === 'string' ? payload.memory : '';
        const nextMemoryRecent = typeof payload.memory_recent === 'string' ? payload.memory_recent : '';
        const dayMap = payload.memory_days && typeof payload.memory_days === 'object' ? payload.memory_days : {};
        const today = localCalendarToday();
        const nextDay = typeof dayMap[today] === 'string' ? dayMap[today] : '';

        setDisplayName(nextDisplayName);
        setCallName(nextCallName);
        setSoulText(nextSoul);
        setMemoryLongText(nextMemory);
        setMemoryRecentText(nextMemoryRecent);
        setMemoryDayDate(today);
        setMemoryDayText(nextDay);
        setAgentFileTab('basic');
        setSoulErr(null);
        setMemoryLongErr(null);
        setMemoryRecentErr(null);
        setMemoryDayErr(null);
        setOtherOpsOk('已导入到编辑区，请点击保存生效');
        clearOtherOpsNoticeSoon();
      } catch (e) {
        setOtherOpsErr(e?.message || String(e));
      } finally {
        setAgentImportLoading(false);
      }
    },
    [selectedAgentId, clearOtherOpsNoticeSoon],
  );

  const handleDeleteCurrentAgent = useCallback(async () => {
    if (!selectedAgentId || agentDeleteLoading) return;
    const sid = selectedAgentId;
    const ok = window.confirm(`确认删除 agent「${sid}」？此操作会清空其 SOUL 并从列表移除。`);
    if (!ok) return;
    setOtherOpsErr(null);
    setOtherOpsOk(null);
    setAgentDeleteLoading(true);
    try {
      // 删 encrypted agent 写空 soul 也是 _save_agent_record 路径，需 K_agent header
      const _baseHeaders = { ...getAuthHeaders(), 'Content-Type': 'application/json' };
      const writeHeaders = await _headersWithKAgent(_baseHeaders, sid);
      const r = await fetch(soulAgentfUrl(sid, true), {
        method: 'POST',
        headers: writeHeaders,
        body: JSON.stringify({ content: '' }),
      });
      if (!r.ok) {
        const t = await r.text();
        throw new Error(t || `HTTP ${r.status}`);
      }
      const ids = await loadAgentIds();
      setSelectedAgentId((prev) => {
        if (prev !== sid) return prev;
        return ids[0] ?? null;
      });
      setOtherOpsOk('已删除当前 Agent');
      clearOtherOpsNoticeSoon();
    } catch (e) {
      setOtherOpsErr(e?.message || String(e));
    } finally {
      setAgentDeleteLoading(false);
    }
  }, [selectedAgentId, agentDeleteLoading, getAuthHeaders, loadAgentIds, clearOtherOpsNoticeSoon]);

  const switchMemoryDayTab = useCallback(
    async (nextDate) => {
      if (!selectedAgentId || !nextDate || nextDate === memoryDayDate) return;
      const aid = selectedAgentId;
      const prevDate = memoryDayDate;
      const prevText = memoryDayText;
      const b = memoryDayBaselineRef.current;
      if (
        prevDate &&
        b.agentId === aid &&
        b.date === prevDate &&
        prevText !== b.text
      ) {
        setMemoryDayErr('当前日期有未保存的修改，请先点击下方「保存」后再切换。');
        return;
      }
      setMemoryDayErr(null);
      setMemoryDayOk(false);
      try {
        // encrypted agent 切换日期需带 K_agent header，否则 server 端解不出 memory_days
        const headers = await _headersWithKAgent(getAuthHeaders(), aid);
        const rr = await fetch(agentfFileUrl(`${aid}/memory/${nextDate}.md`), {
          headers,
        });
        let content = '';
        let max = 8000;
        if (rr.ok) {
          const j = await rr.json();
          content = typeof j.content === 'string' ? j.content : '';
          max = typeof j.max_chars === 'number' ? j.max_chars : max;
        }
        setMemoryDayText(content);
        setMemoryDayMax(max);
        setMemoryDayDate(nextDate);
        memoryDayBaselineRef.current = { agentId: aid, date: nextDate, text: content };
      } catch (e) {
        setMemoryDayErr(e?.message || String(e));
      }
    },
    [selectedAgentId, memoryDayDate, memoryDayText, memoryDayMax, getAuthHeaders],
  );

  const handleCreateAgent = useCallback(async () => {
    if (
      soulMemoryDirty &&
      !window.confirm('SOUL 或记忆有未保存修改，新建 agent 后当前编辑将丢失，确定继续？')
    ) {
      return;
    }
    const raw = window.prompt(
      '新建逻辑助手：请输入 agent_id（仅字母数字、下划线、连字符；首字符须为字母或数字；最长 64）',
      '',
    );
    if (raw == null) return;
    const id = String(raw).trim();
    if (!isValidAgentId(id)) {
      window.alert('agent_id 格式不正确，请重试。');
      return;
    }
    if (agentIds.includes(id)) {
      window.alert('该 agent_id 已存在。');
      requestSelectAgent(id);
      return;
    }
    setAgentsErr(null);
    try {
      let seed = defaultNewAgentSoul;
      if (!seed) {
        const tr = await fetch(API_AGENT_FIELD_TEMPLATES, { headers: getAuthHeaders() });
        if (tr.ok) {
          const td = await tr.json();
          const s = td?.defaults?.new_agent_soul;
          if (typeof s === 'string' && s) {
            seed = s;
            setDefaultNewAgentSoul(s);
            setSoulQuickTemplates(normalizeFieldTemplatesFromApi(td, 'soul'));
          }
        }
      }
      if (!seed) {
        window.alert('无法获取默认人设，请稍后重试或检查网络。');
        return;
      }
      const r = await fetch(soulAgentfUrl(id, true), {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ content: seed }),
      });
      if (!r.ok) {
        const t = await r.text();
        throw new Error(t || `HTTP ${r.status}`);
      }
      await loadAgentIds();
      setSelectedAgentId(id);
      setAgentFileTab('basic');
    } catch (e) {
      setAgentsErr(e?.message || String(e));
    }
  }, [getAuthHeaders, agentIds, loadAgentIds, defaultNewAgentSoul, soulMemoryDirty, requestSelectAgent]);

  const anyAgentSaveErr = soulErr || memoryLongErr || memoryRecentErr || memoryDayErr;

  const isModal = typeof onClose === 'function';
  /** 弹窗下 Agents / 技能分区结构复杂，不显示顶部分区大标题 */
  const showModalSectionHeading =
    isModal && activeSection !== 'agents' && activeSection !== 'skills';

  return (
    <div className={`settings-page${isModal ? ' settings-page--modal' : ''}`}>
      {!isModal ? (
        <header className="settings-header">
          <div className="settings-header-row">
            <Link to="/" className="settings-back">
              ← 返回对话
            </Link>
            <h1 className="settings-title">设置</h1>
          </div>
          <AccountMenu user={user} onLogout={logout} className="header-account-menu" />
        </header>
      ) : null}

      <div className="settings-body">
        <div
          className={`settings-sidebar-shell${resizeTarget === 'sectionNav' ? ' is-resizing' : ''}${
            isModal ? ' settings-sidebar-shell--modal' : ''
          }`}
          style={{ width: settingsSectionNavWidth }}
        >
          {isModal ? (
            <div className="settings-sidebar-brand">
              <button type="button" className="settings-close" onClick={onClose} aria-label="关闭设置">
                <X size={20} strokeWidth={2} aria-hidden />
              </button>
              <h1 className="settings-sidebar-app-title" id="settings-modal-title">
                设置
              </h1>
            </div>
          ) : null}
          <nav className="settings-sidebar" aria-label="设置分区">
            <ul className="settings-sidebar-list">
              {SETTINGS_SECTIONS.map((item) => {
                const SideIcon = item.Icon;
                return (
                  <li key={item.id}>
                    <button
                      type="button"
                      className={`settings-sidebar-item${activeSection === item.id ? ' is-active' : ''}`}
                      onClick={() => {
                        navigate(settingsSectionHref(item.id));
                      }}
                    >
                      <span className="settings-sidebar-item-icon" aria-hidden>
                        <SideIcon size={18} strokeWidth={2} />
                      </span>
                      <span className="settings-sidebar-item-label">{item.label}</span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </nav>
          <div
            className="settings-pane-resize-handle"
            onMouseDown={startResizeSectionNav}
            role="separator"
            aria-orientation="vertical"
            aria-label="拖拽调整设置分区栏宽度"
            title="拖拽调整宽度"
          />
        </div>

        <main
          className={`settings-main${activeSection === 'agents' ? ' settings-main--agents' : ''}${
            activeSection === 'skills' ? ' settings-main--section-skills' : ''
          }${isModal ? ` settings-main--modal${!showModalSectionHeading ? ' settings-main--modal-no-section-heading' : ''}` : ''}`}
        >
          {showModalSectionHeading ? (
            <h2 className="settings-main-section-heading">{activeSectionMeta?.label ?? ''}</h2>
          ) : null}
          {activeSection === 'prefs' ? (
            <div className="settings-sections">
              <section className="settings-card">
                <h2 className="settings-card-title">外观</h2>
                <p className="settings-card-desc">选择浅色、深色，或跟随系统/浏览器的配色偏好。</p>
                <fieldset className="settings-currency-fieldset" disabled={!prefsLoaded}>
                  <legend className="settings-currency-legend">主题</legend>
                  <label className="settings-currency-option">
                    <input
                      type="radio"
                      name="color-theme"
                      checked={colorThemeMode === COLOR_THEME_LIGHT}
                      onChange={() => setColorThemeMode(COLOR_THEME_LIGHT)}
                    />
                    <span>浅色</span>
                  </label>
                  <label className="settings-currency-option">
                    <input
                      type="radio"
                      name="color-theme"
                      checked={colorThemeMode === COLOR_THEME_DARK}
                      onChange={() => setColorThemeMode(COLOR_THEME_DARK)}
                    />
                    <span>深色</span>
                  </label>
                  <label className="settings-currency-option">
                    <input
                      type="radio"
                      name="color-theme"
                      checked={colorThemeMode === COLOR_THEME_SYSTEM}
                      onChange={() => setColorThemeMode(COLOR_THEME_SYSTEM)}
                    />
                    <span>跟随系统</span>
                  </label>
                </fieldset>
              </section>

              <section className="settings-card">
                <h2 className="settings-card-title">对话界面</h2>
                <p className="settings-card-desc">
                  控制是否在对话中显示每条回复与底部的 token 用量（参考价）。关闭后聊天页不再展示用量行；设置页仍可查看统计。
                </p>
                <label className="settings-toggle-row">
                  <input
                    type="checkbox"
                    checked={showTokenUsageInChat}
                    onChange={(e) => setShowTokenUsageInChat(e.target.checked)}
                    disabled={!prefsLoaded}
                  />
                  <span>在对话中显示 token 用量</span>
                </label>
                <label className="settings-toggle-row">
                  <input
                    type="checkbox"
                    checked={hideShortThinking}
                    onChange={(e) => setHideShortThinking(e.target.checked)}
                    disabled={!prefsLoaded}
                  />
                  <span>隐藏 3 秒以内的短思考</span>
                </label>
              </section>

              <section className="settings-card">
                <h2 className="settings-card-title">用量金额显示</h2>
                <p className="settings-card-desc">
                  对话页与用量统计中的「参考价」以何种货币展示（人民币由美元按下方固定汇率换算）。
                </p>
                <fieldset className="settings-currency-fieldset" disabled={!prefsLoaded}>
                  <legend className="settings-currency-legend">币种</legend>
                  <label className="settings-currency-option">
                    <input
                      type="radio"
                      name="usage-currency"
                      checked={usageCurrencyDisplay === USAGE_CURRENCY_USD}
                      onChange={() => setUsageCurrencyDisplay(USAGE_CURRENCY_USD)}
                    />
                    <span>仅美元（~$）</span>
                  </label>
                  <label className="settings-currency-option">
                    <input
                      type="radio"
                      name="usage-currency"
                      checked={usageCurrencyDisplay === USAGE_CURRENCY_CNY}
                      onChange={() => setUsageCurrencyDisplay(USAGE_CURRENCY_CNY)}
                    />
                    <span>仅人民币（~¥，按固定汇率）</span>
                  </label>
                  <label className="settings-currency-option">
                    <input
                      type="radio"
                      name="usage-currency"
                      checked={usageCurrencyDisplay === USAGE_CURRENCY_BOTH}
                      onChange={() => setUsageCurrencyDisplay(USAGE_CURRENCY_BOTH)}
                    />
                    <span>美元 + 人民币</span>
                  </label>
                </fieldset>
              </section>

              <section className="settings-card">
                <h2 className="settings-card-title">汇率说明（展示用）</h2>
                <p className="settings-card-desc">{USD_CNY_REFERENCE_NOTE}</p>
                <p className="settings-rate-line">
                  当前固定汇率：<strong>1 USD = {USD_TO_CNY_FIXED} CNY</strong>
                </p>
              </section>
            </div>
          ) : null}

          {activeSection === 'notifications' ? (
            <div className="settings-sections">
              <section className="settings-card">
                <h2 className="settings-card-title">提醒类型</h2>
                <p className="settings-card-desc">
                  选择哪些事件会通过推送提醒你；偏好按账户保存，所有终端共享。
                  当前应用于 iOS 推送通道（需在手机端开启「接收推送通知」并把设备登记到本账户），
                  后续接入其他平台后将复用同一开关。Flops 处于前台时不会推送。
                </p>

                {pushPrefsLoading && !pushPrefs ? (
                  <p className="settings-card-desc">载入中…</p>
                ) : pushPrefsErr && !pushPrefs ? (
                  <p className="settings-card-desc settings-error-text">
                    载入失败：{pushPrefsErr}
                    <button
                      type="button"
                      className="settings-link-btn"
                      onClick={loadPushPrefs}
                      style={{ marginLeft: 8 }}
                    >
                      重试
                    </button>
                  </p>
                ) : pushPrefs ? (
                  <div className="settings-notification-prefs">
                    {NOTIFICATION_PREF_ROWS.map((row) => (
                      <label
                        key={row.key}
                        className="settings-toggle-row settings-notification-pref-row"
                      >
                        <input
                          type="checkbox"
                          checked={!!pushPrefs[row.key]}
                          disabled={pushPrefsBusyKey !== null}
                          onChange={(e) => togglePushPref(row.key, e.target.checked)}
                        />
                        <span className="settings-notification-pref-text">
                          <span className="settings-notification-pref-label">{row.label}</span>
                          <span className="settings-notification-pref-desc">{row.desc}</span>
                        </span>
                      </label>
                    ))}
                    {pushPrefsErr ? (
                      <p className="settings-error-text" style={{ marginTop: 8 }}>
                        保存失败：{pushPrefsErr}
                      </p>
                    ) : null}
                  </div>
                ) : null}
              </section>
            </div>
          ) : null}

          {activeSection === 'models' ? (
            <div className="settings-sections">
              <section className="settings-card settings-models-allowlist">
                <h2 className="settings-card-title">模型与供应商</h2>
                <h3 className="settings-card-title">默认模型</h3>
                <p className="settings-card-desc" id="default-model-description">
                  选择后自动保存，新建对话将使用此模型。已有对话仍可在聊天页单独切换模型。
                </p>
                <div className="settings-default-model-row">
                  <label htmlFor="default-model-select">更改默认模型 </label>
                  <select
                    id="default-model-select"
                    aria-describedby="default-model-description"
                    value={defaultModelOptions.some(([, value]) => value === defaultModel) ? defaultModel : ''}
                    disabled={modelAllowlistLoading || defaultModelSaving || !modelConfigForSettings || defaultModelOptions.length === 0}
                    onChange={(event) => handleDefaultModelChange(event.target.value)}
                  >
                    {!defaultModelOptions.some(([, value]) => value === defaultModel) ? (
                      <option value="" disabled>{modelAllowlistLoading ? '加载中…' : defaultModelOptions.length ? '请选择默认模型' : '暂无可用模型'}</option>
                    ) : null}
                    {defaultModelOptions.map(([label, value]) => <option key={value} value={value}>{label}</option>)}
                  </select>
                </div>
                {defaultModelSaving ? <p className="settings-card-desc" role="status">保存中…</p> : null}
                {defaultModelError ? <p className="settings-models-allowlist-err" role="alert">{defaultModelError}</p> : null}
                {!modelAllowlistLoading && modelConfigForSettings && defaultModelOptions.length === 0 ? (
                  <p className="settings-card-desc">暂无可用模型，请在下方检查供应商配置与模型勾选。</p>
                ) : null}

                <p className="settings-card-desc">
                  订阅由平台提供；其他供应商添加后填入自己的 API Key 即可使用。
                </p>
                {allowlistSaveError ? (
                  <p className="settings-models-allowlist-err">{allowlistSaveError}</p>
                ) : null}
                {modelAllowlistLoading && modelConfigForSettings == null ? (
                  <p className="settings-card-desc">加载中…</p>
                ) : null}
                {!modelAllowlistLoading && modelConfigForSettings == null ? (
                  <p className="settings-card-desc">无法加载模型目录，请检查登录状态或稍后重试。</p>
                ) : null}
                {modelConfigForSettings != null ? (
                  <>
                    <p className="settings-card-desc">以下为各模型是否在目录中勾选（可先于启用供应商预勾选）。</p>
                    {(() => {
                      const allModels = modelConfigForSettings.all_models || {};
                      const groups = groupModelsByProvider(allModels);
                      const catalog = modelConfigForSettings.allowlist_provider_catalog || [];
                      const orderKeys =
                        catalog.length > 0
                          ? catalog.map((e) => e && e.key).filter(Boolean)
                          : [...new Set(Object.keys(groups))].sort();
                      // BYOK 供应商：允许用户自行配置 key（排除官方/资源节点/其他；
                      // siwc 走 ChatGPT 登录而非填 key，单独处理）
                      const byokProviderKeys = orderKeys.filter(
                        (k) => k !== 'official' && k !== 'flops' && k !== 'other' && k !== 'siwc',
                      );
                      // ChatGPT 订阅（SIWC）状态：/models/config 的 siwc 块（无令牌）
                      const siwcInfo = modelConfigForSettings.siwc || {};
                      const siwcConnected = !!siwcInfo.connected;
                      const priceRefMap = modelConfigForSettings.model_price_reference || {};
                      const capsMap = modelConfigForSettings.model_capabilities || {};
                      const strengthsMap =
                        modelConfigForSettings.model_thinking_strengths || {};
                      const providerKeyStatus = modelConfigForSettings.provider_key_status || {};
                      const officialInfo = modelConfigForSettings.official_subscription || {};
                      const renderRow = (label, mid) => {
                        const market = marketIdOf(mid);
                        const checked = allowlistSelectedIds.includes(mid);
                        const vendorAllowed = (allowlistProviderKeys || []).includes(
                          getAllowlistProviderKeyFromModelId(mid),
                        );
                        const priceRef = priceRefMap[market];
                        const isFree = priceRef === 0;
                        const priceObj =
                          typeof priceRef === 'object' && priceRef != null ? priceRef : null;
                        return (
                          <label
                            key={mid}
                            className={`allowlist-checkbox-row${checked ? ' is-checked' : ''}${vendorAllowed ? '' : ' allowlist-row--vendor-off'}`}
                          >
                            <span className="allowlist-checkbox-wrap">
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={() => void handleAllowlistModelToggle(mid, checked)}
                              />
                            </span>
                            <span className="allowlist-checkbox-label">{label}</span>
                            <span className="allowlist-price-wrap">
                              {isFree ? (
                                <span className="allowlist-price-badge is-free">免费</span>
                              ) : priceObj ? (
                                <span className="allowlist-price-badge">
                                  入 ${priceObj.input} · 出 ${priceObj.output} /M
                                </span>
                              ) : null}
                            </span>
                            <ModelCapabilityIcons
                              capabilities={capsMap[market]}
                              supportedThinkingStrengths={strengthsMap[market]}
                              size={13}
                              className="allowlist-row-caps"
                            />
                          </label>
                        );
                      };
                      // 用户的 BYOK 列表：已配 key 的供应商（provider_key_status）
                      const configuredProviders = Object.keys(providerKeyStatus);
                      const shownByok = byokProviderKeys.filter((p) => configuredProviders.includes(p));
                      // 默认只展示订阅 + 在线资源节点 + 用户已添加（已配 key）的 BYOK 供应商
                      // + 已登录的 ChatGPT 订阅
                      const visibleKeys = orderKeys.filter(
                        (pk) =>
                          pk === 'official' ||
                          pk === 'flops' ||
                          shownByok.includes(pk) ||
                          (pk === 'siwc' && siwcConnected),
                      );
                      const addableProviders = [
                        ...byokProviderKeys.filter((p) => !shownByok.includes(p)),
                        // 没登录 ChatGPT（或登录了但模型清单空、分组渲染不出来）时，入口放在「添加订阅」里
                        ...(siwcConnected && (groups.siwc || []).length > 0 ? [] : ['siwc']),
                      ];
                      const renderProviderSection = (providerKey) => {
                        const entries = groups[providerKey];
                        if (!entries || entries.length === 0) return null;
                        const isExpanded = allowlistProvidersExpanded[providerKey] !== false;
                        const providerTitle = providerKeyLabel(catalog, providerKey);
                        const vendorChecked = (allowlistProviderKeys || []).includes(providerKey);
                        return (
                          <div key={providerKey} className="allowlist-provider-section">
                            <div className="allowlist-provider-header">
                              <button
                                type="button"
                                className="allowlist-provider-expand-btn"
                                onClick={() => handleAllowlistProviderToggle(providerKey)}
                                aria-expanded={isExpanded}
                                aria-label={isExpanded ? '收起该供应商模型列表' : '展开该供应商模型列表'}
                              >
                                <span className="allowlist-provider-chevron">
                                  {isExpanded ? <ChevronDown size={18} /> : <ChevronRight size={18} />}
                                </span>
                              </button>
                              <label
                                className="allowlist-provider-vendor-toggle"
                                title="启用后，该供应商下已勾选的模型才会出现在聊天页列表"
                              >
                                <input
                                  type="checkbox"
                                  checked={vendorChecked}
                                  onChange={() => void handleAllowlistProviderKeyToggle(providerKey, vendorChecked)}
                                />
                              </label>
                              <button
                                type="button"
                                className="allowlist-provider-title-btn"
                                onClick={() => handleAllowlistProviderToggle(providerKey)}
                              >
                                <span className="allowlist-provider-name">{providerTitle}</span>
                                {providerKey === 'official' ? (
                                  <CircleHelp
                                    size={14}
                                    className="allowlist-provider-help"
                                    aria-label="订阅说明"
                                    title="早期用户的免费订阅"
                                  />
                                ) : null}
                                <span className="allowlist-provider-count">{entries.length}</span>
                              </button>
                              {byokProviderKeys.includes(providerKey) ? (
                                <button
                                  type="button"
                                  className="allowlist-provider-config-btn"
                                  onClick={() => openManageProvider(providerKey)}
                                  title="配置该供应商的 API Key"
                                >
                                  <SlidersHorizontal size={13} /> 配置
                                </button>
                              ) : providerKey === 'siwc' ? (
                                <button
                                  type="button"
                                  className="allowlist-provider-config-btn"
                                  onClick={() => openSiwcModal()}
                                  title="管理 ChatGPT 账号连接"
                                >
                                  <SlidersHorizontal size={13} /> 账号
                                </button>
                              ) : null}
                            </div>
                            {isExpanded ? (
                              <div className="allowlist-checkbox-list allowlist-provider-body">
                                {providerKey === 'official' ? (
                                  <p className="settings-card-desc allowlist-provider-byok-note">
                                    {officialInfo.subscribed
                                      ? '由平台后台订阅提供，无需自配 Key。'
                                      : '联系管理员开通订阅后即可使用。'}
                                  </p>
                                ) : null}
                                {providerKey === 'siwc' ? (
                                  <p className="settings-card-desc allowlist-provider-byok-note">
                                    {siwcInfo.needs_reauth
                                      ? 'ChatGPT 授权已失效，点右上角"账号"重新登录。'
                                      : `已连接 ChatGPT 账号 ${siwcInfo.email || ''}，用你自己的订阅额度。`}
                                  </p>
                                ) : null}
                                {entries.map(([lbl, mid]) => renderRow(lbl, mid))}
                              </div>
                            ) : null}
                          </div>
                        );
                      };
                      return (
                        <>
                          {visibleKeys.map((pk) => renderProviderSection(pk))}
                          <div className="allowlist-add-provider">
                            <button
                              type="button"
                              className="allowlist-add-provider-btn"
                              disabled={addableProviders.length === 0}
                              onClick={() => openAddProviderModal()}
                            >
                              <Plus size={15} /> 添加订阅
                            </button>
                          </div>
                        </>
                      );
                    })()}
                    {/* 第一步：选供应商弹窗（带搜索，为将来大列表准备） */}
                    {addProviderStep === 'pick'
                      ? (() => {
                          const cat = modelConfigForSettings.allowlist_provider_catalog || [];
                          const configured = Object.keys(
                            modelConfigForSettings.provider_key_status || {},
                          );
                          const siwcConnectedInModal = !!(modelConfigForSettings.siwc || {}).connected;
                          const modalByok = (Array.isArray(cat)
                            ? cat.map((e) => e && e.key).filter(Boolean)
                            : []
                          ).filter(
                            (k) =>
                              k !== 'official' &&
                              k !== 'flops' &&
                              k !== 'other' &&
                              // ChatGPT 订阅走登录，已连接就不再出现在"可添加"里
                              !(k === 'siwc' && siwcConnectedInModal),
                          );
                          const q = addProviderSearch.trim().toLowerCase();
                          const addable = modalByok.filter(
                            (p) =>
                              !configured.includes(p) &&
                              (!q ||
                                p.toLowerCase().includes(q) ||
                                providerKeyLabel(cat, p).toLowerCase().includes(q)),
                          );
                          return (
                            <div className="allowlist-modal-backdrop" onClick={closeAddProviderModal}>
                              <div className="allowlist-modal" onClick={(e) => e.stopPropagation()}>
                                <h3 className="allowlist-modal-title">选择供应商</h3>
                                <input
                                  type="text"
                                  className="allowlist-modal-input"
                                  placeholder="搜索供应商…"
                                  value={addProviderSearch}
                                  autoFocus
                                  onChange={(e) => setAddProviderSearch(e.target.value)}
                                />
                                <div className="allowlist-modal-picker">
                                  {addable.length === 0 ? (
                                    <span className="allowlist-add-provider-empty">
                                      {addProviderSearch ? '无匹配供应商' : '已添加全部可配置供应商'}
                                    </span>
                                  ) : (
                                    addable.map((pk) => (
                                      <button
                                        key={pk}
                                        type="button"
                                        className="allowlist-modal-picker-item"
                                        onClick={() => pickAddProvider(pk)}
                                      >
                                        {providerKeyLabel(cat, pk)}
                                      </button>
                                    ))
                                  )}
                                </div>
                                <div className="allowlist-modal-actions">
                                  <span className="allowlist-modal-actions-spacer" />
                                  <button
                                    type="button"
                                    className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                    onClick={closeAddProviderModal}
                                  >
                                    取消
                                  </button>
                                </div>
                              </div>
                            </div>
                          );
                        })()
                      : null}
                    {/* 第二步 / 管理：填 token + 测试 + 创建/保存（manage 额外有删除 + 已配置状态） */}
                    {addProviderStep === 'new' || addProviderStep === 'manage'
                      ? (() => {
                          const cat = modelConfigForSettings.allowlist_provider_catalog || [];
                          const isManage = addProviderStep === 'manage';
                          const st = (modelConfigForSettings.provider_key_status || {})[addProviderType];
                          const label = providerKeyLabel(cat, addProviderType);
                          const tokenTrim = addProviderToken.trim();
                          return (
                            <div className="allowlist-modal-backdrop" onClick={closeAddProviderModal}>
                              <div className="allowlist-modal" onClick={(e) => e.stopPropagation()}>
                                <h3 className="allowlist-modal-title">
                                  {isManage ? `配置 ${label} 订阅` : `添加 ${label} 订阅`}
                                </h3>
                                {isManage && st ? (
                                  <div className="allowlist-modal-status is-ok allowlist-modal-configured">
                                    <span className="allowlist-modal-status-icon">✓</span>
                                    <span>
                                      已配置 <code>{st.hint}</code>
                                    </span>
                                  </div>
                                ) : null}
                                <label className="allowlist-modal-label">
                                  {isManage ? '更换 Key（留空则不修改）' : 'API Key'}
                                </label>
                                <input
                                  type="text"
                                  className="allowlist-modal-input allowlist-key-mask"
                                  placeholder={
                                    isManage ? '输入新的 API Key 以替换' : `填入你的 ${label} API Key`
                                  }
                                  value={addProviderToken}
                                  autoFocus
                                  autoComplete="off"
                                  autoCorrect="off"
                                  autoCapitalize="off"
                                  spellCheck={false}
                                  name="flops-provider-key"
                                  data-lpignore="true"
                                  data-1p-ignore=""
                                  data-form-type="other"
                                  onChange={(e) => {
                                    setAddProviderToken(e.target.value);
                                    setAddProviderTestResult(null);
                                  }}
                                />
                                {addProviderTesting ? (
                                  <div className="allowlist-modal-status is-testing">
                                    <span className="allowlist-spinner" />
                                    <span>正在测试连接，请稍候…</span>
                                  </div>
                                ) : addProviderTestResult ? (
                                  <div
                                    className={`allowlist-modal-status ${addProviderTestResult.ok ? 'is-ok' : 'is-err'}`}
                                  >
                                    <span className="allowlist-modal-status-icon">
                                      {addProviderTestResult.ok ? '✓' : '✗'}
                                    </span>
                                    <span>
                                      {addProviderTestResult.ok
                                        ? '测试成功，可以使用'
                                        : addProviderTestResult.message}
                                    </span>
                                  </div>
                                ) : null}
                                <div className="allowlist-modal-actions">
                                  {isManage ? (
                                    <button
                                      type="button"
                                      className="settings-agent-editor-btn allowlist-modal-danger"
                                      disabled={addProviderSaving}
                                      onClick={() => {
                                        if (window.confirm(`删除 ${label} 订阅（清除已保存的 API Key）？`)) {
                                          void handleSaveProviderKey(addProviderType, '');
                                          setAddProviderStep('');
                                        }
                                      }}
                                    >
                                      删除订阅
                                    </button>
                                  ) : (
                                    <button
                                      type="button"
                                      className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                      onClick={() => setAddProviderStep('pick')}
                                    >
                                      返回
                                    </button>
                                  )}
                                  <button
                                    type="button"
                                    className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                    disabled={addProviderTesting || (!isManage && !tokenTrim)}
                                    onClick={() => void handleTestProviderKey()}
                                  >
                                    {addProviderTesting ? '测试中…' : tokenTrim ? '测试' : '测试当前 Key'}
                                  </button>
                                  <span className="allowlist-modal-actions-spacer" />
                                  <button
                                    type="button"
                                    className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                    onClick={closeAddProviderModal}
                                  >
                                    {isManage ? '关闭' : '取消'}
                                  </button>
                                  <button
                                    type="button"
                                    className="settings-agent-editor-btn settings-agent-editor-btn-primary"
                                    disabled={!tokenTrim || addProviderSaving || addProviderTesting}
                                    onClick={() => void handleCreateProvider()}
                                  >
                                    {addProviderSaving ? '保存中…' : isManage ? '保存' : '创建'}
                                  </button>
                                </div>
                              </div>
                            </div>
                          );
                        })()
                      : null}
                    {/* ChatGPT 订阅（Sign in with ChatGPT）：登录 / 粘回调 URL / 断开 */}
                    {addProviderStep === 'siwc'
                      ? (() => {
                          const info = modelConfigForSettings.siwc || {};
                          const connected = !!info.connected;
                          const models = Array.isArray(info.models) ? info.models : [];
                          const busy = siwcBusy;
                          // 粘贴流程只在用户主动展开后出现：
                          // 未连接 → 点"仍要在网页上配置"；已连接 → 点"重新登录"
                          const webFlow = siwcWebFlowOpen;
                          return (
                            <div className="allowlist-modal-backdrop" onClick={closeAddProviderModal}>
                              <div className="allowlist-modal" onClick={(e) => e.stopPropagation()}>
                                <h3 className="allowlist-modal-title">ChatGPT 订阅</h3>
                                {connected ? (
                                  <div className="allowlist-modal-status is-ok allowlist-modal-configured">
                                    <span className="allowlist-modal-status-icon">✓</span>
                                    <span>
                                      已连接 <code>{info.email || '(未提供邮箱)'}</code>
                                      {models.length > 0 ? ` · ${models.length} 个模型可用` : ''}
                                    </span>
                                  </div>
                                ) : null}
                                {info.needs_reauth ? (
                                  <div className="allowlist-modal-status is-err">
                                    <span className="allowlist-modal-status-icon">✗</span>
                                    <span>{info.message || 'ChatGPT 授权已失效，请重新登录'}</span>
                                  </div>
                                ) : null}
                                <p className="settings-card-desc">
                                  {connected
                                    ? '用你自己的 ChatGPT 订阅额度跑 GPT 系列模型；重新登录可换账号。'
                                    : '登录后可用你自己的 ChatGPT 订阅额度跑 GPT 系列模型，无需 API Key。'}
                                </p>
                                {/* 未连接且没展开网页流程：先推桌面端（自动授权），网页配置收在链接后面 */}
                                {!connected && !webFlow ? (
                                  <>
                                    <p className="settings-card-desc">
                                      推荐在 Flops 桌面端登录 —— 自动完成授权，无需复制粘贴。
                                    </p>
                                    <p className="settings-card-desc">
                                      <button
                                        type="button"
                                        className="settings-link-btn"
                                        onClick={() => setSiwcWebFlowOpen(true)}
                                      >
                                        仍要在网页上配置
                                      </button>
                                    </p>
                                  </>
                                ) : null}
                                {/* 已连接且没展开：只给"重新登录"次级入口，不展示任何引导/粘贴框 */}
                                {connected && !webFlow ? (
                                  <button
                                    type="button"
                                    className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                    disabled={!!busy}
                                    onClick={() => {
                                      setSiwcCallbackUrl('');
                                      setSiwcError('');
                                      setSiwcErrorStep('');
                                      setSiwcAuthOpened(false);
                                      setSiwcWebFlowOpen(true);
                                    }}
                                  >
                                    重新登录
                                  </button>
                                ) : null}
                                {webFlow ? (
                                  <>
                                    <p className="settings-card-desc">
                                      1. 点下面的按钮打开 ChatGPT 授权页并完成登录授权；
                                      <br />
                                      2. 授权后浏览器会跳到一个打不开的本机地址（127.0.0.1:1455），这是正常的；
                                      <br />
                                      3. 把那一页浏览器地址栏里的完整 URL 复制粘贴到下面，点"完成连接"。
                                    </p>
                                    <button
                                      type="button"
                                      className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                      disabled={busy === 'login'}
                                      onClick={() => void handleSiwcLogin()}
                                    >
                                      {busy === 'login'
                                        ? '正在生成授权链接…'
                                        : connected
                                          ? '重新登录 ChatGPT'
                                          : '登录 ChatGPT'}
                                    </button>
                                    {siwcAuthOpened ? (
                                      <p className="settings-card-desc">
                                        已在新窗口打开授权页。完成授权后回到这里粘贴地址栏 URL。
                                      </p>
                                    ) : null}
                                    <label className="allowlist-modal-label">
                                      授权完成后，请把浏览器地址栏的完整 URL 粘贴到这里
                                    </label>
                                    <input
                                      type="text"
                                      className="allowlist-modal-input"
                                      placeholder="http://127.0.0.1:1455/auth/callback?code=…&state=…"
                                      value={siwcCallbackUrl}
                                      autoComplete="off"
                                      spellCheck={false}
                                      name="flops-siwc-callback"
                                      data-lpignore="true"
                                      data-1p-ignore=""
                                      data-form-type="other"
                                      onChange={(e) => {
                                        setSiwcCallbackUrl(e.target.value);
                                        setSiwcError('');
                                        setSiwcErrorStep('');
                                      }}
                                    />
                                  </>
                                ) : null}
                                {siwcError ? (
                                  <div className="allowlist-modal-status is-err">
                                    <span className="allowlist-modal-status-icon">✗</span>
                                    <span>{siwcError}</span>
                                  </div>
                                ) : null}
                                {siwcError && siwcErrorStep === 'exchange' && webFlow ? (
                                  <p className="settings-card-desc">
                                    授权码只能用一次、且 10 分钟内有效，同一条回调 URL 不能重复提交。请重新点上面的
                                    "{connected ? '重新登录 ChatGPT' : '登录 ChatGPT'}"
                                    拿一条新链接，重新授权后把新的地址栏 URL 粘到这里。
                                  </p>
                                ) : null}
                                <div className="allowlist-modal-actions">
                                  {connected ? (
                                    <button
                                      type="button"
                                      className="settings-agent-editor-btn allowlist-modal-danger"
                                      disabled={!!busy}
                                      onClick={() => {
                                        if (window.confirm('断开 ChatGPT 连接（将不再能用其订阅模型）？')) {
                                          void handleSiwcDisconnect();
                                        }
                                      }}
                                    >
                                      {busy === 'disconnect' ? '断开中…' : '断开连接'}
                                    </button>
                                  ) : (
                                    <button
                                      type="button"
                                      className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                      onClick={() => {
                                        // 展开过网页流程 → 先退回推荐页，再退回供应商选择
                                        if (webFlow) {
                                          setSiwcWebFlowOpen(false);
                                          setSiwcCallbackUrl('');
                                          setSiwcError('');
                                          setSiwcErrorStep('');
                                          setSiwcAuthOpened(false);
                                          return;
                                        }
                                        setAddProviderStep('pick');
                                      }}
                                    >
                                      返回
                                    </button>
                                  )}
                                  <span className="allowlist-modal-actions-spacer" />
                                  {connected && webFlow ? (
                                    <button
                                      type="button"
                                      className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                      disabled={!!busy}
                                      onClick={() => {
                                        setSiwcWebFlowOpen(false);
                                        setSiwcCallbackUrl('');
                                        setSiwcError('');
                                        setSiwcErrorStep('');
                                        setSiwcAuthOpened(false);
                                      }}
                                    >
                                      取消重连
                                    </button>
                                  ) : null}
                                  <button
                                    type="button"
                                    className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                    onClick={closeAddProviderModal}
                                  >
                                    {connected ? '关闭' : '取消'}
                                  </button>
                                  {/* 完成连接只属于网页粘贴流程，收起时不出现 */}
                                  {webFlow ? (
                                    <button
                                      type="button"
                                      className="settings-agent-editor-btn settings-agent-editor-btn-primary"
                                      disabled={!siwcCallbackUrl.trim() || !!busy}
                                      onClick={() => void handleSiwcExchange()}
                                    >
                                      {busy === 'exchange' ? '连接中…' : '完成连接'}
                                    </button>
                                  ) : null}
                                </div>
                              </div>
                            </div>
                          );
                        })()
                      : null}
                  </>
                ) : null}
              </section>
            </div>
          ) : null}

          {activeSection === 'agents' ? (
            <>
              <div className="settings-agents-wrap">
                {agentsErr ? <p className="settings-soul-err settings-agents-err-banner">{agentsErr}</p> : null}
                <header className="settings-agents-page-header">
                  <h2 className="settings-agents-page-title">身份与记忆</h2>
                  <div
                    ref={agentsHelpAnchorRef}
                    className="settings-agents-help-anchor"
                    onMouseEnter={openAgentsHelpTip}
                    onMouseLeave={scheduleCloseAgentsHelpTip}
                  >
                    <button
                      type="button"
                      className="settings-agents-help-btn"
                      aria-expanded={agentsHelpTipOpen}
                      aria-haspopup="dialog"
                      aria-controls="settings-agents-help-tip"
                      aria-label="身份与记忆 说明"
                    >
                      <CircleHelp size={14} strokeWidth={2} aria-hidden />
                    </button>
                  </div>
                </header>
              <div className="settings-agents-layout">
                <div
                  className={`settings-agents-rail-shell${resizeTarget === 'agentsRail' ? ' is-resizing' : ''}`}
                  style={{ width: agentsRailWidth }}
                >
                  <aside className="settings-agents-rail" aria-label="Agent 列表">
                    <div className="settings-agents-rail-inner">
                      {agentsLoading && !agentIds.length ? (
                        <p className="settings-agents-rail-hint">加载中…</p>
                      ) : null}
                      {!agentsLoading && !agentIds.length ? (
                        <p className="settings-agents-rail-hint">暂无 agent，请点击下方新建。</p>
                      ) : null}
                      {agentIds.length > 0 ? (
                        <div className="settings-agents-rail-head">
                          <span className="settings-agents-rail-head-title">AGENTS</span>
                          {agentIds.length > 1 ? (
                            <div className="settings-agents-rail-head-actions">
                              {agentReorderMode ? (
                                <button
                                  type="button"
                                  className="settings-agents-rail-head-icon"
                                  title="完成排序"
                                  aria-label="完成排序"
                                  onClick={() => setAgentReorderMode(false)}
                                >
                                  <Check size={13} strokeWidth={1.5} aria-hidden />
                                </button>
                              ) : (
                                <button
                                  type="button"
                                  className="settings-agents-rail-head-icon"
                                  title="调整顺序"
                                  aria-label="调整顺序"
                                  onClick={() => setAgentReorderMode(true)}
                                >
                                  <ArrowUpDown size={13} strokeWidth={1.5} aria-hidden />
                                </button>
                              )}
                            </div>
                          ) : null}
                        </div>
                      ) : null}
                      <ul className="settings-agents-rail-list">
                        {agentIds.map((id) =>
                          agentReorderMode && agentIds.length > 1 ? (
                            <li
                              key={id}
                              className="settings-agents-rail-row"
                              onDragOver={handleAgentRowDragOver}
                              onDrop={(ev) => handleAgentRowDrop(ev, id)}
                            >
                              <span
                                className="settings-agents-rail-handle"
                                draggable
                                onDragStart={(ev) => handleAgentDragStart(ev, id)}
                                onDragEnd={handleAgentDragEnd}
                                title="拖曳排序"
                                aria-label={`拖曳排序 ${id}`}
                              >
                                <GripVertical size={14} aria-hidden />
                              </span>
                              <button
                                type="button"
                                className={`settings-agents-rail-item${
                                  selectedAgentId === id ? ' is-active' : ''
                                }`}
                                onClick={() => requestSelectAgent(id)}
                              >
                                {id}
                              </button>
                            </li>
                          ) : (
                            <li key={id}>
                              <button
                                type="button"
                                className={`settings-agents-rail-item${
                                  selectedAgentId === id ? ' is-active' : ''
                                }`}
                                onClick={() => requestSelectAgent(id)}
                              >
                                {id}
                              </button>
                            </li>
                          ),
                        )}
                      </ul>
                      <button type="button" className="settings-agents-new" onClick={handleCreateAgent}>
                        + 新建
                      </button>
                    </div>
                  </aside>
                  <div
                    className="settings-pane-resize-handle"
                    onMouseDown={startResizeAgentsRail}
                    role="separator"
                    aria-orientation="vertical"
                    aria-label="拖拽调整 Agent 列表宽度"
                    title="拖拽调整宽度"
                  />
                </div>
                <div className="settings-agents-panel">
                  {!selectedAgentId ? (
                    <p className="settings-agents-panel-empty">请选择左侧 agent 或新建一个。</p>
                  ) : soulLoading ? (
                    <p className="settings-card-desc settings-agents-panel-loading">加载人设中…</p>
                  ) : (
                    <div className="settings-agent-detail-body">
                      {anyAgentSaveErr ? (
                        <p className="settings-agent-editor-header-err">{anyAgentSaveErr}</p>
                      ) : null}
                      <p className="settings-agents-panel-meta">
                        当前：<code className="settings-agents-id-code">{soulFilePath(selectedAgentId)}</code>
                      </p>
                      <div className="settings-agent-detail-split">
                        <nav className="settings-agent-file-rail" aria-label="Agent 文件">
                          {AGENT_FILE_TABS.map((t) => (
                            <button
                              key={t.id}
                              type="button"
                              className={`settings-agent-file-tab${
                                agentFileTab === t.id ? ' is-active' : ''
                              }`}
                              onClick={() => setAgentFileTab(t.id)}
                            >
                              {t.label}
                            </button>
                          ))}
                        </nav>
                        <div className="settings-agent-file-content">
                          {agentFileTab === 'basic' ? (
                            <div className="settings-agent-editor-page">
                              <header className="settings-agent-editor-header">
                                <div className="settings-agent-editor-header-top">
                                  <h3 className="settings-agent-editor-title">基本配置与人设（SOUL.md）</h3>
                                  <FieldTemplateBar
                                    className="settings-soul-template-hint"
                                    templates={soulQuickTemplates}
                                    onApply={setSoulText}
                                    hasExistingContent={Boolean(String(soulText || '').trim())}
                                    disabled={soulLoading}
                                    loading={fieldTemplatesLoading}
                                    modalTitle="插入 SOUL 模板"
                                  />
                                </div>
                                <p className="settings-agent-editor-hint">
                                  显示名用于助手气泡标题；称呼名写入系统提示（输入停顿后自动保存）。SOUL
                                  与三层记忆需点击下方「保存」才会写入服务器。
                                </p>
                                <div className="settings-agent-editor-header-fields">
                                  <label className="settings-agent-editor-field">
                                    <span className="settings-agent-editor-field-cap">显示名</span>
                                    <input
                                      type="text"
                                      className="settings-agent-editor-field-input"
                                      value={displayName}
                                      onChange={(e) => setDisplayName(e.target.value)}
                                      placeholder="默认如 FLOPS"
                                      maxLength={AGENT_NAME_MAX}
                                      disabled={soulLoading}
                                    />
                                  </label>
                                  <label className="settings-agent-editor-field">
                                    <span className="settings-agent-editor-field-cap">称呼名</span>
                                    <input
                                      type="text"
                                      className="settings-agent-editor-field-input"
                                      value={callName}
                                      onChange={(e) => setCallName(e.target.value)}
                                      placeholder="例如：小智"
                                      maxLength={AGENT_NAME_MAX}
                                      disabled={soulLoading}
                                    />
                                  </label>
                                </div>
                                {profileErr ? (
                                  <p className="settings-agent-editor-header-err">{profileErr}</p>
                                ) : null}
                                {fieldTemplatesErr ? (
                                  <p className="settings-agent-editor-header-err">{fieldTemplatesErr}</p>
                                ) : null}
                                {soulErr ? (
                                  <p className="settings-agent-editor-header-err">{soulErr}</p>
                                ) : null}
                              </header>
                              <div className="settings-agent-editor-body">
                                <textarea
                                  className="settings-agent-code-editor"
                                  value={soulText}
                                  onChange={(e) => setSoulText(e.target.value)}
                                  placeholder="语气、称呼、边界、角色等 Markdown 正文…"
                                  maxLength={soulMax + 500}
                                  spellCheck={false}
                                  autoCapitalize="off"
                                  autoCorrect="off"
                                />
                              </div>
                              <footer className="settings-agent-editor-footer">
                                <div className="settings-agent-editor-footer-meta">
                                  <span className="settings-agent-editor-status-line">
                                    名称 {displayName.length}/{AGENT_NAME_MAX} · {callName.length}/{AGENT_NAME_MAX}
                                    {profileSaving ? (
                                      <span className="settings-autosave-hint"> · 正在保存…</span>
                                    ) : null}
                                    {' · '}
                                    SOUL {soulText.length}/{soulMax}
                                    {agentSoulMemorySaving ? (
                                      <span className="settings-autosave-hint"> · 正在保存…</span>
                                    ) : null}
                                  </span>
                                  <span className="settings-agent-editor-ok-row">
                                    {profileOk ? (
                                      <span className="settings-agent-editor-ok">名称已保存</span>
                                    ) : null}
                                    {soulOk ? (
                                      <span className="settings-agent-editor-ok">SOUL 已保存</span>
                                    ) : null}
                                  </span>
                                  {soulMemoryDirty ? (
                                    <span className="settings-agent-editor-actions">
                                      <button
                                        type="button"
                                        className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                        onClick={discardSoulAndMemories}
                                        disabled={agentSoulMemorySaving}
                                      >
                                        丢弃
                                      </button>
                                      <button
                                        type="button"
                                        className="settings-agent-editor-btn settings-agent-editor-btn-primary"
                                        onClick={() => void saveSoulAndMemories()}
                                        disabled={agentSoulMemorySaving || soulMemoryOverLimit}
                                      >
                                        {agentSoulMemorySaving ? '保存中…' : '保存'}
                                      </button>
                                    </span>
                                  ) : null}
                                </div>
                              </footer>
                            </div>
                          ) : null}

                          {agentFileTab === 'memory-long' ? (
                            <div
                              id={SETTINGS_AGENT_MEMORY_HASH}
                              className="settings-agent-editor-page settings-agent-memory-anchor"
                              tabIndex={-1}
                            >
                              <header className="settings-agent-editor-header">
                                <div className="settings-agent-editor-header-top">
                                  <h3 className="settings-agent-editor-title">长期记忆 · MEMORY.md</h3>
                                  <FieldTemplateBar
                                    className="settings-soul-template-hint"
                                    templates={memoryLongTemplates}
                                    onApply={setMemoryLongText}
                                    hasExistingContent={Boolean(String(memoryLongText || '').trim())}
                                    disabled={soulLoading}
                                    loading={fieldTemplatesLoading}
                                    modalTitle="插入长期记忆模板"
                                  />
                                </div>
                                <p className="settings-agent-editor-hint">
                                  稳定事实与偏好，与 SOUL 一并写入 system；请使用下方「保存」写入。
                                </p>
                                {memoryLongErr ? (
                                  <p className="settings-agent-editor-header-err">{memoryLongErr}</p>
                                ) : null}
                              </header>
                              <div className="settings-agent-editor-body">
                                <textarea
                                  className="settings-agent-code-editor"
                                  value={memoryLongText}
                                  onChange={(e) => setMemoryLongText(e.target.value)}
                                  placeholder="用户偏好、长期项目、约定…"
                                  maxLength={memoryLongMax + 500}
                                  disabled={soulLoading}
                                  spellCheck={false}
                                  autoCapitalize="off"
                                  autoCorrect="off"
                                />
                              </div>
                              <footer className="settings-agent-editor-footer">
                                <div className="settings-agent-editor-footer-meta">
                                  <span
                                    className={`settings-agent-editor-status-line${
                                      memoryLongText.length > memoryLongMax ? ' is-over' : ''
                                    }`}
                                  >
                                    {memoryLongText.length} / {memoryLongMax}
                                    {agentSoulMemorySaving ? (
                                      <span className="settings-autosave-hint"> · 正在保存…</span>
                                    ) : null}
                                  </span>
                                  {memoryLongOk ? (
                                    <span className="settings-agent-editor-ok">已保存</span>
                                  ) : null}
                                  {soulMemoryDirty ? (
                                    <span className="settings-agent-editor-actions">
                                      <button
                                        type="button"
                                        className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                        onClick={discardSoulAndMemories}
                                        disabled={agentSoulMemorySaving}
                                      >
                                        丢弃
                                      </button>
                                      <button
                                        type="button"
                                        className="settings-agent-editor-btn settings-agent-editor-btn-primary"
                                        onClick={() => void saveSoulAndMemories()}
                                        disabled={agentSoulMemorySaving || soulMemoryOverLimit}
                                      >
                                        {agentSoulMemorySaving ? '保存中…' : '保存'}
                                      </button>
                                    </span>
                                  ) : null}
                                </div>
                              </footer>
                            </div>
                          ) : null}

                          {agentFileTab === 'memory-recent' ? (
                            <div className="settings-agent-editor-page">
                              <header className="settings-agent-editor-header">
                                <div className="settings-agent-editor-header-top">
                                  <h3 className="settings-agent-editor-title">近期记忆 · MEMORY_RECENT.md</h3>
                                  <FieldTemplateBar
                                    className="settings-soul-template-hint"
                                    templates={memoryRecentTemplates}
                                    onApply={setMemoryRecentText}
                                    hasExistingContent={Boolean(String(memoryRecentText || '').trim())}
                                    disabled={soulLoading}
                                    loading={fieldTemplatesLoading}
                                    modalTitle="插入近期记忆模板"
                                  />
                                </div>
                                <p className="settings-agent-editor-hint">
                                  数日概况与待跟进；注入时排在长期记忆之后；请使用下方「保存」写入。
                                </p>
                                {memoryRecentErr ? (
                                  <p className="settings-agent-editor-header-err">{memoryRecentErr}</p>
                                ) : null}
                              </header>
                              <div className="settings-agent-editor-body">
                                <textarea
                                  className="settings-agent-code-editor"
                                  value={memoryRecentText}
                                  onChange={(e) => setMemoryRecentText(e.target.value)}
                                  placeholder="本周焦点、临时备忘…"
                                  maxLength={memoryRecentMax + 500}
                                  disabled={soulLoading}
                                  spellCheck={false}
                                  autoCapitalize="off"
                                  autoCorrect="off"
                                />
                              </div>
                              <footer className="settings-agent-editor-footer">
                                <div className="settings-agent-editor-footer-meta">
                                  <span
                                    className={`settings-agent-editor-status-line${
                                      memoryRecentText.length > memoryRecentMax ? ' is-over' : ''
                                    }`}
                                  >
                                    {memoryRecentText.length} / {memoryRecentMax}
                                    {agentSoulMemorySaving ? (
                                      <span className="settings-autosave-hint"> · 正在保存…</span>
                                    ) : null}
                                  </span>
                                  {memoryRecentOk ? (
                                    <span className="settings-agent-editor-ok">已保存</span>
                                  ) : null}
                                  {soulMemoryDirty ? (
                                    <span className="settings-agent-editor-actions">
                                      <button
                                        type="button"
                                        className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                        onClick={discardSoulAndMemories}
                                        disabled={agentSoulMemorySaving}
                                      >
                                        丢弃
                                      </button>
                                      <button
                                        type="button"
                                        className="settings-agent-editor-btn settings-agent-editor-btn-primary"
                                        onClick={() => void saveSoulAndMemories()}
                                        disabled={agentSoulMemorySaving || soulMemoryOverLimit}
                                      >
                                        {agentSoulMemorySaving ? '保存中…' : '保存'}
                                      </button>
                                    </span>
                                  ) : null}
                                </div>
                              </footer>
                            </div>
                          ) : null}

                          {agentFileTab === 'memory-day' ? (
                            <div className="settings-agent-editor-page">
                              <header className="settings-agent-editor-header">
                                <div className="settings-agent-editor-header-top">
                                  <h3 className="settings-agent-editor-title">每日记忆</h3>
                                </div>
                                <div
                                  className="settings-memory-day-tabs settings-memory-day-tabs--header"
                                  role="tablist"
                                  aria-label="按日历日选择"
                                >
                                  {lastNDatesLocal(7).map((dt) => (
                                    <button
                                      key={dt}
                                      type="button"
                                      role="tab"
                                      aria-selected={memoryDayDate === dt}
                                      title={dt}
                                      className={`settings-memory-day-tab${
                                        memoryDayDate === dt ? ' is-active' : ''
                                      }`}
                                      onClick={() => void switchMemoryDayTab(dt)}
                                    >
                                      {formatMemoryDayTabLabel(dt)}
                                    </button>
                                  ))}
                                </div>
                                <p className="settings-agent-editor-hint">
                                  {`当前文件 memory/${memoryDayDate || '…'}.md · 切换日期前请先保存（下方「保存」）`}
                                </p>
                                {memoryDayErr ? (
                                  <p className="settings-agent-editor-header-err">{memoryDayErr}</p>
                                ) : null}
                              </header>
                              <div className="settings-agent-editor-body">
                                <textarea
                                  className="settings-agent-code-editor"
                                  value={memoryDayText}
                                  onChange={(e) => setMemoryDayText(e.target.value)}
                                  placeholder="该日小结、流水…"
                                  maxLength={memoryDayMax + 500}
                                  disabled={soulLoading}
                                  spellCheck={false}
                                  autoCapitalize="off"
                                  autoCorrect="off"
                                />
                              </div>
                              <footer className="settings-agent-editor-footer">
                                <div className="settings-agent-editor-footer-meta">
                                  <span
                                    className={`settings-agent-editor-status-line${
                                      memoryDayText.length > memoryDayMax ? ' is-over' : ''
                                    }`}
                                  >
                                    {memoryDayText.length} / {memoryDayMax}
                                    {agentSoulMemorySaving ? (
                                      <span className="settings-autosave-hint"> · 正在保存…</span>
                                    ) : null}
                                  </span>
                                  {memoryDayOk ? (
                                    <span className="settings-agent-editor-ok">已保存</span>
                                  ) : null}
                                  {soulMemoryDirty ? (
                                    <span className="settings-agent-editor-actions">
                                      <button
                                        type="button"
                                        className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                        onClick={discardSoulAndMemories}
                                        disabled={agentSoulMemorySaving}
                                      >
                                        丢弃
                                      </button>
                                      <button
                                        type="button"
                                        className="settings-agent-editor-btn settings-agent-editor-btn-primary"
                                        onClick={() => void saveSoulAndMemories()}
                                        disabled={agentSoulMemorySaving || soulMemoryOverLimit}
                                      >
                                        {agentSoulMemorySaving ? '保存中…' : '保存'}
                                      </button>
                                    </span>
                                  ) : null}
                                </div>
                              </footer>
                            </div>
                          ) : null}

                          {agentFileTab === 'other-actions' ? (
                            <div className="settings-agent-editor-page">
                              <header className="settings-agent-editor-header">
                                <div className="settings-agent-editor-header-top">
                                  <h3 className="settings-agent-editor-title">其他操作</h3>
                                </div>
                                <p className="settings-agent-editor-hint">
                                  以下操作均为前端入口：导入只写入当前编辑区，不会自动保存到服务器。
                                </p>
                                {otherOpsErr ? (
                                  <p className="settings-agent-editor-header-err">{otherOpsErr}</p>
                                ) : null}
                                {otherOpsOk ? (
                                  <p className="settings-soul-ok">{otherOpsOk}</p>
                                ) : null}
                              </header>
                              <div className="settings-agent-editor-body">
                                <div className="settings-agent-otherops">
                                  <button
                                    type="button"
                                    className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                    onClick={handleExportAgentJson}
                                  >
                                    导出 JSON
                                  </button>
                                  <button
                                    type="button"
                                    className="settings-agent-editor-btn settings-agent-editor-btn-ghost"
                                    onClick={handlePickImportJson}
                                    disabled={agentImportLoading}
                                  >
                                    {agentImportLoading ? '导入中…' : '从 JSON 导入'}
                                  </button>
                                  <button
                                    type="button"
                                    className="settings-agent-editor-btn settings-agent-editor-btn-danger"
                                    onClick={() => void handleDeleteCurrentAgent()}
                                    disabled={agentDeleteLoading}
                                  >
                                    {agentDeleteLoading ? '删除中…' : '删除当前 Agent'}
                                  </button>
                                  <input
                                    ref={importFileInputRef}
                                    type="file"
                                    accept="application/json,.json"
                                    className="settings-agent-import-input"
                                    onChange={(e) => void handleImportJsonFile(e)}
                                  />
                                </div>
                              </div>
                            </div>
                          ) : null}
                        </div>
                      </div>
                    </div>
                  )}
                </div>
              </div>
            </div>
              {agentsHelpTipOpen && agentsHelpTipCoords
                ? createPortal(
                    <div
                      id="settings-agents-help-tip"
                      role="tooltip"
                      className="settings-agents-help-tip-card"
                      style={{
                        position: 'fixed',
                        top: agentsHelpTipCoords.top,
                        left: agentsHelpTipCoords.left,
                        maxWidth: agentsHelpTipCoords.maxWidth,
                        zIndex: 10060,
                      }}
                      onMouseEnter={openAgentsHelpTip}
                      onMouseLeave={scheduleCloseAgentsHelpTip}
                    >
                      {AGENTS_PAGE_HELP_HINT}
                    </div>,
                    document.body,
                  )
                : null}
            </>
          ) : null}

          {activeSection === 'skills' ? <SettingsSkillsSection getAuthHeaders={getAuthHeaders} /> : null}

          {activeSection === 'integrations' ? <GithubIntegrationPanel getAuthHeaders={getAuthHeaders} /> : null}

          {activeSection === 'devices' ? <DevicesSettingsPanel /> : null}

          {activeSection === 'about' ? <AboutVersionPanel /> : null}

          {activeSection === 'usage' ? (
            <div className="settings-sections">
              <section className="settings-card">
                <h2 className="settings-card-title">用量统计（参考）</h2>
                <p className="settings-card-desc">与账户菜单中数据一致；可在此完整查看。</p>
                <button type="button" className="settings-refresh-usage" onClick={loadUsage} disabled={usageLoading}>
                  {usageLoading ? '刷新中…' : '刷新'}
                </button>
                <div className="settings-usage-body">
                  <UsageStatsPanel
                    usageSummary={usageSummary}
                    loading={usageLoading}
                    error={usageErr}
                    noteClassName="settings-usage-note"
                    sectionClassName="settings-usage-section"
                    labelClassName="settings-usage-label"
                    listClassName="settings-usage-list"
                    dailyClassName="settings-usage-daily"
                    monthClassName="settings-usage-month"
                    dateClassName="settings-usage-date"
                    numsClassName="settings-usage-nums"
                    mutedClassName="settings-usage-muted"
                    errClassName="settings-usage-err"
                  />
                </div>
              </section>
            </div>
          ) : null}
        </main>
      </div>
    </div>
  );
}
