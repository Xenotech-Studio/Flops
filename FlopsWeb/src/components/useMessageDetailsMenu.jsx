import { conversationMessageAnchor, copyConversationRef } from '../flops-chat-ui/conversationReferences.js';
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';

/**
 * 文本消息（user / assistant）右键菜单：「复制引用」及「显示消息详情」。
 * 复用工具卡右键菜单的样式（.tool-card-context-menu / -item），portal 固定定位到 body。
 * 组件顶层只调一次，返回 openMenuAt(e, msg) 和要渲染的 menuPortal——避免在 map / 条件里调 hook。
 * @param {(msg: object) => void} onShowDetails
 */
export function useMessageDetailsMenu(onShowDetails, conversation) {
  const [ctx, setCtx] = useState(null); // { x, y, msg }
  const menuRef = useRef(null);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!ctx) return undefined;
    function onPointerDown(e) {
      if (menuRef.current && !menuRef.current.contains(e.target)) setCtx(null);
    }
    function onKeyDown(e) {
      if (e.key === 'Escape') setCtx(null);
    }
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [ctx]);

  const close = useCallback(() => setCtx(null), []);

  const openMenuAt = useCallback(
    (e, msg) => {
      if (!msg) return;
      setError('');
      e.preventDefault();
      e.stopPropagation();
      setCtx({ x: e.clientX, y: e.clientY, msg });
    },
    [],
  );

  const menuPortal =
    ctx &&
    createPortal(
      <div
        ref={menuRef}
        className="tool-card-context-menu"
        style={{ left: ctx.x, top: ctx.y }}
        role="menu"
        aria-label="消息菜单"
        onMouseDown={(e) => e.stopPropagation()}
      >
        <button type="button" role="menuitem" className="tool-card-context-menu-item"
          disabled={!conversation?.id || !conversationMessageAnchor(ctx.msg, conversation)}
          onClick={async () => {
            try {
              await copyConversationRef(conversation, conversationMessageAnchor(ctx.msg, conversation));
              close();
            } catch { setError('复制失败，请重试'); }
          }}>
          复制引用
        </button>
        {error && <div role="alert">{error}</div>}
        {typeof onShowDetails === 'function' && <button
          type="button"
          role="menuitem"
          className="tool-card-context-menu-item"
          onClick={() => {
            const m = ctx.msg;
            close();
            onShowDetails(m);
          }}
        >
          显示消息详情
        </button>}
      </div>,
      document.body,
    );

  return { openMenuAt, menuPortal };
}
