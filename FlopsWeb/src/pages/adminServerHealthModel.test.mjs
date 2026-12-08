import test from 'node:test';
import assert from 'node:assert/strict';

import {
  ADMIN_SERVER_HEALTH_POLL_MS,
  deriveServerHealthView,
  startVisiblePolling,
} from './adminServerHealthModel.js';

const FRESH_HEALTHY_PAYLOAD = {
  status: 'healthy',
  freshness: 'fresh',
  sampled_at: '2026-12-07T14:22:16Z',
  memory: {
    used_pct: 49.54,
    used_mib: 15269.6,
    avail_mib: 15550.9,
    total_mib: 30820.5,
  },
  cpu: {
    used_pct: 23.2,
    iowait_pct: 0.7,
  },
  swap: {
    used_pct: 0.08,
    used_mib: 3.3,
    total_mib: 4096.0,
  },
  root_disk: {
    used_pct: 71.66,
    used_gib: 173.06,
    avail_gib: 68.44,
    total_gib: 251.86,
  },
};

test('deriveServerHealthView renders latest healthy sample with all four metrics and sample time', () => {
  const view = deriveServerHealthView(FRESH_HEALTHY_PAYLOAD, {
    formatTime: (iso) => `FMT(${iso})`,
  });
  assert.equal(view.status, 'healthy');
  assert.equal(view.badgeLabel, '正常');
  assert.equal(view.freshnessLabel, '最新');
  assert.equal(view.notice, null);
  assert.equal(view.sampledAtDisplay, 'FMT(2026-12-07T14:22:16Z)');
  assert.deepEqual(
    view.cells.map((c) => [c.label, c.value]),
    [
      ['内存', '49.5%'],
      ['CPU', '23.2%'],
      ['Swap', '0.1%'],
      ['根盘', '71.7%'],
    ],
  );
  assert.equal(view.cells[0].sub, '14.9 GiB / 30.1 GiB（可用 15.2 GiB）');
  assert.equal(view.cells[1].sub, 'iowait 0.7%');
  assert.equal(view.cells[2].sub, '3 MiB / 4.0 GiB');
  assert.equal(view.cells[3].sub, '173.1 GiB / 251.9 GiB（可用 68.4 GiB）');
});

test('deriveServerHealthView exposes stable keys and clamped meter percentages for the metric cards', () => {
  const view = deriveServerHealthView({
    ...FRESH_HEALTHY_PAYLOAD,
    cpu: { used_pct: 104.2, iowait_pct: 0.1 },
  });
  assert.deepEqual(
    view.cells.map((c) => [c.key, c.pct]),
    [
      ['memory', 49.54],
      ['cpu', 100],
      ['swap', 0.08],
      ['rootDisk', 71.66],
    ],
  );
  // The text value is never clamped: the meter is a visual aid only.
  assert.equal(view.cells[1].value, '104.2%');

  const missing = deriveServerHealthView(null);
  assert.deepEqual(missing.cells.map((c) => c.pct), [null, null, null, null]);

  const swapOff = deriveServerHealthView({
    ...FRESH_HEALTHY_PAYLOAD,
    swap: { used_pct: 0, used_mib: 0, total_mib: 0 },
  });
  assert.equal(swapOff.cells[2].value, '未启用');
  assert.equal(swapOff.cells[2].pct, null);
});

test('deriveServerHealthView renders degraded fresh sample', () => {
  const view = deriveServerHealthView({
    ...FRESH_HEALTHY_PAYLOAD,
    status: 'degraded',
    memory: { ...FRESH_HEALTHY_PAYLOAD.memory, used_pct: 91.2 },
  });
  assert.equal(view.status, 'degraded');
  assert.equal(view.badgeLabel, '负载偏高');
  assert.equal(view.freshnessLabel, '最新');
  assert.equal(view.notice, null);
});

test('deriveServerHealthView marks status unknown when any core metric value is missing', () => {
  const view = deriveServerHealthView({
    ...FRESH_HEALTHY_PAYLOAD,
    status: 'healthy',
    cpu: { used_pct: null, iowait_pct: null },
  });
  assert.equal(view.status, 'unknown');
  assert.equal(view.badgeLabel, '状态未知');
  assert.equal(view.freshnessLabel, '最新（含缺值）');
  assert.match(view.notice, /缺值/);
  assert.equal(view.cells[1].value, '—');
  assert.equal(view.cells[1].sub, '—');
});

test('deriveServerHealthView marks status unknown for stale data (>30s)', () => {
  const view = deriveServerHealthView({
    ...FRESH_HEALTHY_PAYLOAD,
    status: 'unknown',
    freshness: 'stale',
  });
  assert.equal(view.status, 'unknown');
  assert.equal(view.badgeLabel, '状态未知');
  assert.equal(view.freshnessLabel, '已过期');
  assert.equal(view.isStale, true);
  assert.match(view.notice, /超过 30 秒/);
  assert.equal(view.sampledAtDisplay, '2026-12-07T14:22:16Z');
});

