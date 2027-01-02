import test from 'node:test';
import assert from 'node:assert/strict';
import {
  createArchiveHttpError,
  createConversationArchiveSync,
  validArchiveFrame,
} from './conversationArchiveSync.js';

const frame = (ids, seq, epoch = 'epoch-1', extra = {}) => ({
  conversation_ids: ids,
  seq,
  epoch,
  ...extra,
});

const casFrame = (ids, seq, epoch = 'epoch-1', itemRevs = {}, extra = {}) => ({
  conversation_ids: ids,
  seq,
  epoch,
  cas_supported: true,
  cas_gate_mode: 'enforced',
  item_revs: itemRevs,
  ...extra,
});

const appliedReceipt = (change, seq, epoch = 'epoch-1') => ({
  op_id: change.op_id,
  status: 'applied',
  conversation_id: change.id,
  archived: change.archived,
  epoch,
  seq,
  replayed: false,
});

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeClient(requestImpl, opts = {}) {
  const states = [];
  const errors = [];
  const sync = createConversationArchiveSync({
    request: requestImpl,
    onChange: (state) => states.push(state),
    onError: (err) => errors.push(err),
    ...opts,
  });
  return { sync, states, errors, last: () => states[states.length - 1] };
}

test('validArchiveFrame validates frame shape and rejects malformed frames', () => {
  assert.equal(validArchiveFrame({ conversation_ids: ['a'], seq: 0, epoch: '0' }), true);
  assert.equal(validArchiveFrame({ conversation_ids: ['a'], seq: 2 }), true);
  assert.equal(validArchiveFrame(null), false);
  assert.equal(validArchiveFrame({ conversation_ids: 'a', seq: 1 }), false);
  assert.equal(validArchiveFrame({ conversation_ids: [''], seq: 1 }), false);
  assert.equal(validArchiveFrame({ conversation_ids: ['a'], seq: -1 }), false);
  assert.equal(validArchiveFrame({ conversation_ids: ['a'], seq: 1, epoch: '' }), false);
});

test('Option A Non-optimistic invariant: archive and unarchive NEVER change archiveIds before authoritative PUT 200 OK', async () => {
  const unarchDeferred = deferred();
  const archDeferred = deferred();
  let reads = 0;
  let putOps = [];
  const c = makeClient((change) => {
    if (!change) {
      reads += 1;
      return Promise.resolve(frame(['c-hidden'], 5, 'e1'));
    }
    putOps.push(change);
    return change.archived ? archDeferred.promise : unarchDeferred.promise;
  });

  await c.sync.start();
  assert.deepEqual(c.last().archiveIds, ['c-hidden']);

  // 1. Unarchive: stays hidden in archiveIds across every emit BEFORE PUT resolves!
  const beforeUnarch = c.states.length;
  const pUnarch = c.sync.setArchived('c-hidden', false);
  assert.equal(putOps.length, 1);
  assert.ok(typeof putOps[0].op_id === 'string' && putOps[0].op_id.length > 0, 'PUT sends op_id');
  assert.ok(c.last().busyIds.has('c-hidden'));
  assert.deepEqual(c.last().archiveIds, ['c-hidden'], 'unarchive MUST NOT expose before PUT 200');
  assert.ok(c.states.slice(beforeUnarch).every((s) => s.archiveIds.includes('c-hidden')));

  unarchDeferred.resolve(frame([], 6, 'e1', {
    op_status: { op_id: putOps[0].op_id, status: 'applied', conversation_id: 'c-hidden', archived: false, epoch: 'e1', seq: 6, replayed: false },
  }));
  await pUnarch;
  assert.deepEqual(c.last().archiveIds, []);
  assert.equal(c.last().busyIds.size, 0);

  // 2. Archive: stays out of archiveIds BEFORE PUT resolves!
  const pArch = c.sync.setArchived('c-active', true);
  assert.deepEqual(c.last().archiveIds, [], 'archive MUST NOT change list before PUT 200');
  assert.ok(c.last().busyIds.has('c-active'));

  archDeferred.resolve(frame(['c-active'], 7, 'e1', {
    op_status: { op_id: putOps[1].op_id, status: 'applied', conversation_id: 'c-active', archived: true, epoch: 'e1', seq: 7, replayed: false },
  }));
  await pArch;
  assert.deepEqual(c.last().archiveIds, ['c-active']);
  assert.equal(c.last().busyIds.size, 0);
  assert.equal(reads, 1, 'single-tx PUT 200 adopts directly with ZERO extra confirm GET');
});

