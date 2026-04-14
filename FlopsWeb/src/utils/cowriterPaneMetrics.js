/** Web CoWriter：文档区分栏宽度与 `.chat-body` 行宽的关系（与 Desktop cowriterLayoutStorage 对齐） */

/** 与 Chat.css 中 `.chat-body--cowriter .chat-body-main` 期望的最小宽度一致 */
export const CHAT_COWRITER_MIN_WIDTH_PX = 360;

/**
 * 与 Chat.css 中 `.cowriter-doc-pane-shell` 左右 margin 之和一致
 * （--chat-doc-composer-inline + --chat-doc-cowriter-split-gap）
 */
export const COWRITER_DOC_SHELL_MARGIN_H_PX = 28;

export function defaultCowriterPaneWidthPx() {
  if (typeof window === 'undefined') return 600;
  const w = window.innerWidth;
  return Math.min(Math.round(w * 0.58), 720);
}

export function maxCowriterPaneWidthPx() {
  if (typeof window === 'undefined') return 920;
  return Math.min(960, Math.floor(window.innerWidth * 0.72));
}

export function maxCowriterPaneWidthForRow(rowInnerWidthPx) {
  const row = Math.floor(Number(rowInnerWidthPx));
  if (!Number.isFinite(row) || row <= 0) return maxCowriterPaneWidthPx();
  const byChat = row - COWRITER_DOC_SHELL_MARGIN_H_PX - CHAT_COWRITER_MIN_WIDTH_PX;
  const maxByRow = Math.max(0, byChat);
  return Math.min(maxCowriterPaneWidthPx(), maxByRow);
}

export function effectiveCowriterPaneWidthPx(userW, rowInnerWidthPx) {
  const maxAllowed = maxCowriterPaneWidthForRow(rowInnerWidthPx);
  const u = Math.round(Number(userW));
  if (!Number.isFinite(u)) return maxAllowed;
  return Math.min(u, maxAllowed);
}

export function clampCowriterPaneWidthPx(w, rowInnerWidthPx) {
  if (rowInnerWidthPx == null || !Number.isFinite(Number(rowInnerWidthPx)) || Number(rowInnerWidthPx) <= 0) {
    const min = 320;
    const max = maxCowriterPaneWidthPx();
    return Math.max(min, Math.min(max, Math.round(Number(w))));
  }
  const maxAllowed = maxCowriterPaneWidthForRow(rowInnerWidthPx);
  const minAllowed = Math.min(320, maxAllowed);
  const x = Math.round(Number(w));
  if (!Number.isFinite(x)) return minAllowed;
  return Math.max(minAllowed, Math.min(maxAllowed, x));
}
