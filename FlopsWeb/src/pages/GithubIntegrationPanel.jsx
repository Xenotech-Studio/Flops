import { useCallback, useEffect, useState } from 'react';
import { Github, Loader2, Check, X, Trash2, RefreshCw } from 'lucide-react';
import './GithubIntegrationPanel.css';

const API_STATUS = '/api/integrations/github/status';
const API_TOKEN = '/api/integrations/github/token'; // DELETE = 断开连接
const API_OAUTH_START = '/api/integrations/github/oauth/start';

// OAuth 回跳 reason → 用户可读文案
const OAUTH_ERROR_REASONS = {
  access_denied: '你在 GitHub 上取消了授权。',
  bad_state: '授权会话已过期或无效，请重试。',
  missing_code_or_state: '授权回调参数缺失，请重试。',
  exchange_failed: '与 GitHub 交换令牌失败，请重试。',
};

// 授权后 AI 能做什么（读 / 写分组，写操作会先经你确认）
const GH_CAPABILITIES = [
  { rw: 'read', text: '读仓库信息、读文件内容、搜代码、列分支' },
  { rw: 'read', text: '读 issue 与 Pull Request' },
  { rw: 'write', text: '建 issue、评论、开/合并 PR（写操作会先弹确认，你同意才执行）' },
];

