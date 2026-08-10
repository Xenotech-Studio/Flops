import { useCallback, useEffect, useState } from 'react';
import { Github, Loader2, Check, X, Trash2, Eye, EyeOff } from 'lucide-react';
import './GithubIntegrationPanel.css';

const API_STATUS = '/api/integrations/github/status';
const API_TOKEN = '/api/integrations/github/token';
const API_TOKEN_TEST = '/api/integrations/github/token/test';

// GitHub 集成设置：配置 / 测试 / 清除自己的 GitHub token。
// 凭证在服务端 AES-GCM 加密存储，与 LLM BYOK 完全独立；此处只处理明文录入 + 掩码状态展示。
export default function GithubIntegrationPanel({ getAuthHeaders }) {
  const [status, setStatus] = useState(null); // {configured, hint, login, scopes, kind}
  const [loading, setLoading] = useState(true);
  const [draft, setDraft] = useState('');
  const [showToken, setShowToken] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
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

  const save = useCallback(async () => {
    const token = draft.trim();
    if (!token) return;
    setSaving(true);
    setMsg(null);
    try {
      const r = await fetch(API_TOKEN, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ token }),
      });
      const data = await r.json();
      if (!r.ok) {
        setMsg({ kind: 'err', text: data?.detail || '保存失败' });
      } else {
        setDraft('');
        setShowToken(false);
        setMsg({ kind: 'ok', text: `已保存${data?.login ? '（' + data.login + '）' : ''}` });
        await loadStatus();
      }
    } catch {
      setMsg({ kind: 'err', text: '网络错误' });
    } finally {
      setSaving(false);
    }
  }, [draft, getAuthHeaders, loadStatus]);

  const test = useCallback(async () => {
    setTesting(true);
    setMsg(null);
    try {
      const token = draft.trim();
      const r = await fetch(API_TOKEN_TEST, {
        method: 'POST',
        headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(token ? { token } : {}),
      });
      const data = await r.json();
      if (data?.ok) {
        const scopes = Array.isArray(data.scopes) && data.scopes.length ? data.scopes.join(', ') : '（fine-grained / 无 classic scope）';
        setMsg({ kind: 'ok', text: `有效：${data.login || '?'} · scopes: ${scopes}` });
        if (!token) await loadStatus();
      } else {
        setMsg({ kind: 'err', text: data?.message || data?.detail || 'token 无效' });
      }
    } catch {
      setMsg({ kind: 'err', text: '网络错误' });
    } finally {
      setTesting(false);
    }
  }, [draft, getAuthHeaders, loadStatus]);

  const clear = useCallback(async () => {
    setSaving(true);
    setMsg(null);
    try {
      const r = await fetch(API_TOKEN, { method: 'DELETE', headers: getAuthHeaders() });
      if (r.ok) {
        setMsg({ kind: 'ok', text: '已清除' });
        await loadStatus();
      } else {
        setMsg({ kind: 'err', text: '清除失败' });
      }
    } catch {
      setMsg({ kind: 'err', text: '网络错误' });
    } finally {
      setSaving(false);
    }
  }, [getAuthHeaders, loadStatus]);

  const configured = !!status?.configured;

  return (
    <div className="gh-integration">
      <div className="gh-card">
        <div className="gh-card-head">
          <Github size={18} className="gh-card-icon" />
          <div>
            <div className="gh-card-title">GitHub 集成</div>
            <div className="gh-card-desc">
              配置你自己的 GitHub token，让 AI 直接读写你的仓库、issue 与 PR。凭证仅归你所有、
              服务端加密存储，与模型供应商 API Key 完全分开管理。建议使用 fine-grained PAT 并按需最小授权。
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
                    <Check size={13} /> 已配置
                  </span>
                  <span className="gh-status-detail">
                    {status.hint || '••••'}
                    {status.login ? ` · ${status.login}` : ''}
                  </span>
                </>
              ) : (
                <span className="gh-badge gh-badge--off">
                  <X size={13} /> 未配置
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

            <div className="gh-input-row">
              <div className="gh-input-wrap">
                <input
                  className="gh-input"
                  type={showToken ? 'text' : 'password'}
                  placeholder={configured ? '输入新 token 以替换（留空则保留现有）' : 'ghp_… 或 github_pat_…'}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                />
                <button
                  type="button"
                  className="gh-eye"
                  onClick={() => setShowToken((v) => !v)}
                  title={showToken ? '隐藏' : '显示'}
                >
                  {showToken ? <EyeOff size={15} /> : <Eye size={15} />}
                </button>
              </div>
            </div>

            <div className="gh-actions">
              <button className="gh-btn gh-btn--primary" onClick={save} disabled={saving || !draft.trim()}>
                {saving ? <Loader2 size={14} className="gh-spin" /> : null}
                保存
              </button>
              <button className="gh-btn" onClick={test} disabled={testing || (!draft.trim() && !configured)}>
                {testing ? <Loader2 size={14} className="gh-spin" /> : null}
                测试连通
              </button>
              {configured && (
                <button className="gh-btn gh-btn--danger" onClick={clear} disabled={saving}>
                  <Trash2 size={14} /> 清除
                </button>
              )}
            </div>

            {msg && <div className={`gh-msg gh-msg--${msg.kind}`}>{msg.text}</div>}

            <div className="gh-hint">
              需要 fine-grained PAT？前往 GitHub → Settings → Developer settings → Personal access tokens →
              Fine-grained tokens，仅授予目标仓库与所需权限（Contents / Issues / Pull requests）。
            </div>
          </>
        )}
      </div>
    </div>
  );
}
