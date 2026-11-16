import { useEffect, useRef, useState } from 'react';
import { OAUTH_PROVIDERS, oauthRequest } from '../utils/oauthConnectionProviders.js';
import ConfirmDialog from './ConfirmDialog.jsx';
import './OAuthConnectionDialog.css';

export default function OAuthProviderActions({ provider, getAuthHeaders, apiRoot, onChanged, onResult, onReauthorize }) {
  const [confirmDisconnect, setConfirmDisconnect] = useState(false);
  const [busy, setBusy] = useState(''), [error, setError] = useState('');
  const inFlight = useRef(false), alive = useRef(false);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const run = async action => {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(action); setError('');
    try {
      const data = await oauthRequest(provider, action, getAuthHeaders, undefined, apiRoot);
      if (!alive.current) return;
      onResult?.(action, data);
      await onChanged?.(action);
    } catch {
      if (alive.current) setError(action === 'disconnect' ? '未能确认断开，请重新读取连接状态后重试。' : '目录刷新未完成，当前连接与列表已保留。');
    } finally { inFlight.current = false; if (alive.current) setBusy(''); }
  };
  return <div className="oauth-provider-actions" aria-label="连接管理" aria-busy={!!busy}>
    <div className="oauth-provider-secondary">
      <button type="button" disabled={!!busy} onClick={() => void run('refresh-models')}>{busy === 'refresh-models' ? '正在刷新…' : '刷新模型列表'}</button>
      {onReauthorize ? <button type="button" disabled={!!busy} onClick={onReauthorize}>重新授权</button> : null}
      <button type="button" disabled={!!busy} onClick={() => setConfirmDisconnect(true)}>{busy === 'disconnect' ? '正在断开…' : '断开连接'}</button>
    </div>
    {error ? <span role="alert">{error}</span> : null}
    <ConfirmDialog isOpen={confirmDisconnect} className="oauth-disconnect-confirm"
      title={`断开 ${OAUTH_PROVIDERS[provider].label}？`}
      message="仅断开当前 Flops 账号保存的此订阅连接，不会取消订阅，也不会退出其它应用。"
      cancelText="取消" confirmText="确认断开"
      onCancel={() => setConfirmDisconnect(false)}
      onConfirm={() => { setConfirmDisconnect(false); void run('disconnect'); }} />
  </div>;
}