test('First archive transitions epoch 0 -> uuid directly AND resolves 0/0 concurrent GET race without false conflict, distinguishing success / conflict / unknown', async () => {
  // 1. Direct 0/0 -> uuid-epoch-1 without concurrent GET
  let getCalls = 0;
  const c = makeClient((change) => {
    if (!change) {
      getCalls += 1;
      return Promise.resolve(casFrame([], 0, '0', {}));
    }
    return Promise.resolve(casFrame(['c1'], 1, 'uuid-epoch-1', { c1: 1 }, {
      item_rev: 1,
      op_status: appliedReceipt(change, 1, 'uuid-epoch-1'),
    }));
  });
  await c.sync.start();
  await c.sync.setArchived('c1', true);
  assert.equal(c.last().epoch, 'uuid-epoch-1');
  assert.equal(c.last().seq, 1);
  assert.deepEqual(c.last().archiveIds, ['c1']);
  assert.equal(getCalls, 1);

  // 2. Concurrent GET returning stale 0/0 while first-archive PUT returns new_epoch/1 -> MUST SUCCEED (NOT false conflict!)
  const putDef = deferred();
  const concGetDef = deferred();
  let r2 = 0;
  let lastChange2 = null;
  const cRace = makeClient((change) => {
    if (!change) {
      r2 += 1;
      if (r2 === 1) return Promise.resolve(casFrame([], 0, '0', {}));
      return concGetDef.promise;
    }
    lastChange2 = change;
    return putDef.promise;
  });
  await cRace.sync.start();
  assert.equal(cRace.last().epoch, '0');

  const pFirst = cRace.sync.setArchived('c1', true);
  // Start concurrent GET while PUT is in flight -> returns stale 0/0!
  const pConcGet = cRace.sync.refresh({ silentOnError: true });
  concGetDef.resolve(casFrame([], 0, '0', {}));
  putDef.resolve(casFrame(['c1'], 1, 'uuid-epoch-2', { c1: 1 }, {
    item_rev: 1,
    op_status: appliedReceipt(lastChange2, 1, 'uuid-epoch-2'),
  }));
  await pConcGet;
  await pFirst;
  assert.equal(cRace.last().epoch, 'uuid-epoch-2', '0/0 concurrent GET MUST NOT cause false conflict on successful PUT');
  assert.equal(cRace.last().seq, 1);
  assert.deepEqual(cRace.last().archiveIds, ['c1']);
  assert.equal(cRace.last().unconfirmedIds.size, 0);

  // 3. Genuine non-0/0 epoch race: follow-up GET distinguishes Success vs Conflict vs Unknown!
  for (const scenario of ['success', 'conflict', 'unknown-503', 'unknown-foreign']) {
    const pD = deferred();
    const gD = deferred();
    let reads = 0;
    let lastChange = null;
    const cs = makeClient((change) => {
      if (!change) {
        reads += 1;
        if (reads === 1) return Promise.resolve(casFrame([], 5, 'e1', {}));
        if (reads === 2) return gD.promise;
        if (scenario === 'success') {
          return Promise.resolve(casFrame(['c1'], 2, 'e2', { c1: 1 }, {
            op_status: appliedReceipt(lastChange, 2, 'e2'),
          }));
        }
        if (scenario === 'conflict') {
          return Promise.resolve(casFrame([], 3, 'e2', { c1: 2 }, {
            op_status: appliedReceipt(lastChange, 2, 'e2'),
          }));
        }
        if (scenario === 'unknown-503') {
          return Promise.reject(createArchiveHttpError(503, 'Service Unavailable'));
        }
        return Promise.resolve(casFrame([], 0, 'e4', {}, {
          op_status: { op_id: lastChange.op_id, status: 'not_found' },
        }));
      }
      lastChange = change;
      return pD.promise;
    });
    await cs.sync.start();
    const pW = cs.sync.setArchived('c1', true);
    const pG = cs.sync.refresh({ silentOnError: true });
    gD.resolve(casFrame([], 1, 'e3', {}));
    pD.resolve(casFrame(['c1'], 2, 'e2', { c1: 1 }, {
      op_status: appliedReceipt(lastChange, 2, 'e2'),
    }));
    await pG;
    if (scenario === 'success') {
      await pW;
      assert.deepEqual(cs.last().archiveIds, ['c1']);
      assert.equal(cs.last().unconfirmedIds.size, 0);
    } else if (scenario === 'conflict') {
      await assert.rejects(() => pW, (e) => e.authoritativeConflict === true);
      assert.deepEqual(cs.last().archiveIds, []);
      assert.equal(cs.last().unconfirmedIds.size, 0);
    } else {
      await assert.rejects(() => pW, (e) => e.resultUnknown === true && !e.authoritativeConflict);
      assert.ok(cs.last().unconfirmedIds.has('c1'));
    }
    cs.sync.dispose();
  }
});

