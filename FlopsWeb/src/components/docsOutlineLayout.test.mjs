import assert from 'node:assert/strict';
import test from 'node:test';
import {
  computeOutlinePreviewLayout,
  isOutlineItemTruncated,
  isOutlineItemVisible,
} from './docsOutlineLayout.js';

test('isOutlineItemTruncated detects horizontal overflow with 1px tolerance', () => {
  assert.equal(isOutlineItemTruncated(null), false);
  assert.equal(isOutlineItemTruncated({ scrollWidth: 200, clientWidth: 200 }), false);
  assert.equal(isOutlineItemTruncated({ scrollWidth: 201, clientWidth: 200 }), false);
  assert.equal(isOutlineItemTruncated({ scrollWidth: 202, clientWidth: 200 }), true);
  assert.equal(isOutlineItemTruncated({ scrollWidth: 420, clientWidth: 199 }), true);
});

test('isOutlineItemVisible checks vertical overlap with outline viewport', () => {
  const container = { top: 155, bottom: 892 };
  assert.equal(isOutlineItemVisible({ top: 155, bottom: 189 }, container), true);
  assert.equal(isOutlineItemVisible({ top: 880, bottom: 914 }, container), true);
  assert.equal(isOutlineItemVisible({ top: 100, bottom: 155 }, container), false);
  assert.equal(isOutlineItemVisible({ top: 892, bottom: 926 }, container), false);
});

test('computeOutlinePreviewLayout extends purely rightward when right viewport has room', () => {
  const layout = computeOutlinePreviewLayout({
    anchorRect: { left: 1180, top: 240, width: 200, height: 34 },
    naturalWidth: 244,
    viewportWidth: 1440,
    safeMargin: 12,
  });
  assert.deepEqual(layout, {
    left: 1180,
    top: 239,
    minHeight: 36,
    maxWidth: 1416,
    clamped: false,
  });
});

test('computeOutlinePreviewLayout clamps to right viewport boundary when long heading exceeds right margin', () => {
  const layout = computeOutlinePreviewLayout({
    anchorRect: { left: 1180, top: 400, width: 200, height: 34 },
    naturalWidth: 426,
    viewportWidth: 1440,
    safeMargin: 12,
  });
  assert.equal(layout.clamped, true);
  assert.equal(layout.left, 1440 - 12 - 426);
  assert.equal(layout.left + 426, 1428);
  assert.equal(layout.top, 399);
  assert.equal(layout.minHeight, 36);
});

test('computeOutlinePreviewLayout caps ultra-long headings inside viewport safe margins', () => {
  const layout = computeOutlinePreviewLayout({
    anchorRect: { left: 1048, top: 300, width: 200, height: 34 },
    naturalWidth: 1800,
    viewportWidth: 1280,
    safeMargin: 12,
  });
  assert.equal(layout.clamped, true);
  assert.equal(layout.left, 12);
  assert.equal(layout.maxWidth, 1256);
});
