/**
 * Coplanner 任务详情底部卡片（CoplannerTaskDetailCard）的高度持久化：浏览器 localStorage。
 * 与 Desktop `lib/coplannerDetailCardHeight.js` 同构（Desktop 落 localSettings）。
 */
const DETAIL_CARD_HEIGHT_STORAGE_KEY = 'flopsCoplannerDetailCardHeightPx';
export const DETAIL_CARD_MIN_H = 160;
const DETAIL_CARD_DEFAULT_H = 260;
/** 两卡接缝，与 CSS --coplanner-detail-card-gap 一致（聚焦补偿要把它算进画布收缩量） */
export const DETAIL_CARD_GAP = 10;

/** 读持久化高度；缺省/非法回落默认值。 */
export function readDetailCardHeight() {
    try {
        const n = parseInt(String(localStorage.getItem(DETAIL_CARD_HEIGHT_STORAGE_KEY) ?? ''), 10);
        return Number.isFinite(n) && n >= DETAIL_CARD_MIN_H ? n : DETAIL_CARD_DEFAULT_H;
    } catch {
        return DETAIL_CARD_DEFAULT_H;
    }
}

export function persistDetailCardHeight(h) {
    try {
        localStorage.setItem(DETAIL_CARD_HEIGHT_STORAGE_KEY, String(Math.round(h)));
    } catch {
        /* ignore */
    }
}