test('SSE out-of-order, connectionId binding, malformed frame guard, and stale confirm-GET revision fencing', async () => {
  const get1 = deferred();
  const get2 = deferred();
  let getCount = 0;
  const c = makeClient((change) => {
    if (!change) {
      getCount += 1;
      if (getCount === 1) return Promise.resolve(frame(['a', 'b'], 5, 'e1'));
      if (getCount === 2) return get1.promise;
      return get2.promise;
    }
    return Promise.resolve(frame(['a', 'b'], 5, 'e1'));
  });

  await c.sync.start();
  assert.equal(c.last().seq, 5);

  // Malformed frame on conn-1 MUST NOT consume conn-1's first-valid-frame marker.
  c.sync.receive({ conversation_ids: 'bad', seq: 1 }, { connectionId: 'conn-1' });
  assert.equal(getCount, 1);

  // Delayed first valid frame seq=4 on conn-1 triggers ONE confirm GET (never rolls back directly).
  c.sync.receive(frame(['a'], 4, 'e1'), { connectionId: 'conn-1' });
  assert.equal(getCount, 2);
  assert.equal(c.last().seq, 5, 'delayed SSE seq=4 does NOT roll back directly');

  // Duplicate stale frame on same conn-1 is ignored (no extra GET).
  c.sync.receive(frame(['a'], 4, 'e1'), { connectionId: 'conn-1' });
  assert.equal(getCount, 2);

  // Normal SSE seq=6 arrives while confirm GET is in flight!
  c.sync.receive(frame(['a', 'b', 'c'], 6, 'e1'), { connectionId: 'conn-1' });
  assert.equal(c.last().seq, 6);
  assert.deepEqual(c.last().archiveIds, ['a', 'b', 'c']);

  // Now the earlier confirm GET returns stale seq=5 -> MUST be discarded, NEVER roll back seq=6!
  get1.resolve(frame(['a', 'b'], 5, 'e1'));
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(c.last().seq, 6, 'stale confirm GET seq=5 MUST NOT roll back SSE seq=6');
  assert.deepEqual(c.last().archiveIds, ['a', 'b', 'c']);

  // Real epoch change from SSE triggers confirm GET and adopts new epoch!
  c.sync.receive(frame([], 1, 'e2'), { connectionId: 'conn-2' });
  assert.equal(getCount, 3);
  get2.resolve(frame(['x'], 2, 'e2'));
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(c.last().epoch, 'e2');
  assert.equal(c.last().seq, 2);
  assert.deepEqual(c.last().archiveIds, ['x']);
});

