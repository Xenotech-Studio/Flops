/** 与设置页、layout-preferences API 字段 `color_theme` 一致 */

export const COLOR_THEME_LIGHT = 'light';
export const COLOR_THEME_DARK = 'dark';
export const COLOR_THEME_SYSTEM = 'system';

export const LS_COLOR_THEME_KEY = 'flops.colorTheme';

export function normalizeColorThemeMode(raw) {
  if (raw === COLOR_THEME_LIGHT || raw === COLOR_THEME_DARK || raw === COLOR_THEME_SYSTEM) {
    return raw;
  }
  return COLOR_THEME_SYSTEM;
}

export function readStoredColorThemeMode() {
  try {
    return normalizeColorThemeMode(localStorage.getItem(LS_COLOR_THEME_KEY));
  } catch {
    return COLOR_THEME_SYSTEM;
  }
}

export function writeStoredColorThemeMode(mode) {
  const next = normalizeColorThemeMode(mode);
  try {
    localStorage.setItem(LS_COLOR_THEME_KEY, next);
  } catch {
    /* private mode / quota */
  }
  return next;
}

export function getSystemPrefersDark() {
  if (typeof window === 'undefined' || !window.matchMedia) return false;
  return window.matchMedia('(prefers-color-scheme: dark)').matches;
}

export function resolveEffectiveTheme(mode) {
  const m = normalizeColorThemeMode(mode);
  if (m === COLOR_THEME_DARK) return 'dark';
  if (m === COLOR_THEME_LIGHT) return 'light';
  return getSystemPrefersDark() ? 'dark' : 'light';
}

/** 这些路径始终用浅色界面，不跟随用户「外观」主题（管理后台、工具测试等） */
export const FIXED_LIGHT_CHROME_PATH_PREFIXES = ['/admin', '/tools-test'];

export function pathUsesFixedLightChrome(pathname) {
  const p = pathname || '';
  if (!p.startsWith('/')) return false;
  return FIXED_LIGHT_CHROME_PATH_PREFIXES.some(
    (prefix) => p === prefix || p.startsWith(`${prefix}/`),
  );
}

let __themeSwitchTimer = null;

/** 同步到 <html data-theme>，供 CSS 与首屏内联脚本一致 */
export function applyColorThemeToDocument(effective) {
  if (typeof document === 'undefined') return;
  const root = document.documentElement;
  const next = effective === 'dark' ? 'dark' : 'light';
  const current = root.getAttribute('data-theme');

  const commit = () => {
    root.setAttribute('data-theme', next);
    root.style.colorScheme = next;
  };

  // 首屏 / 无变化：直接落值，不做过渡
  const canAnimate =
    typeof window !== 'undefined' &&
    typeof window.requestAnimationFrame === 'function' &&
    current &&
    current !== next;

  if (!canAnimate) {
    commit();
    return;
  }

  // 给全局加统一的淡入淡出，让所有元素同时渐变到暗/亮色
  root.classList.add('theme-switching');
  if (__themeSwitchTimer) clearTimeout(__themeSwitchTimer);

  // 先触发 transition 注册（下一帧）再变 data-theme
  window.requestAnimationFrame(() => {
    commit();
  });

  // 略长于 transition 时长，留余量后移除类
  __themeSwitchTimer = setTimeout(() => {
    root.classList.remove('theme-switching');
    __themeSwitchTimer = null;
  }, 300);
}
