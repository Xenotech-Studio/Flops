const COMMON_ERRORS = {
  expired_token: '本次授权已过期，请重新前往授权。',
  callback_state_mismatch: '回调链接不属于本次授权，请重新前往授权。',
  session_not_found: '本次授权已取消或过期，请重新前往授权。',
  session_already_consumed: '本次授权已使用，请重新前往授权。',
  invalid_callback_url: '请粘贴授权完成后地址栏中的完整回调链接。',
  access_denied: '授权未获同意，可以重新前往授权。',
  authorization_failed: '授权未完成，请重新前往授权。',
  provider_rate_limited: '授权服务暂时限流，请稍后重试。',
  provider_unreachable: '暂时无法连接授权服务，请稍后重试。',
  operation_in_progress: '另一个授权操作正在进行，请稍后重试。',
  reconnect_required: '授权已失效，请重新前往授权。',
};

export const OAUTH_PROVIDERS = {
  siwc: {
    title: '连接 ChatGPT', label: 'ChatGPT', subtitle: '官方 App Connect / SIWC',
    authorizationPath: '/api/accounts/authorize',
    startLabel: '前往 ChatGPT 授权', start: 'authorize-url', complete: 'exchange',
    callback: 'http://127.0.0.1:1455/auth/callback',
    session(data) {
      return data?.url ? { url: data.url, oauthState: data.state, callback: data.redirect_uri || this.callback } : null;
    },
    completeBody(session, callback) { return { callback_url: callback }; },
    completed(data) { return !!data?.connected; },
    cancelPath(session) { return session?.oauthState ? 'cancel' : null; },
    cancelBody(session) { return { state: session.oauthState }; },
    directoryReady(data) { return Array.isArray(data?.models) && data.models.length > 0 && !data.warning; },
  },
  codex: {
    title: '连接 Codex 订阅', label: 'Codex', subtitle: '使用 ChatGPT 账号授权',
    authorizationPath: '/oauth/authorize',
    startLabel: '前往 Codex 授权', start: 'browser/start', complete: 'browser/complete',
    callback: 'http://localhost:1455/auth/callback',
    risk: '第三方接入 Codex 后端的兼容性、额度政策与条款可能变化。',
    session(data) {
      const pending = data?.pending;
      return pending && ['starting', 'pending', 'exchanging'].includes(pending.state)
        ? { id: pending.session_id, flow: pending.flow || 'device', state: pending.state,
          url: pending.authorization_url, callback: this.callback } : null;
    },
    completeBody(session, callback) { return { session_id: session.id, callback_url: callback }; },
    completed(data, session) {
      return !!data?.connected && data.pending?.state === 'completed' && data.pending.session_id === session?.id;
    },
    cancelPath(session) { return session?.id ? `${session.flow === 'browser' ? 'browser' : 'device'}/cancel` : null; },
    cancelBody(session) { return { session_id: session.id }; },
    directoryReady(data) { return data?.model_count > 0 && !data.catalog_error; },
  },
};

// Connection is authoritative status, independent of catalog readiness or access-token age.
export function oauthConnected(data) {
  return data?.connected === true && !data.needs_reauth;
}

export function oauthAccountLabel(data) {
  const raw = typeof data?.display_name === 'string' ? data.display_name
    : typeof data?.email === 'string' ? data.email : '';
  const account = raw.includes('@') ? raw.replace(/^[^@]+@/, `${raw[0]}***@`) : raw;
  const plan = typeof data?.plan === 'string' ? data.plan : '';
  return [account, plan].filter(Boolean).join(' · ');
}

export function safeAuthorizationUrl(value, provider) {
  try {
    const url = new URL(value);
    return url.origin === 'https://auth.openai.com' && url.pathname === OAUTH_PROVIDERS[provider]?.authorizationPath &&
      !url.username && !url.password && !url.hash ? url.href : '';
  } catch { return ''; }
}

export function validCallback(value, session) {
  try {
    const url = new URL(value), expected = new URL(session.callback);
    const state = session.oauthState || (session.url ? new URL(session.url).searchParams.get('state') : '');
    return url.origin === expected.origin && url.pathname === expected.pathname &&
      !url.username && !url.password && !url.hash && !!url.searchParams.get('state') &&
      !!(url.searchParams.get('code') || url.searchParams.get('error')) &&
      (!state || url.searchParams.get('state') === state);
  } catch { return false; }
}

export async function oauthRequest(provider, action, getAuthHeaders, body, apiRoot = '/api') {
  const response = await fetch(`${apiRoot.replace(/\/$/, '')}/user/${provider}/${action}`, {
    method: action === 'status' ? 'GET' : 'POST',
    headers: { ...getAuthHeaders(), ...(provider === 'codex' ? { 'X-Flops-Codex-Action': '1' } : {}),
      ...(body ? { 'Content-Type': 'application/json' } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}),
  }).catch(() => { throw new Error('网络连接未完成，请检查网络后重试。'); });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const code = typeof data.detail === 'string' ? data.detail : '';
    const message = action === 'refresh-models' ? `模型目录暂不可用（HTTP ${response.status}），连接已保留。`
      : COMMON_ERRORS[code] || (response.status === 401 ? '登录或授权已失效，请检查登录状态后重试。'
        : `连接未完成（HTTP ${response.status}），请重试；已提交的回调链接请勿重复使用。`);
    throw new Error(message); // Never render arbitrary provider error bodies / token echoes.
  }
  return data;
}
