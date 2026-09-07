/** Web CoWriter：文档区分栏宽度与 `.chat-body` 行宽的关系（与 Desktop cowriterLayoutStorage 对齐） */

import {
  COWRITER_PANE_MAX_WIDTH_CAP_PX,
  normalizeCowriterChromeTextPreset,
} from './cowriterEditorChromePreset.js';

/** 与 Desktop `cowriterLayoutStorage.js` 中 `COWRITER_DOC_PANE_WIDTH_STORAGE_KEY` 一致 */
export const COWRITER_DOC_PANE_WIDTH_STORAGE_KEY = 'flopsCowriterDocPaneWidth';

export function readCowriterDocPaneWidthFromStorage() {
  try {
    const raw = localStorage.getItem(COWRITER_DOC_PANE_WIDTH_STORAGE_KEY);
    if (!raw) return null;
    const n = parseInt(String(raw).trim(), 10);
    if (!Number.isFinite(n) || n < 280 || n > 4000) return null;
    return n;
  } catch {
    return null;
  }
}

export function persistCowriterDocPaneWidthPx(w) {
  try {
    const x = Math.round(Number(w));
    if (!Number.isFinite(x)) return;
    localStorage.setItem(COWRITER_DOC_PANE_WIDTH_STORAGE_KEY, String(x));
  } catch {
    /* ignore */
  }
}

/**
 * flowbase / coplanner 文档区分栏宽度独立持久化：与普通文档宽度分开记忆，切换文档类型时各自恢复，
 * 且走 flowbase 宽版上限（避免多维表格/任务规划被文档窄宽度压局促），同时仍可拖拽调整。
 * 与 Desktop `cowriterLayoutStorage.js` 中 `COWRITER_FLOWBASE_PANE_WIDTH_STORAGE_KEY` 一致。
 */
export const COWRITER_FLOWBASE_PANE_WIDTH_STORAGE_KEY = 'flopsCowriterFlowbasePaneWidthPx';

export function readCowriterFlowbasePaneWidthFromStorage() {
  try {
    const raw = localStorage.getItem(COWRITER_FLOWBASE_PANE_WIDTH_STORAGE_KEY);
    if (!raw) return null;
    const n = parseInt(String(raw).trim(), 10);
    if (!Number.isFinite(n) || n < 280 || n > 4000) return null;
    return n;
  } catch {
    return null;
  }
}

export function persistCowriterFlowbasePaneWidthPx(w) {
  try {
    const x = Math.round(Number(w));
    if (!Number.isFinite(x)) return;
    localStorage.setItem(COWRITER_FLOWBASE_PANE_WIDTH_STORAGE_KEY, String(x));
  } catch {
    /* ignore */
  }
}

/**
 * cocoder（代码工作区）普通文件视图的窄桶宽度：**独立持久化**，不与 cowriter 散文文档共享。
 * 散文常被拖窄以便阅读，而代码需要更多横向空间；共享一个 key 会让 cocoder 首次打开就继承散文的
 * 窄值、显得特别窄。故给 cocoder 自己的 key + 固定默认（对齐 Desktop 的固定 530、略宽给代码留余量）。
 * git 视图仍走 flowbase 宽桶，与本窄桶互不污染。
 */
export const COCODER_PANE_WIDTH_STORAGE_KEY = 'flopsCocoderPaneWidthPx';
/** cocoder 文件视图默认宽（固定值，不随窗口比例缩水；对齐 Desktop 固定默认、略宽给代码） */
export const COCODER_PANE_DEFAULT_PX = 560;

export function readCocoderPaneWidthFromStorage() {
  try {
    const raw = localStorage.getItem(COCODER_PANE_WIDTH_STORAGE_KEY);
    if (!raw) return null;
    const n = parseInt(String(raw).trim(), 10);
    if (!Number.isFinite(n) || n < 280 || n > 4000) return null;
    return n;
  } catch {
    return null;
  }
}

export function persistCocoderPaneWidthPx(w) {
  try {
    const x = Math.round(Number(w));
    if (!Number.isFinite(x)) return;
    localStorage.setItem(COCODER_PANE_WIDTH_STORAGE_KEY, String(x));
  } catch {
    /* ignore */
  }
}

/** cocoder 文件视图默认宽度：固定 COCODER_PANE_DEFAULT_PX，按窄桶上限收敛（不走窗口 0.58 比例） */
export function defaultCocoderPaneWidthPx(chromeTextPreset = 'default') {
  const cap = maxCowriterPaneWidthPx(chromeTextPreset);
  return Math.min(COCODER_PANE_DEFAULT_PX, cap);
}

