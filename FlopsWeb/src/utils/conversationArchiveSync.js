/**
 * Account-scoped conversation archive sync engine (FlopsWeb).
 *
 * Minimal verifiable server-authoritative model (zero localStorage WAL / zero unsafe retry):
 * - SQLite on the server is the single source of truth; `PUT /api/user/conversation-archives/{id}`
 *   commits membership, monotonically advances persistent per-(user_id, conversation_id) `item_rev`
 *   (including same-state writes and surviving delete+recreate), and returns the post-commit
 *   snapshot in ONE `BEGIN IMMEDIATE` transaction.
 * - Non-optimistic writes: neither archive nor unarchive changes `archiveIds` (nor navigates)
 *   before authoritative server confirmation + 3-field receipt verification.
 * - Strict CAS capability state machine:
 *   - `'unknown'` (initial / SSE arrived before initial GET / initial GET held or failed):
 *     WRITES STRICTLY FORBIDDEN (ZERO unconditional PUTs).
 *   - `'gate_disabled'` (server deploy gate is `'draining'` or `'legacy_writer_detected'`):
 *     WRITES STRICTLY FORBIDDEN (fail-closed; mixed old/new writers are NOT safe).
 *   - `'supported'` (server explicitly confirmed `cas_supported: true` + `item_revs`):
 *     CONDITIONAL PUT ONLY (`expected_item_rev` always attached; `PUT 200` must pass 3-field
 *     `op_id + conversation_id + archived` receipt verification).
 *   - `'legacy_no_cas'` (confirmed pre-CAS old server via completed HTTP GET 200 without
 *     `cas_supported`/`item_revs`): explicitly flagged `legacyDegraded: true`, `casSupported: false`.
 *     Compatible degraded writes are permitted by default (`allowLegacyNoCasWrites: true`) with
 *     explicit acknowledgment that old servers cannot prevent delayed-PUT last-write-wins;
 *     unsafe retry stays disabled (`receipt_unsupported`).
 * - Honest unknown-outcome handling (timeout / disconnect / 5xx / receipt mismatch):
 *   - Marks item in-memory as `resultUnknown` (`unconfirmedIds`) and disables retry.
 *   - Offers strictly read-only `checkUnknownOp` (`GET ?op_id=...&include_item_revs=1`, 3-field
 *     receipt verification) and explicit `dismissUnknownOp` whose copy clearly warns that
 *     dismissing hides the notice only and does NOT cancel an earlier in-flight request.
 */

const UNSUPPORTED_STATUSES = new Set([404, 405, 501]);
const MAX_RECONFIRM_ATTEMPTS = 3;

export const DISMISS_UNKNOWN_WARNING =
  '已隐藏未知状态提示。注意：忽略不会取消先前发出的请求，旧操作仍可能在服务端稍后执行；请以刷新后的列表状态为准。';

let nextOpSeq = 0;

function makeOpId() {
  nextOpSeq += 1;
  if (typeof globalThis !== 'undefined' && globalThis.crypto && typeof globalThis.crypto.randomUUID === 'function') {
    return globalThis.crypto.randomUUID();
  }
  const rand = Math.random().toString(36).slice(2, 10);
  return `op_${Date.now()}_${nextOpSeq}_${rand}`;
}

export function isArchiveUnsupportedStatus(status) {
  return UNSUPPORTED_STATUSES.has(Number(status));
}

export function validArchiveFrame(frame) {
  if (!frame || typeof frame !== 'object') return false;
  if (!Array.isArray(frame.conversation_ids)) return false;
  if (!Number.isInteger(frame.seq) || frame.seq < 0) return false;
  if (frame.epoch !== undefined && (typeof frame.epoch !== 'string' || frame.epoch.trim().length === 0)) {
    return false;
  }
  return frame.conversation_ids.every((id) => typeof id === 'string' && id.trim().length > 0);
}

export function normalizeArchiveFrame(frame) {
  const seen = new Set();
  const ids = [];
  for (let i = 0; i < frame.conversation_ids.length; i += 1) {
    const id = frame.conversation_ids[i].trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    ids.push(id);
  }
  return {
    conversation_ids: ids,
    seq: frame.seq,
    epoch: frame.epoch,
  };
}

export function createArchiveHttpError(status, message, extra = null) {
  const err = new Error(message || `归档同步失败 (${status})`);
  err.status = status;
  if (extra && typeof extra === 'object') {
    Object.assign(err, extra);
  }
  return err;
}

function createAuthoritativeConflictError(archived, customMessage = '') {
  const err = new Error(
    customMessage ||
      (archived
        ? '服务端最新状态显示该对话当前未归档，已按服务端状态更新'
        : '服务端最新状态显示该对话当前仍为已归档，已按服务端状态更新'),
  );
  err.confirmationConflict = true;
  err.authoritativeConflict = true;
  return err;
}

