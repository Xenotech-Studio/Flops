import test from 'node:test';
import assert from 'node:assert/strict';
import {
  UNCONFIRMED_ARCHIVE_STORAGE_PREFIX,
  createArchiveHttpError,
  createConversationArchiveSync,
  projectArchiveIds,
  readPersistedUnconfirmedArchives,
  validArchiveFrame,
} from './conversationArchiveSync.js';

const frame = (ids, seq, epoch = 'epoch-a') => ({ conversation_ids: ids, seq, epoch });

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flush() {
  for (let i = 0; i < 20; i += 1) await Promise.resolve();
}

function makeClient(request, opts = {}) {
  const states = [];
  const errors = [];
  const sync = createConversationArchiveSync({
    request,
    onChange: (state) => states.push(state),
    onError: (err) => errors.push(err),
    ...opts,
  });
  return {
    sync,
    states,
    errors,
    last: () => states[states.length - 1],
  };
}

test('validArchiveFrame validates shape and rejects malformed frames', () => {
  assert.equal(validArchiveFrame({ conversation_ids: [], seq: 0, epoch: '0' }), true);
  assert.equal(validArchiveFrame({ conversation_ids: ['a', 'b'], seq: 3 }), true);
  assert.equal(validArchiveFrame(null), false);
  assert.equal(validArchiveFrame({ conversation_ids: 'bad', seq: 0 }), false);
  assert.equal(validArchiveFrame({ conversation_ids: [''], seq: 0 }), false);
  assert.equal(validArchiveFrame({ conversation_ids: [123], seq: 0 }), false);
  assert.equal(validArchiveFrame({ conversation_ids: [], seq: -1 }), false);
  assert.equal(validArchiveFrame({ conversation_ids: [], seq: 1.5 }), false);
  assert.equal(validArchiveFrame({ conversation_ids: [], seq: 0, epoch: '' }), false);
});

test('projectArchiveIds applies pending archive/unarchive ops in order', () => {
  assert.deepEqual(
    projectArchiveIds(['c1'], [
      { id: 'c2', archived: true },
      { id: 'c1', archived: false },
      { id: 'c2', archived: false },
      { id: 'c3', archived: true },
    ]),
    ['c3'],
  );
});

test('Finding 2A: concurrent GET seq=5 followed by delayed SSE first frame seq=4 does NOT roll back', async () => {
  let reads = 0;
  const c = makeClient((change) => {
    assert.equal(change, undefined);
    reads += 1;
    return Promise.resolve(frame(['newer-5'], 5, 'epoch-a'));
  });

  await c.sync.start();
  assert.deepEqual(c.last().archiveIds, ['newer-5']);
  assert.equal(c.last().seq, 5);

  // Delayed initial SSE frame from conn 1 arrives with seq=4
  c.sync.receive(frame(['stale-4'], 4, 'epoch-a'), { connectionId: 1 });
  await flush();

  // Confirmed via fresh post-frame GET -> stays at seq=5, never rolled back to seq=4!
  assert.equal(reads, 2);
  assert.ok(c.states.every((s) => !s.archiveIds.includes('stale-4')));
  assert.deepEqual(c.last().archiveIds, ['newer-5']);
  assert.equal(c.last().seq, 5);
});

test('Finding 2A/2C: real rollback on new connection is confirmed via fresh GET; malformed first frame does NOT consume connection marker', async () => {
  const preReconnectRead = deferred();
  let reads = 0;
  const c = makeClient((change) => {
    assert.equal(change, undefined);
    reads += 1;
    if (reads === 1) return Promise.resolve(frame(['before'], 9, 'gen-a'));
    if (reads === 2) return preReconnectRead.promise;
    // Fresh GET started AFTER rollback SSE frame confirms server rolled back to seq=4
    return Promise.resolve(frame(['restored-backup'], 4, 'gen-a'));
  });

  await c.sync.start();
  assert.deepEqual(c.last().archiveIds, ['before']);

  // Stale GET started before reconnect
  const staleRead = c.sync.refresh({ silentOnError: true });

  // Malformed frame arrives FIRST on conn 2 -> MUST NOT consume conn 2 first-frame marker
  c.sync.receive({ conversation_ids: 'corrupt', seq: -1, epoch: 'gen-a' }, { connectionId: 2 });
  // Valid rollback frame arrives on conn 2 -> triggers fresh GET #3
  c.sync.receive(frame(['restored-backup'], 4, 'gen-a'), { connectionId: 2 });
  await flush();

  // Stale pre-reconnect GET resolves afterwards with seq=9 -> MUST be ignored
  preReconnectRead.resolve(frame(['old-read-9'], 9, 'gen-a'));
  await staleRead;
  await flush();

  assert.equal(reads, 3);
  assert.deepEqual(c.last().archiveIds, ['restored-backup']);
  assert.equal(c.last().seq, 4);

  // Duplicate stale frame on SAME conn 2 (e.g. after duplicate inbox_snapshot) does NOT trigger another GET
  c.sync.receive(frame(['older-2'], 2, 'gen-a'), { connectionId: 2 });
  await flush();
  assert.equal(reads, 3);
  assert.deepEqual(c.last().archiveIds, ['restored-backup']);
});

test('Finding 2B: in-flight PUT across normal SSE reconnect is NEVER dropped', async () => {
  const putDef = deferred();
  let reads = 0;
  const c = makeClient((change) => {
    if (!change) {
      reads += 1;
      return Promise.resolve(frame(['existing'], 5, 'epoch-a'));
    }
    return putDef.promise;
  });

  await c.sync.start();
  const putPromise = c.sync.setArchived('new-conv', true);
  assert.deepEqual(c.last().archiveIds, ['new-conv', 'existing']);

  // New SSE connection arrives while PUT is in flight (with seq=5 or delayed seq=4)
  c.sync.receive(frame(['existing'], 5, 'epoch-a'), { connectionId: 2 });
  await flush();

  // PUT finishes with seq=6 -> MUST be accepted, NOT dropped!
  putDef.resolve(frame(['new-conv', 'existing'], 6, 'epoch-a'));
  await putPromise;
  await flush();

  assert.equal(reads, 1);
  assert.deepEqual(c.last().archiveIds, ['new-conv', 'existing']);
  assert.equal(c.last().seq, 6);
});

