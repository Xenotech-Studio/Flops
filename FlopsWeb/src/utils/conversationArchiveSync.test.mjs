import test from 'node:test';
import assert from 'node:assert/strict';
import {
  createArchiveHttpError,
  createConversationArchiveSync,
  projectArchiveIds,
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
  for (let i = 0; i < 16; i += 1) await Promise.resolve();
}

function makeClient(request) {
  const states = [];
  const errors = [];
  const sync = createConversationArchiveSync({
    request,
    onChange: (state) => states.push(state),
    onError: (err) => errors.push(err),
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

test('rapid archive -> unarchive -> archive stays serial without SSE echo flicker', async () => {
  const calls = [];
  const responses = [deferred(), deferred(), deferred()];
  const c = makeClient((change) => {
    if (!change) return Promise.resolve(frame([], 0));
    calls.push(change);
    return responses[calls.length - 1].promise;
  });

  await c.sync.start();
  assert.equal(c.last().supported, true);
  assert.deepEqual(c.last().archiveIds, []);

  const p1 = c.sync.setArchived('a', true);
  assert.deepEqual(c.last().archiveIds, ['a']);
  const p2 = c.sync.setArchived('a', false);
  assert.deepEqual(c.last().archiveIds, []);
  const p3 = c.sync.setArchived('a', true);
  assert.deepEqual(c.last().archiveIds, ['a']);
  assert.equal(calls.length, 1);

  // SSE echo for op 1 arrives before HTTP response 1
  c.sync.receive(frame(['a'], 1));
  assert.deepEqual(c.last().archiveIds, ['a']);
  responses[0].resolve(frame(['a'], 1));
  await p1;
  await flush();
  assert.equal(calls.length, 2);
  // Op 2 and Op 3 still projected -> UI stays ['a'] without flickering to []
  assert.deepEqual(c.last().archiveIds, ['a']);

  c.sync.receive(frame([], 2));
  assert.deepEqual(c.last().archiveIds, ['a']);
  responses[1].resolve(frame([], 2));
  await p2;
  await flush();
  assert.equal(calls.length, 3);
  assert.deepEqual(c.last().archiveIds, ['a']);

  responses[2].resolve(frame(['a'], 3));
  await p3;
  await flush();
  // Stale SSE cannot roll back seq 3
  c.sync.receive(frame([], 2));
  assert.deepEqual(c.last().archiveIds, ['a']);
  assert.deepEqual(calls, [
    { id: 'a', archived: true },
    { id: 'a', archived: false },
    { id: 'a', archived: true },
  ]);
});

test('first SSE snapshot on reconnect accepts rollback and fences stale HTTP responses', async () => {
  const readDef = deferred();
  const writeDef = deferred();
  let reads = 0;
  const c = makeClient((change) => {
    if (!change) {
      reads += 1;
      return reads === 1 ? Promise.resolve(frame(['before'], 9, 'gen-a')) : readDef.promise;
    }
    return writeDef.promise;
  });

  await c.sync.start();
  assert.deepEqual(c.last().archiveIds, ['before']);

  const readPromise = c.sync.refresh({ silentOnError: true });
  const writePromise = c.sync.setArchived('before', false);
  await flush();

  // New SSE connection delivers authoritative lower seq
  c.sync.receive(frame(['restored-backup'], 4, 'gen-a'), { authoritative: true });
  // Stale HTTP responses finish afterwards and must be fenced off
  readDef.resolve(frame(['old-read'], 9, 'gen-a'));
  writeDef.resolve(frame(['old-write'], 10, 'gen-a'));
  await Promise.all([readPromise, writePromise]);

  assert.deepEqual(c.last().archiveIds, ['restored-backup']);
  assert.equal(c.last().seq, 4);

  // Subsequent same-epoch higher seq applies, duplicate ignored
  c.sync.receive(frame(['latest'], 7, 'gen-a'));
  c.sync.receive(frame(['duplicate'], 7, 'gen-a'));
  assert.deepEqual(c.last().archiveIds, ['latest']);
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
  assert.deepEqual(c.last().archiveIds, []);

  const beforeIdx = c.states.length;
  await c.sync.setArchived('written', true);
  assert.equal(reads, 2);
  assert.deepEqual(c.last().archiveIds, ['written']);
  assert.equal(c.last().epoch, 'durable-uuid');
  // Every emitted state after clicking archive kept 'written' archived (zero flicker)
  assert.ok(c.states.slice(beforeIdx).every((s) => s.archiveIds.includes('written')));

  // Stale frame from an old epoch triggers GET confirmation and cannot overwrite
  c.sync.receive(frame(['stale-other-epoch'], 999, 'old-epoch'));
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
    assert.deepEqual(c.last().archiveIds, []);

    await assert.rejects(() => c.sync.setArchived('c1', true), (err) => err.archiveUnsupported === true);

    // Server upgraded mid-session and SSE delivers conversation_archives
    c.sync.receive(frame(['c1'], 1, 'upgraded'), { authoritative: true });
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

test('dispose on account switch drops delayed responses and stops queued writes', async () => {
  const writeDef = deferred();
  let writes = 0;
  const c = makeClient((change) => {
    if (!change) return Promise.resolve(frame([], 0));
    writes += 1;
    return writeDef.promise;
  });

  await c.sync.start();
  const p1 = c.sync.setArchived('priv-1', true);
  const p2 = c.sync.setArchived('priv-2', true);
  const countBeforeDispose = c.states.length;

  c.sync.dispose();
  await assert.rejects(() => p1, (err) => err.disposed === true);
  await assert.rejects(() => p2, (err) => err.disposed === true);

  writeDef.resolve(frame(['priv-1'], 1));
  await flush();
  c.sync.receive(frame(['leaked'], 99), { authoritative: true });
  assert.equal(c.states.length, countBeforeDispose);
  assert.equal(writes, 1);
});
