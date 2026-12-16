import { useCallback, useEffect, useRef, useState } from 'react';
import { Archive, ArchiveRestore, Bug, GitBranch, Info, Lock, Mail } from 'lucide-react';
import './ConversationHeaderMenu.css';

const ITEM_ICON_PX = 15;

/**
 * 对话 header 右上角的 ⋯ 菜单：当前对话的本地操作（区别于 page 级 nav）。
 *
 * Items（按需可见）：
 *  - 对话信息（always）→ 调 onOpenInfo
 *  - 在新对话续聊（仅在对话已就绪）→ 调 onContinue
 *  - 复制诊断资料发给开发者（always）→ 调 onOpenDiag
 *    （明文对话 blob 不带钥匙，只是 conv_id / user_id 指针；加密对话才带 K_conv / K_agent）
 *  - 升级为端到端加密（仅明文对话且本机有 K_user）→ 调 onUpgrade
 *
 * @param {object} props
 * @param {object} props.conversation
 * @param {boolean} props.hasKUser — 本机是否有 K_user（决定 "升级加密" 是否可点）
 * @param {() => void} props.onOpenInfo
 * @param {() => void} props.onOpenDiag
 * @param {() => void} props.onUpgrade
 * @param {() => void} props.onContinue — 在新对话续聊
 */
export default function ConversationHeaderMenu({
  conversation,
  hasKUser,
  isArchived = false,
  onToggleArchive,
  onOpenInfo,
  onMarkUnread,
  onOpenDiag,
  onUpgrade,
  onContinue,
}) {
  const [open, setOpen] = useState(false);
  const triggerRef = useRef(null);
  const menuRef = useRef(null);

  const close = useCallback(() => setOpen(false), []);

  useEffect(() => {
    if (!open) return undefined;
    function onDown(e) {
      const t = e.target;
      if (menuRef.current?.contains(t) || triggerRef.current?.contains(t)) return;
      close();
    }
    function onKey(e) {
      if (e.key === 'Escape') close();
    }
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open, close]);

  const isEncrypted = Boolean(conversation?.encrypted);
  const canShowUpgrade = Boolean(conversation && !isEncrypted && hasKUser);
  const ready = Boolean(conversation);

  const handleItem = (fn) => () => {
    close();
    try { fn?.(); } catch (e) { console.error('[conv-header-menu] item handler error:', e); }
  };

  return (
    <div className="conv-header-menu-wrap">
      <button
        ref={triggerRef}
        type="button"
        className={`conv-header-menu-trigger${open ? ' is-open' : ''}`}
        onClick={() => setOpen((o) => !o)}
        disabled={!ready}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label="当前对话选项"
        title="当前对话选项"
      >
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" aria-hidden>
          <circle cx="5" cy="12" r="1.6" fill="currentColor" />
          <circle cx="12" cy="12" r="1.6" fill="currentColor" />
          <circle cx="19" cy="12" r="1.6" fill="currentColor" />
        </svg>
      </button>
      {open ? (
        <div ref={menuRef} className="conv-header-menu-dropdown" role="menu">
          <button
            type="button"
            role="menuitem"
            className="conv-header-menu-item"
            onClick={handleItem(onOpenInfo)}
          >
            <Info size={ITEM_ICON_PX} strokeWidth={2} aria-hidden className="conv-header-menu-item-icon" />
            <span>对话信息</span>
          </button>
          {onMarkUnread ? (
            <button
              type="button"
              role="menuitem"
              className="conv-header-menu-item"
              onClick={handleItem(onMarkUnread)}
            >
              <Mail size={ITEM_ICON_PX} strokeWidth={2} aria-hidden className="conv-header-menu-item-icon" />
              <span>标为未读</span>
            </button>
          ) : null}
          {onContinue ? (
            <button
              type="button"
              role="menuitem"
              className="conv-header-menu-item"
              onClick={handleItem(onContinue)}
            >
              <GitBranch size={ITEM_ICON_PX} strokeWidth={2} aria-hidden className="conv-header-menu-item-icon" />
              <span>在新对话续聊</span>
            </button>
          ) : null}
          {onToggleArchive ? (
            <button
              type="button"
              role="menuitem"
              className="conv-header-menu-item"
              onClick={handleItem(onToggleArchive)}
            >
              {isArchived ? (
                <ArchiveRestore size={ITEM_ICON_PX} strokeWidth={2} aria-hidden className="conv-header-menu-item-icon" />
              ) : (
                <Archive size={ITEM_ICON_PX} strokeWidth={2} aria-hidden className="conv-header-menu-item-icon" />
              )}
              <span>{isArchived ? '取消归档' : '归档对话'}</span>
            </button>
          ) : null}
          <button
            type="button"
            role="menuitem"
            className="conv-header-menu-item"
            onClick={handleItem(onOpenDiag)}
          >
            <Bug size={ITEM_ICON_PX} strokeWidth={2} aria-hidden className="conv-header-menu-item-icon" />
            <span>复制诊断资料发给开发者</span>
          </button>
          {canShowUpgrade ? (
            <button
              type="button"
              role="menuitem"
              className="conv-header-menu-item"
              onClick={handleItem(onUpgrade)}
            >
              <Lock size={ITEM_ICON_PX} strokeWidth={2} aria-hidden className="conv-header-menu-item-icon" />
              <span>升级为端到端加密</span>
            </button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
