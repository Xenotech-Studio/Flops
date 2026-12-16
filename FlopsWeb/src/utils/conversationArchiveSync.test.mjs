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

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeClient(requestImpl) {
  const states = [];
  const errors = [];
  const sync = createConversationArchiveSync({
    request: requestImpl,
    onChange: (state) => states.push(state),
    onError: (err) => errors.push(err),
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

test('First archive transitions epoch 0 -> uuid directly from atomic PUT 200 OK without extra GET', async () => {
  let getCalls = 0;
  const c = makeClient((change) => {
    if (!change) {
      getCalls += 1;
      return Promise.resolve(frame([], 0, '0'));
    }
    return Promise.resolve(frame(['c1'], 1, 'uuid-epoch-1'));
  });
  await c.sync.start();
  assert.equal(c.last().epoch, '0');
  assert.deepEqual(c.last().archiveIds, []);

  await c.sync.setArchived('c1', true);
  assert.equal(c.last().epoch, 'uuid-epoch-1');
  assert.equal(c.last().seq, 1);
  assert.deepEqual(c.last().archiveIds, ['c1']);
  assert.equal(getCalls, 1, 'no secondary confirm GET needed for atomic PUT epoch transition');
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

test('Dropped response / delayed PUT timing proof: timeout marks resultUnknown with ZERO auto-retry, GET ?op_id not_found stays honest, delayed SSE commit auto-resolves, and manual retry uses SAME idempotent op_id without overwriting Device 2', async () => {
  let putCalls = [];
  let getOpIds = [];
  let serverIds = ['target'];
  let serverSeq = 5;
  const appliedOps = new Map();
  let nextPutMode = 'timeout';

  const c = makeClient((change, opts = {}) => {
    if (!change) {
      if (opts.opId) getOpIds.push(opts.opId);
      const snap = frame([...serverIds], serverSeq, 'e1');
      if (opts.opId) {
        const rec = appliedOps.get(opts.opId);
        snap.op_status = rec
          ? { op_id: opts.opId, status: 'applied', ...rec }
          : { op_id: opts.opId, status: 'not_found' };
      }
      return Promise.resolve(snap);
    }
    putCalls.push(change);
    if (nextPutMode === 'timeout') {
      const err = new Error('Timeout');
      err.name = 'TimeoutError';
      return Promise.reject(err);
    }
    // Simulate real server SQLite idempotency for op_id!
    if (change.op_id && appliedOps.has(change.op_id)) {
      const rec = appliedOps.get(change.op_id);
      return Promise.resolve(
        frame([...serverIds], serverSeq, 'e1', {
          op_status: { op_id: change.op_id, status: 'applied', ...rec, replayed: true },
        }),
      );
    }
    if (change.archived) {
      if (!serverIds.includes(change.id)) {
        serverIds = [change.id, ...serverIds];
        serverSeq += 1;
      }
    } else if (serverIds.includes(change.id)) {
      serverIds = serverIds.filter((x) => x !== change.id);
      serverSeq += 1;
    }
    const rec = { conversation_id: change.id, archived: change.archived, epoch: 'e1', seq: serverSeq };
    if (change.op_id) appliedOps.set(change.op_id, rec);
    return Promise.resolve(
      frame([...serverIds], serverSeq, 'e1', {
        op_status: { op_id: change.op_id, status: 'applied', ...rec, replayed: false },
      }),
    );
  });

  await c.sync.start();
  assert.deepEqual(c.last().archiveIds, ['target']);

  // Step 1: Unarchive times out -> stays hidden, marks resultUnknown, ZERO auto-retry!
  let timeoutErr = null;
  await c.sync.setArchived('target', false).catch((e) => { timeoutErr = e; });
  assert.ok(timeoutErr && timeoutErr.resultUnknown === true && timeoutErr.opId);
  const op1 = timeoutErr.opId;
  assert.equal(putCalls.length, 1, 'ZERO automatic PUT retry after timeout');
  assert.deepEqual(c.last().archiveIds, ['target'], 'hidden state preserved on timeout');
  assert.ok(c.last().unconfirmedIds.has('target'));

  // Step 2: Delayed PUT is STILL in flight on server -> read-only GET ?op_id=op1 returns not_found!
  // Client MUST stay honestly unknown (NOT claim it never happened, NOT auto-retry PUT)!
  const check1 = await c.sync.checkUnknownOp('target');
  assert.equal(check1.status, 'not_found');
  assert.equal(getOpIds[getOpIds.length - 1], op1);
  assert.equal(putCalls.length, 1, 'checkUnknownOp is strictly read-only');
  assert.ok(c.last().unconfirmedIds.has('target'), 'stays honestly unknown when op_status=not_found');
  assert.deepEqual(c.last().archiveIds, ['target']);

  // Step 3A: Delayed PUT finally commits on server at seq=6 [] and SSE pushes seq=6 [] ->
  // engine automatically triggers read-only GET ?op_id=op1 -> status=applied -> clears unknown cleanly!
  serverIds = [];
  serverSeq = 6;
  appliedOps.set(op1, { conversation_id: 'target', archived: false, epoch: 'e1', seq: 6 });
  c.sync.receive(frame([], 6, 'e1'), { connectionId: 'conn-1' });
  await new Promise((r) => setTimeout(r, 15));
  assert.deepEqual(c.last().archiveIds, []);
  assert.equal(c.last().unconfirmedIds.size, 0, 'delayed PUT commit + SSE auto-resolved unknown via read-only op_status');
  assert.equal(putCalls.length, 1, 'still ZERO automatic PUT retries');

  // Step 3B: Dropped-response race with Device 2 flip + explicit manual retry using SAME op_id!
  // Re-archive target at seq=7 first.
  nextPutMode = 'normal';
  await c.sync.setArchived('target', true);
  assert.deepEqual(c.last().archiveIds, ['target']);
  assert.equal(c.last().seq, 7);

  // Now unarchive PUT times out on client, EVEN THOUGH server actually committed op2 at seq=8 [],
  // AND Device 2 immediately re-archived target at seq=9 ['target']!
  nextPutMode = 'timeout';
  let err2 = null;
  await c.sync.setArchived('target', false).catch((e) => { err2 = e; });
  assert.ok(err2 && err2.resultUnknown === true);
  const op2 = err2.opId;
  // Simulate server had already committed op2 at seq=8, then Device 2 flipped at seq=9!
  appliedOps.set(op2, { conversation_id: 'target', archived: false, epoch: 'e1', seq: 8 });
  serverIds = ['target'];
  serverSeq = 9;

  // User clicks manual "重试" -> sends PUT with SAME op_id=op2 -> server replays without overwriting Device 2!
  nextPutMode = 'normal';
  const beforeRetryPuts = putCalls.length;
  await assert.rejects(
    () => c.sync.retryUnknownOp('target'),
    (err) => err.authoritativeConflict === true && err.message.includes('服务端'),
  );
  assert.equal(putCalls.length, beforeRetryPuts + 1);
  assert.equal(putCalls[putCalls.length - 1].op_id, op2, 'manual retry reuses SAME idempotent op_id');
  assert.deepEqual(c.last().archiveIds, ['target'], 'Device 2 concurrent archive preserved');
  assert.equal(c.last().seq, 9);
  assert.equal(c.last().unconfirmedIds.size, 0, 'unknown cleared after authoritative replay');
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
  assert.equal(chk.status, 'unknown');
  assert.ok(cNoOpStatus.last().unconfirmedIds.has('target'));

  // Definitive 422 on another ID does NOT enter unknownOps!
  failPut = false;
  await assert.rejects(() => cNoOpStatus.sync.setArchived('other', true), (e) => e.status === 422);
  assert.equal(cNoOpStatus.last().unconfirmedIds.has('other'), false);
  assert.ok(cNoOpStatus.last().unconfirmedIds.has('target'), '422 on other ID preserves existing unknown');

  // Explicit user dismiss clears unknown cleanly!
  cNoOpStatus.sync.dismissUnknownOp('target');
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