/** CoWriter 右侧对话「正文列」max-width（与 Desktop `cowriterLayoutStorage` 同 key） */
export const COWRITER_CHAT_CONTENT_MAX_WIDTH_STORAGE_KEY = 'flopsCowriterChatContentMaxWidthPx';
export const COWRITER_CHAT_CONTENT_MAX_DEFAULT_PX = 640;
export const COWRITER_CHAT_CONTENT_MIN_PX = 360;
export const COWRITER_CHAT_CONTENT_HARD_MAX_PX = 1200;
/** 须与 Chat.css `.chat-body--cowriter` 下 `--chat-cowriter-inline-pad` 一致 */
export const COWRITER_WEB_CHAT_INLINE_PAD_PX = 12;

export function readCowriterChatContentMaxWidthFromStorage() {
  try {
    const raw = localStorage.getItem(COWRITER_CHAT_CONTENT_MAX_WIDTH_STORAGE_KEY);
    if (!raw) return null;
    const n = parseInt(String(raw).trim(), 10);
    if (!Number.isFinite(n)) return null;
    return n;
  } catch {
    return null;
  }
}

export function persistCowriterChatContentMaxWidthPx(w) {
  try {
    const x = Math.round(Number(w));
    if (!Number.isFinite(x)) return;
    localStorage.setItem(COWRITER_CHAT_CONTENT_MAX_WIDTH_STORAGE_KEY, String(x));
  } catch {
    /* ignore */
  }
}

/**
 * @param {number} userPx
 * @param {number} mainInnerWidthPx `.chat-body-main` 宽度；≤0 时仅应用硬上下限
 * @param {number} inlinePadPx 单侧 padding，须与 CSS `--chat-cowriter-inline-pad` 一致
 */
export function clampCowriterChatContentMaxWidthPx(
  userPx,
  mainInnerWidthPx,
  inlinePadPx = COWRITER_WEB_CHAT_INLINE_PAD_PX,
) {
  const min = COWRITER_CHAT_CONTENT_MIN_PX;
  const maxByMain =
    mainInnerWidthPx > 0
      ? Math.max(min, Math.floor(mainInnerWidthPx - 2 * inlinePadPx))
      : COWRITER_CHAT_CONTENT_HARD_MAX_PX;
  const max = Math.min(COWRITER_CHAT_CONTENT_HARD_MAX_PX, maxByMain);
  const x = Math.round(Number(userPx));
  if (!Number.isFinite(x)) return COWRITER_CHAT_CONTENT_MAX_DEFAULT_PX;
  return Math.max(min, Math.min(max, x));
}

/**
 * `clampCowriterChatContentMaxWidthPx(user, main, …)` 在固定 main 时的上界（与 clamp 内部一致）。
 * 用于判定对话列是否仍有「窄于列宽上限」的余量；无则不应渲染右侧拖拽条，避免绝对定位溢出触发横向滚动。
 */
export function maxCowriterChatContentWidthForMainPx(
  mainInnerWidthPx,
  inlinePadPx = COWRITER_WEB_CHAT_INLINE_PAD_PX,
) {
  if (mainInnerWidthPx <= 0) return 0;
  const min = COWRITER_CHAT_CONTENT_MIN_PX;
  const maxByMain = Math.max(min, Math.floor(mainInnerWidthPx - 2 * inlinePadPx));
  return Math.min(COWRITER_CHAT_CONTENT_HARD_MAX_PX, maxByMain);
}

/** 与 `cowriterWideTreeActive` 等布局估算：正文 max-width + 左右 inline pad */
export function cowriterChatMainOuterWidthPx(contentMaxPx, inlinePadPx = COWRITER_WEB_CHAT_INLINE_PAD_PX) {
  return Math.round(Number(contentMaxPx)) + 2 * inlinePadPx;
}

/** 与 Chat.css 中 `.chat-body--cowriter .chat-body-main` 期望的最小宽度一致 */
export const CHAT_COWRITER_MIN_WIDTH_PX = 360;

/**
 * 与 Chat.css 中 `.cowriter-doc-pane-shell` 左右 margin 之和一致
 * （--chat-doc-composer-inline + --chat-doc-cowriter-split-gap）
 */
export const COWRITER_DOC_SHELL_MARGIN_H_PX = 28;

/**
 * @param {string} [chromeTextPreset] small | compact | default
 */
