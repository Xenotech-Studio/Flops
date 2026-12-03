import test from 'node:test';
import assert from 'node:assert/strict';

import { parseInstant } from '../flowtask-core/utils/timezone.js';
import {
  USER_DATE_TIME_FORMATTER_CACHE_LIMIT,
  clearUserDateTimeFormatterCache,
  formatUserDateTime,
  getUserDateTimeFormatterCacheSize,
  parseUserInstantEpoch,
  userInstantEpoch,
} from './userTime.js';

const FALLBACK_TIME_ZONE = 'Asia/Shanghai';

function legacyFormatUserDateTime(value, timeZone, options = {}) {
  const instant = parseInstant(value);
  if (!instant) return '';
  const format = (zone) => new Intl.DateTimeFormat('zh-CN', { timeZone: zone, ...options }).format(instant);
  try {
    return format(timeZone || FALLBACK_TIME_ZONE);
  } catch {
    return format(FALLBACK_TIME_ZONE);
  }
}

test('formatUserDateTime matches legacy across active caller options, timezones, and timestamps', () => {
  clearUserDateTimeFormatterCache();

  const timestamps = [
    '2026-12-02T21:05:37.123Z',
    '2026-03-08T09:30:00Z', // US spring-forward boundary
    '2026-11-01T08:30:00Z', // US fall-back boundary
    '2024-02-29T23:59:59+08:00',
    '2026-07-15 08:05:09', // legacy naive Shanghai
    '2026-01-01T00:00:00', // legacy naive Shanghai
    0,
    -86_400_000,
    1_700_000_000, // epoch seconds
    1_700_000_000_123, // epoch ms
    new Date('2026-06-18T14:22:33Z'),
  ];

  const timeZones = [
    'Asia/Shanghai',
    'America/Los_Angeles',
    'America/New_York',
    'Europe/London',
    'Asia/Tokyo',
    'UTC',
    'Etc/UTC',
    'Australia/Sydney',
    '',
    null,
    undefined,
    'Invalid/Time_Zone',
    '  Asia/Shanghai  ',
  ];

  const optionSets = [
    undefined,
    {},
    null,
    { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' },
    { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' },
    { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' },
    { year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' },
    { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' },
    { year: '2-digit', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' },
    { weekday: 'short', hour12: true, hour: 'numeric', minute: '2-digit' },
  ];

  for (const tz of timeZones) {
    for (const opts of optionSets) {
      for (const ts of timestamps) {
        const actual = opts === undefined
          ? formatUserDateTime(ts, tz)
          : formatUserDateTime(ts, tz, opts);
        const expected = opts === undefined
          ? legacyFormatUserDateTime(ts, tz)
          : legacyFormatUserDateTime(ts, tz, opts);
        assert.equal(actual, expected, `mismatch tz=${String(tz)} ts=${String(ts)} opts=${JSON.stringify(opts)}`);
      }
    }
  }
  assert.ok(getUserDateTimeFormatterCacheSize() <= USER_DATE_TIME_FORMATTER_CACHE_LIMIT);
});

test('formatUserDateTime handles invalid timestamps without touching cache', () => {
  clearUserDateTimeFormatterCache();
  const invalidValues = ['', '   ', null, undefined, NaN, 'not-a-date', '2026-02-30', new Date('invalid'), {}];
  for (const bad of invalidValues) {
    assert.equal(formatUserDateTime(bad, 'Asia/Shanghai', { month: 'short' }), '');
    assert.equal(formatUserDateTime(bad, 'Invalid/Zone'), '');
  }
  assert.equal(getUserDateTimeFormatterCacheSize(), 0);
});

test('formatUserDateTime preserves option edge cases, overrides, key order, and error semantics', () => {
  clearUserDateTimeFormatterCache();
  const ts = '2026-12-02T12:34:56Z';

  // Key-order independence & undefined-valued non-timeZone properties share cache entry
  const a = formatUserDateTime(ts, 'UTC', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  assert.equal(getUserDateTimeFormatterCacheSize(), 1);
  const b = formatUserDateTime(ts, 'UTC', { minute: '2-digit', hour: '2-digit', day: 'numeric', month: 'short' });
  const c = formatUserDateTime(ts, 'UTC', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', year: undefined });
  assert.equal(a, b);
  assert.equal(a, c);
  assert.equal(getUserDateTimeFormatterCacheSize(), 1);

  // Explicit options.timeZone overrides the timeZone parameter just like { timeZone: zone, ...options }
  assert.equal(
    formatUserDateTime(ts, 'Asia/Shanghai', { timeZone: 'UTC', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }),
    legacyFormatUserDateTime(ts, 'Asia/Shanghai', { timeZone: 'UTC', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }),
  );
  assert.equal(
    formatUserDateTime(ts, 'Invalid/Zone', { timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }),
    legacyFormatUserDateTime(ts, 'Invalid/Zone', { timeZone: 'America/New_York', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }),
  );
  assert.equal(
    formatUserDateTime(ts, 'Asia/Shanghai', { timeZone: undefined, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }),
    legacyFormatUserDateTime(ts, 'Asia/Shanghai', { timeZone: undefined, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }),
  );

  // Null-prototype options object
  const nullProto = Object.assign(Object.create(null), { month: 'short', day: 'numeric' });
  assert.equal(formatUserDateTime(ts, 'Asia/Shanghai', nullProto), legacyFormatUserDateTime(ts, 'Asia/Shanghai', nullProto));

  // Non-primitive option value (bypass cache safely, preserve exact Intl semantics)
  const customValOpts = { month: { toString: () => 'short' }, day: 'numeric' };
  assert.equal(
    formatUserDateTime(ts, 'Asia/Shanghai', customValOpts),
    legacyFormatUserDateTime(ts, 'Asia/Shanghai', customValOpts),
  );

  // Non-object primitive options (bypass cache safely, match { timeZone, ...options })
  assert.equal(formatUserDateTime(ts, 'Asia/Shanghai', false), legacyFormatUserDateTime(ts, 'Asia/Shanghai', false));
  assert.equal(formatUserDateTime(ts, 'Asia/Shanghai', 42), legacyFormatUserDateTime(ts, 'Asia/Shanghai', 42));

  // Invalid options must still throw RangeError and must not pollute cache
  const sizeBeforeErrors = getUserDateTimeFormatterCacheSize();
  assert.throws(() => formatUserDateTime(ts, 'Asia/Shanghai', { month: 'bogus' }), RangeError);
  assert.throws(() => formatUserDateTime(ts, 'Asia/Shanghai', { timeZone: 'Invalid/Override' }), RangeError);
  assert.equal(getUserDateTimeFormatterCacheSize(), sizeBeforeErrors);
});

test('formatUserDateTime keeps formatter cache strictly bounded and reuses instances across list renders', () => {
  clearUserDateTimeFormatterCache();

  // 1) Verify boundedness under high-cardinality (timeZone, options) combinations
  const zones = [
    'UTC', 'Asia/Shanghai', 'Asia/Tokyo', 'Asia/Seoul', 'Asia/Singapore',
    'Asia/Kolkata', 'Europe/London', 'Europe/Paris', 'Europe/Berlin', 'America/New_York',
    'America/Chicago', 'America/Denver', 'America/Los_Angeles', 'America/Sao_Paulo',
    'Australia/Sydney', 'Pacific/Auckland',
  ];
  const optionVariants = [
    { month: 'short', day: 'numeric' },
    { month: 'long', day: 'numeric' },
    { month: '2-digit', day: '2-digit' },
    { year: 'numeric', month: '2-digit', day: '2-digit' },
    { year: '2-digit', month: '2-digit', day: '2-digit' },
    { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' },
    { hour: '2-digit', minute: '2-digit', hourCycle: 'h12' },
    { hour: '2-digit', minute: '2-digit', second: '2-digit' },
  ]; // 16 * 8 = 128 distinct combinations > 64 limit

  const ts = '2026-12-02T15:30:00Z';
  for (const z of zones) {
    for (const opts of optionVariants) {
      assert.equal(formatUserDateTime(ts, z, opts), legacyFormatUserDateTime(ts, z, opts));
      assert.ok(
        getUserDateTimeFormatterCacheSize() <= USER_DATE_TIME_FORMATTER_CACHE_LIMIT,
        `cache size ${getUserDateTimeFormatterCacheSize()} exceeded limit ${USER_DATE_TIME_FORMATTER_CACHE_LIMIT}`,
      );
    }
  }
  assert.equal(getUserDateTimeFormatterCacheSize(), USER_DATE_TIME_FORMATTER_CACHE_LIMIT);

  // 2) Verify invalid timeZone never bloats cache (only fallback zone cached)
  clearUserDateTimeFormatterCache();
  for (let i = 0; i < 100; i += 1) {
    const out = formatUserDateTime(ts, `Invalid/Zone_${i}`, { month: 'short', day: 'numeric' });
    assert.equal(out, legacyFormatUserDateTime(ts, `Invalid/Zone_${i}`, { month: 'short', day: 'numeric' }));
  }
  assert.equal(getUserDateTimeFormatterCacheSize(), 1);

  // 3) Verify real construction count: 200 list rows construct Intl.DateTimeFormat once
  clearUserDateTimeFormatterCache();
  const RealDTF = Intl.DateTimeFormat;
  let constructCount = 0;
  function SpyDTF(...args) {
    constructCount += 1;
    return new RealDTF(...args);
  }
  Intl.DateTimeFormat = SpyDTF;
  try {
    const base = Date.UTC(2026, 10, 1, 0, 0, 0);
    for (let i = 0; i < 200; i += 1) {
      formatUserDateTime(new Date(base + i * 60_000).toISOString(), 'America/Los_Angeles', {
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
      });
    }
    assert.equal(constructCount, 1);

    // Switching timezone constructs exactly 1 more formatter, then reuses both
    for (let i = 0; i < 50; i += 1) {
      formatUserDateTime(new Date(base + i * 60_000).toISOString(), 'Asia/Shanghai', {
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
      });
    }
    assert.equal(constructCount, 2);

    formatUserDateTime('2026-12-02T00:00:00Z', 'America/Los_Angeles', {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
    assert.equal(constructCount, 2);
  } finally {
    Intl.DateTimeFormat = RealDTF;
  }
});

test('userInstantEpoch and parseUserInstantEpoch preserve parseInstant behavior', () => {
  assert.equal(userInstantEpoch('2026-12-02T00:00:00Z'), Date.UTC(2026, 11, 2, 0, 0, 0));
  assert.equal(userInstantEpoch('invalid'), 0);
  assert.equal(parseUserInstantEpoch('2026-12-02T00:00:00Z'), Date.UTC(2026, 11, 2, 0, 0, 0));
  assert.ok(Number.isNaN(parseUserInstantEpoch('invalid')));
});
