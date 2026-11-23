import { useState, useRef, useEffect } from 'react';
import { Link } from 'react-router-dom';
import {
  Archive,
  ChartColumn,
  Download,
  Info,
  KeyRound,
  LogOut,
  Mail,
  Monitor,
  Shield,
  Settings,
  Smartphone,
  UserPen,
} from 'lucide-react';
import {
  useAuthContext,
  EditProfileModal,
  ChangePasswordModal,
  AccountSecurityModal,
} from '../userSystem/app/index.js';
import BindEmailModal from './BindEmailModal.jsx';
import BindPhoneModal from './BindPhoneModal.jsx';
import { fetchAuthConfig } from '../utils/captcha.js';
import { settingsSectionHref } from '../constants/settingsNavigation.js';
import './AccountMenu.css';

function userAvatarSrc(u) {
  if (!u) return null;
  return u.avatar || u.avatar_url || u.avatarUrl || null;
}

function avatarInitial(u) {
  if (!u) return '?';
  const n = (u.nickname || '').trim();
  if (n) return n.slice(0, 1).toUpperCase();
  const id = String(u.id || '');
  return id ? id.slice(0, 1).toUpperCase() : '?';
}

/**
 * 账户下拉菜单：设置 / 用量统计 / 设备管理 / 关于 Flops / 下载；这几项走设置弹窗对应分区或下载页；退出登录带确认。
 * @param {'header'|'sidebar'} [props.variant] — sidebar：左下角头像行 + 菜单向上展开（对齐 FlowDoc 侧栏底栏）
 * @param {() => void} [props.onOpenArchivedConversations] — 仅聊天侧栏：切换到「仅已归档对话」筛选列表
 */
