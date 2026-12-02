import { parseInstant } from '../flowtask-core/utils/timezone.js';

const FALLBACK_TIME_ZONE = 'Asia/Shanghai';
const CACHE_KEY_SEP = '\u001f';

export const USER_DATE_TIME_FORMATTER_CACHE_LIMIT = 64;

const formatterCache = new Map();
let lastCacheKey = null;
let lastFormatter = null;

function buildFormatterCacheKey(zone, options) {
  if (typeof zone !== 'string' || zone.includes(CACHE_KEY_SEP)) return null;
  if (options == null) return `s:${zone}`;
  if (typeof options !== 'object') return null;
  const proto = Object.getPrototypeOf(options);
  if (proto !== Object.prototype && proto !== null) return null;
  const keys = Object.keys(options);
  if (keys.length === 0) return `s:${zone}`;

  let zonePart = `s:${zone}`;
  const parts = [];
  for (let i = 0; i < keys.length; i += 1) {
    const key = keys[i];
    if (key.includes(CACHE_KEY_SEP) || key.includes('=')) return null;
    const val = options[key];
    const type = typeof val;
    if (key === 'timeZone') {
      if (val === undefined) {
        zonePart = 'u:';
      } else if (type === 'string' && !val.includes(CACHE_KEY_SEP)) {
        zonePart = `s:${val}`;
      } else {
        return null;
      }
      continue;
    }
    if (val === undefined) continue;
    if (type === 'string') {
      if (val.includes(CACHE_KEY_SEP)) return null;
      parts.push(`${key}=s:${val}`);
    } else if (type === 'number' || type === 'boolean') {
      parts.push(`${key}=${type[0]}:${val}`);
    } else {
      return null;
    }
  }
  if (parts.length === 0) return zonePart;
  if (parts.length > 1) parts.sort();
  return `${zonePart}${CACHE_KEY_SEP}${parts.join(CACHE_KEY_SEP)}`;
}

function getCachedFormatter(zone, options) {
  const key = buildFormatterCacheKey(zone, options);
  if (key === null) {
    return new Intl.DateTimeFormat('zh-CN', { timeZone: zone, ...options });
  }
  if (key === lastCacheKey && lastFormatter) {
    return lastFormatter;
  }
  const hit = formatterCache.get(key);
  if (hit) {
    formatterCache.delete(key);
    formatterCache.set(key, hit);
    lastCacheKey = key;
    lastFormatter = hit;
    return hit;
  }
  const formatter = new Intl.DateTimeFormat('zh-CN', { timeZone: zone, ...options });
  if (formatterCache.size >= USER_DATE_TIME_FORMATTER_CACHE_LIMIT) {
    const oldestKey = formatterCache.keys().next().value;
    formatterCache.delete(oldestKey);
  }
  formatterCache.set(key, formatter);
  lastCacheKey = key;
  lastFormatter = formatter;
  return formatter;
}

export function getUserDateTimeFormatterCacheSize() {
  return formatterCache.size;
}

export function clearUserDateTimeFormatterCache() {
  formatterCache.clear();
  lastCacheKey = null;
  lastFormatter = null;
}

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
  try {
    return getCachedFormatter(timeZone || FALLBACK_TIME_ZONE, options).format(instant);
  } catch {
    return getCachedFormatter(FALLBACK_TIME_ZONE, options).format(instant);
  }
}
