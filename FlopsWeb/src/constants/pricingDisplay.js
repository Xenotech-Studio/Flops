/**
 * 前端展示用固定美元兑人民币汇率（非实时、非交易价）。
 * 参考：2025 年 3 月中上旬公开中间价/即期大致区间约 7.23–7.26 CNY/USD（如 exchange-rates.org、银行间中间价等），
 * 此处取整便于心算，仅用于用量预估的人民币展示。
 */
export const USD_TO_CNY_FIXED = 7.25;

export const USD_CNY_REFERENCE_NOTE =
  '固定参考汇率 1 USD = 7.25 CNY（约 2025 年 3 月市场区间），仅供界面估算，非实时牌价。';

/** 用量预估金额展示：仅美元 / 仅人民币（按固定汇率换算）/ 两者并列 */
export const USAGE_CURRENCY_USD = 'usd';
export const USAGE_CURRENCY_CNY = 'cny';
export const USAGE_CURRENCY_BOTH = 'both';

/** @param {unknown} raw */
export function normalizeUsageCurrencyMode(raw) {
  if (raw === USAGE_CURRENCY_USD || raw === USAGE_CURRENCY_CNY || raw === USAGE_CURRENCY_BOTH) {
    return raw;
  }
  return USAGE_CURRENCY_BOTH;
}