test('Cross-device conflict: same-epoch SSE seq=7 negates in-flight PUT seq=6 -> rejects with non-speculative authoritativeConflict', async () => {
  const putDef = deferred();
  const c = makeClient((change) => {
    if (!change) return Promise.resolve(frame(['target'], 5, 'e1'));
    return putDef.promise;
  });
  await c.sync.start();

  const p = c.sync.setArchived('target', false);
  // While PUT is in flight, SSE delivers higher seq=7 where target is STILL archived!
  c.sync.receive(frame(['target'], 7, 'e1'), { connectionId: 'conn-1' });
  assert.equal(c.last().seq, 7);

  // PUT returns its earlier committed seq=6 [] -> MUST NOT roll back seq=7, rejects as authoritativeConflict!
  putDef.resolve(frame([], 6, 'e1'));
  await assert.rejects(
    () => p,
    (err) =>
      err.authoritativeConflict === true &&
      err.message.includes('服务端') &&
      !err.message.includes('其他设备'),
  );
  assert.equal(c.last().seq, 7);
  assert.deepEqual(c.last().archiveIds, ['target']);
  assert.equal(c.last().unconfirmedIds.size, 0);
});

test('Honest unknown outcome: removes unsafe retry, blocks setArchived while unknown, verifies 3-field receipt (op_id+conversation_id+archived), handles 409 item_rev conflict, and disables retry on old server', async () => {
  let putCalls = [];
  let getOpIds = [];
  let serverIds = ['target'];
  let serverSeq = 5;
  let serverItemRevs = { target: 1 };
  const appliedOps = new Map();
  let nextPutMode = 'timeout';
  let corruptReceiptMode = null;

  const c = makeClient((change, opts = {}) => {
    if (!change) {
      if (opts.opId) getOpIds.push(opts.opId);
      const snap = casFrame([...serverIds], serverSeq, 'e1', { ...serverItemRevs });
      if (opts.opId) {
        if (corruptReceiptMode === 'wrong-conv') {
          snap.op_status = { op_id: opts.opId, status: 'applied', conversation_id: 'other-id', archived: false, epoch: 'e1', seq: 6 };
        } else if (corruptReceiptMode === 'wrong-dir') {
          snap.op_status = { op_id: opts.opId, status: 'applied', conversation_id: 'target', archived: true, epoch: 'e1', seq: 6 };
        } else {
          const rec = appliedOps.get(opts.opId);
          snap.op_status = rec
            ? { op_id: opts.opId, status: 'applied', ...rec }
            : { op_id: opts.opId, status: 'not_found' };
        }
      }
      return Promise.resolve(snap);
    }
    putCalls.push(change);
    if (nextPutMode === 'timeout') {
      const err = new Error('Timeout');
      err.name = 'TimeoutError';
      return Promise.reject(err);
    }
    if (nextPutMode === '409') {
      return Promise.reject(
        createArchiveHttpError(409, 'Conflict', {
          conflictMessage: '该对话归档状态已在服务端更新，已同步最新状态，请确认后再操作',
          conflictSnapshot: casFrame(['target'], 9, 'e1', { target: 4 }),
        }),
      );
    }
    if (change.archived) {
      if (!serverIds.includes(change.id)) { serverIds = [change.id, ...serverIds]; serverSeq += 1; }
    } else if (serverIds.includes(change.id)) {
      serverIds = serverIds.filter((x) => x !== change.id); serverSeq += 1;
    }
    serverItemRevs[change.id] = (serverItemRevs[change.id] || 0) + 1;
    const rec = { conversation_id: change.id, archived: change.archived, epoch: 'e1', seq: serverSeq };
    if (change.op_id) appliedOps.set(change.op_id, rec);
    return Promise.resolve(casFrame([...serverIds], serverSeq, 'e1', { ...serverItemRevs }, {
      item_rev: serverItemRevs[change.id],
      op_status: { op_id: change.op_id, status: 'applied', ...rec, replayed: false },
    }));
  });

  await c.sync.start();
  assert.equal(typeof c.sync.retryUnknownOp, 'undefined', 'unsafe retryUnknownOp MUST be removed');

  // Step 1: Unarchive times out -> sends expected_item_rev=1, marks resultUnknown, ZERO auto-retry!
  let timeoutErr = null;
  await c.sync.setArchived('target', false).catch((e) => { timeoutErr = e; });
  assert.ok(timeoutErr && timeoutErr.resultUnknown === true && timeoutErr.opId);
  const op1 = timeoutErr.opId;
  assert.equal(putCalls.length, 1);
  assert.equal(putCalls[0].expected_item_rev, 1, 'PUT includes per-conversation expected_item_rev');
  assert.deepEqual(c.last().archiveIds, ['target']);
  assert.ok(c.last().unconfirmedIds.has('target'));

  // Calling setArchived while unknown MUST be blocked (no blind retry!)
  await assert.rejects(
    () => c.sync.setArchived('target', false),
    (e) => e.resultUnknown === true && e.retryBlocked === true,
  );
  assert.equal(putCalls.length, 1, 'blocked retry sends ZERO PUTs');

  // Step 2: Read-only GET ?op_id=op1 returns not_found -> stays honestly unknown!
  const check1 = await c.sync.checkUnknownOp('target');
  assert.equal(check1.status, 'not_found');
  assert.equal(getOpIds[getOpIds.length - 1], op1);
  assert.ok(c.last().unconfirmedIds.has('target'));

  // Step 3: Mismatched receipt (wrong conversation_id or wrong archived direction) MUST be rejected!
  corruptReceiptMode = 'wrong-conv';
  const chkBadConv = await c.sync.checkUnknownOp('target');
  assert.equal(chkBadConv.status, 'mismatch');
  assert.ok(c.last().unconfirmedIds.has('target'), 'wrong conversation_id receipt MUST NOT clear unknown');

  corruptReceiptMode = 'wrong-dir';
  const chkBadDir = await c.sync.checkUnknownOp('target');
  assert.equal(chkBadDir.status, 'mismatch');
  assert.ok(c.last().unconfirmedIds.has('target'), 'wrong archived direction receipt MUST NOT clear unknown');

  // Step 4: Valid 3-field receipt via delayed SSE commit auto-resolves cleanly!
  corruptReceiptMode = null;
  serverIds = [];
  serverSeq = 6;
  serverItemRevs.target = 2;
  appliedOps.set(op1, { conversation_id: 'target', archived: false, epoch: 'e1', seq: 6 });
  c.sync.receive(frame([], 6, 'e1'), { connectionId: 'conn-1' });
  await new Promise((r) => setTimeout(r, 15));
  assert.deepEqual(c.last().archiveIds, []);
  assert.equal(c.last().unconfirmedIds.size, 0);
  assert.equal(putCalls.length, 1);

  // Step 5: HTTP 409 item_rev conflict syncs authoritative conflictSnapshot & rejects cleanly (NOT unknown)!
  nextPutMode = '409';
  await assert.rejects(
    () => c.sync.setArchived('target', true),
    (e) => e.authoritativeConflict === true && e.itemRevConflict === true && e.status === 409,
  );
  assert.deepEqual(c.last().archiveIds, ['target'], '409 conflict adopted authoritative snapshot');
  assert.equal(c.last().seq, 9);
  assert.equal(c.last().unconfirmedIds.size, 0);
});