export function defaultCowriterPaneWidthPx(chromeTextPreset = 'default') {
  const p = normalizeCowriterChromeTextPreset(chromeTextPreset);
  if (typeof window === 'undefined') {
    if (p === 'small') return 520;
    if (p === 'compact') return 560;
    return 600;
  }
  const w = window.innerWidth;
  if (p === 'default') {
    return Math.min(Math.round(w * 0.58), 720);
  }
  const maxCap = maxCowriterPaneWidthPx(p);
  const frac = p === 'small' ? 0.52 : 0.55;
  return Math.min(Math.round(w * frac), Math.round(maxCap * 0.9));
}

/** 宽版面（flowbase 多维表格、未来其他宽内容类型）的 pane 宽度上限 */
export const FLOWBASE_PANE_MAX_WIDTH_CAP_PX = 1400;

/**
 * flowbase / coplanner 宽区默认宽度：flowbase 上限不限宽，按窗口宽度取一个收敛默认，可再拖宽/拖窄。
 * @param {string} [chromeTextPreset]
 */
export function defaultCowriterFlowbasePaneWidthPx(chromeTextPreset = 'default') {
  const p = normalizeCowriterChromeTextPreset(chromeTextPreset);
  const cap = maxCowriterPaneWidthPx(p, 'flowbase');
  if (typeof window === 'undefined') return cap;
  return Math.min(cap, window.innerWidth - 500);
}

/**
 * @param {string} [chromeTextPreset]
 * @param {string} [docKind] 'document' | 'paper' | 'flowbase' | '' — 宽内容类型用更大的上限
 */
export function maxCowriterPaneWidthPx(chromeTextPreset = 'default', docKind = '') {
  const p = normalizeCowriterChromeTextPreset(chromeTextPreset);
  // flowbase 类型不限宽度，填满可用空间
  if (docKind === 'flowbase') return 99999;
  const cap = COWRITER_PANE_MAX_WIDTH_CAP_PX[p] ?? COWRITER_PANE_MAX_WIDTH_CAP_PX.default;
  if (typeof window === 'undefined') return cap;
  return Math.min(cap, Math.floor(window.innerWidth * 0.72));
}

/**
 * @param {number} rowInnerWidthPx
 * @param {string} [chromeTextPreset]
 * @param {string} [docKind]
 */
export function maxCowriterPaneWidthForRow(rowInnerWidthPx, chromeTextPreset = 'default', docKind = '') {
  const row = Math.floor(Number(rowInnerWidthPx));
  if (!Number.isFinite(row) || row <= 0) return maxCowriterPaneWidthPx(chromeTextPreset, docKind);
  const byChat = row - COWRITER_DOC_SHELL_MARGIN_H_PX - CHAT_COWRITER_MIN_WIDTH_PX;
  const maxByRow = Math.max(0, byChat);
  return Math.min(maxCowriterPaneWidthPx(chromeTextPreset, docKind), maxByRow);
}

/**
 * @param {number} userW
 * @param {number} rowInnerWidthPx
 * @param {string} [chromeTextPreset]
 * @param {string} [docKind]
 */
export function effectiveCowriterPaneWidthPx(userW, rowInnerWidthPx, chromeTextPreset = 'default', docKind = '') {
  const maxAllowed = maxCowriterPaneWidthForRow(rowInnerWidthPx, chromeTextPreset, docKind);
  // flowbase 与普通文档一样复用拖拽宽度（flowbase 走独立的宽 cap），只受行宽钳制；
  // 不再钉死为 maxAllowed，从而让分隔条对 flowbase 也可拖拽。
  const u = Math.round(Number(userW));
  if (!Number.isFinite(u)) return maxAllowed;
  return Math.min(u, maxAllowed);
}

/**
 * @param {string} [chromeTextPreset]
 * @param {string} [docKind]
 */
export function clampCowriterPaneWidthPx(w, rowInnerWidthPx, chromeTextPreset = 'default', docKind = '') {
  if (rowInnerWidthPx == null || !Number.isFinite(Number(rowInnerWidthPx)) || Number(rowInnerWidthPx) <= 0) {
    const min = 320;
    const max = maxCowriterPaneWidthPx(chromeTextPreset, docKind);
    return Math.max(min, Math.min(max, Math.round(Number(w))));
  }
  const maxAllowed = maxCowriterPaneWidthForRow(rowInnerWidthPx, chromeTextPreset, docKind);
  const minAllowed = Math.min(320, maxAllowed);
  const x = Math.round(Number(w));
  if (!Number.isFinite(x)) return minAllowed;
  return Math.max(minAllowed, Math.min(maxAllowed, x));
}
