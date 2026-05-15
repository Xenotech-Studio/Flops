/**
 * 腾讯云 CAPTCHA 集成助手。
 *
 * 用法：
 *   const { ticket, randstr } = await obtainCaptcha();
 *   if (ticket === '') { ... 后端未启用 captcha ... }
 *
 * 抛错语义：
 *   - 'CAPTCHA_USER_CANCELED'：用户关闭了验证弹窗，**应静默**（不要红字报错）
 *   - 其他：SDK 加载失败 / 实例化异常，向用户展示
 */

import { getConfig as getUSConfig } from '../userSystem/config.js';

const CAPTCHA_SDK_URL = 'https://turing.captcha.qcloud.com/TJCaptcha.js';

let sdkPromise = null;
let configPromise = null;

export function loadCaptchaSdk() {
  if (typeof window === 'undefined') return Promise.reject(new Error('no window'));
  if (window.TencentCaptcha) return Promise.resolve();
  if (sdkPromise) return sdkPromise;
  sdkPromise = new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = CAPTCHA_SDK_URL;
    s.async = true;
    s.onload = () => resolve();
    s.onerror = () => {
      sdkPromise = null;
      reject(new Error('人机验证组件加载失败，请检查网络'));
    };
    document.head.appendChild(s);
  });
  return sdkPromise;
}

export function fetchAuthConfig() {
  if (configPromise) return configPromise;
  const cfg = getUSConfig();
  configPromise = fetch(`${cfg.apiBase}/auth/config`)
    .then((r) => (r.ok ? r.json() : { captcha_enabled: false }))
    .catch(() => ({ captcha_enabled: false }));
  return configPromise;
}

/**
 * 走 captcha 校验。通过 → resolve({ticket, randstr})。
 * 用户取消 → reject(Error('CAPTCHA_USER_CANCELED'))
 * 加载失败 → reject(Error(...))
 * 后端未启用 captcha → resolve({ticket: '', randstr: ''})（后端也不会校）
 */
export async function obtainCaptcha() {
  const conf = await fetchAuthConfig();
  if (!conf?.captcha_enabled || !conf?.captcha_app_id) {
    return { ticket: '', randstr: '' };
  }
  await loadCaptchaSdk();
  return new Promise((resolve, reject) => {
    try {
      const c = new window.TencentCaptcha(String(conf.captcha_app_id), (res) => {
        if (res && res.ret === 0 && res.ticket && res.randstr) {
          resolve({ ticket: res.ticket, randstr: res.randstr });
        } else {
          // ret === 2 是用户主动关闭；其他非 0 也视作取消
          const err = new Error('CAPTCHA_USER_CANCELED');
          err.code = 'CAPTCHA_USER_CANCELED';
          reject(err);
        }
      });
      c.show();
    } catch (e) {
      reject(e);
    }
  });
}

export function isCaptchaCanceled(err) {
  return err?.code === 'CAPTCHA_USER_CANCELED' || err?.message === 'CAPTCHA_USER_CANCELED';
}
