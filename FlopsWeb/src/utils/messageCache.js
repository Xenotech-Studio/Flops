import { isProgrammaticLlmCall } from '../flops-chat-ui/refAutoOpenPackages.js';

/** Per-call message details: missing metrics stay unknown, never a cache miss. */
export function knownTokenCount(value) {
  if (value == null || !['number', 'string'].includes(typeof value) || (typeof value === 'string' && !value.trim())) return null;
  const number = Number(value);
  return Number.isSafeInteger(number) && number >= 0 ? number : null;
}

export function cacheHitPct(call) {
  if (isProgrammaticLlmCall(call)) return '—';
  const cached = knownTokenCount(call?.cached_tokens);
  const input = knownTokenCount(call?.prompt_tokens);
  if (cached == null || input == null || input <= 0) return '未知';
  // Recompute from this call's counts; stored rates can have lost precision.
  const percent = cached / input * 100;
  if (percent > 0 && percent < 0.1) return '<0.1%';
  return `${percent.toFixed(1)}%`;
}
