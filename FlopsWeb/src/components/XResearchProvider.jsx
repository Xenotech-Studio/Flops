import { useId, useRef, useState } from 'react';
import './XResearchProvider.css';

export function XResearchProviderCard({ config, onManage }) {
  return <section className="allowlist-provider-section x-research-card" aria-label="Grok / xAI X 研究">
    <div className="x-research-card-heading"><strong>Grok / xAI</strong><span>{config?.enabled ? 'X 检索已启用' : '已保存 · 未启用'}</span>
      <button type="button" className="settings-agent-editor-btn settings-agent-editor-btn-ghost" onClick={onManage}>配置</button></div>
    <p>仅用于 X 信息研究 subagent，不作为主对话模型。</p>
    <small>主 agent 可异步发起或继续研究。费用由你的 xAI API 团队承担。</small>
  </section>;
}

export default function XResearchProvider({ config, keyStatus, getAuthHeaders, onConfig, onClose }) {
  const id = useId();
  const [key, setKey] = useState('');
  const [busy, setBusy] = useState('');
  const inFlight = useRef(false);
  const [error, setError] = useState('');
  const [check, setCheck] = useState(null);
  const configured = !!config?.configured;
  async function request(path, body) {
    const response = await fetch(`/api/models/${path}`, { method: 'POST', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : `操作失败 (${response.status})，请重试。`);
    return result;
  }
  async function checkKey() {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy('check'); setError(''); setCheck(null);
    try { setCheck(await request('provider_key/test', { provider: 'xai', purpose: 'x_research', mode: 'auth_only', api_key: key.trim() })); }
    catch (e) { setError(e.message); }
    finally { inFlight.current = false; setBusy(''); }
  }
  async function save(enabled) {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy('save'); setError('');
    let keySaved = false;
    try {
      if (key.trim()) {
        const result = await request('provider_key', { provider: 'xai', purpose: 'x_research', api_key: key.trim() });
        keySaved = true; setKey(''); onConfig(result);
      }
      const result = await request('specialist_config', { purpose: 'x_research', enabled });
      onConfig(result); onClose();
    } catch (e) { setError(`${keySaved ? '密钥已保存，但研究配置未保存；弹窗保留，请重试。' : ''}${e.message}`); }
    finally { inFlight.current = false; setBusy(''); }
  }
  async function remove() {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy('remove'); setError('');
    try { onConfig(await request('provider_key', { provider: 'xai', purpose: 'x_research', api_key: '' })); onClose(); }
    catch (e) { setError(e.message); }
    finally { inFlight.current = false; setBusy(''); }
  }
  return <div className="allowlist-modal-backdrop" onClick={() => !busy && onClose()}>
    <section className="allowlist-modal x-research-dialog" role="dialog" aria-modal="true" aria-labelledby={`${id}-title`} onClick={e => e.stopPropagation()} onKeyDown={e => { if (e.key === 'Escape') { e.stopPropagation(); if (!busy) onClose(); } }}>
      <h3 id={`${id}-title`}>配置 Grok / xAI</h3>
      <p><strong>仅用于 X 信息研究 subagent，不作为主对话模型。</strong></p>
      <p>主 agent 可使用你的 API Key 发起 X 搜索与研究。请在 <a href="https://console.x.ai/" target="_blank" rel="noopener noreferrer">xAI Console</a> 创建允许 Grok 4.7 和 Responses 的团队 API Key。额度、权限和费用以 Console 为准；这里不使用 Grok 网页或 X 订阅登录。</p>
      {configured ? <p>已保存密钥 {keyStatus?.hint || ''} · {config?.enabled ? 'X 检索已启用' : '未启用'}</p> : null}
      <label htmlFor={`${id}-key`}>xAI API Key{configured ? '（留空保留当前密钥）' : ''}</label>
      <input id={`${id}-key`} className="allowlist-modal-input" type="password" autoComplete="off" spellCheck={false} autoFocus value={key} onChange={e => { setKey(e.target.value); setCheck(null); }} disabled={!!busy} />
      <p className="x-research-help">新密钥加密保存。检查仅验证鉴权与可见权限，不发推理请求、不验证实际检索能力。</p>
      <button type="button" className="settings-agent-editor-btn settings-agent-editor-btn-ghost" disabled={!!busy || (!key.trim() && !configured)} onClick={checkKey}>{busy === 'check' ? '检查中…' : '检查密钥（无推理）'}</button>
      {check ? <p role="status" className={check.ok ? 'x-research-ok' : 'x-research-error'}>{check.message} {check.ok ? '未执行真实检索。' : ''}</p> : null}
      <p className="x-research-help">{config?.limits_enforced === false ? '研究将持续到 Grok 正常完成，可手动停止。仍受 xAI 的模型与服务限制；费用按实际使用计入对应团队。' : '服务端尚未声明移除研究限额，请更新服务端；本页面不会修改旧限额。'}</p>
      <p className="x-research-help">默认关闭图片和视频理解。停止本地任务不能保证上游立即停费。</p>
      {error ? <p role="alert" className="x-research-error">{error}</p> : null}
      <div className="x-research-actions">
        {configured ? <button type="button" className="settings-agent-editor-btn settings-agent-editor-btn-ghost" disabled={!!busy} onClick={remove}>移除密钥并停用</button> : null}
        {config?.enabled ? <button type="button" className="settings-agent-editor-btn settings-agent-editor-btn-ghost" disabled={!!busy} onClick={() => save(false)}>停用 X 检索</button> : null}
        <button type="button" className="settings-agent-editor-btn settings-agent-editor-btn-ghost" disabled={!!busy} onClick={onClose}>取消</button>
        <button type="button" className="settings-agent-editor-btn settings-agent-editor-btn-ghost" disabled={!!busy || (!key.trim() && !configured)} onClick={() => save(!!config?.enabled)}>{config?.enabled ? '保存（保持启用）' : '仅保存'}</button>
        {!config?.enabled ? <button type="button" className="settings-agent-editor-btn" disabled={!!busy || (!key.trim() && !configured)} onClick={() => save(true)}>{busy === 'save' ? '保存中…' : '保存并启用 X 检索'}</button> : null}
      </div>
    </section>
  </div>;
}