test('Old server compatibility (404/405/501 degrade + no op_status dismiss escape), 422 definitive rejection, and dispose isolation', async () => {
  // 1. Old server returning 404 degrades silently, upgrades if SSE arrives.
  const cOld = makeClient(() => Promise.reject(createArchiveHttpError(404, 'Not Found')));
  await cOld.sync.start();
  assert.equal(cOld.last().unsupported, true);
  assert.equal(cOld.last().supported, false);
  cOld.sync.receive(frame(['a'], 1, 'e1'), { connectionId: 'c1' });
  assert.equal(cOld.last().supported, true);
  assert.deepEqual(cOld.last().archiveIds, ['a']);

  // 2. Old server without op_status: timeout -> checkUnknownOp stays unknown if unchanged -> dismissUnknownOp clears!
  let failPut = true;
  const cNoOpStatus = makeClient((change) => {
    if (!change) return Promise.resolve(frame(['target'], 5, 'e1'));
    if (failPut) return Promise.reject(createArchiveHttpError(503, 'Unavailable'));
    return Promise.reject(createArchiveHttpError(422, 'Invalid'));
  });
  await cNoOpStatus.sync.start();
  await assert.rejects(() => cNoOpStatus.sync.setArchived('target', false), (e) => e.resultUnknown === true);
  assert.ok(cNoOpStatus.last().unconfirmedIds.has('target'));

  const chk = await cNoOpStatus.sync.checkUnknownOp('target');
  assert.equal(chk.status, 'receipt_unsupported');
  assert.ok(cNoOpStatus.last().unconfirmedIds.has('target'));

  // Definitive 422 on another ID does NOT enter unknownOps!
  failPut = false;
  await assert.rejects(() => cNoOpStatus.sync.setArchived('other', true), (e) => e.status === 422);
  assert.equal(cNoOpStatus.last().unconfirmedIds.has('other'), false);
  assert.ok(cNoOpStatus.last().unconfirmedIds.has('target'), '422 on other ID preserves existing unknown');

  // Explicit user dismiss clears unknown AND returns honest non-cancellation warning!
  const dismissRes = cNoOpStatus.sync.dismissUnknownOp('target');
  assert.equal(dismissRes.dismissed, true);
  assert.ok(dismissRes.warning.includes('不会取消') && dismissRes.warning.includes('仍可能'));
  assert.equal(cNoOpStatus.last().unconfirmedIds.size, 0);

  // 3. Dispose aborts in-flight requests and drops delayed responses.
  let seenSignal = null;
  const delayed = deferred();
  const cDisp = makeClient((change, opts) => {
    seenSignal = opts?.signal || null;
    if (!change) return delayed.promise;
    return delayed.promise;
  });
  const startP = cDisp.sync.start();
  cDisp.sync.dispose();
  assert.equal(seenSignal?.aborted, true);
  delayed.resolve(frame(['leak'], 99, 'e1'));
  await startP;
  assert.equal(cDisp.states.length, 0, 'disposed sync never emits delayed frames');
});