function createUnknownOutcomeError(cause, opId, customMessage = '') {
  const isTimeout = cause?.name === 'TimeoutError';
  const err = new Error(
    customMessage ||
      (isTimeout
        ? '归档操作超时，结果暂不确定（服务端可能仍在处理）。已禁用直接重试，请点击「查询状态」核实；「忽略」仅隐藏提示，不会取消旧请求。'
        : '网络中断或服务端异常，操作结果暂不确定。已禁用直接重试，请点击「查询状态」核实；「忽略」仅隐藏提示，不会取消旧请求。'),
  );
  err.resultUnknown = true;
  err.confirmationPending = true;
  err.opId = opId;
  if (cause?.status) err.status = cause.status;
  if (cause) err.cause = cause;
  return err;
}

function createCapabilityUnknownError() {
  const err = new Error('正在确认服务端归档能力，暂不可写入，请稍后再试。');
  err.capabilityUnknown = true;
  return err;
}

function createCasGateBlockedError(mode, customMessage = '') {
  const msg =
    customMessage ||
    (mode === 'legacy_writer_detected'
      ? '服务端检测到未排空的旧写节点，已暂停归档写入以防并发覆盖，请待升级完成后再试。'
      : '服务端正在排空旧写节点，归档写入已暂时禁用以防并发覆盖，请待升级完成后再试。');
  const err = new Error(msg);
  err.casGateBlocked = true;
  err.casGateMode = mode || 'draining';
  return err;
}

function createLegacyWriteBlockedError() {
  const err = new Error('旧版服务端不支持归档条件版本校验（CAS），当前策略已禁止不安全写入。');
  err.legacyWriteBlocked = true;
  return err;
}

function createArchiveUnpinUnavailableError(customMessage = '') {
  const err = new Error(
    customMessage || '置顶同步服务暂不可用，未执行归档以避免状态不一致，请稍后重试。',
  );
  err.status = 503;
  err.archiveUnpinUnavailable = true;
  err.archivedCommitted = false;
  err.unpinned = false;
  return err;
}

function createArchiveUnpinFailedError(customMessage = '') {
  const err = new Error(
    customMessage || '对话已归档，但取消置顶同步失败，已同步最新归档状态，请稍后重试或手动取消置顶。',
  );
  err.status = 503;
  err.archiveUnpinFailed = true;
  err.archivedCommitted = true;
  err.unpinned = false;
  return err;
}

function isDefinitiveClientRejection(error) {
  const status = Number(error?.status);
  return status === 400 || status === 401 || status === 403 || status === 404 || status === 422;
}

function isPlainObject(v) {
  return Boolean(v && typeof v === 'object' && !Array.isArray(v));
}

function verifyAppliedReceipt(opStatus, expected) {
  if (!isPlainObject(opStatus)) return false;
  return (
    opStatus.status === 'applied' &&
    opStatus.op_id === expected.opId &&
    opStatus.conversation_id === expected.id &&
    opStatus.archived === expected.archived
  );
}

