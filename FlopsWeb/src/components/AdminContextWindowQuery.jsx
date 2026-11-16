import { useRef, useState } from 'react';
import { FLOPS_MODELS_CONFIG_REFRESH_EVENT } from '../constants.js';
import './AdminContextWindowQuery.css';

export default function AdminContextWindowQuery({ channels = [], getAuthHeaders, onCatalog }) {
  const pending = useRef(false);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState({ text: '', error: false });
  async function refresh(channel) {
    if (pending.current || !channel.connected) return;
    pending.current = true;
    setBusy(true);
    setStatus({ text: '', error: false });
    let saved = false;
    try {
      const response = await fetch('/api/admin/vision-test/context-windows/refresh', {
        method: 'POST', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify({ provider: channel.provider }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : `查询失败 (${response.status})`);
      saved = true;
      window.dispatchEvent(new CustomEvent(FLOPS_MODELS_CONFIG_REFRESH_EVENT));
      const catalogResponse = await fetch('/api/admin/vision-test/catalog', { headers: getAuthHeaders() });
      if (!catalogResponse.ok) throw new Error('列表刷新失败');
      onCatalog(await catalogResponse.json());
      const missing = result.missing_window_models?.length || 0;
      setStatus({ error: false, text: result.updated_count > 0
        ? `已更新 ${result.updated_count} 个平台查询窗口${missing ? `；${missing} 个未返回窗口，保留历史记录` : ''}`
        : '目录未返回可用窗口，旧平台记录已保留' });
    } catch (error) {
      setStatus({ error: true, text: saved ? '目录查询已完成，但列表刷新失败；请刷新模型列表' : (error?.message || '目录查询失败；旧平台记录已保留') });
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }
  return (
    <div className="admin-context-query" aria-busy={busy}>
      {channels.map(channel => (
        <button key={channel.provider} type="button" className="admin-rn-btn admin-rn-btn--secondary"
          disabled={busy || !channel.connected} onClick={() => refresh(channel)}
          title={channel.connected ? `${channel.label}：查询供应商目录并保存共享窗口，不发送推理请求` : `请先在设置中连接 ${channel.label}`}>
          {busy ? '查询窗口中…' : '查询窗口'}
        </button>
      ))}
      {status.text ? <span role={status.error ? 'alert' : 'status'}
        className={status.error ? 'admin-vision-test-error' : 'admin-vision-test-source-msg'}>{status.text}</span> : null}
    </div>
  );
}
