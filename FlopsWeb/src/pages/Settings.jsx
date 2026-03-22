import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import { useDisplaySettings } from '../context/DisplaySettingsContext.jsx';
import AccountMenu from '../components/AccountMenu';
import UsageStatsPanel from '../components/UsageStatsPanel';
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

/** 新建 agent 时写入的初始 SOUL，与后端 prompts.DEFAULT_SOUL_SEED_FOR_NEW_USER 一致 */
const DEFAULT_NEW_AGENT_SOUL =
  '你是 Flops 助手，一名个人助手，具备工具调用与设备操作能力，用于帮助用户解决其提出的各类需求。';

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
        return;
      }
      setSoulLoading(true);
      setSoulErr(null);
      try {
        const r = await fetch(soulAgentfUrl(agentId, false), { headers: getAuthHeaders() });
        if (!r.ok) {
          const t = await r.text();
          throw new Error(t || `HTTP ${r.status}`);
        }
        const data = await r.json();
        setSoulText(typeof data.content === 'string' ? data.content : '');
        setSoulMax(typeof data.max_chars === 'number' ? data.max_chars : 32000);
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

  const saveSoul = useCallback(async () => {
    if (!selectedAgentId) return;
    if (soulText.length > soulMax) {
      setSoulErr(`超出上限（最多 ${soulMax} 字）`);
      return;
    }
    setSoulSaving(true);
    setSoulErr(null);
    setSoulOk(false);
    try {
      const r = await fetch(soulAgentfUrl(selectedAgentId, true), {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ content: soulText }),
      });
      if (!r.ok) {
        const t = await r.text();
        throw new Error(t || `HTTP ${r.status}`);
      }
      const data = await r.json();
      setSoulText(typeof data.content === 'string' ? data.content : soulText);
      setSoulOk(true);
      setTimeout(() => setSoulOk(false), 2000);
      const ids = await loadAgentIds();
      if (selectedAgentId && !ids.includes(selectedAgentId)) {
        setSelectedAgentId(ids[0] ?? null);
      }
    } catch (e) {
      setSoulErr(e?.message || String(e));
    } finally {
      setSoulSaving(false);
    }
  }, [getAuthHeaders, soulText, soulMax, selectedAgentId, loadAgentIds]);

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
      const r = await fetch(soulAgentfUrl(id, true), {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ content: DEFAULT_NEW_AGENT_SOUL }),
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
  }, [getAuthHeaders, agentIds, loadAgentIds]);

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
                      <h3 className="settings-agents-subtitle">人设（SOUL）</h3>
                      <p className="settings-card-desc settings-agents-subdesc">
                        保存后下一条消息起，绑定到该 agent 的对话会使用此内容。
                      </p>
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
                      </p>
                      {soulErr ? <p className="settings-soul-err">{soulErr}</p> : null}
                      {soulOk ? <p className="settings-soul-ok">已保存</p> : null}
                      <button
                        type="button"
                        className="settings-save-soul"
                        onClick={saveSoul}
                        disabled={soulSaving || soulText.length > soulMax}
                      >
                        {soulSaving ? '保存中…' : '保存人设'}
                      </button>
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
