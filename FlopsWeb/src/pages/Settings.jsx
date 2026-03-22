import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import AccountMenu from '../components/AccountMenu';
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
import './Settings.css';

const API_USAGE = '/api/user/usage-summary';
const API_AGENT_IDS = '/api/agentf/agent-ids';
const API_AGENT_PROFILE = '/api/agent/profile';
const AGENT_NAME_MAX = 64;
const AUTO_SAVE_PROFILE_MS = 450;
const AUTO_SAVE_SOUL_MS = 650;

function normalizeSoulTemplatesFromApi(data) {
  if (!data || typeof data !== 'object') return [];
  const by = data.by_target;
  if (!by || typeof by !== 'object') return [];
  const soul = by.soul;
  if (!Array.isArray(soul)) return [];
  return soul.filter(
    (t) =>
      t &&
      typeof t === 'object' &&
      typeof t.id === 'string' &&
      typeof t.label === 'string' &&
      typeof t.content === 'string',
  );
}

function isValidAgentId(raw) {
  const s = String(raw || '').trim();
  if (!s || s.includes('/')) return false;
  return /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(s);
}

function soulFilePath(agentId) {
  return `${String(agentId || '').trim()}/SOUL.md`;
}

const soulAgentfUrl = (agentId, forWrite = false) => {
  const q = new URLSearchParams({ file: soulFilePath(agentId) });
  if (!forWrite) q.set('meta', '1');
  return `/api/agentf?${q.toString()}`;
};

const SETTINGS_SECTIONS = [
  { id: 'prefs', label: '偏好设置' },
  { id: 'agents', label: 'Agents' },
  { id: 'usage', label: '用量统计' },
];