test('Counterexample 3: SSE-before-GET / held initial GET forbids writes (0 PUTs); draining/legacy_writer_detected blocks writes; confirmed legacy server exposes legacyDegraded & respects strict policy', async () => {
  // 3A. Initial GET held while SSE arrives first -> casCapability stays 'unknown' -> setArchived MUST reject with 0 PUTs!
  const initGetDef = deferred();
  const putCalls = [];
  const c = makeClient((change) => {
    if (!change) return initGetDef.promise;
    putCalls.push(change);
    return Promise.resolve(casFrame(['c1'], 6, 'e1', { c1: 2 }, {
      item_rev: 2,
      op_status: appliedReceipt(change, 6, 'e1'),
    }));
  });
  const startP = c.sync.start();
  c.sync.receive(frame([], 5, 'e1'), { connectionId: 'conn-1' });
  assert.equal(c.last().supported, true);
  assert.equal(c.last().casCapability, 'unknown');
  assert.equal(c.last().canWrite, false);

  await assert.rejects(() => c.sync.setArchived('c1', true), (e) => e.capabilityUnknown === true);
  assert.equal(putCalls.length, 0, 'SSE-before-GET MUST NOT send unconditional PUT');

  // Once initial GET resolves with cas_supported=true + item_revs (same seq=5 as SSE!), capability upgrades & conditional PUT works!
  initGetDef.resolve(casFrame([], 5, 'e1', { c1: 1 }));
  await startP;
  assert.equal(c.last().casCapability, 'supported');
  assert.equal(c.last().casSupported, true);
  assert.equal(c.last().canWrite, true);

  await c.sync.setArchived('c1', true);
  assert.equal(putCalls.length, 1);
  assert.equal(putCalls[0].expected_item_rev, 1, 'conditional PUT carries expected_item_rev after GET confirmed CAS');

  // 3B. Server in draining / legacy_writer_detected mode -> gate_disabled -> ZERO PUTs!
  const drainPuts = [];
  const cDrain = makeClient((change) => {
    if (!change) {
      return Promise.resolve(frame([], 5, 'e1', { cas_supported: false, cas_gate_mode: 'draining' }));
    }
    drainPuts.push(change);
    return Promise.resolve(frame(['c1'], 6, 'e1'));
  });
  await cDrain.sync.start();
  assert.equal(cDrain.last().casCapability, 'gate_disabled');
  assert.equal(cDrain.last().casGateMode, 'draining');
  assert.equal(cDrain.last().canWrite, false);
  await assert.rejects(() => cDrain.sync.setArchived('c1', true), (e) => e.casGateBlocked === true);
  assert.equal(drainPuts.length, 0);

  // 3C. Confirmed old pre-CAS server exposes legacyDegraded=true, casSupported=false, and obeys allowLegacyNoCasWrites=false!
  const legacyPuts = [];
  const cStrictLegacy = makeClient((change) => {
    if (!change) return Promise.resolve(frame([], 5, 'e1'));
    legacyPuts.push(change);
    return Promise.resolve(frame(['c1'], 6, 'e1'));
  }, { allowLegacyNoCasWrites: false });
  await cStrictLegacy.sync.start();
  assert.equal(cStrictLegacy.last().casCapability, 'legacy_no_cas');
  assert.equal(cStrictLegacy.last().casSupported, false);
  assert.equal(cStrictLegacy.last().legacyDegraded, true);
  assert.equal(cStrictLegacy.last().canWrite, false);
  await assert.rejects(() => cStrictLegacy.sync.setArchived('c1', true), (e) => e.legacyWriteBlocked === true);
  assert.equal(legacyPuts.length, 0);
});

