/** 与 FlopsDesktop 一致：随内容增高，有上限；与 `.composer-field` textarea 样式配套 */
export const COMPOSER_TEXTAREA_MAX_HEIGHT_PX = 220;
export const COMPOSER_TEXTAREA_MIN_HEIGHT_PX = 40;

/** 多行时 `.composer-pill` 固定圆角；单行时为药丸高度的一半（由 JS 写入 pill.style.borderRadius） */
export const COMPOSER_PILL_MULTILINE_RADIUS_PX = 26;

/** 内容区高度超过约 1.5 倍行高则视为多行（含自动折行），用于药丸圆角策略 */
const MULTILINE_INNER_TO_LINE_RATIO = 1.48;

/**
 * @param {HTMLTextAreaElement} textareaEl
 * @param {{ layoutStacked?: boolean }} [options] 若传入则药丸圆角按布局走（与「粘滞多行」一致）；否则按内容是否多行
 */
export function fitComposerTextarea(textareaEl, options = {}) {
  if (!textareaEl || textareaEl.tagName !== 'TEXTAREA') return null;
  const max = COMPOSER_TEXTAREA_MAX_HEIGHT_PX;
  const min = COMPOSER_TEXTAREA_MIN_HEIGHT_PX;
  textareaEl.style.height = 'auto';
  const sh = textareaEl.scrollHeight;
  const cs = getComputedStyle(textareaEl);
  const pt = parseFloat(cs.paddingTop) || 0;
  const pb = parseFloat(cs.paddingBottom) || 0;
  const lh = parseFloat(cs.lineHeight);
  const linePx = Number.isFinite(lh) && lh > 0 ? lh : 22;
  const inner = Math.max(0, sh - pt - pb);
  const isMultiline = inner > linePx * MULTILINE_INNER_TO_LINE_RATIO;
  const h = Math.min(Math.max(sh, min), max);
  textareaEl.style.height = `${h}px`;

  const layoutStacked =
    typeof options.layoutStacked === 'boolean' ? options.layoutStacked : isMultiline;

  const pill = textareaEl.closest('.composer-pill');
  if (pill) {
    if (layoutStacked) {
      pill.style.borderRadius = `${COMPOSER_PILL_MULTILINE_RADIUS_PX}px`;
    } else {
      const ph = pill.offsetHeight;
      pill.style.borderRadius = `${ph / 2}px`;
    }
  }

  return { isMultiline };
}