test('deriveServerHealthView marks status unknown when unavailable or request fails without reporting outage', () => {
  const emptyView = deriveServerHealthView({
    status: 'unknown',
    freshness: 'stale',
    sampled_at: null,
    memory: null,
    cpu: null,
    swap: null,
    root_disk: null,
  });
  assert.equal(emptyView.status, 'unknown');
  assert.equal(emptyView.badgeLabel, '状态未知');
  assert.equal(emptyView.freshnessLabel, '无样本');
  assert.equal(emptyView.sampledAtDisplay, '—');
  assert.match(emptyView.notice, /不代表服务宕机/);
  assert.deepEqual(
    emptyView.cells.map((c) => c.value),
    ['—', '—', '—', '—'],
  );

  const errView = deriveServerHealthView(FRESH_HEALTHY_PAYLOAD, {
    error: 'HTTP 503',
  });
  assert.equal(errView.status, 'unknown');
  assert.equal(errView.badgeLabel, '状态未知');
  assert.equal(errView.freshnessLabel, '读取失败');
  assert.match(errView.notice, /不代表服务宕机/);
});

test('startVisiblePolling polls only while visible, pauses when hidden, and cleans up on leave', () => {
  const listeners = new Map();
  const fakeDoc = {
    visibilityState: 'visible',
    addEventListener(type, fn) {
      listeners.set(type, fn);
    },
    removeEventListener(type, fn) {
      if (listeners.get(type) === fn) listeners.delete(type);
    },
  };

  let scheduledFn = null;
  let scheduledMs = null;
  let clearedCount = 0;
  const fakeSetInterval = (fn, ms) => {
    scheduledFn = fn;
    scheduledMs = ms;
    return 1;
  };
  const fakeClearInterval = () => {
    scheduledFn = null;
    clearedCount += 1;
  };

  const signals = [];
  const stop = startVisiblePolling({
    intervalMs: ADMIN_SERVER_HEALTH_POLL_MS,
    doc: fakeDoc,
    setIntervalFn: fakeSetInterval,
    clearIntervalFn: fakeClearInterval,
    onPoll: (signal) => {
      signals.push(signal);
      return new Promise(() => {}); // stays pending so we can verify abort on hide/stop
    },
  });

  // Immediate poll on visible mount + 10s timer scheduled.
  assert.equal(signals.length, 1);
  assert.equal(signals[0].aborted, false);
  assert.equal(scheduledMs, 10000);
  assert.equal(typeof scheduledFn, 'function');

  // Timer tick triggers next poll and aborts previous in-flight request.
  scheduledFn();
  assert.equal(signals.length, 2);
  assert.equal(signals[0].aborted, true);
  assert.equal(signals[1].aborted, false);

  // Page hidden -> stops timer and aborts in-flight poll.
  fakeDoc.visibilityState = 'hidden';
  listeners.get('visibilitychange')();
  assert.equal(scheduledFn, null);
  assert.equal(clearedCount, 1);
  assert.equal(signals[1].aborted, true);

  // Page visible again -> immediate refresh + restarts timer.
  fakeDoc.visibilityState = 'visible';
  listeners.get('visibilitychange')();
  assert.equal(signals.length, 3);
  assert.equal(signals[2].aborted, false);
  assert.equal(typeof scheduledFn, 'function');

  // Leave / unmount cleanup -> stops timer, aborts in-flight, removes listener.
  stop();
  assert.equal(scheduledFn, null);
  assert.equal(signals[2].aborted, true);
  assert.equal(listeners.has('visibilitychange'), false);
});

test('startVisiblePolling does not poll while initially hidden until visible', () => {
  const listeners = new Map();
  const fakeDoc = {
    visibilityState: 'hidden',
    addEventListener(type, fn) {
      listeners.set(type, fn);
    },
    removeEventListener(type, fn) {
      if (listeners.get(type) === fn) listeners.delete(type);
    },
  };

  let timerStarts = 0;
  let pollCount = 0;
  const stop = startVisiblePolling({
    intervalMs: 10000,
    doc: fakeDoc,
    setIntervalFn: () => {
      timerStarts += 1;
      return 1;
    },
    clearIntervalFn: () => {},
    onPoll: () => {
      pollCount += 1;
    },
  });

  assert.equal(pollCount, 0);
  assert.equal(timerStarts, 0);

  fakeDoc.visibilityState = 'visible';
  listeners.get('visibilitychange')();
  assert.equal(pollCount, 1);
  assert.equal(timerStarts, 1);

  stop();
});
