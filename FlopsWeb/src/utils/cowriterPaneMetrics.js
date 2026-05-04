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

/**
 * @param {string} [chromeTextPreset]
 */
export function maxCowriterPaneWidthPx(chromeTextPreset = 'default') {
  const p = normalizeCowriterChromeTextPreset(chromeTextPreset);
  const cap = COWRITER_PANE_MAX_WIDTH_CAP_PX[p] ?? COWRITER_PANE_MAX_WIDTH_CAP_PX.default;
  if (typeof window === 'undefined') return cap;
  return Math.min(cap, Math.floor(window.innerWidth * 0.72));
}

/**
 * @param {number} rowInnerWidthPx
 * @param {string} [chromeTextPreset]
 */
export function maxCowriterPaneWidthForRow(rowInnerWidthPx, chromeTextPreset = 'default') {
  const row = Math.floor(Number(rowInnerWidthPx));
  if (!Number.isFinite(row) || row <= 0) return maxCowriterPaneWidthPx(chromeTextPreset);
  const byChat = row - COWRITER_DOC_SHELL_MARGIN_H_PX - CHAT_COWRITER_MIN_WIDTH_PX;
  const maxByRow = Math.max(0, byChat);
  return Math.min(maxCowriterPaneWidthPx(chromeTextPreset), maxByRow);
}

/**
 * @param {string} [chromeTextPreset]
 */
export function effectiveCowriterPaneWidthPx(userW, rowInnerWidthPx, chromeTextPreset = 'default') {
  const maxAllowed = maxCowriterPaneWidthForRow(rowInnerWidthPx, chromeTextPreset);
  const u = Math.round(Number(userW));
  if (!Number.isFinite(u)) return maxAllowed;
  return Math.min(u, maxAllowed);
}

/**
 * @param {string} [chromeTextPreset]
 */
export function clampCowriterPaneWidthPx(w, rowInnerWidthPx, chromeTextPreset = 'default') {
  if (rowInnerWidthPx == null || !Number.isFinite(Number(rowInnerWidthPx)) || Number(rowInnerWidthPx) <= 0) {
    const min = 320;
    const max = maxCowriterPaneWidthPx(chromeTextPreset);
    return Math.max(min, Math.min(max, Math.round(Number(w))));
  }
  const maxAllowed = maxCowriterPaneWidthForRow(rowInnerWidthPx, chromeTextPreset);
  const minAllowed = Math.min(320, maxAllowed);
  const x = Math.round(Number(w));
  if (!Number.isFinite(x)) return minAllowed;
  return Math.max(minAllowed, Math.min(maxAllowed, x));
}
