/**
 * Pure view-model and visibility-gated poller for the Admin "服务器健康状态" card.
 *
 * Consumes GET /api/admin/server-health (admin-only, private/no-store) and never
 * renders raw logs, process lists, or historical series.
 */

export const ADMIN_SERVER_HEALTH_ENDPOINT = '/api/admin/server-health';
export const ADMIN_SERVER_HEALTH_POLL_MS = 10000;

function isFiniteNumber(value) {
  return typeof value === 'number' && Number.isFinite(value);
}

/** Clamp a finite percentage into [0, 100] for meter widths; null when unavailable. */
export function meterPercent(value) {
  if (!isFiniteNumber(value)) return null;
  return Math.min(100, Math.max(0, value));
}

export function formatPercent(value) {
  if (!isFiniteNumber(value)) return '—';
  return `${value.toFixed(1)}%`;
}

export function formatMibCapacity(mib) {
  if (!isFiniteNumber(mib) || mib < 0) return null;
  if (mib >= 1024) {
    return `${(mib / 1024).toFixed(1)} GiB`;
  }
  return `${Math.round(mib)} MiB`;
}

export function formatGibCapacity(gib) {
  if (!isFiniteNumber(gib) || gib < 0) return null;
  return `${gib.toFixed(1)} GiB`;
}

function buildMemoryCell(memory) {
  const value = formatPercent(memory?.used_pct);
  const used = formatMibCapacity(memory?.used_mib);
  const total = formatMibCapacity(memory?.total_mib);
  const avail = formatMibCapacity(memory?.avail_mib);
  let sub = '—';
  if (used && total && avail) {
    sub = `${used} / ${total}（可用 ${avail}）`;
  } else if (used && total) {
    sub = `${used} / ${total}`;
  } else if (avail) {
    sub = `可用 ${avail}`;
  }
  return { key: 'memory', label: '内存', value, sub, pct: meterPercent(memory?.used_pct) };
}

function buildCpuCell(cpu) {
  const value = formatPercent(cpu?.used_pct);
  const sub = isFiniteNumber(cpu?.iowait_pct)
    ? `iowait ${formatPercent(cpu.iowait_pct)}`
    : '—';
  return { key: 'cpu', label: 'CPU', value, sub, pct: meterPercent(cpu?.used_pct) };
}

function buildSwapCell(swap) {
  if (swap && isFiniteNumber(swap.total_mib) && swap.total_mib === 0) {
    return { key: 'swap', label: 'Swap', value: '未启用', sub: '0 MiB', pct: null };
  }
  const value = formatPercent(swap?.used_pct);
  const used = formatMibCapacity(swap?.used_mib);
  const total = formatMibCapacity(swap?.total_mib);
  const sub = used && total ? `${used} / ${total}` : '—';
  return { key: 'swap', label: 'Swap', value, sub, pct: meterPercent(swap?.used_pct) };
}

function buildRootDiskCell(rootDisk) {
  const value = formatPercent(rootDisk?.used_pct);
  const used = formatGibCapacity(rootDisk?.used_gib);
  const total = formatGibCapacity(rootDisk?.total_gib);
  const avail = formatGibCapacity(rootDisk?.avail_gib);
  let sub = '—';
  if (used && total && avail) {
    sub = `${used} / ${total}（可用 ${avail}）`;
  } else if (used && total) {
    sub = `${used} / ${total}`;
  } else if (avail) {
    sub = `可用 ${avail}`;
  }
  return { key: 'rootDisk', label: '根盘', value, sub, pct: meterPercent(rootDisk?.used_pct) };
}

/**
 * Derive display state for the compact Admin health card.
 *
 * Rules:
 * - Missing core values, stale freshness (>30s), absent sample, or fetch error
 *   all resolve to status='unknown' (never presented as service down).
 * - Fresh sample with degraded backend status resolves to 'degraded'.
 * - Fresh sample with all four core occupancy metrics present resolves to 'healthy'.
 */