export default function AccountMenu({
  user,
  onLogout,
  className = '',
  variant = 'header',
  onOpenArchivedConversations,
}) {
  const { checkAuth } = useAuthContext();
  const [open, setOpen] = useState(false);
  const [profileOpen, setProfileOpen] = useState(false);
  const [passwordOpen, setPasswordOpen] = useState(false);
  const [securityOpen, setSecurityOpen] = useState(false);
  const [bindEmailOpen, setBindEmailOpen] = useState(false);
  const [bindPhoneOpen, setBindPhoneOpen] = useState(false);
  // 后端未配 FLOPS_SMS_* 或未配 captcha 时 sms_enabled=false → 整个入口不出现。
  // fetchAuthConfig 内部有 promise 缓存，多个 AccountMenu 实例只会打一次 /api/auth/config。
  const [smsEnabled, setSmsEnabled] = useState(false);
  const menuRef = useRef(null);

  useEffect(() => {
    let alive = true;
    fetchAuthConfig()
      .then((conf) => { if (alive) setSmsEnabled(!!conf?.sms_enabled); })
      .catch(() => { /* 拉不到就当没开，入口隐藏 */ });
    return () => { alive = false; };
  }, []);

  useEffect(() => {
    if (!open) return;
    const handleClickOutside = (e) => {
      if (menuRef.current && !menuRef.current.contains(e.target)) setOpen(false);
    };
    const onKey = (e) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', handleClickOutside);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const handleLogoutClick = () => {
    if (window.confirm('确定要退出登录吗？')) {
      setOpen(false);
      onLogout?.();
    }
  };

  const displayName = user?.nickname || user?.id || '账户';
  const isSidebar = variant === 'sidebar';
  const av = user ? userAvatarSrc(user) : null;

  return (
    <div
      className={`account-menu ${isSidebar ? 'account-menu--sidebar' : ''}${
        open && isSidebar ? ' account-menu--open-anchor' : ''
      } ${className}`}
      ref={menuRef}
    >
      <button
        type="button"
        className={isSidebar ? 'account-menu-sidebar-trigger' : 'account-menu-trigger'}
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-haspopup="true"
        aria-label={isSidebar ? '账户菜单' : '账户与退出'}
      >
        {isSidebar ? (
          <>
            <div className="account-menu-sidebar-avatar" aria-hidden>
              {av ? (
                <img className="account-menu-sidebar-avatar-img" src={av} alt="" />
              ) : (
                <span className="account-menu-sidebar-avatar-letter">{user ? avatarInitial(user) : '?'}</span>
              )}
            </div>
            <div className="account-menu-sidebar-meta">
              <span className="account-menu-sidebar-nick" title={user?.nickname || user?.id}>
                {displayName}
              </span>
              {user?.id ? (
                <span className="account-menu-sidebar-id" title={String(user.id)}>
                  {user.id}
                </span>
              ) : null}
            </div>
            <span className="account-menu-sidebar-menu-icon" aria-hidden>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
                <path
                  d="M4 7h16M4 12h16M4 17h16"
                  stroke="currentColor"
                  strokeWidth="1.75"
                  strokeLinecap="round"
                />
              </svg>
            </span>
          </>
        ) : (
          <>
            <span className="account-menu-trigger-label">{displayName}</span>
            <span className={`account-menu-chevron ${open ? 'is-open' : ''}`} aria-hidden="true">
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <polyline points="6 9 12 15 18 9" />
              </svg>
            </span>
          </>
        )}
      </button>
      {open && (
        <div className={`account-menu-dropdown${isSidebar ? ' account-menu-dropdown--sidebar' : ''}`} role="menu">
          <div className="account-menu-dropdown-group">
            <Link
              to="/settings"
              className="account-menu-settings-link"
              onClick={() => setOpen(false)}
            >
              <span className="account-menu-dropdown-icon" aria-hidden>
                <Settings size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">设置</span>
            </Link>

            <Link
              to={settingsSectionHref('usage')}
              className="account-menu-settings-link"
              onClick={() => setOpen(false)}
            >
              <span className="account-menu-dropdown-icon" aria-hidden>
                <ChartColumn size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">用量统计</span>
            </Link>

            <Link
              to={settingsSectionHref('devices')}
              className="account-menu-settings-link"
              onClick={() => setOpen(false)}
            >
              <span className="account-menu-dropdown-icon" aria-hidden>
                <Monitor size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">设备管理</span>
            </Link>

            <Link
              to={settingsSectionHref('about')}
              className="account-menu-settings-link"
              onClick={() => setOpen(false)}
            >
              <span className="account-menu-dropdown-icon" aria-hidden>
                <Info size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">关于 Flops</span>
            </Link>

            <Link
              to="/download"
              className="account-menu-settings-link"
              onClick={() => setOpen(false)}
            >
              <span className="account-menu-dropdown-icon" aria-hidden>
                <Download size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">下载</span>
            </Link>
          </div>

          <div className="account-menu-dropdown-divider" role="separator" />

          {typeof onOpenArchivedConversations === 'function' ? (
            <>
              <div className="account-menu-dropdown-group">
                <button
                  type="button"
                  className="account-menu-profile-button"
                  onClick={() => {
                    setOpen(false);
                    onOpenArchivedConversations();
                  }}
                >
                  <span className="account-menu-dropdown-icon" aria-hidden>
                    <Archive size={18} strokeWidth={2} />
                  </span>
                  <span className="account-menu-dropdown-label">已归档的对话</span>
                </button>
              </div>
              <div className="account-menu-dropdown-divider" role="separator" />
            </>
          ) : null}

          <div className="account-menu-dropdown-group">
            <button
              type="button"
              className="account-menu-profile-button"
              onClick={() => {
                setOpen(false);
                setProfileOpen(true);
              }}
            >
              <span className="account-menu-dropdown-icon" aria-hidden>
                <UserPen size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">编辑个人信息</span>
            </button>

            <button
              type="button"
              className="account-menu-profile-button"
              onClick={() => {
                setOpen(false);
                setBindEmailOpen(true);
              }}
            >
              <span className="account-menu-dropdown-icon" aria-hidden>
                <Mail size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">
                {user?.email ? '改绑邮箱' : '绑定邮箱'}
              </span>
            </button>

            {smsEnabled && (
              <button
                type="button"
                className="account-menu-profile-button"
                onClick={() => {
                  setOpen(false);
                  setBindPhoneOpen(true);
                }}
              >
                <span className="account-menu-dropdown-icon" aria-hidden>
                  <Smartphone size={18} strokeWidth={2} />
                </span>
                <span className="account-menu-dropdown-label">
                  {user?.phone ? '改绑手机号' : '绑定手机号'}
                </span>
              </button>
            )}

            <button
              type="button"
              className="account-menu-profile-button"
              onClick={() => {
                setOpen(false);
                setPasswordOpen(true);
              }}
            >
              <span className="account-menu-dropdown-icon" aria-hidden>
                <KeyRound size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">更改密码</span>
            </button>

            <button
              type="button"
              className="account-menu-profile-button"
              onClick={() => {
                setOpen(false);
                setSecurityOpen(true);
              }}
            >
              <span className="account-menu-dropdown-icon" aria-hidden>
                <Shield size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">账号安全</span>
            </button>

            <button
              type="button"
              className="account-menu-logout"
              onClick={handleLogoutClick}
              role="menuitem"
            >
              <span className="account-menu-dropdown-icon account-menu-dropdown-icon--danger" aria-hidden>
                <LogOut size={18} strokeWidth={2} />
              </span>
              <span className="account-menu-dropdown-label">退出登录</span>
            </button>
          </div>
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

      <ChangePasswordModal
        open={passwordOpen}
        onClose={() => setPasswordOpen(false)}
        userId={user?.id != null ? String(user.id) : ''}
      />

      <AccountSecurityModal
        open={securityOpen}
        onClose={() => setSecurityOpen(false)}
        userId={user?.id != null ? String(user.id) : ''}
        onRevokedCurrentSession={checkAuth}
      />

      <BindEmailModal
        open={bindEmailOpen}
        onClose={() => setBindEmailOpen(false)}
        user={user}
        onSaved={async () => { await checkAuth(); }}
      />

      <BindPhoneModal
        open={bindPhoneOpen}
        onClose={() => setBindPhoneOpen(false)}
        user={user}
        onSaved={async () => { await checkAuth(); }}
      />
    </div>
  );
}