test('Finding 2B: in-flight PUT across confirmed rollback reconciles via post-PUT GET without dropping success', async () => {
  const putDef = deferred();
  let reads = 0;
  const c = makeClient((change) => {
    if (!change) {
      reads += 1;
      if (reads === 1) return Promise.resolve(frame(['before'], 9, 'gen-a'));
      if (reads === 2) return Promise.resolve(frame(['restored-backup'], 4, 'gen-a'));
      // Post-PUT confirmation GET observes that our PUT committed after rollback
      return Promise.resolve(frame(['added-after-rollback', 'restored-backup'], 5, 'gen-a'));
    }
    return putDef.promise;
  });

  await c.sync.start();
  const putPromise = c.sync.setArchived('added-after-rollback', true);
  await flush();

  // Rollback confirmed while PUT is in flight (reads #2)
  c.sync.receive(frame(['restored-backup'], 4, 'gen-a'), { connectionId: 2 });
  await flush();

  // PUT resolves with gen-a seq=5 (> current gen-a seq=4): matches current epoch & newer seq -> adopted directly!
  putDef.resolve(frame(['added-after-rollback', 'restored-backup'], 5, 'gen-a'));
  await putPromise;
  await flush();

  assert.equal(reads, 2);
  assert.deepEqual(c.last().archiveIds, ['added-after-rollback', 'restored-backup']);
  assert.equal(c.last().seq, 5);
});

test('rapid archive -> unarchive -> archive stays serial without SSE echo flicker', async () => {
  const calls = [];
  const responses = [deferred(), deferred(), deferred()];
  const c = makeClient((change) => {
    if (!change) return Promise.resolve(frame([], 0));
    calls.push(change);
    return responses[calls.length - 1].promise;
  });

  await c.sync.start();
  const p1 = c.sync.setArchived('a', true);
  const p2 = c.sync.setArchived('a', false);
  const p3 = c.sync.setArchived('a', true);
  assert.equal(calls.length, 1);

  c.sync.receive(frame(['a'], 1), { connectionId: 1 });
  responses[0].resolve(frame(['a'], 1));
  await p1;
  await flush();
  assert.equal(calls.length, 2);
  assert.deepEqual(c.last().archiveIds, ['a']);

  c.sync.receive(frame([], 2), { connectionId: 1 });
  responses[1].resolve(frame([], 2));
  await p2;
  await flush();
  assert.equal(calls.length, 3);
  assert.deepEqual(c.last().archiveIds, ['a']);

  responses[2].resolve(frame(['a'], 3));
  await p3;
  await flush();
  c.sync.receive(frame([], 2), { connectionId: 1 });
  assert.deepEqual(c.last().archiveIds, ['a']);
});

test('first archive transitions epoch 0 -> uuid via GET without UI flicker, stale epoch ignored', async () => {
  let reads = 0;
  const c = makeClient((change) => {
    if (!change) {
      reads += 1;
      if (reads === 1) return Promise.resolve(frame([], 0, '0'));
      return Promise.resolve(frame(['written'], 1, 'durable-uuid'));
    }
    return Promise.resolve(frame(['written'], 1, 'durable-uuid'));
  });

  await c.sync.start();
  const beforeIdx = c.states.length;
  await c.sync.setArchived('written', true);
  assert.equal(reads, 2);
  assert.deepEqual(c.last().archiveIds, ['written']);
  assert.equal(c.last().epoch, 'durable-uuid');
  assert.ok(c.states.slice(beforeIdx).every((s) => s.archiveIds.includes('written')));

  c.sync.receive(frame(['stale-other-epoch'], 999, 'old-epoch'), { connectionId: 1 });
  await flush();
  assert.deepEqual(c.last().archiveIds, ['written']);
  assert.equal(c.last().epoch, 'durable-uuid');
});

test('old server returning 404/405/501 degrades silently and upgrades if SSE later arrives', async () => {
  for (const status of [404, 405, 501]) {
    const c = makeClient(() => Promise.reject(createArchiveHttpError(status, `HTTP ${status}`)));
    await c.sync.start();
    assert.equal(c.errors.length, 0);
    assert.equal(c.last().supported, false);
    assert.equal(c.last().unsupported, true);
    await assert.rejects(() => c.sync.setArchived('c1', true), (err) => err.archiveUnsupported === true);

    c.sync.receive(frame(['c1'], 1, 'upgraded'), { connectionId: 1 });
    assert.equal(c.last().supported, true);
    assert.equal(c.last().unsupported, false);
    assert.deepEqual(c.last().archiveIds, ['c1']);
  }
});

test('PUT failure rolls back optimistic state and reconciles on ambiguous 5xx', async () => {
  let reads = 0;
  const c = makeClient((change) => {
    if (!change) {
      reads += 1;
      return Promise.resolve(reads === 1 ? frame([], 0) : frame(['server-truth'], 2));
    }
    return Promise.reject(createArchiveHttpError(502, 'Bad Gateway'));
  });

  await c.sync.start();
  await assert.rejects(() => c.sync.setArchived('x', true));
  await flush();
  assert.equal(c.errors.length, 1);
  assert.equal(reads, 2);
  assert.deepEqual(c.last().archiveIds, ['server-truth']);
});

test('dispose aborts in-flight requests via AbortSignal and drops delayed responses', async () => {
  const writeDef = deferred();
  let capturedSignal = null;
  let writes = 0;
  const c = makeClient((change, { signal } = {}) => {
    if (!change) return Promise.resolve(frame([], 0));
    writes += 1;
    capturedSignal = signal;
    return writeDef.promise;
  });

  await c.sync.start();
  const p1 = c.sync.setArchived('priv-1', true);
  const p2 = c.sync.setArchived('priv-2', true);
  const countBeforeDispose = c.states.length;
  assert.equal(capturedSignal?.aborted, false);

  c.sync.dispose();
  assert.equal(capturedSignal?.aborted, true);
  await assert.rejects(() => p1, (err) => err.disposed === true);
  await assert.rejects(() => p2, (err) => err.disposed === true);

  writeDef.resolve(frame(['priv-1'], 1));
  await flush();
  c.sync.receive(frame(['leaked'], 99), { connectionId: 99 });
  assert.equal(c.states.length, countBeforeDispose);
  assert.equal(writes, 1);
});

