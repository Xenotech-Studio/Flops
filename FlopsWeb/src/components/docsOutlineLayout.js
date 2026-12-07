export function isOutlineItemTruncated(element) {
  if (!element) return false;
  return element.scrollWidth > element.clientWidth + 1;
}

export function isOutlineItemVisible(anchorRect, containerRect) {
  if (!anchorRect || !containerRect) return false;
  return anchorRect.bottom > containerRect.top + 1 && anchorRect.top < containerRect.bottom - 1;
}

export function computeOutlinePreviewLayout({
  anchorRect,
  naturalWidth,
  viewportWidth,
  safeMargin = 12,
}) {
  const safeRight = Math.max(safeMargin, viewportWidth - safeMargin);
  const maxWidth = Math.max(0, safeRight - safeMargin);
  const desiredWidth = Math.max(naturalWidth, anchorRect.width);
  const effectiveWidth = Math.min(desiredWidth, maxWidth);
  const preferredLeft = anchorRect.left;

  let left = preferredLeft;
  let clamped = false;
  if (preferredLeft + effectiveWidth > safeRight) {
    left = Math.max(safeMargin, safeRight - effectiveWidth);
    clamped = left < preferredLeft - 0.5;
  }

  return {
    left: Math.round(left),
    top: Math.round(anchorRect.top - 1),
    minHeight: Math.round(anchorRect.height + 2),
    maxWidth: Math.floor(maxWidth),
    clamped,
  };
}