test('Counterexample 4: PUT 200 MUST verify op_id + conversation_id + archived direction (rejects mismatch/missing as resultUnknown) and dismiss warns old op may still run', async () => {
  for (const badMode of ['wrong_op_id', 'wrong_conv', 'wrong_dir', 'missing_receipt']) {
    const c = makeClient((change) => {
      if (!change) return Promise.resolve(casFrame([], 5, 'e1', { c1: 1 }));
      const badReceipt =
        badMode === 'missing_receipt'
          ? undefined
          : {
              op_id: badMode === 'wrong_op_id' ? 'other-op' : change.op_id,
              status: 'applied',
              conversation_id: badMode === 'wrong_conv' ? 'other-conv' : change.id,
              archived: badMode === 'wrong_dir' ? !change.archived : change.archived,
              epoch: 'e1',
              seq: 6,
            };
      return Promise.resolve(casFrame(['c1'], 6, 'e1', { c1: 2 }, {
        ...(badReceipt !== undefined ? { op_status: badReceipt } : {}),
      }));
    });
    await c.sync.start();
    await assert.rejects(
      () => c.sync.setArchived('c1', true),
      (e) => e.resultUnknown === true && e.receiptMismatch === true,
      `PUT 200 with ${badMode} MUST NOT resolve as success`,
    );
    assert.ok(c.last().unconfirmedIds.has('c1'), `${badMode} keeps c1 marked unknown`);
    const dis = c.sync.dismissUnknownOp('c1');
    assert.equal(dis.dismissed, true);
    assert.ok(dis.warning.includes('不会取消') && dis.warning.includes('仍可能'));
    c.sync.dispose();
  }
});

