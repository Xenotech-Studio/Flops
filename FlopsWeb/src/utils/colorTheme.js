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

/**
 * 同步到 <html data-theme>，供 CSS 与首屏内联脚本一致。
 * 瞬时切换（对齐 Desktop）：全页同帧一起变，不做 0.2s 淡入淡出——渐变遮罩(background-image)
 * 不可 animate，只会瞬时 snap，与纯色元素的 0.2s 过渡不同步，故索性全部瞬时以保证同步。
 */
export function applyColorThemeToDocument(effective) {
  if (typeof document === 'undefined') return;
  const root = document.documentElement;
  const next = effective === 'dark' ? 'dark' : 'light';
  root.setAttribute('data-theme', next);
  root.style.colorScheme = next;
}