export function createConversationArchiveSync({
  request,
  onChange,
  onError,
  onPinFrame,
  allowLegacyNoCasWrites = true,
}) {
  let serverFrame = null;
  let supported = false;
  let unsupported = false;
  // 'unknown' | 'supported' | 'gate_disabled' | 'legacy_no_cas'
  let casCapability = 'unknown';
  let casGateMode = null;
  const itemRevs = new Map();
  const sseChangedIds = new Set();
  let pending = [];
  // Purely in-memory ambiguous timeout/disconnect/mismatch entries: Map<convId, { id, archived, opId, baseEpoch, baseSeq }>
  const unknownOps = new Map();
  let sending = false;
  let disposed = false;
  let rollbackGen = 0;
  let frameRevision = 0;
  let lastAcceptedMeta = { source: null, connectionId: null };
  let latestRead = 0;
  let latestRefreshRun = null;
  let rollbackConfirmMinReadId = 0;
  const seenConnectionIds = new Set();
  const abortController = typeof AbortController !== 'undefined' ? new AbortController() : null;

  const markDiffIdsDirty = (frameA, frameB) => {
    if (!frameA || !frameB) return;
    const setA = new Set(frameA.conversation_ids);
    const setB = new Set(frameB.conversation_ids);
    for (const id of setA) {
      if (!setB.has(id)) sseChangedIds.add(id);
    }
    for (const id of setB) {
      if (!setA.has(id)) sseChangedIds.add(id);
    }
  };

  const syncCapabilityFromHttpPayload = (raw, source, { clearSseChanges = true } = {}) => {
    if (!isPlainObject(raw)) return false;
    const prevCap = casCapability;
    const prevGate = casGateMode;

    const hasExplicitCasBool = typeof raw.cas_supported === 'boolean';
    const hasGateMode = typeof raw.cas_gate_mode === 'string' && raw.cas_gate_mode.trim().length > 0;
    const hasItemRevs = isPlainObject(raw.item_revs);

    if (
      raw.cas_supported === false ||
      raw.cas_gate_mode === 'draining' ||
      raw.cas_gate_mode === 'legacy_writer_detected'
    ) {
      casCapability = 'gate_disabled';
      casGateMode = hasGateMode ? raw.cas_gate_mode.trim() : 'draining';
      itemRevs.clear();
      sseChangedIds.clear();
    } else if (raw.cas_supported === true && hasItemRevs) {
      casCapability = 'supported';
      casGateMode = hasGateMode ? raw.cas_gate_mode.trim() : 'enforced';
      itemRevs.clear();
      if (clearSseChanges) sseChangedIds.clear();
      for (const [k, v] of Object.entries(raw.item_revs)) {
        const sid = String(k ?? '').trim();
        if (sid && Number.isInteger(v) && v >= 0) {
          itemRevs.set(sid, v);
        }
      }
    } else if (!hasExplicitCasBool && !hasGateMode && !hasItemRevs) {
      // Confirmed pre-CAS legacy archive response (exact 3-key {conversation_ids, epoch, seq}).
      if (casCapability === 'unknown') {
        if (source === 'get') {
          casCapability = 'legacy_no_cas';
          casGateMode = null;
        }
      } else if (casCapability === 'supported') {
        // A CAS-enabled session unexpectedly received a legacy response without cas_supported/item_revs:
        // fail closed to gate_disabled rather than silently downgrading to unconditional writes!
        casCapability = 'gate_disabled';
        casGateMode = 'legacy_writer_detected';
        itemRevs.clear();
      }
    }

    return casCapability !== prevCap || casGateMode !== prevGate;
  };

  const canWriteNow = () => {
    if (!supported) return false;
    if (casCapability === 'supported') return true;
    if (casCapability === 'legacy_no_cas' && allowLegacyNoCasWrites) return true;
    return false;
  };

  const emit = () => {
    if (disposed) return;
    const baseIds = supported && serverFrame ? [...serverFrame.conversation_ids] : [];
    const busyIds = new Set(pending.map((p) => p.id));
    const unconfirmedIds = new Set(unknownOps.keys());
    const pendingIds = new Set([...busyIds, ...unconfirmedIds]);
    const unknownDetails = {};
    for (const [id, entry] of unknownOps.entries()) {
      unknownDetails[id] = {
        id: entry.id,
        archived: entry.archived,
        opId: entry.opId,
      };
    }
    onChange?.({
      archiveIds: baseIds,
      archivedIds: new Set(baseIds),
      serverArchiveIds: [...baseIds],
      supported,
      unsupported,
      casCapability,
      casGateMode,
      casSupported: casCapability === 'supported',
      itemRevsSupported: casCapability === 'supported',
      legacyDegraded: casCapability === 'legacy_no_cas',
      canWrite: canWriteNow(),
      seq: serverFrame ? serverFrame.seq : -1,
      epoch: serverFrame?.epoch,
      busyIds,
      pendingIds,
      unconfirmedIds,
      unknownDetails,
    });
  };

  const scheduleReadOnlyUnknownChecks = () => {
    if (disposed || unknownOps.size === 0) return;
    const entries = [...unknownOps.values()];
    for (let i = 0; i < entries.length; i += 1) {
      const entry = entries[i];
      if (pending.some((p) => p.id === entry.id)) continue;
      void checkUnknownOp(entry.id, { silentOnNotFound: true }).catch(() => {});
    }
  };

  const accept = (
    rawFrame,
    { allowEpochChange = false, allowRollback = false, source = 'unknown', connectionId = null } = {},
  ) => {
    if (disposed || !validArchiveFrame(rawFrame)) return false;
    const frame = normalizeArchiveFrame(rawFrame);
    const previous = serverFrame;
    const isHttpSource = source === 'get' || source === 'put' || source === 'conflict';
    if (previous) {
      const sameEpoch = previous.epoch === frame.epoch;
      if (sameEpoch) {
        if (frame.seq === previous.seq) {
          if (isHttpSource) {
            const capChanged = syncCapabilityFromHttpPayload(rawFrame, source, { clearSseChanges: true });
            if (capChanged) emit();
          }
          return false;
        }
        if (frame.seq < previous.seq && !allowRollback) return false;
      } else if (!allowEpochChange) {
        return false;
      }
    }
    const isRollbackOrEpochSwitch = Boolean(
      previous && (previous.epoch !== frame.epoch || frame.seq < previous.seq),
    );
    if (isRollbackOrEpochSwitch) {
      rollbackGen += 1;
    }
    if (source === 'sse' && previous) {
      markDiffIdsDirty(previous, frame);
    } else if (isHttpSource) {
      syncCapabilityFromHttpPayload(rawFrame, source, { clearSseChanges: true });
    }
    serverFrame = frame;
    frameRevision += 1;
    lastAcceptedMeta = { source, connectionId };
    supported = true;
    unsupported = false;
    emit();
    if (source === 'sse' && unknownOps.size > 0) {
      scheduleReadOnlyUnknownChecks();
    }
    return true;
  };

  const shouldReconfirmAfterDiscard = (confirmTrigger) => {
    if (!confirmTrigger || !serverFrame) return false;
    if (confirmTrigger.epoch !== serverFrame.epoch) return true;
    if (confirmTrigger.seq < serverFrame.seq) {
      const sameSseConnProgressed =
        lastAcceptedMeta.source === 'sse' &&
        confirmTrigger.connectionId !== undefined &&
        confirmTrigger.connectionId !== null &&
        lastAcceptedMeta.connectionId === confirmTrigger.connectionId;
      return !sameSseConnProgressed;
    }
    return false;
  };

  const refreshInternal = ({
    silentOnError = false,
    confirmRollback = false,
    confirmTrigger = null,
    confirmAttempt = 0,
    opId = null,
    includeItemRevs = true,
  } = {}) => {
    if (disposed) return Promise.resolve({ status: 'aborted', frame: null, opStatus: null, error: null });
    const readId = ++latestRead;
    if (confirmRollback) {
      rollbackConfirmMinReadId = readId;
    }
    const startRollbackGen = rollbackGen;
    const startFrameRevision = frameRevision;

    const run = (async () => {
      try {
        const raw = await request(undefined, {
          signal: abortController?.signal,
          includeItemRevs,
          ...(opId ? { opId } : {}),
        });
        if (disposed) return { status: 'aborted', frame: null, opStatus: null, error: null };
        if (!validArchiveFrame(raw)) {
          const err = new Error('归档接口返回了无效数据，请重试。');
          if (!silentOnError) onError?.(err);
          return { status: 'failed', frame: null, opStatus: null, error: err };
        }
        const opStatus = isPlainObject(raw?.op_status) ? raw.op_status : null;
        const normalizedRaw = normalizeArchiveFrame(raw);
        const isLatestRead = readId === latestRead;
        const canConfirmRollback =
          rollbackConfirmMinReadId > 0 &&
          readId >= rollbackConfirmMinReadId &&
          isLatestRead;
        const frameAdvancedDuringRead = frameRevision !== startFrameRevision;

        if (!isLatestRead) {
          if (opId && opStatus) {
            return { status: 'superseded', frame: serverFrame, opStatus, error: null };
          }
          if (latestRefreshRun && latestRefreshRun !== run) {
            return await latestRefreshRun;
          }
          return { status: 'superseded', frame: serverFrame, opStatus, error: null };
        }

        if (frameAdvancedDuringRead) {
          if (canConfirmRollback) {
            rollbackConfirmMinReadId = 0;
          }
          if (
            confirmRollback &&
            confirmAttempt < MAX_RECONFIRM_ATTEMPTS &&
            shouldReconfirmAfterDiscard(confirmTrigger)
          ) {
            return await refreshInternal({
              silentOnError,
              confirmRollback: true,
              confirmTrigger,
              confirmAttempt: confirmAttempt + 1,
              opId,
              includeItemRevs,
            });
          }
          if (
            !confirmRollback &&
            startRollbackGen === rollbackGen &&
            serverFrame &&
            normalizedRaw.epoch === serverFrame.epoch &&
            normalizedRaw.seq > serverFrame.seq
          ) {
            accept(raw, { allowEpochChange: false, allowRollback: false, source: 'get' });
            return { status: 'applied', frame: serverFrame, opStatus, error: null };
          }
          if (
            serverFrame &&
            normalizedRaw.epoch === serverFrame.epoch &&
            normalizedRaw.seq === serverFrame.seq
          ) {
            const capChanged = syncCapabilityFromHttpPayload(raw, 'get', { clearSseChanges: true });
            if (capChanged) emit();
          } else if (
            serverFrame &&
            normalizedRaw.epoch === serverFrame.epoch &&
            normalizedRaw.seq < serverFrame.seq
          ) {
            // SSE moved ahead while initial GET was in flight: adopt server capability truthfully,
            // keep SSE-mutated IDs dirty so next write refreshes item_rev before conditional PUT.
            const capChanged = syncCapabilityFromHttpPayload(raw, 'get', { clearSseChanges: false });
            markDiffIdsDirty(normalizedRaw, serverFrame);
            if (capChanged) emit();
          } else if (
            raw.cas_supported === false ||
            raw.cas_gate_mode === 'draining' ||
            raw.cas_gate_mode === 'legacy_writer_detected'
          ) {
            const capChanged = syncCapabilityFromHttpPayload(raw, 'get', { clearSseChanges: false });
            if (capChanged) emit();
          }
          return { status: 'discarded', frame: serverFrame, opStatus, error: null };
        }

        if (canConfirmRollback) {
          rollbackConfirmMinReadId = 0;
        }
        const changedEpoch = Boolean(serverFrame && serverFrame.epoch !== normalizedRaw.epoch);
        if (startRollbackGen !== rollbackGen && !canConfirmRollback) {
          return { status: 'discarded', frame: serverFrame, opStatus, error: null };
        }
        const allowRollback = canConfirmRollback || (changedEpoch && isLatestRead);
        const allowEpochChange = !serverFrame || isLatestRead;
        const applied = accept(raw, {
          allowEpochChange,
          allowRollback,
          source: 'get',
        });
        return {
          status:
            applied ||
            (serverFrame && serverFrame.epoch === normalizedRaw.epoch && serverFrame.seq === normalizedRaw.seq)
              ? 'applied'
              : 'discarded',
          frame: serverFrame || normalizedRaw,
          opStatus,
          error: null,
        };
      } catch (error) {
        if (disposed) return { status: 'aborted', frame: null, opStatus: null, error };
        if (isArchiveUnsupportedStatus(error?.status)) {
          if (!supported) {
            unsupported = true;
            emit();
          }
          return { status: 'unsupported', frame: null, opStatus: null, error };
        }
        if (!silentOnError && error?.name !== 'AbortError') {
          onError?.(error);
        }
        return { status: 'failed', frame: null, opStatus: null, error };
      }
    })();

    latestRefreshRun = run;
    return run;
  };

  const refresh = async (opts = {}) => {
    const res = await refreshInternal(opts);
    if (res.status === 'failed') {
      throw res.error;
    }
    if (res.status === 'unsupported' || res.status === 'aborted') {
      return null;
    }
    if (!opts.opId && unknownOps.size > 0) {
      scheduleReadOnlyUnknownChecks();
    }
    return serverFrame;
  };

  const checkUnknownOp = async (id, { silentOnNotFound = false } = {}) => {
    const sid = String(id ?? '').trim();
    const entry = unknownOps.get(sid);
    if (!entry) {
      await refresh({ silentOnError: silentOnNotFound });
      return { status: 'none', frame: serverFrame };
    }
    const res = await refreshInternal({ silentOnError: silentOnNotFound, opId: entry.opId });
    if (disposed || res.status === 'aborted') {
      return { status: 'aborted', frame: null };
    }
    if (res.status === 'failed') {
      throw res.error;
    }
    const liveEntry = unknownOps.get(sid);
    if (!liveEntry || liveEntry.opId !== entry.opId) {
      return { status: 'settled', frame: serverFrame };
    }

    const opStatus = res.opStatus;
    if (isPlainObject(opStatus)) {
      if (opStatus.status === 'applied') {
        if (!verifyAppliedReceipt(opStatus, entry)) {
          if (!silentOnNotFound) {
            const mismatchErr = new Error(
              '服务端返回的操作回执与当前请求不匹配，结果仍不确定，请刷新核对列表；「忽略」仅隐藏提示，不会取消旧请求。',
            );
            mismatchErr.resultUnknown = true;
            mismatchErr.receiptMismatch = true;
            onError?.(mismatchErr);
          }
          return { status: 'mismatch', frame: serverFrame, opStatus };
        }
        unknownOps.delete(sid);
        emit();
        if (serverFrame && serverFrame.conversation_ids.includes(sid) !== entry.archived) {
          onError?.(createAuthoritativeConflictError(entry.archived));
        }
        return { status: 'applied', frame: serverFrame, opStatus };
      }
      if (opStatus.status === 'not_found' && opStatus.op_id === entry.opId) {
        if (!silentOnNotFound) {
          const infoErr = new Error(
            '服务端当前回执窗口内未查到该操作（可能未送达、仍在处理中，或已超过保留期被淘汰）。「忽略」仅隐藏提示，不会取消可能仍在执行的旧请求。',
          );
          infoErr.resultUnknown = true;
          infoErr.opNotFound = true;
          onError?.(infoErr);
        }
        return { status: 'not_found', frame: serverFrame, opStatus };
      }
    }

    if (!silentOnNotFound) {
      const infoErr = new Error(
        '旧版服务端不支持操作回执查询，已禁用重试；已刷新当前列表，「忽略」仅隐藏提示，不会取消可能仍在执行的旧请求。',
      );
      infoErr.resultUnknown = true;
      infoErr.receiptUnsupported = true;
      onError?.(infoErr);
    }
    return { status: 'receipt_unsupported', frame: serverFrame };
  };

  const receive = (rawFrame, options = {}) => {
    if (disposed || !validArchiveFrame(rawFrame)) return;
    const hasConnId = options && options.connectionId !== undefined && options.connectionId !== null;
    const connId = hasConnId ? options.connectionId : null;
    let isFirstValidOnConn = false;
    if (hasConnId) {
      if (!seenConnectionIds.has(connId)) {
        isFirstValidOnConn = true;
        if (seenConnectionIds.size >= 64) {
          const oldest = seenConnectionIds.values().next().value;
          seenConnectionIds.delete(oldest);
        }
        seenConnectionIds.add(connId);
      }
    }

    if (!serverFrame) {
      accept(rawFrame, { allowEpochChange: true, allowRollback: false, source: 'sse', connectionId: connId });
      return;
    }
    if (rawFrame.epoch !== serverFrame.epoch) {
      void refreshInternal({
        silentOnError: true,
        confirmRollback: true,
        confirmTrigger: { epoch: rawFrame.epoch, seq: rawFrame.seq, connectionId: connId },
      });
      return;
    }
    if (rawFrame.seq > serverFrame.seq) {
      accept(rawFrame, { allowEpochChange: false, allowRollback: false, source: 'sse', connectionId: connId });
      return;
    }
    if (rawFrame.seq < serverFrame.seq && isFirstValidOnConn) {
      void refreshInternal({
        silentOnError: true,
        confirmRollback: true,
        confirmTrigger: { epoch: rawFrame.epoch, seq: rawFrame.seq, connectionId: connId },
      });
    }
  };

  const rejectWriteCapability = () => {
    if (casCapability === 'unknown') return createCapabilityUnknownError();
    if (casCapability === 'gate_disabled') return createCasGateBlockedError(casGateMode);
    if (casCapability === 'legacy_no_cas' && !allowLegacyNoCasWrites) return createLegacyWriteBlockedError();
    return null;
  };

  const drain = async () => {
    if (sending || disposed) return;
    sending = true;
    try {
      while (pending.length > 0 && !disposed) {
        const current = pending[0];

        const capErrBefore = rejectWriteCapability();
        if (capErrBefore) {
          if (pending[0] === current) pending.shift();
          emit();
          onError?.(capErrBefore);
          current.reject(capErrBefore);
          continue;
        }

        // Refresh stale item_rev ONLY when SSE mutated this specific ID since our last HTTP GET/PUT.
        if (casCapability === 'supported' && sseChangedIds.has(current.id)) {
          const preSync = await refreshInternal({ silentOnError: true, includeItemRevs: true });
          if (disposed || preSync.status === 'aborted') break;
          if (preSync.status === 'failed') {
            if (pending[0] === current) pending.shift();
            emit();
            onError?.(preSync.error);
            current.reject(preSync.error);
            continue;
          }
          const capErrAfterPreSync = rejectWriteCapability();
          if (capErrAfterPreSync) {
            if (pending[0] === current) pending.shift();
            emit();
            onError?.(capErrAfterPreSync);
            current.reject(capErrAfterPreSync);
            continue;
          }
          if (serverFrame && serverFrame.conversation_ids.includes(current.id) === current.archived) {
            if (pending[0] === current) pending.shift();
            emit();
            current.resolve(serverFrame);
            continue;
          }
        }

        const writeCapability = casCapability;
        const expectedItemRev = writeCapability === 'supported' ? (itemRevs.get(current.id) ?? 0) : undefined;
        current.baseEpoch = serverFrame?.epoch;
        current.baseSeq = serverFrame ? serverFrame.seq : -1;
        const startReadId = latestRead;

        try {
          const raw = await request(
            {
              id: current.id,
              archived: current.archived,
              op_id: current.opId,
              ...(expectedItemRev !== undefined ? { expected_item_rev: expectedItemRev } : {}),
            },
            { signal: abortController?.signal },
          );
          if (disposed) break;
          if (!validArchiveFrame(raw)) {
            throw new Error('归档接口返回了无效数据，请重试。');
          }

          // Strict PUT 200 receipt verification:
          // - On CAS-enabled servers, `op_status` MUST exist and match op_id + conversation_id + archived.
          // - Even on legacy servers, if an `op_status` object is present, it MUST match all 3 fields.
          const hasReceiptObj = raw.op_status !== undefined && raw.op_status !== null;
          const requireReceipt = writeCapability === 'supported';
          const receiptValid = requireReceipt
            ? verifyAppliedReceipt(raw.op_status, current)
            : (!hasReceiptObj || verifyAppliedReceipt(raw.op_status, current));

          if (!receiptValid) {
            if (pending[0] === current) pending.shift();
            // Do not hide a newer server snapshot, but NEVER treat the PUT as confirmed!
            const rawFrame = normalizeArchiveFrame(raw);
            if (!serverFrame || (rawFrame.epoch === serverFrame.epoch && rawFrame.seq > serverFrame.seq)) {
              accept(raw, { allowEpochChange: !serverFrame, allowRollback: false, source: 'put' });
            }
            unknownOps.set(current.id, {
              id: current.id,
              archived: current.archived,
              opId: current.opId,
              baseEpoch: current.baseEpoch,
              baseSeq: current.baseSeq,
            });
            emit();
            const mismatchErr = createUnknownOutcomeError(
              null,
              current.opId,
              '服务端返回的归档回执与本次操作不匹配，结果暂不确定。已禁用直接重试，请点击「查询状态」核实；「忽略」仅隐藏提示，不会取消旧请求。',
            );
            mismatchErr.receiptMismatch = true;
            onError?.(mismatchErr);
            current.reject(mismatchErr);
            continue;
          }

          const putFrame = normalizeArchiveFrame(raw);
          let postPutOutcome = 'resolved'; // 'resolved' | 'unknown'
          let postPutUnknownErr = null;

          if (!serverFrame) {
            accept(raw, { allowEpochChange: true, allowRollback: false, source: 'put' });
          } else if (putFrame.epoch === serverFrame.epoch) {
            accept(raw, { allowEpochChange: false, allowRollback: false, source: 'put' });
          } else if (latestRead === startReadId) {
            accept(raw, { allowEpochChange: true, allowRollback: true, source: 'put' });
          } else {
            if (latestRefreshRun) {
              await latestRefreshRun;
              if (disposed) break;
            }
            if (serverFrame && serverFrame.epoch === '0' && putFrame.epoch !== '0') {
              accept(raw, { allowEpochChange: true, allowRollback: true, source: 'put' });
            } else if (serverFrame && putFrame.epoch === serverFrame.epoch) {
              accept(raw, { allowEpochChange: false, allowRollback: false, source: 'put' });
            } else {
              const followUp = await refreshInternal({
                silentOnError: true,
                confirmRollback: true,
                opId: current.opId,
                includeItemRevs: true,
              });
              if (disposed || followUp.status === 'aborted') break;
              if (followUp.status === 'failed') {
                postPutOutcome = 'unknown';
                postPutUnknownErr = followUp.error;
              } else if (
                followUp.status === 'applied' &&
                serverFrame &&
                (serverFrame.epoch === putFrame.epoch ||
                  verifyAppliedReceipt(followUp.opStatus, current))
              ) {
                postPutOutcome = 'resolved';
              } else {
                postPutOutcome = 'unknown';
              }
            }
          }

          if (pending[0] === current) pending.shift();

          if (postPutOutcome === 'unknown') {
            unknownOps.set(current.id, {
              id: current.id,
              archived: current.archived,
              opId: current.opId,
              baseEpoch: current.baseEpoch,
              baseSeq: current.baseSeq,
            });
            emit();
            const unknownErr = createUnknownOutcomeError(
              postPutUnknownErr,
              current.opId,
              '归档请求已返回，但并发对账未能确认最终版本，结果暂不确定。已禁用直接重试，请点击「查询状态」核实；「忽略」仅隐藏提示，不会取消旧请求。',
            );
            onError?.(unknownErr);
            current.reject(unknownErr);
            continue;
          }

          unknownOps.delete(current.id);
          emit();

          if (isPlainObject(raw.pins)) {
            onPinFrame?.(raw.pins);
          }

          if (serverFrame && serverFrame.conversation_ids.includes(current.id) === current.archived) {
            const resolvedResult =
              typeof raw.unpinned === 'boolean' || isPlainObject(raw.pins)
                ? {
                    ...serverFrame,
                    ...(typeof raw.unpinned === 'boolean' ? { unpinned: raw.unpinned } : {}),
                    ...(isPlainObject(raw.pins) ? { pins: raw.pins } : {}),
                  }
                : serverFrame;
            current.resolve(resolvedResult);
          } else {
            const conflictErr = createAuthoritativeConflictError(current.archived);
            onError?.(conflictErr);
            current.reject(conflictErr);
          }
        } catch (error) {
          if (disposed) break;
          if (pending[0] === current) pending.shift();

          if (Number(error?.status) === 503 && error?.casGateMode) {
            // Server deployment gate explicitly rejected the conditional PUT BEFORE mutating!
            casCapability = 'gate_disabled';
            casGateMode = error.casGateMode;
            itemRevs.clear();
            emit();
            const gateErr = createCasGateBlockedError(error.casGateMode, error.casGateMessage || '');
            gateErr.status = 503;
            onError?.(gateErr);
            current.reject(gateErr);
          } else if (Number(error?.status) === 503 && error?.archiveErrorCode === 'archive_unpin_unavailable') {
            // Definitive pre-commit rejection: neither SQLite archive nor Redis unpin occurred.
            emit();
            const unavailableErr = createArchiveUnpinUnavailableError(error.archiveErrorMessage || '');
            onError?.(unavailableErr);
            current.reject(unavailableErr);
          } else if (Number(error?.status) === 503 && error?.archiveErrorCode === 'archive_unpin_failed') {
            // SQLite archive committed, Redis unpin failed: apply authoritative archive snapshot
            // truthfully and reject with explicit unpin failure (never falsely show success).
            if (error?.archiveSnapshot && validArchiveFrame(error.archiveSnapshot)) {
              accept(error.archiveSnapshot, {
                allowEpochChange: true,
                allowRollback: false,
                source: 'conflict',
              });
            } else {
              emit();
              void refreshInternal({ silentOnError: true, includeItemRevs: true });
            }
            const unpinFailedErr = createArchiveUnpinFailedError(error.archiveErrorMessage || '');
            onError?.(unpinFailedErr);
            current.reject(unpinFailedErr);
          } else if (Number(error?.status) === 409) {
            if (error?.conflictSnapshot && validArchiveFrame(error.conflictSnapshot)) {
              accept(error.conflictSnapshot, {
                allowEpochChange: true,
                allowRollback: false,
                source: 'conflict',
              });
            } else {
              emit();
              void refreshInternal({ silentOnError: true, includeItemRevs: true });
            }
            const conflictErr = createAuthoritativeConflictError(
              current.archived,
              error?.conflictMessage || '该对话归档状态已在服务端更新，已同步最新状态，请确认后再操作',
            );
            conflictErr.status = 409;
            conflictErr.itemRevConflict = true;
            onError?.(conflictErr);
            current.reject(conflictErr);
          } else if (isDefinitiveClientRejection(error)) {
            emit();
            onError?.(error);
            current.reject(error);
          } else if (error?.name === 'AbortError' && abortController?.signal?.aborted) {
            const dispErr = new Error('归档会话已切换');
            dispErr.disposed = true;
            current.reject(dispErr);
          } else {
            unknownOps.set(current.id, {
              id: current.id,
              archived: current.archived,
              opId: current.opId,
              baseEpoch: current.baseEpoch,
              baseSeq: current.baseSeq,
            });
            emit();
            const unknownErr = createUnknownOutcomeError(error, current.opId);
            onError?.(unknownErr);
            current.reject(unknownErr);
          }
        }
      }
    } finally {
      sending = false;
      if (pending.length > 0 && !disposed) {
        void drain();
      }
    }
  };

  return {
    start() {
      return refresh({ silentOnError: true, includeItemRevs: true }).catch(() => null);
    },
    refresh,
    receive,
    setArchived(id, archived) {
      const sid = String(id ?? '').trim();
      if (disposed) {
        const err = new Error('归档会话已切换');
        err.disposed = true;
        return Promise.reject(err);
      }
      if (!sid) {
        return Promise.reject(new Error('无效的对话 ID'));
      }
      if (!supported) {
        const err = new Error('当前服务端暂不支持跨设备归档');
        err.archiveUnsupported = true;
        return Promise.reject(err);
      }
      if (unknownOps.has(sid)) {
        const err = new Error(
          '该对话上次操作结果未知，已禁用直接重试。请先点击「查询状态」核实，或核对当前列表后点击「忽略」（忽略不会取消旧请求）。',
        );
        err.resultUnknown = true;
        err.retryBlocked = true;
        onError?.(err);
        return Promise.reject(err);
      }
      const capErr = rejectWriteCapability();
      if (capErr) {
        onError?.(capErr);
        return Promise.reject(capErr);
      }
      const desired = Boolean(archived);
      const opId = makeOpId();

      return new Promise((resolve, reject) => {
        pending.push({
          id: sid,
          archived: desired,
          opId,
          baseEpoch: serverFrame?.epoch,
          baseSeq: serverFrame ? serverFrame.seq : -1,
          resolve,
          reject,
        });
        emit();
        void drain();
      });
    },
    checkUnknownOp,
    dismissUnknownOp(id) {
      const sid = String(id ?? '').trim();
      if (!sid || !unknownOps.has(sid)) return { dismissed: false, warning: '' };
      unknownOps.delete(sid);
      emit();
      return { dismissed: true, warning: DISMISS_UNKNOWN_WARNING };
    },
    clearConversation(id) {
      const sid = String(id ?? '').trim();
      if (!sid) return;
      itemRevs.delete(sid);
      sseChangedIds.delete(sid);
      if (unknownOps.delete(sid)) {
        emit();
      }
    },
    dispose() {
      disposed = true;
      rollbackGen += 1;
      try {
        abortController?.abort();
      } catch {
        /* ignore */
      }
      const dropped = pending;
      pending = [];
      unknownOps.clear();
      itemRevs.clear();
      sseChangedIds.clear();
      for (let i = 0; i < dropped.length; i += 1) {
        const err = new Error('归档会话已切换');
        err.disposed = true;
        dropped[i].reject(err);
      }
    },
  };
}
