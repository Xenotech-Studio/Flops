/**
 * "获取验证码" 60s 冷却的本地持久化。
 *
 * 注意：仅 UX 层，不是安全防线。
 * - 后端 Redis cooldown 才是真权威；这里只是不让刷新弄丢倒计时。
 * - 按邮箱 + 用途（register / bind）分桶，换邮箱不复用。
 */

const PREFIX = 'flops_auth_cooldown:';

function _key(scope, email) {
  return `${PREFIX}${scope}:${(email || '').trim().toLowerCase()}`;
}

export function setCooldown(scope, email, seconds) {
  if (typeof window === 'undefined' || !email) return;
  try {
    const expiresAt = Date.now() + Math.max(0, Number(seconds) || 0) * 1000;
    localStorage.setItem(_key(scope, email), String(expiresAt));
  } catch { /* ignore quota etc */ }
}

export function remainingCooldown(scope, email) {
  if (typeof window === 'undefined' || !email) return 0;
  try {
    const raw = localStorage.getItem(_key(scope, email));
    if (!raw) return 0;
    const expiresAt = parseInt(raw, 10);
    if (!expiresAt) return 0;
    const left = Math.ceil((expiresAt - Date.now()) / 1000);
    if (left <= 0) {
      localStorage.removeItem(_key(scope, email));
      return 0;
    }
    return left;
  } catch {
    return 0;
  }
}
