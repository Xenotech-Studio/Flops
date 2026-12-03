import {
  addCivilDays,
  civilDateParts,
  civilDayKey,
  normalizeTimeZone,
  todayCivilDate,
  zonedWallTimeToDate,
} from '../flowtask-core/utils/timezone.js';

export const EMPTY_MENU_EXTRAS = Object.freeze([]);

const MAX_TIMEOUT_MS = 2_147_483_647;
const MIN_ROLLOVER_MS = 1_000;
const ROLLOVER_BUFFER_MS = 250;

/**
 * Build a string-keyed lookup map preserving exact Array.prototype.find
 * first-match semantics for handleNodeSelect.
 */
export function buildTaskByIdMap(tasks) {
  const map = new Map();
  if (!Array.isArray(tasks)) return map;
  for (let i = 0; i < tasks.length; i += 1) {
    const task = tasks[i];
    if (!task) continue;
    const key = String(task.id);
    if (!map.has(key)) map.set(key, task);
  }
  return map;
}

export function findTaskById(taskByIdMap, nodeId) {
  if (!nodeId || !(taskByIdMap instanceof Map)) return undefined;
  return taskByIdMap.get(String(nodeId));
}

/**
 * Current civil calendar day key ('YYYY-MM-DD') in the user's configured timeZone.
 * Mirrors TaskAgendaPanel's todayCivilDate(timeZone) semantics so cross-day
 * rollovers invalidate MemoTaskAgendaPanel without re-rendering on same-day frames.
 */
export function computeCivilDayKey(timeZone, now = new Date()) {
  const tz = normalizeTimeZone(timeZone);
  return civilDayKey(todayCivilDate(tz, now));
}

/**
 * Milliseconds until the next civil midnight (+250ms buffer) in timeZone.
 * Clamped to [1000, 2^31 - 1] for safe single-shot setTimeout scheduling.
 */
export function msUntilNextCivilDay(timeZone, now = new Date()) {
  const tz = normalizeTimeZone(timeZone);
  const nowDate = now instanceof Date ? now : new Date(now);
  const nextDay = addCivilDays(todayCivilDate(tz, nowDate), 1);
  const parts = civilDateParts(nextDay);
  if (!parts) return 60_000;
  const nextMidnight = zonedWallTimeToDate(
    { year: parts.year, month: parts.month, day: parts.day, hour: 0, minute: 0, second: 0, millisecond: 0 },
    tz,
  );
  if (!nextMidnight) return 60_000;
  const delta = nextMidnight.getTime() - nowDate.getTime() + ROLLOVER_BUFFER_MS;
  return Math.max(MIN_ROLLOVER_MS, Math.min(MAX_TIMEOUT_MS, delta));
}
