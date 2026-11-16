import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Check, X } from 'lucide-react';
import { OAUTH_PROVIDERS, oauthRequest, oauthConnected, oauthAccountLabel, safeAuthorizationUrl, validCallback } from '../utils/oauthConnectionProviders.js';
import OAuthProviderActions from './OAuthProviderActions.jsx';
import './OAuthConnectionDialog.css';

// Changing identity or API origin discards the old view before it can render another account.
export default function OAuthConnectionDialog({ provider, userId = '', apiRoot = '/api', ...props }) {
  return <OAuthConnectionFlow key={JSON.stringify([provider, userId, apiRoot])}
    provider={provider} apiRoot={apiRoot} {...props} />;
}

// Providers share interaction, not OAuth parameters or a pending authorization.
function OAuthConnectionFlow({ provider, apiRoot, onClose, getAuthHeaders, onChanged, returnFocusRef }) {
  const config = OAUTH_PROVIDERS[provider];
  const [stage, setStage] = useState('loading');
  const [callback, setCallback] = useState('');
  const [session, setSession] = useState(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [directoryReady, setDirectoryReady] = useState(true);
  const [accountLabel, setAccountLabel] = useState('');
  const state = useRef(null);
  const callbacks = useRef({ getAuthHeaders, onChanged, onClose });
  const dialog = useRef(null), input = useRef(null), primary = useRef(null);
  useEffect(() => { callbacks.current = { getAuthHeaders, onChanged, onClose }; }, [getAuthHeaders, onChanged, onClose]);

  useEffect(() => {
    // Capture this flow's headers/root. Late cleanup must not use a new user's callbacks.
    const headers = { ...callbacks.current.getAuthHeaders() };
    const flow = { alive: true, busy: false, loading: false, session: null, done: false, tab: null, timer: null,
      request: (action, body) => oauthRequest(provider, action, () => headers, body, apiRoot) };
    state.current = flow;
    const previous = document.activeElement;
    const fallbackFocus = returnFocusRef?.current;
    const overflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    dialog.current?.focus();
    async function load() {
      if (!flow.alive || flow.loading) return;
      flow.loading = true;
      try {
        const data = await flow.request('status');
        if (!flow.alive) return;
        const pending = config.session(data);
        if (flow.session && config.completed(data, flow.session)) {
          flow.done = true; flow.session = null;
          setDirectoryReady(config.directoryReady(data)); setAccountLabel(oauthAccountLabel(data)); setStage('success');
          try { await callbacks.current.onChanged?.(); }
          catch { if (flow.alive) setDirectoryReady(false); }
        } else if (oauthConnected(data)) {
          // Merely opening an existing connection never adopts/cancels another pending flow.
          flow.done = true; flow.session = null;
          setDirectoryReady(config.directoryReady(data)); setAccountLabel(oauthAccountLabel(data)); setStage('connected');
        } else if (pending?.flow === 'device') {
          // The browser flow can replace this on an explicit start, not on status observation.
          setStage('initial');
        } else if (pending?.state === 'exchanging') {
          flow.session = pending; setStage('verifying');
          // Resume only status observation, never replay an authorization code.
          flow.timer = window.setTimeout(load, 3000);
        } else if (pending?.url && safeAuthorizationUrl(pending.url, provider)) {
          flow.session = pending; setSession(pending); setStage('callback');
        } else {
          if (data?.needs_reauth) setNotice('授权已失效，请重新前往授权。');
          setStage('initial');
        }
      } catch {
        if (flow.alive) { setError('暂时无法读取连接状态，请重试。'); setStage('load-error'); }
      } finally { flow.loading = false; }
    }
    flow.load = load;
    void load();
    return () => {
      flow.alive = false;
      window.clearTimeout(flow.timer);
      flow.tab?.close(); flow.tab = null;
      // Keep the account. Only cancel this dialog's still-pending authorization.
      const pending = flow.session; flow.session = null;
      const action = !flow.done && config.cancelPath(pending);
      if (action) void flow.request(action, config.cancelBody(pending)).catch(() => {});
      document.body.style.overflow = overflow;
      if (previous?.isConnected && previous !== document.body) previous.focus?.();
      else if (fallbackFocus?.isConnected) fallbackFocus.focus();
    };
  }, [provider, config, apiRoot, returnFocusRef]);

  useEffect(() => {
    if (stage === 'callback') input.current?.focus();
    else if (['initial', 'connected', 'success', 'load-error'].includes(stage)) primary.current?.focus();
    else dialog.current?.focus();
  }, [stage]);

  const close = () => {
    if (!state.current?.alive) return;
    state.current.alive = false;
    setCallback('');
    callbacks.current.onClose();
  };

  const start = async () => {
    const flow = state.current;
    if (!flow?.alive || flow.busy) return;
    flow.busy = true; flow.done = false;
    // Reserve a tab within the click, before either cancellation or URL fetching.
    let tab = null;
    setStage('starting'); setError(''); setNotice(''); setCallback('');
    try {
      tab = window.open('about:blank', '_blank');
      if (tab) tab.opener = null;
      flow.tab = tab;
      const pending = flow.session;
      const cancel = config.cancelPath(pending);
      if (cancel) await flow.request(cancel, config.cancelBody(pending));
      flow.session = null;
      if (!flow.alive) { tab?.close(); return; }
      const data = await flow.request(config.start, {});
      const next = config.session(data);
      const url = safeAuthorizationUrl(next?.url, provider);
      if (!flow.alive) {
        const action = config.cancelPath(next);
        if (action) await flow.request(action, config.cancelBody(next));
        tab?.close(); return;
      }
      flow.session = next;
      if (!url) throw new Error('未获取到有效的授权地址，请重新尝试。');
      setSession(next); setStage('callback');
      if (tab && !tab.closed) { tab.location.replace(url); flow.tab = null; }
      else setNotice('浏览器未打开新页面，请点下方「重新打开授权页」。');
    } catch (failure) {
      tab?.close(); flow.tab = null;
      if (flow.alive) { setError(failure.message || '无法打开授权页，请重试。'); setStage('initial'); }
    } finally { flow.busy = false; }
  };

  const complete = async event => {
    event.preventDefault();
    const flow = state.current, pending = flow?.session, value = callback.trim();
    if (!flow?.alive || flow.busy || !pending || !value) return;
    if (!validCallback(value, pending)) {
      setError('请粘贴本次授权后的完整回调链接，包含地址栏中的全部参数。'); input.current?.focus(); return;
    }
    flow.busy = true; setStage('verifying'); setError(''); setNotice(''); setCallback('');
    const finish = async data => {
      flow.done = true; flow.session = null;
      if (!flow.alive) return;
      setSession(null); setDirectoryReady(config.directoryReady(data)); setAccountLabel(oauthAccountLabel(data)); setStage('success');
      try { await callbacks.current.onChanged?.(); }
      catch { if (flow.alive) setDirectoryReady(false); }
    };
    try {
      const data = await flow.request(config.complete, config.completeBody(pending, value));
      if (!config.completed(data, pending)) throw new Error('授权未完成，请重新前往授权。');
      await finish(data);
    } catch (failure) {
      // A response may be lost after exchange. Observe only this session; never replay its code
      // or mistake an already-connected older account for a successful new authorization.
      const latest = provider === 'codex' && flow.alive
        ? await flow.request('status').catch(() => null) : null;
      if (config.completed(latest, pending)) await finish(latest);
      else if (flow.alive) {
        setError(failure.message || '未能确认连接，请重新前往授权。');
        setSession(null); setStage('initial');
      }
    } finally { flow.busy = false; }
  };

  const managementResult = (action, data) => {
    const flow = state.current;
    if (!flow?.alive) return;
    setError(''); setNotice('');
    if (action === 'disconnect') {
      flow.done = true; flow.session = null;
      setSession(null); setAccountLabel(''); setStage('initial');
      setNotice('连接已断开。');
    } else setDirectoryReady(config.directoryReady(data));
  };

  const managementChanged = async action => {
    const flow = state.current;
    if (!flow?.alive) return;
    try { await callbacks.current.onChanged?.(action); }
    catch { if (flow.alive) setError('连接状态已更新，模型列表未能重新加载，请稍后重试。'); }
  };

  const connected = stage === 'connected' || stage === 'success';
  const observing = stage === 'loading' || stage === 'load-error';
  const busy = ['loading', 'starting', 'verifying'].includes(stage);
  const pastFirst = ['callback', 'verifying', 'success'].includes(stage);
  return createPortal(<div className="oauth-dialog-backdrop" onClick={close}>
    <section ref={dialog} className="oauth-dialog" role="dialog" aria-modal="true" tabIndex={-1}
      aria-labelledby="oauth-dialog-title" aria-describedby="oauth-dialog-description"
      onClick={event => event.stopPropagation()} onKeyDown={event => {
        if (event.key === 'Escape') { event.stopPropagation(); close(); }
        if (event.key !== 'Tab') return;
        const items = [...event.currentTarget.querySelectorAll('button:not(:disabled),a[href],textarea:not(:disabled)')];
        const first = items[0], last = items.at(-1);
        if (event.shiftKey && (document.activeElement === first || document.activeElement === event.currentTarget)) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && (document.activeElement === last || document.activeElement === event.currentTarget)) { event.preventDefault(); first?.focus(); }
      }}>
      <button type="button" className="oauth-dialog-close" onClick={close} aria-label="关闭授权窗口"><X size={19} aria-hidden="true" /></button>
      <header className="oauth-dialog-header">
        <p className="oauth-dialog-eyebrow">{config.subtitle}</p>
        <h2 id="oauth-dialog-title" className="oauth-dialog-title">{stage === 'connected' ? '已连接' : stage === 'success' ? '连接成功' : observing ? `${config.label} 连接状态` : config.title}{connected ? <Check size={23} strokeWidth={1.8} aria-hidden="true" /> : null}</h2>
        <p id="oauth-dialog-description">{connected ? `${config.label} 已连接到 Flops。` : observing ? '先确认当前账号的连接状态。' : '在浏览器完成授权，再将回调链接粘贴回来。'}</p>
      </header>
      {!connected && !observing ? <ol className="oauth-dialog-steps" aria-label="连接步骤">
        <li aria-current={!pastFirst ? 'step' : undefined}><span>{pastFirst ? <Check size={13} aria-hidden="true" /> : '1'}</span>前往授权</li>
        <li aria-current={pastFirst ? 'step' : undefined}><span>2</span>粘贴回调</li>
      </ol> : null}
      <form onSubmit={complete} aria-busy={busy}>
        {stage === 'callback' || stage === 'verifying' ? <div className="oauth-dialog-callback">
          <label htmlFor={`flops-${provider}-callback`}>完整回调链接</label>
          <textarea ref={input} id={`flops-${provider}-callback`} name={`flops-${provider}-callback`} rows={3}
            maxLength={16384} autoComplete="off" autoCorrect="off" autoCapitalize="none" spellCheck={false}
            data-lpignore="true" data-1p-ignore="" data-form-type="other" value={callback} disabled={busy}
            aria-describedby="oauth-callback-help oauth-dialog-feedback" aria-invalid={!!error}
            placeholder={`${config.callback}?code=…&state=…`} onChange={event => { setCallback(event.target.value); setError(''); }} />
          <p id="oauth-callback-help" className="oauth-dialog-hint">回调页无法打开是正常的，复制地址栏中的完整链接即可。请勿分享此链接。</p>
          {stage === 'callback' ? <div className="oauth-dialog-secondary">
            {safeAuthorizationUrl(session?.url, provider) ? <a href={safeAuthorizationUrl(session.url, provider)} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">重新打开授权页</a> : null}
            <button type="button" onClick={start}>重新开始</button>
          </div> : null}
        </div> : connected ? <div className="oauth-dialog-success" role="status">
          {accountLabel ? <p className="oauth-dialog-account">{accountLabel}</p> : null}
          <p>{directoryReady ? '可以回到模型列表选择可用模型。' : '授权已成功，模型目录暂不可用。无需重新登录。'}</p>
        </div> : observing ? null : <p className="oauth-dialog-initial">授权将在新标签页打开。完成后，回到此处继续连接。</p>}
        <div id="oauth-dialog-feedback" className="oauth-dialog-feedback">
          {error ? <p role="alert">{error}</p> : null}
          {notice ? <p role="status">{notice}</p> : null}
          {busy ? <p role="status">{stage === 'loading' ? '正在读取连接状态…' : stage === 'starting' ? '正在打开授权页…' : '正在核验授权并保存连接…'}</p> : null}
        </div>
        {connected ? <OAuthProviderActions provider={provider} apiRoot={apiRoot} getAuthHeaders={getAuthHeaders}
          onChanged={managementChanged} onResult={managementResult}
          onReauthorize={() => { setError(''); setNotice(''); setStage('initial'); }} /> : null}
        {connected ? <button ref={primary} type="button" className="oauth-dialog-primary" onClick={close}>完成并关闭</button>
          : stage === 'loading' ? null : pastFirst ? <button ref={primary} type="submit" className="oauth-dialog-primary" disabled={busy || !callback.trim()}>{stage === 'verifying' ? '正在确认…' : '确认连接'}</button>
          : <button ref={primary} type="button" className="oauth-dialog-primary" disabled={busy} onClick={stage === 'load-error' ? () => { setStage('loading'); setError(''); void state.current?.load(); } : start}>{stage === 'load-error' ? '重试读取连接状态' : stage === 'starting' ? '正在打开…' : config.startLabel}</button>}
      </form>
      {config.risk ? <p className="oauth-dialog-note">{config.risk}</p> : null}
    </section>
  </div>, document.body);
}
