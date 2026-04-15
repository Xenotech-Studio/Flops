/** CoWriter 编辑器字号预设：localStorage + 与文档区最大宽度联动 */

/** v2：默认改为更小；与 v1 分键避免旧「紧凑」继续当作默认 */
export const COWRITER_CHROME_TEXT_PRESET_STORAGE_KEY = 'flops.cowriterEditorChromeTextPreset.v2';

export function normalizeCowriterChromeTextPreset(v) {
  if (v === 'default' || v === 'compact' || v === 'small') return v;
  return 'small';
}

export function readCowriterChromeTextPreset() {
  if (typeof window === 'undefined') return 'small';
  try {
    return normalizeCowriterChromeTextPreset(window.localStorage.getItem(COWRITER_CHROME_TEXT_PRESET_STORAGE_KEY));
  } catch {
    return 'small';
  }
}

/** 与 Chat.css 中 .cowriter-doc-pane-shell[data-cowriter-chrome-text-preset] 的 px 上限一致 */
export const COWRITER_PANE_MAX_WIDTH_CAP_PX = {
  small: 820,
  compact: 880,
  default: 960,
};
