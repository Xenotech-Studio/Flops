/**
 * 客户端最低支持版本网关：包装全局 fetch
 *  - 给每个请求带上 X-Client-Platform / X-Client-Version
 *  - 命中 426 Upgrade Required 时，渲染全屏遮罩、阻止用户继续操作
 *
 * 与后端 backend/common/client_compat.py + server.py _ClientVersionGate 对齐。
 * 服务器一般会做不向前兼容的大改时把 min 调上来；旧端打任何 API 立刻就锁。
 */

const WEB_VERSION =
  typeof __WEB_VERSION__ === 'string' && __WEB_VERSION__ ? __WEB_VERSION__ : '0.0.0';

let _installed = false;
let _overlayMounted = false;

function appendVersionHeaders(init) {
  const next = { ...(init || {}) };
  const headers = new Headers(next.headers || {});
  if (!headers.has('X-Client-Platform')) headers.set('X-Client-Platform', 'web');
  if (!headers.has('X-Client-Version')) headers.set('X-Client-Version', WEB_VERSION);
  next.headers = headers;
  return next;
}

async function _read426Detail(res) {
  try {
    const clone = res.clone();
    const data = await clone.json();
    return {
      platform: data?.platform || 'web',
      min: data?.min_supported_version || '',
      reported: data?.reported_version || WEB_VERSION,
      message: data?.detail || '',
    };
  } catch {
    return { platform: 'web', min: '', reported: WEB_VERSION, message: '' };
  }
}

function showUpgradeRequiredOverlay(detail) {
  if (_overlayMounted) return;
  _overlayMounted = true;
  const root = document.createElement('div');
  root.setAttribute('data-flops-upgrade-required', '1');
  root.style.cssText = [
    'position:fixed', 'inset:0', 'z-index:2147483600',
    'background:rgba(15,15,18,0.92)', 'color:#fff',
    'display:flex', 'flex-direction:column', 'align-items:center', 'justify-content:center',
    'padding:24px', 'font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif',
    'text-align:center', 'gap:16px',
  ].join(';');
  const title = document.createElement('div');
  title.textContent = '需要升级 Flops Web';
  title.style.cssText = 'font-size:22px;font-weight:600';
  const body = document.createElement('div');
  body.style.cssText = 'max-width:480px;line-height:1.55;color:rgba(255,255,255,0.82);font-size:14px';
  body.textContent = `当前版本 ${detail.reported || WEB_VERSION} 已不再受服务器支持`
    + (detail.min ? `（要求 ≥ ${detail.min}）` : '')
    + '。请刷新页面以加载新版前端。';
  const btn = document.createElement('button');
  btn.textContent = '刷新页面';
  btn.style.cssText = [
    'margin-top:8px', 'padding:10px 22px', 'border-radius:9999px',
    'border:1px solid rgba(255,255,255,0.25)', 'background:#fff', 'color:#111',
    'font-size:14px', 'font-weight:600', 'cursor:pointer',
  ].join(';');
  btn.onclick = () => {
    try { window.location.reload(); } catch { /* noop */ }
  };
  root.append(title, body, btn);
  document.body.appendChild(root);
}

export function installClientCompat() {
  if (_installed || typeof window === 'undefined') return;
  if (typeof window.fetch !== 'function') return;
  _installed = true;
  const native = window.fetch.bind(window);
  window.fetch = async function patchedFetch(input, init) {
    const res = await native(input, appendVersionHeaders(init));
    if (res && res.status === 426) {
      const detail = await _read426Detail(res);
      try {
        window.dispatchEvent(new CustomEvent('flops:client-outdated', { detail }));
      } catch { /* noop */ }
      showUpgradeRequiredOverlay(detail);
    }
    return res;
  };
}

export function currentWebVersion() {
  return WEB_VERSION;
}