// GitHub 集成设置（纯 OAuth）：一键授权连接 / 重新授权 / 断开。
// 凭证在服务端 AES-GCM 加密存储、按用户隔离，明文永不回传前端。
export default function GithubIntegrationPanel({ getAuthHeaders }) {
  const [status, setStatus] = useState(null); // {configured, login, scopes, kind, oauth_available}
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false); // 断开连接进行中
  const [msg, setMsg] = useState(null); // {kind:'ok'|'err', text}

  const loadStatus = useCallback(async () => {
    setLoading(true);
    try {
      const r = await fetch(API_STATUS, { headers: getAuthHeaders() });
      const data = await r.json();
      setStatus(data && typeof data === 'object' ? data : { configured: false });
    } catch {
      setStatus({ configured: false });
    } finally {
      setLoading(false);
    }
  }, [getAuthHeaders]);

  useEffect(() => {
    loadStatus();
  }, [loadStatus]);

  // OAuth 回跳：读 ?github_oauth=success|error 显示提示，清掉 URL 参数，刷新状态
  useEffect(() => {
    let params;
    try {
      params = new URLSearchParams(window.location.search);
    } catch {
      return;
    }
    const outcome = params.get('github_oauth');
    if (!outcome) return;
    if (outcome === 'success') {
      setMsg({ kind: 'ok', text: 'GitHub 已授权连接成功。' });
      loadStatus();
    } else {
      const reason = params.get('reason') || '';
      setMsg({ kind: 'err', text: `GitHub 授权失败：${OAUTH_ERROR_REASONS[reason] || reason || '未知错误'}` });
    }
    try {
      params.delete('github_oauth');
      params.delete('reason');
      const qs = params.toString();
      window.history.replaceState({}, '', window.location.pathname + (qs ? `?${qs}` : '') + window.location.hash);
    } catch {
      /* noop */
    }
  }, [loadStatus]);

  // SSO 登录时 token 在 HttpOnly Cookie 中，顶层同源导航会自动携带。
  // 保留旧 Bearer 客户端的 query token 兼容。
  const connectOAuth = useCallback(() => {
    const headers = new Headers(getAuthHeaders());
    const bearer = (headers.get('Authorization') || '').replace(/^Bearer\s+/i, '');
    window.location.href = bearer
      ? `${API_OAUTH_START}?access_token=${encodeURIComponent(bearer)}`
      : API_OAUTH_START;
  }, [getAuthHeaders]);

  const disconnect = useCallback(async () => {
    setBusy(true);
    setMsg(null);
    try {
      const r = await fetch(API_TOKEN, { method: 'DELETE', headers: getAuthHeaders() });
      if (r.ok) {
        setMsg({ kind: 'ok', text: '已断开 GitHub 连接。' });
        await loadStatus();
      } else {
        setMsg({ kind: 'err', text: '断开失败，请重试。' });
      }
    } catch {
      setMsg({ kind: 'err', text: '网络错误' });
    } finally {
      setBusy(false);
    }
  }, [getAuthHeaders, loadStatus]);

  const configured = !!status?.configured;
  const oauthAvailable = !!status?.oauth_available;

  return (
    <div className="gh-integration">
      <div className="gh-card">
        <div className="gh-card-head">
          <Github size={18} className="gh-card-icon" />
          <div>
            <div className="gh-card-title">GitHub 集成</div>
            <div className="gh-card-desc">
              用 GitHub 账号一键授权，让 AI 直接读写你的仓库、issue 与 PR。授权仅归你所有、
              服务端加密存储，可随时断开；无需手动创建或粘贴任何 token。
            </div>
          </div>
        </div>

        {loading ? (
          <div className="gh-loading">
            <Loader2 size={16} className="gh-spin" /> 加载中…
          </div>
        ) : (
          <>
            <div className="gh-status-row">
              {configured ? (
                <>
                  <span className="gh-badge gh-badge--ok">
                    <Check size={13} /> 已连接
                  </span>
                  <span className="gh-status-detail">
                    以 GitHub OAuth 连接
                    {status.login ? ` · ${status.login}` : ''}
                  </span>
                </>
              ) : (
                <span className="gh-badge gh-badge--off">
                  <X size={13} /> 未连接
                </span>
              )}
            </div>

            {configured && Array.isArray(status.scopes) && status.scopes.length > 0 && (
              <div className="gh-scopes">
                {status.scopes.map((s) => (
                  <span className="gh-scope-chip" key={s}>
                    {s}
                  </span>
                ))}
              </div>
            )}

            {/* 授权后 AI 能做什么 */}
            <div className="gh-caps">
              <div className="gh-caps-title">授权后 AI 可以帮你：</div>
              <ul className="gh-caps-list">
                {GH_CAPABILITIES.map((c) => (
                  <li className="gh-cap-item" key={c.text}>
                    <span className={`gh-cap-tag gh-cap-tag--${c.rw}`}>
                      {c.rw === 'read' ? '读' : '写'}
                    </span>
                    <span className="gh-cap-text">{c.text}</span>
                  </li>
                ))}
              </ul>
            </div>

            {/* 未连接 + 本站启用了 OAuth：唯一入口 = 一键授权 */}
            {!configured && oauthAvailable && (
              <div className="gh-oauth">
                <button className="gh-connect-btn" onClick={connectOAuth}>
                  <Github size={16} /> 使用 GitHub 授权连接
                </button>
                <div className="gh-oauth-sub">
                  点上方按钮 → 跳转 GitHub 授权页 → 点 <b>Approve</b> → 自动回跳完成，全程无需输入。
                </div>
              </div>
            )}

            {/* 未连接 + 本站未配置 OAuth：提示管理员配置 */}
            {!configured && !oauthAvailable && (
              <div className="gh-manage-hint gh-manage-hint--warn">
                本站尚未启用 GitHub 授权：请管理员在服务器 <code>config.py</code> 配置
                <code>GITHUB_OAUTH_CLIENT_ID</code> / <code>GITHUB_OAUTH_CLIENT_SECRET</code> 后即可使用。
              </div>
            )}

            {/* 已连接：重新授权 / 断开 */}
            {configured && (
              <>
                <div className="gh-manage-hint">
                  已通过 GitHub OAuth 连接。想调整授权范围或更换账号，点“重新授权”；不再需要时点“断开连接”。
                </div>
                <div className="gh-actions">
                  {oauthAvailable && (
                    <button className="gh-btn" onClick={connectOAuth} disabled={busy}>
                      <RefreshCw size={14} /> 重新授权
                    </button>
                  )}
                  <button className="gh-btn gh-btn--danger" onClick={disconnect} disabled={busy}>
                    {busy ? <Loader2 size={14} className="gh-spin" /> : <Trash2 size={14} />}
                    断开连接
                  </button>
                </div>
              </>
            )}

            {msg && <div className={`gh-msg gh-msg--${msg.kind}`}>{msg.text}</div>}

            <div className="gh-hint">
              授权仅归你所有、服务端加密存储、按用户隔离；access / refresh 令牌明文不会回传给任何前端。
            </div>
          </>
        )}
      </div>
    </div>
  );
}
