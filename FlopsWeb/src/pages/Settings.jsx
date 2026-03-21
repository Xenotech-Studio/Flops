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

const SETTINGS_SECTIONS = [
  { id: 'prefs', label: '偏好设置' },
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