export function deriveServerHealthView(
  data,
  { loading = false, error = null, formatTime = (iso) => iso || '—' } = {},
) {
  const hasPayload = Boolean(data && typeof data === 'object');
  const sampledAt =
    hasPayload && typeof data.sampled_at === 'string' && data.sampled_at.trim()
      ? data.sampled_at.trim()
      : null;
  const freshness = hasPayload && data.freshness === 'fresh' ? 'fresh' : 'stale';

  const hasMissingCoreValue =
    !hasPayload ||
    !isFiniteNumber(data.memory?.used_pct) ||
    !isFiniteNumber(data.cpu?.used_pct) ||
    !isFiniteNumber(data.swap?.used_pct) ||
    !isFiniteNumber(data.root_disk?.used_pct);

  let status = 'unknown';
  if (!error && hasPayload && sampledAt && freshness === 'fresh') {
    if (data.status === 'degraded') {
      status = 'degraded';
    } else if (data.status === 'healthy' && !hasMissingCoreValue) {
      status = 'healthy';
    }
  }

  const badgeLabel =
    status === 'healthy'
      ? '正常'
      : status === 'degraded'
        ? '负载偏高'
        : '状态未知';

  let freshnessLabel = '无样本';
  let notice = null;
  if (error) {
    freshnessLabel = '读取失败';
    notice = `读取健康状态失败（不代表服务宕机）：${error}`;
  } else if (!hasPayload || !sampledAt) {
    freshnessLabel = loading ? '加载中' : '无样本';
    notice = loading ? null : '暂未获取到主机采样数据，当前状态未知（不代表服务宕机）。';
  } else if (freshness !== 'fresh') {
    freshnessLabel = '已过期';
    notice = '采样数据已超过 30 秒未更新，当前健康状态未知。';
  } else if (status === 'unknown') {
    freshnessLabel = '最新（含缺值）';
    notice = '部分核心指标缺值，当前健康状态未知。';
  } else {
    freshnessLabel = '最新';
  }

  return {
    status,
    tone: status,
    badgeLabel,
    freshness,
    freshnessLabel,
    isStale: status === 'unknown',
    sampledAt,
    sampledAtDisplay: sampledAt ? formatTime(sampledAt) : '—',
    notice,
    cells: [
      buildMemoryCell(hasPayload ? data.memory : null),
      buildCpuCell(hasPayload ? data.cpu : null),
      buildSwapCell(hasPayload ? data.swap : null),
      buildRootDiskCell(hasPayload ? data.root_disk : null),
    ],
  };
}

/**
 * Visibility-aware periodic poller:
 * - Fires immediately and polls every `intervalMs` ONLY while the document is visible.
 * - Pauses timer and aborts in-flight fetch when the page becomes hidden.
 * - Resumes with an immediate refresh when the page becomes visible again.
 * - Cleans up timer, listener, and in-flight AbortController on stop().
 */
export function startVisiblePolling({
  intervalMs = ADMIN_SERVER_HEALTH_POLL_MS,
  onPoll,
  doc = typeof document !== 'undefined' ? document : null,
  setIntervalFn = setInterval,
  clearIntervalFn = clearInterval,
}) {
  let disposed = false;
  let timerId = null;
  let activeController = null;

  const isVisible = () => !doc || doc.visibilityState === 'visible';

  const abortInFlight = () => {
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
  };

  const stopTimer = () => {
    if (timerId !== null) {
      clearIntervalFn(timerId);
      timerId = null;
    }
  };

  const runOnce = () => {
    if (disposed || !isVisible()) return;
    abortInFlight();
    const controller = new AbortController();
    activeController = controller;
    Promise.resolve(onPoll(controller.signal)).finally(() => {
      if (activeController === controller) {
        activeController = null;
      }
    });
  };

  const startTimer = () => {
    if (disposed || timerId !== null || !isVisible()) return;
    timerId = setIntervalFn(runOnce, intervalMs);
  };

  const handleVisibilityChange = () => {
    if (disposed) return;
    if (isVisible()) {
      runOnce();
      startTimer();
    } else {
      stopTimer();
      abortInFlight();
    }
  };

  if (doc && typeof doc.addEventListener === 'function') {
    doc.addEventListener('visibilitychange', handleVisibilityChange);
  }

  if (isVisible()) {
    runOnce();
    startTimer();
  }

  return () => {
    disposed = true;
    stopTimer();
    abortInFlight();
    if (doc && typeof doc.removeEventListener === 'function') {
      doc.removeEventListener('visibilitychange', handleVisibilityChange);
    }
  };
}
