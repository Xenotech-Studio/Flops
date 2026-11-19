import { parseInstant } from '../flowtask-core';

const FALLBACK_TIME_ZONE = 'Asia/Shanghai';

/**
 * Parse product timestamps without letting JavaScript's host timezone decide
 * what an old offset-free ISO string means.  The shared core applies the
 * documented Asia/Shanghai legacy rule and preserves absolute epochs.
 */
export function userInstantEpoch(value) {
  return parseInstant(value)?.getTime() ?? 0;
}

export function parseUserInstantEpoch(value) {
  return parseInstant(value)?.getTime() ?? NaN;
}

/** Format an instant in the authenticated user's persisted IANA preference. */
export function formatUserDateTime(value, timeZone, options = {}) {
  const instant = parseInstant(value);
  if (!instant) return '';
  const format = (zone) => new Intl.DateTimeFormat('zh-CN', { timeZone: zone, ...options }).format(instant);
  try {
    return format(timeZone || FALLBACK_TIME_ZONE);
  } catch {
    return format(FALLBACK_TIME_ZONE);
  }
}
