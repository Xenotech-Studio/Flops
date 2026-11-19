const DEFAULT_TIME_ZONE = 'Asia/Shanghai';

let currentTimeZone = DEFAULT_TIME_ZONE;

export function normalizeCurrentUserTimeZone(value) {
  const raw = String(value || '').trim();
  if (!raw) return DEFAULT_TIME_ZONE;
  try {
    return new Intl.DateTimeFormat('en-US', { timeZone: raw }).resolvedOptions().timeZone || raw;
  } catch {
    return DEFAULT_TIME_ZONE;
  }
}

export function setCurrentUserTimeZone(value) {
  currentTimeZone = normalizeCurrentUserTimeZone(value);
}

export function getCurrentUserTimeZone() {
  return currentTimeZone;
}
