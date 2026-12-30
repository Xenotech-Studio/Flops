import { USD_TO_CNY_FIXED, normalizeUsageCurrencyMode } from '../constants/pricingDisplay.js';

/**
 * @param {number|string|null|undefined} usd
 * @param {string} [mode] 'usd' | 'cny' | 'both'
 */
export function formatUsdCnyEstimate(usd, mode = 'both') {
  const m = normalizeUsageCurrencyMode(mode);
  const x = Number(usd);
  if (!Number.isFinite(x) || x <= 0) return '—';
  const cny = x * USD_TO_CNY_FIXED;
  if (m === 'usd') return `~$${x.toFixed(4)}`;
  if (m === 'cny') return `~¥${cny.toFixed(2)}`;
  return `~$${x.toFixed(4)} (~¥${cny.toFixed(2)})`;
}

/**
 * 账号级按月/按日汇总金额展示：如实区分未收录价目模型与混合汇总，避免将未知价目静默显示为「—」或遗漏提示。
 * @param {object|null|undefined} row
 * @param {string} [mode] 'usd' | 'cny' | 'both'
 */
export function formatUsageSummaryCost(row, mode = 'both') {
  const usd = row?.estimated_cost_usd;
  const priceUnknown = row?.price_unknown === true;
  const x = usd == null ? NaN : Number(usd);
  if (Number.isFinite(x) && x > 0) {
    const base = formatUsdCnyEstimate(x, mode);
    return priceUnknown ? `${base}（含未收录价目模型）` : base;
  }
  const hasTokens =
    (Number(row?.prompt_tokens) || 0) > 0 ||
    (Number(row?.completion_tokens) || 0) > 0 ||
    (Number(row?.total_tokens) || 0) > 0;
  if (priceUnknown || (hasTokens && usd === null)) {
    return '未知（未收录价目）';
  }
  return formatUsdCnyEstimate(usd, mode);
}

/** 标题栏等紧凑场景：极小美元价仍保留有效数字，避免被看成 0 */
export function formatUsdCnyHeaderMoney(usd, mode = 'both') {
  const m = normalizeUsageCurrencyMode(mode);
  const x = Number(usd);
  if (!Number.isFinite(x) || x <= 0) return '';
  const cny = x * USD_TO_CNY_FIXED;
  const fmtUsd = (v) => {
    if (v >= 1) return v.toFixed(2);
    if (v >= 0.01) return v.toFixed(4);
    if (v >= 0.0001) return v.toFixed(6);
    return v.toFixed(8);
  };
  const fmtCny = (v) => {
    if (v >= 1) return v.toFixed(2);
    if (v >= 0.01) return v.toFixed(4);
    return v.toFixed(6);
  };
  if (m === 'usd') return `~$${fmtUsd(x)}`;
  if (m === 'cny') return `~¥${fmtCny(cny)}`;
  return `~$${fmtUsd(x)} (~¥${fmtCny(cny)})`;
}