test('Archive + Unpin coordination (Web): delivers pins on 200, handles 503 pre-commit/post-commit unpin failures without false success or unknownOps lock, and never auto-pins on restore', async () => {
  const pinFrames = [];
  let mode = 'ok_pinned';
  const states = [];
  const errors = [];
  const sync = createConversationArchiveSync({
    request: (change) => {
      if (!change) return Promise.resolve(casFrame([], 1, 'e1', { c1: 0, c2: 0, c3: 0 }));
      if (mode === 'ok_pinned') {
        return Promise.resolve(
          casFrame(['c1'], 2, 'e1', { c1: 1, c2: 0, c3: 0 }, {
            op_status: {
              op_id: change.op_id,
              status: 'applied',
              conversation_id: change.id,
              archived: change.archived,
              epoch: 'e1',
              seq: 2,
            },
            unpinned: true,
            pins: { conversation_ids: ['keep'], collapsed_ids: [], seq: 4, initialized: true },
          }),
        );
      }
      if (mode === 'ok_unpinned') {
        return Promise.resolve(
          casFrame(['c2', 'c1'], 3, 'e1', { c1: 1, c2: 1, c3: 0 }, {
            op_status: {
              op_id: change.op_id,
              status: 'applied',
              conversation_id: change.id,
              archived: change.archived,
              epoch: 'e1',
              seq: 3,
            },
            unpinned: false,
            pins: { conversation_ids: ['keep'], collapsed_ids: [], seq: 4, initialized: true },
          }),
        );
      }
      if (mode === 'restore') {
        return Promise.resolve(
          casFrame(['c2'], 4, 'e1', { c1: 2, c2: 1, c3: 0 }, {
            op_status: {
              op_id: change.op_id,
              status: 'applied',
              conversation_id: change.id,
              archived: false,
              epoch: 'e1',
              seq: 4,
            },
          }),
        );
      }
      if (mode === 'pre_fail') {
        return Promise.reject(
          createArchiveHttpError(503, '归档同步失败（503）', {
            archiveErrorCode: 'archive_unpin_unavailable',
            archiveErrorMessage: '置顶同步服务暂不可用，未执行归档以避免状态不一致',
          }),
        );
      }
      if (mode === 'post_fail') {
        return Promise.reject(
          createArchiveHttpError(503, '归档同步失败（503）', {
            archiveErrorCode: 'archive_unpin_failed',
            archiveErrorMessage: '对话已归档，但取消置顶同步失败',
            archiveSnapshot: casFrame(['c3', 'c2'], 5, 'e1', { c1: 2, c2: 1, c3: 1 }),
          }),
        );
      }
      return Promise.reject(new Error('unexpected'));
    },
    onChange: (s) => states.push(s),
    onError: (e) => errors.push(e),
    onPinFrame: (pf) => pinFrames.push(pf),
  });

  await sync.start();

  // 1. Archive pinned conversation
  const res1 = await sync.setArchived('c1', true);
  assert.equal(res1.unpinned, true);
  assert.deepEqual(res1.pins.conversation_ids, ['keep']);
  assert.equal(pinFrames.length, 1);

  // 2. Archive unpinned conversation
  mode = 'ok_unpinned';
  const res2 = await sync.setArchived('c2', true);
  assert.equal(res2.unpinned, false);
  assert.deepEqual(states.at(-1).archiveIds, ['c2', 'c1']);

  // 3. Restore archived conversation (no unpinned/pins touch)
  mode = 'restore';
  const res3 = await sync.setArchived('c1', false);
  assert.equal('unpinned' in res3, false);
  assert.deepEqual(states.at(-1).archiveIds, ['c2']);

  // 4. Pre-commit unpin service unavailable -> rejects cleanly, no archive mutation, no unknownOps lock
  mode = 'pre_fail';
  await assert.rejects(
    () => sync.setArchived('c3', true),
    (e) => e.status === 503 && e.archiveUnpinUnavailable === true && e.archivedCommitted === false,
  );
  assert.deepEqual(states.at(-1).archiveIds, ['c2']);
  assert.equal(states.at(-1).unconfirmedIds.has('c3'), false);

  // 5. Post-commit unpin failure -> adopts committed snapshot truthfully, rejects honestly, no unknownOps lock
  mode = 'post_fail';
  await assert.rejects(
    () => sync.setArchived('c3', true),
    (e) => e.status === 503 && e.archiveUnpinFailed === true && e.archivedCommitted === true && e.unpinned === false,
  );
  assert.deepEqual(states.at(-1).archiveIds, ['c3', 'c2']);
  assert.equal(states.at(-1).unconfirmedIds.has('c3'), false);
  sync.dispose();
});
