import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useAuthContext } from '../userSystem/app/index.js';
import { ADMIN_USER_IDS } from '../constants.js';
import './ServerHotReloadAction.css';

/**
 * 复用的"热重载服务器"动作 + 二次确认弹窗。
 *
 * 被 admin 服务器管理面板与「完整版本历史」modal 两处共用，
 * 把同一份 POST /api/admin/reload-server 调用、轮询 started_at 检测新 worker、
 * 确认弹窗都收进这里。两处样式不同：
 *   variant="button"  橙色块按钮（admin 面板用）
 *   variant="link"    紧凑链接按钮（版本历史 modal 顶条用）
 *
 * 非超管自动渲染 null，调用方可以无条件挂载本组件。
 *
 * confirm modal 用 createPortal 渲染到 document.body，z-index 1300，
 * 保证压住 z-index 1200 的版本历史 modal 与同等量级的其它弹窗。
 *
 * Props:
 *  - variant: 'button' | 'link'
 *  - onReloaded?: (newStartedAt) => void  新 worker 上线后回调，可选
 *  - getAuthHeaders?: () => Record<string, string>  允许调用方传现成的 auth headers；
 *      不传则从 useAuthContext 自取。
 */
export default function ServerHotReloadAction({
  variant = 'button',
  onReloaded,
  getAuthHeaders: getAuthHeadersOverride,
}) {
  const auth = useAuthContext();
  const isAdmin = !!(auth?.user?.id && ADMIN_USER_IDS.includes(auth.user.id));
  const getAuthHeaders = getAuthHeadersOverride || auth?.getAuthHeaders;

  const [confirmOpen, setConfirmOpen] = useState(false);
  // {kind: 'triggering'|'waiting'|'done'|'error', detail?}
  const [status, setStatus] = useState(null);

  const startedAtBeforeRef = useRef(null);
  const pollRef = useRef(null);

  const stopPoll = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  useEffect(() => () => stopPoll(), [stopPoll]);

  const running = status && (status.kind === 'triggering' || status.kind === 'waiting');

  const captureStartedAt = useCallback(async () => {
    try {
      const r = await fetch('/api/server-info', { headers: getAuthHeaders?.() || {} });
      const d = await r.json().catch(() => ({}));
      return r.ok ? d?.started_at || null : null;
    } catch {
      return null;
    }
  }, [getAuthHeaders]);

  const runReload = useCallback(async () => {
    setConfirmOpen(false);
    startedAtBeforeRef.current = await captureStartedAt();
    setStatus({ kind: 'triggering' });
    try {
      const r = await fetch('/api/admin/reload-server', {
        method: 'POST',
        headers: { ...(getAuthHeaders?.() || {}) },
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d?.detail || d?.error || `HTTP ${r.status}`);
      setStatus({ kind: 'waiting' });
      // 轮询 server-info；started_at 变了即新 worker 已上线
      let elapsed = 0;
      pollRef.current = setInterval(async () => {
        elapsed += 1;
        const r2 = await fetch('/api/server-info', { headers: getAuthHeaders?.() || {} });
        const d2 = await r2.json().catch(() => ({}));
        if (r2.ok && d2?.started_at && d2.started_at !== startedAtBeforeRef.current) {
          stopPoll();
          setStatus({ kind: 'done', detail: d2.started_at });
          try { onReloaded?.(d2.started_at); } catch { /* swallow */ }
        } else if (elapsed > 30) {
          stopPoll();
          setStatus({ kind: 'error', detail: '30 秒内未检测到新 worker 上线' });
        }
      }, 1000);
    } catch (e) {
      stopPoll();
      setStatus({ kind: 'error', detail: e?.message || String(e) });
    }
  }, [captureStartedAt, getAuthHeaders, onReloaded, stopPoll]);

  if (!isAdmin || !getAuthHeaders) return null;

  const label = status?.kind === 'triggering' ? '提交触发请求…'
    : status?.kind === 'waiting' ? '等待新 worker 上线…'
    : '热重载服务器';

  const triggerBtn = (
    <button
      type="button"
      className={`server-hot-reload-trigger server-hot-reload-trigger--${variant}`}
      disabled={running}
      onClick={() => setConfirmOpen(true)}
    >
      {label}
    </button>
  );

  // 自绘的"?"hover 提示卡：用 CSS :hover 触发，不依赖 title 原生 tooltip；
  // 鼠标停在问号上时不变 pointer——只是查看信息，不是可点击操作。
  const helpHint = (
    <span
      className="server-hot-reload-help"
      aria-label="这个按钮做什么的？"
      role="img"
    >
      ?
      <span className="server-hot-reload-help-card" role="tooltip">
        触发后 server 会 touch 哨兵 .py 让 uvicorn 重启 worker，
        新 worker 起来时重新读 <code>version.txt</code> 与 <code>backend/changelog.json</code>。
        进行中的 SSE / WebSocket 连接会断开（前端有自动重连），一般 1–3 秒内恢复。仅超管可见。
      </span>
    </span>
  );

  // link variant 是版本历史 modal 顶条挂件，旁边没空间放说明文字——补一个 ? 悬浮卡。
  // button variant（admin 面板）所在 section 已经有完整 hint <p>，再加 ? 是冗余，不重复。
  return (
    <span className={`server-hot-reload-action server-hot-reload-action--${variant}`}>
      {triggerBtn}
      {variant === 'link' ? helpHint : null}
      {status?.kind === 'done' && (
        <span className="server-hot-reload-status server-hot-reload-status--ok">
          ✓ 新 worker 已上线
        </span>
      )}
      {status?.kind === 'error' && (
        <span className="server-hot-reload-status server-hot-reload-status--err">
          ✗ {String(status.detail)}
        </span>
      )}

      {confirmOpen && typeof document !== 'undefined' && createPortal(
        <div className="server-hot-reload-confirm-backdrop" role="presentation" onClick={() => setConfirmOpen(false)}>
          <div
            className="server-hot-reload-confirm"
            role="dialog"
            aria-modal="true"
            aria-labelledby="server-hot-reload-confirm-title"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 id="server-hot-reload-confirm-title">确认触发热加载？</h3>
            <p>
              所有进行中的 SSE / WebSocket 连接会断开。Worker 进程会被 kill 后由 uvicorn 重新派生，
              一般 1–3 秒内恢复对外服务。
            </p>
            <div className="server-hot-reload-confirm-actions">
              <button
                type="button"
                className="server-hot-reload-confirm-cancel"
                onClick={() => setConfirmOpen(false)}
              >
                取消
              </button>
              <button
                type="button"
                className="server-hot-reload-confirm-ok"
                onClick={runReload}
              >
                确认热加载
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}
    </span>
  );
}
