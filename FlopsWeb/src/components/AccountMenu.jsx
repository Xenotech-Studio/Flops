import { useState, useRef, useEffect } from 'react';
import { Link } from 'react-router-dom';
import { useAuthContext, EditProfileModal } from '../userSystem/app/index.js';
import UsageStatsPanel from './UsageStatsPanel';
import './AccountMenu.css';

const API_USAGE = '/api/user/usage-summary';

/**
 * 账户下拉菜单：展示当前账户，退出登录放入菜单内并带二次确认，避免误触一键登出。
 * 可选：用量统计（按 UTC 日聚合、按月汇总、本地参考价）。
 */
export default function AccountMenu({ user, onLogout, className = '' }) {
  const { token, getAuthHeaders, checkAuth } = useAuthContext();
  const [open, setOpen] = useState(false);
  const [profileOpen, setProfileOpen] = useState(false);
  const menuRef = useRef(null);
  const [usageSummary, setUsageSummary] = useState(null);
  const [usageErr, setUsageErr] = useState(null);
  const [usageLoading, setUsageLoading] = useState(false);
  const [usageExpanded, setUsageExpanded] = useState(false);

  useEffect(() => {
    if (!open) return;
    const handleClickOutside = (e) => {
      if (menuRef.current && !menuRef.current.contains(e.target)) setOpen(false);
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [open]);

  useEffect(() => {
    if (!open || !token) return;
    let cancelled = false;
    setUsageLoading(true);
    setUsageErr(null);
    (async () => {
      try {
        const r = await fetch(`${API_USAGE}?days=90`, { headers: getAuthHeaders() });
        if (!r.ok) {
          const t = await r.text();
          throw new Error(t || `HTTP ${r.status}`);
        }
        const data = await r.json();
        if (!cancelled) setUsageSummary(data);
      } catch (e) {
        if (!cancelled) setUsageErr(e?.message || String(e));
      } finally {
        if (!cancelled) setUsageLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [open, token, getAuthHeaders]);

  const handleLogoutClick = () => {
    if (window.confirm('确定要退出登录吗？')) {
      setOpen(false);
      onLogout?.();
    }
  };

  const displayName = user?.nickname || user?.id || '账户';

  return (
    <div className={`account-menu ${className}`} ref={menuRef}>
      <button
        type="button"
        className="account-menu-trigger"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="true"
        aria-label="账户与退出"
      >
        <span className="account-menu-trigger-label">{displayName}</span>
        <span className={`account-menu-chevron ${open ? 'is-open' : ''}`} aria-hidden="true">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <polyline points="6 9 12 15 18 9" />
          </svg>
        </span>
      </button>
      {open && (
        <div className="account-menu-dropdown" role="menu">
          <div className="account-menu-user">
            当前账户：<strong>{displayName}</strong>
          </div>

          <Link to="/settings" className="account-menu-settings-link" onClick={() => setOpen(false)}>
            设置
          </Link>

          <button
            type="button"
            className="account-menu-profile-button"
            onClick={() => {
              setOpen(false);
              setProfileOpen(true);
            }}
          >
            编辑个人信息
          </button>

          <div className="account-menu-usage">
            <button
              type="button"
              className="account-menu-usage-toggle"
              onClick={() => setUsageExpanded((v) => !v)}
              aria-expanded={usageExpanded}
            >
              用量统计（参考）
              <span className={`account-menu-usage-chevron ${usageExpanded ? 'is-open' : ''}`} aria-hidden="true">
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <polyline points="6 9 12 15 18 9" />
                </svg>
              </span>
            </button>
            {usageExpanded ? (
              <div className="account-menu-usage-body">
                <UsageStatsPanel
                  usageSummary={usageSummary}
                  loading={usageLoading}
                  error={usageErr}
                  noteClassName="account-menu-usage-note"
                  sectionClassName="account-menu-usage-section"
                  labelClassName="account-menu-usage-label"
                  listClassName="account-menu-usage-list"
                  dailyClassName="account-menu-usage-daily"
                  monthClassName="account-menu-usage-month"
                  dateClassName="account-menu-usage-date"
                  numsClassName="account-menu-usage-nums"
                  mutedClassName="account-menu-usage-muted"
                  errClassName="account-menu-usage-err"
                />
              </div>
            ) : null}
          </div>

          <button
            type="button"
            className="account-menu-logout"
            onClick={handleLogoutClick}
            role="menuitem"
          >
            退出登录
          </button>
        </div>
      )}

      <EditProfileModal
        open={profileOpen}
        onClose={() => setProfileOpen(false)}
        user={user}
        onSaved={async () => {
          await checkAuth();
        }}
      />
    </div>
  );
}