test('epoch-changing PUT waits for superseding SSE-triggered confirmation GET without flickering empty', async () => {
  const get2 = deferred();
  const get3 = deferred();
  let reads = 0;
  const c = makeClient((change) => {
    if (!change) {
      reads += 1;
      if (reads === 1) return Promise.resolve(frame([], 0, '0'));
      if (reads === 2) return get2.promise;
      return get3.promise;
    }
    return Promise.resolve(frame(['c1'], 1, 'uuid-1'));
  });

  await c.sync.start();
  const beforeIdx = c.states.length;
  const putPromise = c.sync.setArchived('c1', true);
  await flush();
  assert.equal(reads, 2);

  // SSE delivers the new epoch while drain()'s GET #2 is still in flight -> starts GET #3.
  c.sync.receive(frame(['c1'], 1, 'uuid-1'), { connectionId: 1 });
  await flush();
  assert.equal(reads, 3);

  // GET #2 resolves BEFORE GET #3: drain() must wait for GET #3 instead of dropping optimistic c1!
  get2.resolve(frame(['c1'], 1, 'uuid-1'));
  await flush();
  assert.deepEqual(c.last().archiveIds, ['c1']);

  get3.resolve(frame(['c1'], 1, 'uuid-1'));
  await putPromise;
  assert.deepEqual(c.last().archiveIds, ['c1']);
  assert.equal(c.last().epoch, 'uuid-1');
  assert.ok(c.states.slice(beforeIdx).every((s) => s.archiveIds.includes('c1')));
});

test('R2 Finding 1: GET seq=5 -> delayed SSE first frame seq=4 triggers confirm GET -> normal SSE seq=6 -> confirm GET returning seq=5 MUST NOT roll back seq=6', async () => {
  const confirmGet = deferred();
  let reads = 0;
  const c = makeClient((change) => {
    assert.equal(change, undefined);
    reads += 1;
    if (reads === 1) return Promise.resolve(frame(['a'], 5, 'e1'));
    return confirmGet.promise;
  });

  await c.sync.start();
  assert.equal(c.last().seq, 5);
  assert.deepEqual(c.last().archiveIds, ['a']);

  // Delayed SSE first frame seq=4 on conn 2 triggers confirm GET #2 (recording startFrameRevision at seq=5)
  c.sync.receive(frame(['old'], 4, 'e1'), { connectionId: 2 });
  await flush();
  assert.equal(reads, 2);

  // While confirm GET #2 is in flight, normal SSE seq=6 arrives on conn 2!
  c.sync.receive(frame(['a', 'b'], 6, 'e1'), { connectionId: 2 });
  assert.equal(c.last().seq, 6);
  assert.deepEqual(c.last().archiveIds, ['a', 'b']);

  // Confirm GET #2 returns stale seq=5 -> MUST be discarded, NEVER roll back seq=6!
  confirmGet.resolve(frame(['a'], 5, 'e1'));
  await flush();
  assert.equal(c.last().seq, 6);
  assert.deepEqual(c.last().archiveIds, ['a', 'b']);
  assert.equal(reads, 2);
});

test('R2 Finding 1B: confirm GET discarded due to concurrent old-epoch frame re-issues fresh GET to resolve epoch switch', async () => {
  const get2 = deferred();
  const get3 = deferred();
  let reads = 0;
  const c = makeClient((change) => {
    assert.equal(change, undefined);
    reads += 1;
    if (reads === 1) return Promise.resolve(frame(['a'], 5, 'e1'));
    if (reads === 2) return get2.promise;
    return get3.promise;
  });

  await c.sync.start();
  // New connection reports epoch e2 -> starts confirm GET #2
  c.sync.receive(frame(['e2-item'], 1, 'e2'), { connectionId: 2 });
  await flush();
  assert.equal(reads, 2);

  // Stray old-epoch frame advances frameRevision during GET #2
  c.sync.receive(frame(['a', 'late'], 6, 'e1'), { connectionId: 1 });
  assert.equal(c.last().seq, 6);
  assert.equal(c.last().epoch, 'e1');

  // GET #2 resolves with stale e1 seq=5 -> discarded AND re-issues fresh GET #3 for unresolved e2!
  get2.resolve(frame(['a'], 5, 'e1'));
  await flush();
  assert.equal(reads, 3);
  assert.equal(c.last().seq, 6); // never rolled back to 5

  // Fresh GET #3 returns authoritative e2 seq=1 -> cleanly switches to e2!
  get3.resolve(frame(['e2-item'], 1, 'e2'));
  await flush();
  assert.equal(c.last().epoch, 'e2');
  assert.equal(c.last().seq, 1);
  assert.deepEqual(c.last().archiveIds, ['e2-item']);
});

test('R2 Finding 2A: mid-PUT rollback already moved serverFrame to e2 seq=1 -> PUT returning e2 seq=2 adopts directly without GET', async () => {
  const putDef = deferred();
  let reads = 0;
  const c = makeClient((change) => {
    if (!change) {
      reads += 1;
      if (reads === 1) return Promise.resolve(frame(['old'], 5, 'e1'));
      if (reads === 2) return Promise.resolve(frame(['base'], 1, 'e2'));
      return Promise.reject(createArchiveHttpError(503, 'Service Unavailable'));
    }
    return putDef.promise;
  });

  await c.sync.start();
  const putPromise = c.sync.setArchived('mine', true);
  await flush();

  // Mid-PUT: SSE + GET #2 confirms rollback to e2 seq=1
  c.sync.receive(frame(['base'], 1, 'e2'), { connectionId: 2 });
  await flush();
  assert.equal(c.last().epoch, 'e2');
  assert.equal(c.last().seq, 1);

  // PUT returns e2 seq=2 (matches current epoch e2 AND seq 2 > 1) -> adopted directly, NO GET #3 (503)!
  putDef.resolve(frame(['mine', 'base'], 2, 'e2'));
  await putPromise;
  assert.equal(reads, 2);
  assert.equal(c.last().epoch, 'e2');
  assert.equal(c.last().seq, 2);
  assert.deepEqual(c.last().archiveIds, ['mine', 'base']);
  assert.equal(c.errors.length, 0);
});

