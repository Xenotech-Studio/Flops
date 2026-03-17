import { useState, useRef, useEffect } from 'react';
import './AccountMenu.css';

/**
 * 账户下拉菜单：展示当前账户，退出登录放入菜单内并带二次确认，避免误触一键登出。
 */
export default function AccountMenu({ user, onLogout, className = '' }) {
  const [open, setOpen] = useState(false);
  const menuRef = useRef(null);

  useEffect(() => {
    if (!open) return;
    const handleClickOutside = (e) => {
      if (menuRef.current && !menuRef.current.contains(e.target)) setOpen(false);
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [open]);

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
    </div>
  );
}