export default function Settings() {
  const { user, getAuthHeaders, logout } = useAuthContext();
  const {
    showTokenUsageInChat,
    setShowTokenUsageInChat,
    usageCurrencyDisplay,
    setUsageCurrencyDisplay,
    prefsLoaded,
  } = useDisplaySettings();
  const [usageSummary, setUsageSummary] = useState(null);
  const [usageErr, setUsageErr] = useState(null);
  const [usageLoading, setUsageLoading] = useState(true);
  const [activeSection, setActiveSection] = useState('prefs');

  const [agentIds, setAgentIds] = useState([]);
  const [agentsLoading, setAgentsLoading] = useState(false);
  const [agentsErr, setAgentsErr] = useState(null);
  const [selectedAgentId, setSelectedAgentId] = useState(null);

  const [soulText, setSoulText] = useState('');
  const [soulMax, setSoulMax] = useState(32000);
  const [soulLoading, setSoulLoading] = useState(false);
  const [soulSaving, setSoulSaving] = useState(false);
  const [soulErr, setSoulErr] = useState(null);
  const [soulOk, setSoulOk] = useState(false);

  const [displayName, setDisplayName] = useState('');
  const [callName, setCallName] = useState('');
  const [profileSaving, setProfileSaving] = useState(false);
  const [profileErr, setProfileErr] = useState(null);
  const [profileOk, setProfileOk] = useState(false);

  const [soulQuickTemplates, setSoulQuickTemplates] = useState([]);
  const [defaultNewAgentSoul, setDefaultNewAgentSoul] = useState('');
  const [fieldTemplatesLoading, setFieldTemplatesLoading] = useState(false);
  const [fieldTemplatesErr, setFieldTemplatesErr] = useState(null);

  const selectedAgentIdRef = useRef(null);
  const profileBaselineRef = useRef({ agentId: null, displayName: '', callName: '' });
  const soulBaselineRef = useRef({ agentId: null, text: '' });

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
      setSoulQuickTemplates(normalizeSoulTemplatesFromApi(data));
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

  const loadSoul = useCallback(
    async (agentId) => {
      if (!agentId) {
        setSoulText('');
        setDisplayName('');
        setCallName('');
        return;
      }
      setSoulLoading(true);
      setSoulErr(null);
      try {
        const [r, pr] = await Promise.all([
          fetch(soulAgentfUrl(agentId, false), { headers: getAuthHeaders() }),
          fetch(`${API_AGENT_PROFILE}?agent_id=${encodeURIComponent(agentId)}`, {
            headers: getAuthHeaders(),
          }),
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

  useEffect(() => {
    if (!selectedAgentId || soulLoading) return;
    const b = soulBaselineRef.current;
    if (b.agentId !== selectedAgentId) return;
    if (soulText === b.text) return;
    if (soulText.length > soulMax) {
      setSoulErr(`超出上限（最多 ${soulMax} 字），请删至限额内后才会自动保存`);
      return;
    }
    setSoulErr(null);
    const aid = selectedAgentId;
    const text = soulText;
    const t = setTimeout(async () => {
      if (selectedAgentIdRef.current !== aid) return;
      setSoulSaving(true);
      setSoulOk(false);
      try {
        const r = await fetch(soulAgentfUrl(aid, true), {
          method: 'POST',
          headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ content: text }),
        });
        if (!r.ok) {
          const errText = await r.text();
          throw new Error(errText || `HTTP ${r.status}`);
        }
        const data = await r.json();
        const saved = typeof data.content === 'string' ? data.content : text;
        if (selectedAgentIdRef.current !== aid) return;
        setSoulText(saved);
        soulBaselineRef.current = { agentId: aid, text: saved };
        setSoulOk(true);
        setTimeout(() => setSoulOk(false), 1800);
        const ids = await loadAgentIds();
        if (selectedAgentIdRef.current === aid && aid && !ids.includes(aid)) {
          setSelectedAgentId(ids[0] ?? null);
        }
      } catch (e) {
        if (selectedAgentIdRef.current === aid) {
          setSoulErr(e?.message || String(e));
        }
      } finally {
        if (selectedAgentIdRef.current === aid) {
          setSoulSaving(false);
        }
      }
    }, AUTO_SAVE_SOUL_MS);
    return () => clearTimeout(t);
  }, [soulText, soulMax, selectedAgentId, soulLoading, getAuthHeaders, loadAgentIds]);

  const handleCreateAgent = useCallback(async () => {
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
      setSelectedAgentId(id);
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
            setSoulQuickTemplates(normalizeSoulTemplatesFromApi(td));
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
    } catch (e) {
      setAgentsErr(e?.message || String(e));
    }
  }, [getAuthHeaders, agentIds, loadAgentIds, defaultNewAgentSoul]);

  return (
    <div className="settings-page">
      <header className="settings-header">
        <div className="settings-header-row">
          <Link to="/" className="settings-back">
            ← 返回对话
          </Link>
          <h1 className="settings-title">设置</h1>
        </div>
        <AccountMenu user={user} onLogout={logout} className="header-account-menu" />
      </header>

      <div className="settings-body">
        <nav className="settings-sidebar" aria-label="设置分区">
          <ul className="settings-sidebar-list">
            {SETTINGS_SECTIONS.map((item) => (
              <li key={item.id}>
                <button
                  type="button"
                  className={`settings-sidebar-item${activeSection === item.id ? ' is-active' : ''}`}
                  onClick={() => setActiveSection(item.id)}
                >
                  {item.label}
                </button>
              </li>
            ))}
          </ul>
        </nav>

        <main className="settings-main">
          {activeSection === 'prefs' ? (
            <div className="settings-sections">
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

          {activeSection === 'agents' ? (
            <div className="settings-agents-wrap">
              {agentsErr ? <p className="settings-soul-err settings-agents-err-banner">{agentsErr}</p> : null}
              <div className="settings-agents-layout">
                <aside className="settings-agents-rail" aria-label="Agent 列表">
                  <div className="settings-agents-rail-inner">
                    {agentsLoading && !agentIds.length ? (
                      <p className="settings-agents-rail-hint">加载中…</p>
                    ) : null}
                    {!agentsLoading && !agentIds.length ? (
                      <p className="settings-agents-rail-hint">暂无 agent，请点击下方新建。</p>
                    ) : null}
                    <ul className="settings-agents-rail-list">
                      {agentIds.map((id) => (
                        <li key={id}>
                          <button
                            type="button"
                            className={`settings-agents-rail-item${
                              selectedAgentId === id ? ' is-active' : ''
                            }`}
                            onClick={() => setSelectedAgentId(id)}
                          >
                            {id}
                          </button>
                        </li>
                      ))}
                    </ul>
                    <button type="button" className="settings-agents-new" onClick={handleCreateAgent}>
                      + 新建
                    </button>
                  </div>
                </aside>
                <div className="settings-agents-panel">
                  {!selectedAgentId ? (
                    <p className="settings-agents-panel-empty">请选择左侧 agent 或新建一个。</p>
                  ) : soulLoading ? (
                    <p className="settings-card-desc">加载人设中…</p>
                  ) : (
                    <>
                      <p className="settings-agents-panel-meta">
                        当前：<code className="settings-agents-id-code">{soulFilePath(selectedAgentId)}</code>
                      </p>
                      <h3 className="settings-agents-subtitle">显示名与称呼</h3>
                      <p className="settings-card-desc settings-agents-subdesc">
                        显示名用于对话里每条助手回复前的标题；称呼名会写入系统提示，指导模型如何被称呼与自称（留空则仅用 SOUL
                        与人设默认）。修改后短暂停顿即自动保存。
                      </p>
                      <label className="settings-agent-name-label">
                        <span className="settings-agent-name-caption">显示名（气泡标题）</span>
                        <input
                          type="text"
                          className="settings-agent-name-input"
                          value={displayName}
                          onChange={(e) => setDisplayName(e.target.value)}
                          placeholder="留空则用默认（如 default → FLOPS）"
                          maxLength={AGENT_NAME_MAX}
                          disabled={soulLoading}
                        />
                      </label>
                      <label className="settings-agent-name-label">
                        <span className="settings-agent-name-caption">称呼名（对用户/自称）</span>
                        <input
                          type="text"
                          className="settings-agent-name-input"
                          value={callName}
                          onChange={(e) => setCallName(e.target.value)}
                          placeholder="例如：小智"
                          maxLength={AGENT_NAME_MAX}
                          disabled={soulLoading}
                        />
                      </label>
                      <p className="settings-soul-counter">
                        {displayName.length} / {AGENT_NAME_MAX} · {callName.length} / {AGENT_NAME_MAX}
                        {profileSaving ? (
                          <span className="settings-autosave-hint"> · 正在保存…</span>
                        ) : null}
                      </p>
                      {profileErr ? <p className="settings-soul-err">{profileErr}</p> : null}
                      {profileOk ? <p className="settings-soul-ok">已自动保存</p> : null}
                      <div className="settings-soul-section-head">
                        <h3 className="settings-agents-subtitle settings-soul-section-title">人设（SOUL）</h3>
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
                      <p className="settings-card-desc settings-agents-subdesc">
                        修改后短暂停顿即自动保存；下一条消息起，绑定到该 agent 的对话会使用此内容。
                      </p>
                      {fieldTemplatesErr ? (
                        <p className="settings-soul-err settings-field-templates-err">{fieldTemplatesErr}</p>
                      ) : null}
                      <textarea
                        className="settings-soul-textarea"
                        rows={12}
                        value={soulText}
                        onChange={(e) => setSoulText(e.target.value)}
                        placeholder="例如：语气偏好、称呼、边界、长期角色等…"
                        maxLength={soulMax + 500}
                      />
                      <p
                        className={`settings-soul-counter${soulText.length > soulMax ? ' is-over' : ''}`}
                      >
                        {soulText.length} / {soulMax}
                        {soulSaving ? (
                          <span className="settings-autosave-hint"> · 正在保存…</span>
                        ) : null}
                      </p>
                      {soulErr ? <p className="settings-soul-err">{soulErr}</p> : null}
                      {soulOk ? <p className="settings-soul-ok">已自动保存</p> : null}
                    </>
                  )}
                </div>
              </div>
            </div>
          ) : null}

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