test('R2 Finding 2B: cross-epoch PUT succeeds (e2 seq=2) while confirm GET returns 503 -> keeps optimistic state, does not resolve early, retries and resolves only on confirmed 200', async () => {
  const retryGet = deferred();
  let reads = 0;
  const c = makeClient(
    (change) => {
      if (!change) {
        reads += 1;
        if (reads === 1) return Promise.resolve(frame(['old'], 5, 'e1'));
        if (reads === 2) return Promise.reject(createArchiveHttpError(503, 'Service Unavailable'));
        return retryGet.promise;
      }
      return Promise.resolve(frame(['mine'], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [5, 5] },
  );

  await c.sync.start();
  let resolved = false;
  let rejected = false;
  const putPromise = c.sync.setArchived('mine', true).then(
    () => { resolved = true; },
    () => { rejected = true; },
  );

  // Wait for PUT + first confirm GET (503) + retry GET #3 to launch
  await new Promise((r) => setTimeout(r, 30));
  assert.equal(reads, 3);
  assert.equal(resolved, false, 'MUST NOT falsely resolve success while confirmation GET returned 503');
  assert.equal(rejected, false);
  // Optimistic state MUST remain projected (not withdrawn!)
  assert.ok(c.last().archiveIds.includes('mine'));

  // Retry GET #3 returns 200 with e2 seq=2 -> NOW resolves cleanly!
  retryGet.resolve(frame(['mine'], 2, 'e2'));
  await putPromise;
  assert.equal(resolved, true);
  assert.equal(rejected, false);
  assert.equal(c.last().epoch, 'e2');
  assert.equal(c.last().seq, 2);
  assert.deepEqual(c.last().archiveIds, ['mine']);
});

test('R2 Finding 2C: cross-epoch PUT succeeds (e2 seq=2) and ALL confirm GET retries fail with 503 -> rejects (never false success), preserves optimistic projection until later refresh confirms', async () => {
  let reads = 0;
  let allowSuccess = false;
  const c = makeClient(
    (change) => {
      if (!change) {
        reads += 1;
        if (reads === 1) return Promise.resolve(frame(['old'], 5, 'e1'));
        if (!allowSuccess) return Promise.reject(createArchiveHttpError(503, 'Service Unavailable'));
        return Promise.resolve(frame(['mine'], 2, 'e2'));
      }
      return Promise.resolve(frame(['mine'], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [1, 1] },
  );

  await c.sync.start();
  await assert.rejects(
    () => c.sync.setArchived('mine', true),
    (err) => err.status === 503 && err.confirmationPending === true,
  );
  // Optimistic state MUST still be projected as unconfirmed (not withdrawn back to pre-PUT state!)
  assert.ok(c.last().archiveIds.includes('mine'));
  assert.ok(c.last().unconfirmedIds.has('mine'));
  assert.equal(c.errors.length, 1);

  // Later recovery refresh confirms server truth -> switches to e2 seq=2 and clears unconfirmedIds
  allowSuccess = true;
  await c.sync.refresh({ silentOnError: true });
  assert.equal(c.last().epoch, 'e2');
  assert.equal(c.last().seq, 2);
  assert.deepEqual(c.last().archiveIds, ['mine']);
  assert.equal(c.last().unconfirmedIds.size, 0);
});

test('R3 Finding 1A: e1/5 -> PUT e2/2 -> confirm GET superseded by refresh -> confirm GET returns e2/2, refresh 503 -> MUST NOT complete with cached e1/5 or drop target', async () => {
  // Sub-case 1: retries keep returning 503 -> rejects (never false success), target stays projected & unconfirmed!
  const confirmGet2 = deferred();
  const supersedingGet3 = deferred();
  let reads = 0;
  const c1 = makeClient(
    (change) => {
      if (!change) {
        reads += 1;
        if (reads === 1) return Promise.resolve(frame([], 5, 'e1'));
        if (reads === 2) return confirmGet2.promise;
        if (reads === 3) return supersedingGet3.promise;
        return Promise.reject(createArchiveHttpError(503, 'Service Unavailable'));
      }
      return Promise.resolve(frame(['target'], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [5] },
  );

  await c1.sync.start();
  assert.deepEqual(c1.last().archiveIds, []);

  let settled1 = null;
  const putP1 = c1.sync.setArchived('target', true).then(
    () => { settled1 = 'resolved'; },
    (err) => { settled1 = err; },
  );
  await flush();
  assert.equal(reads, 2);

  // Another refresh supersedes confirm GET #2 while #2 is in flight!
  const extRefresh = c1.sync.refresh({ silentOnError: true }).catch((e) => e);
  await flush();
  assert.equal(reads, 3);

  // Confirm GET #2 returns 200 e2/2 ['target'], then superseding GET #3 fails with 503!
  confirmGet2.resolve(frame(['target'], 2, 'e2'));
  await flush();
  supersedingGet3.reject(createArchiveHttpError(503, 'Service Unavailable'));
  await extRefresh;
  await putP1;

  assert.notEqual(settled1, 'resolved', 'MUST NOT falsely resolve PUT using cached e1/5');
  assert.equal(settled1?.confirmationPending, true);
  assert.equal(settled1?.status, 503);
  assert.ok(c1.last().archiveIds.includes('target'), 'target MUST NOT disappear');
  assert.ok(c1.last().unconfirmedIds.has('target'), 'target MUST stay in unconfirmedIds');
  assert.ok(reads >= 4, 'must have retried confirmation after superseded 503');

  // Sub-case 2: retry GET #4 returns authoritative 200 e2/2 ['target'] -> resolves cleanly!
  const g2 = deferred();
  const g3 = deferred();
  let r2 = 0;
  const c2 = makeClient(
    (change) => {
      if (!change) {
        r2 += 1;
        if (r2 === 1) return Promise.resolve(frame([], 5, 'e1'));
        if (r2 === 2) return g2.promise;
        if (r2 === 3) return g3.promise;
        return Promise.resolve(frame(['target'], 2, 'e2'));
      }
      return Promise.resolve(frame(['target'], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [5] },
  );
  await c2.sync.start();
  const putP2 = c2.sync.setArchived('target', true);
  await flush();
  const ext2 = c2.sync.refresh({ silentOnError: true }).catch(() => null);
  await flush();
  g2.resolve(frame(['target'], 2, 'e2'));
  await flush();
  g3.reject(createArchiveHttpError(503, 'Service Unavailable'));
  await ext2;
  await putP2;
  assert.equal(r2, 4);
  assert.equal(c2.last().epoch, 'e2');
  assert.equal(c2.last().seq, 2);
  assert.deepEqual(c2.last().archiveIds, ['target']);
  assert.equal(c2.last().unconfirmedIds.size, 0);
});

test('R3 Finding 1B & R4 Finding 2: authoritative confirm GET without target is definitive conflict (grouped by authoritative state, no stale unconfirmed); stale/503 GET is genuinely unknown', async () => {
  // Definitive authoritative conflict: PUT archive e2/2 ['target'] vs authoritative GET e2/2 []
  const c = makeClient(
    (change) => {
      if (!change) {
        return Promise.resolve(c.states.length === 0 ? frame([], 5, 'e1') : frame([], 2, 'e2'));
      }
      return Promise.resolve(frame(['target'], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [2] },
  );

  await c.sync.start();
  await assert.rejects(
    () => c.sync.setArchived('target', true),
    (err) => err.authoritativeConflict === true && err.confirmationConflict === true,
  );
  assert.deepEqual(c.last().archiveIds, [], 'authoritative conflict groups by authoritative server state');
  assert.equal(c.last().unconfirmedIds.size, 0, 'definitive conflict must NOT leave stale unconfirmed');
  assert.equal(c.errors.length, 1);

  // Genuine unknown: PUT archive e2/2 ['target'] vs GET still returning old epoch e1/5 []
  let r2 = 0;
  const cUnknown = makeClient(
    (change) => {
      if (!change) {
        r2 += 1;
        return Promise.resolve(frame([], 5, 'e1'));
      }
      return Promise.resolve(frame(['target'], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [2] },
  );
  await cUnknown.sync.start();
  await assert.rejects(
    () => cUnknown.sync.setArchived('target', true),
    (err) => err.confirmationPending === true && !err.authoritativeConflict,
  );
  assert.ok(r2 >= 3);
  assert.ok(cUnknown.last().archiveIds.includes('target'), 'unknown archive stays projected hidden');
  assert.ok(cUnknown.last().unconfirmedIds.has('target'));
});

test('R4 Finding 1: same-epoch e1/5 -> PUT e1/6 in flight -> SSE e1/7 negates target -> MUST reject as authoritative conflict (both directions + queued ops)', async () => {
  // 1A. Archive PUT e1/6 ['target'] superseded by SSE e1/7 []
  const putDef = deferred();
  const c = makeClient((change) => {
    if (!change) return Promise.resolve(frame([], 5, 'e1'));
    return putDef.promise;
  });
  await c.sync.start();
  const putP = c.sync.setArchived('target', true);
  await flush();

  // Newer same-epoch SSE e1/7 arrives without target before PUT e1/6 resolves!
  c.sync.receive(frame([], 7, 'e1'), { connectionId: 1 });
  assert.equal(c.last().seq, 7);

  putDef.resolve(frame(['target'], 6, 'e1'));
  await assert.rejects(
    () => putP,
    (err) => err.authoritativeConflict === true && err.confirmationConflict === true,
  );
  assert.equal(c.last().seq, 7);
  assert.deepEqual(c.last().archiveIds, []);
  assert.equal(c.last().unconfirmedIds.size, 0);
  assert.equal(c.errors.length, 1);

  // 1B. Opposite direction: Unarchive PUT e1/6 [] superseded by SSE e1/7 ['target']
  const putDef2 = deferred();
  const c2 = makeClient((change) => {
    if (!change) return Promise.resolve(frame(['target'], 5, 'e1'));
    return putDef2.promise;
  });
  await c2.sync.start();
  const unarchP = c2.sync.setArchived('target', false);
  await flush();
  c2.sync.receive(frame(['target'], 7, 'e1'), { connectionId: 1 });
  putDef2.resolve(frame([], 6, 'e1'));
  await assert.rejects(
    () => unarchP,
    (err) => err.authoritativeConflict === true && err.confirmationConflict === true,
  );
  assert.deepEqual(c2.last().archiveIds, ['target'], 'must stay archived per authoritative e1/7');
  assert.equal(c2.last().unconfirmedIds.size, 0);

  // 1C. Multi-queued ops: op1 hits conflict at e1/7 [], op2 (archive) still drains cleanly to e1/8 ['target']
  const qPut1 = deferred();
  const qPut2 = deferred();
  let writes = 0;
  const c3 = makeClient((change) => {
    if (!change) return Promise.resolve(frame([], 5, 'e1'));
    writes += 1;
    return writes === 1 ? qPut1.promise : qPut2.promise;
  });
  await c3.sync.start();
  const qp1 = c3.sync.setArchived('target', true);
  const qp2 = c3.sync.setArchived('target', true);
  await flush();
  c3.sync.receive(frame([], 7, 'e1'), { connectionId: 1 });
  qPut1.resolve(frame(['target'], 6, 'e1'));
  await assert.rejects(() => qp1, (err) => err.authoritativeConflict === true);
  qPut2.resolve(frame(['target'], 8, 'e1'));
  await qp2;
  assert.equal(c3.last().seq, 8);
  assert.deepEqual(c3.last().archiveIds, ['target']);
});

test('R4 Finding 2: unarchive PUT e2/2 [] -> authoritative GET e2/3 [target] keeps target archived with empty unconfirmed; 503 unknown keeps target hidden in archiveIds and marks unconfirmed', async () => {
  // 2A. Authoritative conflict: unarchive PUT e2/2 [] vs authoritative GET e2/3 ['target']
  let reads = 0;
  const cConflict = makeClient(
    (change) => {
      if (!change) {
        reads += 1;
        if (reads === 1) return Promise.resolve(frame(['target'], 5, 'e1'));
        return Promise.resolve(frame(['target'], 3, 'e2'));
      }
      return Promise.resolve(frame([], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [2] },
  );
  await cConflict.sync.start();
  await assert.rejects(
    () => cConflict.sync.setArchived('target', false),
    (err) => err.authoritativeConflict === true && err.confirmationConflict === true,
  );
  assert.equal(cConflict.last().epoch, 'e2');
  assert.equal(cConflict.last().seq, 3);
  assert.deepEqual(cConflict.last().archiveIds, ['target'], 'MUST keep target in archived group per authoritative e2/3');
  assert.equal(cConflict.last().unconfirmedIds.size, 0, 'MUST NOT leave stale unconfirmed on authoritative conflict');
  assert.equal(cConflict.errors.length, 1);

  // 2B. Genuine unknown: unarchive PUT e2/2 [] while confirm GET fails 503 ->
  // MUST NOT expose still-possibly-archived target in active list, AND marks unconfirmed until later GET resolves!
  let allowRecovery = false;
  let r2 = 0;
  const cUnknown = makeClient(
    (change) => {
      if (!change) {
        r2 += 1;
        if (r2 === 1) return Promise.resolve(frame(['target'], 5, 'e1'));
        if (!allowRecovery) return Promise.reject(createArchiveHttpError(503, 'Service Unavailable'));
        return Promise.resolve(frame([], 2, 'e2'));
      }
      return Promise.resolve(frame([], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [2] },
  );
  await cUnknown.sync.start();
  await assert.rejects(
    () => cUnknown.sync.setArchived('target', false),
    (err) => err.confirmationPending === true && !err.authoritativeConflict,
  );
  assert.deepEqual(cUnknown.last().archiveIds, ['target'], 'unknown unarchive MUST NOT expose still-possibly-archived item');
  assert.ok(cUnknown.last().unconfirmedIds.has('target'));

  // Later recovery GET confirms e2/2 [] -> clears unconfirmed and moves target to active!
  allowRecovery = true;
  await cUnknown.sync.refresh({ silentOnError: true });
  assert.deepEqual(cUnknown.last().archiveIds, []);
  assert.equal(cUnknown.last().unconfirmedIds.size, 0);
});

test('R5 Blocker: e1/5 [target] -> unarchive PUT e2/2 [] -> confirm GET returns different empty epoch e3/0 [] -> MUST keep target hidden in archiveIds & unconfirmedIds, and handle queued opposite ops + non-speculative copy', async () => {
  // 5A. Exact sequence: e1/5 [target] -> unarchive PUT e2/2 [] -> confirm GET e3/0 []
  let mode = 'e3-empty';
  let reads = 0;
  const c = makeClient(
    (change) => {
      if (!change) {
        reads += 1;
        if (reads === 1) return Promise.resolve(frame(['target'], 5, 'e1'));
        if (mode === 'e3-empty') return Promise.resolve(frame([], 0, 'e3'));
        return Promise.resolve(frame([], 2, 'e2'));
      }
      if (mode === 'retry-on-e3') return Promise.resolve(frame([], 1, 'e3'));
      return Promise.resolve(frame([], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [2] },
  );

  await c.sync.start();
  assert.deepEqual(c.last().archiveIds, ['target']);

  await assert.rejects(
    () => c.sync.setArchived('target', false),
    (err) => err.confirmationPending === true && !err.authoritativeConflict,
  );
  // Even though serverFrame switched to empty e3/0, target MUST stay hidden in archiveIds!
  assert.equal(c.last().epoch, 'e3');
  assert.equal(c.last().seq, 0);
  assert.deepEqual(c.last().archiveIds, ['target'], 'pre-op hidden state MUST be preserved across e3/0 switch');
  assert.ok(c.last().unconfirmedIds.has('target'));

  // Reconcile while server still returns e3/0 -> still hidden & unconfirmed
  await c.sync.refresh({ silentOnError: true });
  assert.deepEqual(c.last().archiveIds, ['target']);
  assert.ok(c.last().unconfirmedIds.has('target'));

  // Explicit user retry on current epoch e3 -> adopts e3/1 [] cleanly and clears unconfirmedIds!
  mode = 'retry-on-e3';
  await c.sync.setArchived('target', false);
  assert.deepEqual(c.last().archiveIds, []);
  assert.equal(c.last().unconfirmedIds.size, 0);

  // 5B. Opposite direction: e1/5 [] -> archive PUT e2/2 [target] -> confirm GET e3/0 []
  let rB = 0;
  const cArch = makeClient(
    (change) => {
      if (!change) {
        rB += 1;
        if (rB === 1) return Promise.resolve(frame([], 5, 'e1'));
        return Promise.resolve(frame([], 0, 'e3'));
      }
      return Promise.resolve(frame(['target'], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [2] },
  );
  await cArch.sync.start();
  await assert.rejects(() => cArch.sync.setArchived('target', true), (err) => err.confirmationPending === true);
  assert.deepEqual(cArch.last().archiveIds, ['target']);
  assert.ok(cArch.last().unconfirmedIds.has('target'));

  // 5C. Queued opposite ops: op1(unarchive -> e2/2, confirm GET e3/0) + op2(archive -> e3/1 [target])
  let rQ = 0;
  let wQ = 0;
  const cQ = makeClient(
    (change) => {
      if (!change) {
        rQ += 1;
        if (rQ === 1) return Promise.resolve(frame(['target'], 5, 'e1'));
        return Promise.resolve(frame([], 0, 'e3'));
      }
      wQ += 1;
      if (wQ === 1) return Promise.resolve(frame([], 2, 'e2'));
      return Promise.resolve(frame(['target'], 1, 'e3'));
    },
    { confirmRetryDelaysMs: [2] },
  );
  await cQ.sync.start();
  const qp1 = cQ.sync.setArchived('target', false);
  const qp2 = cQ.sync.setArchived('target', true);
  await assert.rejects(() => qp1, (err) => err.confirmationPending === true);
  await qp2;
  assert.deepEqual(cQ.last().archiveIds, ['target']);
  assert.equal(cQ.last().unconfirmedIds.size, 0);

  // 5D. Conflict copy states server current state only (never speculates "其他设备")
  let rC = 0;
  const cCopy = makeClient(
    (change) => {
      if (!change) {
        rC += 1;
        if (rC === 1) return Promise.resolve(frame(['target'], 5, 'e1'));
        return Promise.resolve(frame(['target'], 3, 'e2'));
      }
      return Promise.resolve(frame([], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [2] },
  );
  await cCopy.sync.start();
  await assert.rejects(
    () => cCopy.sync.setArchived('target', false),
    (err) =>
      err.authoritativeConflict === true &&
      err.message.includes('服务端') &&
      !err.message.includes('其他设备'),
  );
});

function makeMemoryStorage() {
  const map = new Map();
  return {
    map,
    getItem(k) {
      return map.has(k) ? map.get(k) : null;
    },
    setItem(k, v) {
      map.set(String(k), String(v));
    },
    removeItem(k) {
      map.delete(String(k));
    },
  };
}

test('R6 Unified Invariant: zero brief exposure on every emit, persisted cold-start & account round-trip, 422/500 failure preservation, queued opposite ops, and explicit unlock/delete cleanup', async () => {
  const storage = makeMemoryStorage();
  const u1Scope = 'https://flops.example.test|/api|u1';
  const u2Scope = 'https://flops.example.test|/api|u2';
  const storageKeyU1 = `${UNCONFIRMED_ARCHIVE_STORAGE_PREFIX}${u1Scope}`;

  // --- Part A: ZERO brief exposure on EVERY SINGLE emit (before PUT returns AND during accept(e3/0)) ---
  let releasePut = null;
  let releaseGet = null;
  let getCount = 0;
  let serverMode = 'e3-empty';
  const c1 = makeClient(
    (change) => {
      if (!change) {
        getCount += 1;
        if (getCount === 1) return Promise.resolve(frame(['target'], 5, 'e1'));
        if (serverMode === 'e3-empty') {
          return new Promise((resolve) => {
            releaseGet = () => resolve(frame([], 0, 'e3'));
          });
        }
        return Promise.resolve(frame([], 2, 'e2'));
      }
      return new Promise((resolve) => {
        releasePut = () => resolve(frame([], 2, 'e2'));
      });
    },
    { confirmRetryDelaysMs: [2], accountScopeKey: u1Scope, storage },
  );

  await c1.sync.start();
  assert.deepEqual(c1.last().archiveIds, ['target']);

  const beforeUnarchiveIdx = c1.states.length;
  const unarchivePromise = c1.sync.setArchived('target', false);
  // Immediately after user initiates unarchive (BEFORE PUT resolves!): MUST stay hidden!
  assert.ok(c1.states.length > beforeUnarchiveIdx, 'enqueue emitted');
  assert.deepEqual(c1.last().archiveIds, ['target'], 'BEFORE PUT returns: target MUST remain hidden');

  // Release PUT (returns e2/2 []) -> starts confirm GET #1 (held)
  releasePut();
  await new Promise((r) => setTimeout(r, 5));
  assert.ok(releaseGet, 'confirm GET #1 started');
  assert.deepEqual(c1.last().archiveIds, ['target'], 'while confirm GET #1 in flight: target MUST remain hidden');

  // Release confirm GET #1 returning foreign empty epoch e3/0 [] -> accept(e3/0) emits!
  const rg1 = releaseGet;
  releaseGet = null;
  rg1();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(releaseGet, 'confirm GET #2 (retry) started');
  assert.equal(c1.last().epoch, 'e3', 'foreign empty epoch e3/0 accepted');
  assert.deepEqual(c1.last().archiveIds, ['target'], 'during accept(e3/0): target MUST remain hidden');

  // Release confirm GET #2 returning e3/0 [] -> retries exhaust -> rejects confirmationPending
  const rg2 = releaseGet;
  releaseGet = null;
  rg2();
  await assert.rejects(
    () => unarchivePromise,
    (err) => err.confirmationPending === true && !err.authoritativeConflict,
  );

  // Assert EVERY SINGLE emit from enqueue through exhaustion kept 'target' hidden!
  const allInFlightEmits = c1.states.slice(beforeUnarchiveIdx);
  assert.ok(allInFlightEmits.length >= 3);
  for (let i = 0; i < allInFlightEmits.length; i += 1) {
    assert.ok(
      allInFlightEmits[i].archiveIds.includes('target'),
      `emit #${i} MUST NOT briefly expose target (got ${JSON.stringify(allInFlightEmits[i].archiveIds)})`,
    );
  }
  assert.ok(c1.last().unconfirmedIds.has('target'));

  // --- Part B: Persisted minimal record survives dispose(), zero leak to u2, frame-0 restore on u1 ---
  const rawStored = storage.getItem(storageKeyU1);
  assert.ok(rawStored, 'minimal unconfirmed record persisted for u1');
  const parsedStored = JSON.parse(rawStored);
  assert.equal(parsedStored.length, 1);
  assert.deepEqual(Object.keys(parsedStored[0]).sort(), ['archived', 'epoch', 'id', 'keepHidden', 'seq']);
  assert.equal(parsedStored[0].id, 'target');
  assert.equal(parsedStored[0].keepHidden, true);

  c1.sync.dispose();
  assert.ok(storage.getItem(storageKeyU1), 'dispose MUST NOT wipe persisted protection');

  // Switch to u2 sharing same storage -> ZERO leak!
  const c2 = makeClient(
    () => Promise.resolve(frame([], 1, 'eu2')),
    { accountScopeKey: u2Scope, storage },
  );
  await c2.sync.start();
  assert.deepEqual(c2.last().archiveIds, []);
  assert.equal(c2.last().unconfirmedIds.size, 0);
  c2.sync.dispose();

  // Re-enter u1 with a SLOW initial GET -> frame-0 protection restores BEFORE GET resolves!
  let releaseReentryGet = null;
  let reentryMode = 'e3-empty';
  let nextPutMode = '422';
  const c1Re = makeClient(
    (change) => {
      if (!change) {
        if (reentryMode === 'hold-first') {
          return new Promise((resolve) => {
            releaseReentryGet = () => resolve(frame([], 0, 'e3'));
          });
        }
        if (reentryMode === 'e3-empty') return Promise.resolve(frame([], 0, 'e3'));
        if (reentryMode === 'e2-conflict') return Promise.resolve(frame(['target'], 3, 'e2'));
        if (reentryMode === 'e2-confirmed') return Promise.resolve(frame([], 2, 'e2'));
        return Promise.resolve(frame([], 0, 'e3'));
      }
      if (nextPutMode === '422') return Promise.reject(createArchiveHttpError(422, 'Validation failed'));
      if (nextPutMode === '500') return Promise.reject(createArchiveHttpError(500, 'Server error'));
      if (nextPutMode === 'e3-archive-ok') return Promise.resolve(frame(['target'], 1, 'e3'));
      return Promise.resolve(frame([], 1, 'e3'));
    },
    { confirmRetryDelaysMs: [2], accountScopeKey: u1Scope, storage },
  );
  reentryMode = 'hold-first';
  const reentryStartPromise = c1Re.sync.start();
  // Synchronous frame-0 emit BEFORE initial GET finishes!
  assert.ok(c1Re.states.length >= 1, 'frame-0 hydrated emit fired synchronously in start()');
  assert.deepEqual(c1Re.last().archiveIds, ['target'], 'frame-0 restores hidden protection before GET');
  assert.ok(c1Re.last().unconfirmedIds.has('target'), 'frame-0 restores unconfirmedIds before GET');

  reentryMode = 'e3-empty';
  releaseReentryGet();
  await reentryStartPromise;
  assert.deepEqual(c1Re.last().archiveIds, ['target'], 'still protected after e3/0 GET');
  assert.ok(c1Re.last().unconfirmedIds.has('target'));

  // --- Part C: New queued operation failing with 422 or 500 MUST NEVER drop existing guard ---
  nextPutMode = '422';
  await assert.rejects(() => c1Re.sync.setArchived('target', false), (e) => e.status === 422);
  assert.deepEqual(c1Re.last().archiveIds, ['target'], 'failed 422 unarchive MUST keep existing protection');
  assert.ok(c1Re.last().unconfirmedIds.has('target'));
  assert.equal(readPersistedUnconfirmedArchives(u1Scope, storage).length, 1);

  await assert.rejects(() => c1Re.sync.setArchived('target', true), (e) => e.status === 422);
  assert.deepEqual(c1Re.last().archiveIds, ['target'], 'failed 422 archive MUST keep existing protection');
  assert.ok(c1Re.last().unconfirmedIds.has('target'));

  nextPutMode = '500';
  await assert.rejects(() => c1Re.sync.setArchived('target', false), (e) => e.status === 500);
  assert.deepEqual(c1Re.last().archiveIds, ['target'], 'failed 500 MUST keep existing protection');
  assert.ok(c1Re.last().unconfirmedIds.has('target'));
  assert.equal(readPersistedUnconfirmedArchives(u1Scope, storage).length, 1);

  // --- Part D1: Queued opposite ops: op1(unarchive 422 fail) + op2(archive e3/1 ok) -> unlocks cleanly ---
  let queuedCall = 0;
  const cQ1 = makeClient(
    (change) => {
      if (!change) return Promise.resolve(frame([], 0, 'e3'));
      queuedCall += 1;
      if (queuedCall === 1) return Promise.reject(createArchiveHttpError(422, 'bad'));
      return Promise.resolve(frame(['target'], 1, 'e3'));
    },
    { confirmRetryDelaysMs: [2], accountScopeKey: u1Scope, storage },
  );
  c1Re.sync.dispose();
  await cQ1.sync.start();
  assert.deepEqual(cQ1.last().archiveIds, ['target']);
  const pFail = cQ1.sync.setArchived('target', false);
  const pOk = cQ1.sync.setArchived('target', true);
  await assert.rejects(() => pFail, (e) => e.status === 422);
  await pOk;
  assert.deepEqual(cQ1.last().archiveIds, ['target']);
  assert.equal(cQ1.last().unconfirmedIds.size, 0, 'explicit success unlocks persisted guard');
  assert.equal(readPersistedUnconfirmedArchives(u1Scope, storage).length, 0, 'storage cleaned on unlock');
  cQ1.sync.dispose();

  // --- Part D2: e1/5 [] (not hidden) -> op1(archive ok e1/6) + op2(unarchive PUT e2/2, confirm e3/0) -> op2 dynamically protects! ---
  let rD2 = 0;
  let wD2 = 0;
  const cD2 = makeClient(
    (change) => {
      if (!change) {
        rD2 += 1;
        return rD2 === 1 ? Promise.resolve(frame([], 5, 'e1')) : Promise.resolve(frame([], 0, 'e3'));
      }
      wD2 += 1;
      return wD2 === 1 ? Promise.resolve(frame(['target'], 6, 'e1')) : Promise.resolve(frame([], 2, 'e2'));
    },
    { confirmRetryDelaysMs: [2], accountScopeKey: u1Scope, storage },
  );
  await cD2.sync.start();
  const d2p1 = cD2.sync.setArchived('target', true);
  const d2p2 = cD2.sync.setArchived('target', false);
  await d2p1;
  await assert.rejects(() => d2p2, (e) => e.confirmationPending === true);
  assert.deepEqual(cD2.last().archiveIds, ['target'], 'op2 picked up post-op1 hidden state in drain()');
  assert.ok(cD2.last().unconfirmedIds.has('target'));
  assert.equal(readPersistedUnconfirmedArchives(u1Scope, storage).length, 1);

  // --- Part E1: Authoritative conflict (e2/3 [target]) unlocks & cleans persisted storage ---
  const cConflictUnlock = makeClient(
    () => Promise.resolve(frame(['target'], 3, 'e2')),
    { accountScopeKey: u1Scope, storage },
  );
  cD2.sync.dispose();
  await cConflictUnlock.sync.start();
  assert.deepEqual(cConflictUnlock.last().archiveIds, ['target']);
  assert.equal(cConflictUnlock.last().unconfirmedIds.size, 0, 'authoritative conflict e2/3 unlocks guard');
  assert.equal(readPersistedUnconfirmedArchives(u1Scope, storage).length, 0);
  cConflictUnlock.sync.dispose();

  // --- Part E2: Delete cleanup (clearConversation) unlocks & cleans persisted storage ---
  storage.setItem(
    storageKeyU1,
    JSON.stringify([{ id: 'target', archived: false, epoch: 'e2', seq: 2, keepHidden: true }]),
  );
  const cDel = makeClient(
    () => Promise.resolve(frame([], 0, 'e3')),
    { accountScopeKey: u1Scope, storage },
  );
  await cDel.sync.start();
  assert.ok(cDel.last().unconfirmedIds.has('target'));
  assert.deepEqual(cDel.last().archiveIds, ['target']);
  cDel.sync.clearConversation('target');
  assert.equal(cDel.last().unconfirmedIds.size, 0, 'delete cleanup unlocks guard');
  assert.deepEqual(cDel.last().archiveIds, []);
  assert.equal(readPersistedUnconfirmedArchives(u1Scope, storage).length, 0, 'delete cleanup removes persisted entry');
  cDel.sync.dispose();

  // --- Part E3: Explicit confirmation (e2/2 []) unlocks & cleans persisted storage ---
  storage.setItem(
    storageKeyU1,
    JSON.stringify([{ id: 'target', archived: false, epoch: 'e2', seq: 2, keepHidden: true }]),
  );
  const cConfirmUnlock = makeClient(
    () => Promise.resolve(frame([], 2, 'e2')),
    { accountScopeKey: u1Scope, storage },
  );
  await cConfirmUnlock.sync.start();
  assert.equal(cConfirmUnlock.last().unconfirmedIds.size, 0, 'authoritative e2/2 confirms & unlocks guard');
  assert.deepEqual(cConfirmUnlock.last().archiveIds, []);
  assert.equal(readPersistedUnconfirmedArchives(u1Scope, storage).length, 0);
  cConfirmUnlock.sync.dispose();
});
