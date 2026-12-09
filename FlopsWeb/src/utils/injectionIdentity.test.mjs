import test from 'node:test';
import assert from 'node:assert/strict';

import {
  injectionKeys,
  sameInjection,
  sameTaskEvent,
  taskEventKeys,
  injectionText,
  injectionBlock,
  upsertInjection,
  upsertTaskEventBlock,
  upsertTriggerTaskEventMessage,
  injectionBlocks,
  reconcileInjections,
  withoutPersistedInjections,
} from './injectionIdentity.mjs';

/** Exact legacy reference implementations prior to Set-indexed optimization. */
function legacyInjectionKeys(value) {
  const keys = [];
  const client = value?.client_msg_id || value?.metadata?.client_msg_id || value?.id;
  const message = value?._msg_id;
  if (client) keys.push(`input:${client}`);
  if (message) keys.push(`message:${message}`);
  return keys;
}

function legacySameInjection(a, b) {
  const keys = new Set(legacyInjectionKeys(a));
  return legacyInjectionKeys(b).some((key) => keys.has(key));
}

function legacyInjectionBlocks(messages) {
  return messages.flatMap((m) => (Array.isArray(m?.blocks) ? m.blocks.filter((b) => b?.type === 'user_injection') : []));
}

function legacyReconcileInjections(pending, blocks) {
  const next = pending.filter((item) => !blocks.some((block) => injectionText(block) && legacySameInjection(item, block)));
  return next.length === pending.length ? pending : next;
}

function legacyWithoutPersistedInjections(blocks, messages) {
  const persisted = legacyInjectionBlocks(messages);
  const next = blocks.filter(
    (block) =>
      block?.type !== 'user_injection' ||
      !persisted.some((saved) => injectionText(saved) && legacySameInjection(block, saved)),
  );
  return next.length === blocks.length ? blocks : next;
}

test('matching priority, numeric/string coercion, falsy IDs, empty IDs, and duplicate IDs parity', () => {
  // client_msg_id takes precedence over metadata.client_msg_id and id
  assert.deepEqual(
    injectionKeys({ client_msg_id: 'c1', metadata: { client_msg_id: 'm1' }, id: 'i1', _msg_id: 99 }),
    ['input:c1', 'message:99'],
  );
  assert.deepEqual(
    injectionKeys({ client_msg_id: '', metadata: { client_msg_id: 42 }, id: 'i1', _msg_id: 0 }),
    ['input:42'],
  );
  // Numeric vs string coercion parity
  assert.equal(sameInjection({ client_msg_id: 42 }, { id: '42' }), true);
  assert.equal(sameInjection({ _msg_id: 7 }, { _msg_id: '7' }), true);
  // Input key never collides with message key
  assert.equal(sameInjection({ client_msg_id: '42' }, { _msg_id: '42' }), false);
  // Empty/missing IDs never match each other
  assert.equal(sameInjection({ content: 'a' }, { content: 'a' }), false);
  assert.equal(sameInjection({ client_msg_id: '' }, { id: 0 }), false);

  const pending = [
    { client_msg_id: 'c1', content: 'p1' },
    { client_msg_id: 'c1', content: 'p1-dup' },
    { metadata: { client_msg_id: 42 }, content: 'p-num' },
    { _msg_id: 'm-empty-block', content: 'should-stay-empty-text-block' },
    { content: 'anon-1' },
    { content: 'anon-2' },
    { _msg_id: 'm-img', content: 'p-img' },
    { client_msg_id: 'stay', content: 'p-stay' },
  ];
  const blocks = [
    { type: 'user_injection', id: 'c1', content: 'saved c1' },
    { type: 'user_injection', client_msg_id: '42', content: 'saved 42' },
    { type: 'user_injection', _msg_id: 'm-empty-block', content: '   ' }, // empty text -> must NOT reconcile!
    { type: 'user_injection', _msg_id: 'm-img', content: [{ type: 'image_url', image_url: { url: 'x' } }] },
    { type: 'user_injection', content: 'anon-saved' }, // no IDs -> must NOT reconcile anon pending!
  ];

  const actual = reconcileInjections(pending, blocks);
  const expected = legacyReconcileInjections(pending, blocks);
  assert.deepEqual(actual, expected);
  assert.deepEqual(
    actual.map((x) => x.content),
    ['should-stay-empty-text-block', 'anon-1', 'anon-2', 'p-stay'],
  );

  // Referential identity when nothing is removed
  assert.equal(reconcileInjections(actual, []), actual);
  assert.equal(reconcileInjections(actual, [{ type: 'user_injection', client_msg_id: 'other', content: 'x' }]), actual);
  assert.equal(reconcileInjections(actual, [{ type: 'user_injection', client_msg_id: 'stay', content: '' }]), actual);
});

test('withoutPersistedInjections preserves streaming order, non-injection blocks, and referential identity', () => {
  const messages = [
    {
      role: 'assistant',
      blocks: [
        { type: 'text', content: 'hi', _msg_id: 'shared-id' },
        { type: 'user_injection', client_msg_id: 'c1', _msg_id: 'm1', content: 'persisted-1' },
        { type: 'user_injection', client_msg_id: 'c-blank', content: '   ' }, // empty text ignored
        { type: 'user_injection', id: 'c2', metadata: { flops_attachments: [{ name: 'a.pdf' }] } },
      ],
    },
    { role: 'user', content: 'plain user' },
  ];

  // Fast path: streamBlocks with no user_injection returns exact same reference
  const noInjStream = [
    { type: 'thinking', content: 'hmm' },
    { type: 'text', content: 'hello', _msg_id: 'm1' },
  ];
  assert.equal(withoutPersistedInjections(noInjStream, messages), noInjStream);

  // Mixed streamBlocks: removes only persisted user_injection blocks; keeps text/tool even with same IDs
  const mixed = [
    { type: 'text', content: 'lead', _msg_id: 'm1', client_msg_id: 'c1' },
    { type: 'user_injection', client_msg_id: 'c1', content: 'dup-of-c1' },
    { type: 'user_injection', _msg_id: 'm1', content: 'dup-of-m1' },
    { type: 'user_injection', client_msg_id: 'c-blank', content: 'stays-because-saved-was-blank' },
    { type: 'user_injection', metadata: { client_msg_id: 'c2' }, content: 'dup-of-attachment-c2' },
    { type: 'user_injection', content: 'anon-stays' },
    { type: 'user_injection', client_msg_id: 'live-only', content: 'live-stays' },
    { type: 'tool', tool_name: 'search', id: 'c1' },
  ];

  const actual = withoutPersistedInjections(mixed, messages);
  const expected = legacyWithoutPersistedInjections(mixed, messages);
  assert.deepEqual(actual, expected);
  assert.deepEqual(
    actual.map((b) => b.content || b.tool_name),
    ['lead', 'stays-because-saved-was-blank', 'anon-stays', 'live-stays', 'search'],
  );

  // Referential identity when no user_injection matches persisted
  assert.equal(withoutPersistedInjections(actual, messages), actual);
});

test('upsertInjection preserves minimum matching index and streaming order', () => {
  let blocks = [{ type: 'text', content: 'step 1' }];
  blocks = upsertInjection(blocks, { client_msg_id: 'c1', content: 'first' });
  blocks = upsertInjection(blocks, { _msg_id: 'm2', content: 'second' });
  // Cross-key match hits minimum index (1, not 2)
  blocks = upsertInjection(blocks, { client_msg_id: 'c1', _msg_id: 'm2', content: 'updated-first' });
  // Empty text is a no-op returning same reference
  const sameRef = upsertInjection(blocks, { client_msg_id: 'c3', content: '   ' });
  assert.equal(sameRef, blocks);
  assert.equal(blocks.length, 3);
  assert.equal(blocks[1].content, 'updated-first');
  assert.equal(blocks[2].content, 'second');
  assert.deepEqual(injectionBlock({ id: 'x', content: 'y' }).client_msg_id, 'x');
});

test('seeded fuzz differential parity across 100 synthetic scenarios', () => {
  let seed = 0x152026;
  const rand = () => {
    seed |= 0;
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const pick = (arr) => arr[Math.floor(rand() * arr.length)];
  const cids = ['c1', 'c2', 'c3', 'c4', 42, '', 0, undefined];
  const mids = ['m1', 'm2', 'm3', 7, '', undefined];
  const contents = ['hello', 'steer', '   ', '', [{ type: 'image_url', image_url: { url: 'u' } }], [{ type: 'text', text: 't' }]];

  function makeItem(type) {
    const cid = pick(cids);
    const metaCid = pick(cids);
    const idVal = pick(cids);
    const mid = pick(mids);
    return {
      type,
      ...(cid !== undefined ? { client_msg_id: cid } : null),
      ...(idVal !== undefined ? { id: idVal } : null),
      ...(mid !== undefined ? { _msg_id: mid } : null),
      ...(metaCid !== undefined || rand() < 0.2
        ? {
            metadata: {
              ...(metaCid !== undefined ? { client_msg_id: metaCid } : null),
              ...(rand() < 0.15 ? { flops_refs: [{ id: 1 }] } : null),
            },
          }
        : null),
      content: pick(contents),
    };
  }

  for (let trial = 0; trial < 100; trial++) {
    const pending = Array.from({ length: Math.floor(rand() * 20) }, () => makeItem('user_injection'));
    const streamBlocks = Array.from({ length: Math.floor(rand() * 25) }, () =>
      makeItem(pick(['user_injection', 'user_injection', 'text', 'tool'])),
    );
    const messages = Array.from({ length: Math.floor(rand() * 10) }, () => ({
      role: 'assistant',
      blocks:
        rand() < 0.85
          ? Array.from({ length: Math.floor(rand() * 12) }, () =>
              makeItem(pick(['user_injection', 'text', 'tool', 'thinking'])),
            )
          : null,
    }));

    assert.deepEqual(
      injectionBlocks(messages),
      legacyInjectionBlocks(messages),
      `trial=${trial}: injectionBlocks`,
    );
    assert.deepEqual(
      reconcileInjections(pending, streamBlocks),
      legacyReconcileInjections(pending, streamBlocks),
      `trial=${trial}: reconcileInjections`,
    );
    assert.deepEqual(
      withoutPersistedInjections(streamBlocks, messages),
      legacyWithoutPersistedInjections(streamBlocks, messages),
      `trial=${trial}: withoutPersistedInjections`,
    );
    for (let i = 0; i < Math.min(pending.length, streamBlocks.length); i++) {
      assert.equal(
        sameInjection(pending[i], streamBlocks[i]),
        legacySameInjection(pending[i], streamBlocks[i]),
        `trial=${trial}: sameInjection[${i}]`,
      );
    }
  }
});

test('task_event history/SSE deduplication merges by stable identity without hiding non-persisted mid-run cards', () => {
  const regMsg = {
    role: 'task_event',
    _msg_id: 'task-event-xwait:xw_123:registered',
    task_event: {
      kind: 'external_wait',
      wait_id: 'xw_123',
      phase: 'registered',
      notification_id: 'xwait:xw_123:registered',
      core_projection: { v: 1, state: 'opened', notification: { title: '报表已进入队列' } },
    },
  };
  const inlineSubagentPersisted = {
    role: 'assistant',
    blocks: [
      {
        type: 'task_event',
        _msg_id: 'task-event-sa-1',
        task_event: { kind: 'subagent_done', notification_id: 'sa-1', session_id: 'sess-1' },
      },
    ],
  };
  const messages = [regMsg, inlineSubagentPersisted];

  const streamBlocks = [
    { type: 'thinking', content: 'analyzing...' },
    // Same external_wait via wait_id+phase even without _msg_id -> deduplicated against standalone history card
    { type: 'task_event', task_event: { kind: 'external_wait', wait_id: 'xw_123', phase: 'registered' } },
    // Same subagent_done already persisted in assistant blocks -> deduplicated
    { type: 'task_event', task_event: { kind: 'subagent_done', notification_id: 'sa-1' } },
    // Different phase (terminal) NOT yet in history -> preserved in thinking stream!
    { type: 'task_event', _msg_id: 'task-event-xwait:xw_123:terminal', task_event: { kind: 'external_wait', wait_id: 'xw_123', phase: 'terminal' } },
    // Unpersisted wechat_message -> preserved in thinking stream!
    { type: 'task_event', _msg_id: 'task-event-wx-9', task_event: { kind: 'wechat_message', notification_id: 'wx-9' } },
  ];

  assert.equal(sameTaskEvent(regMsg, streamBlocks[1]), true);
  assert.ok(taskEventKeys(streamBlocks[1]).includes('te-xwait:xw_123:registered'));
  const filtered = withoutPersistedInjections(streamBlocks, messages);
  assert.deepEqual(
    filtered.map((b) => (b.type === 'task_event' ? b._msg_id : b.type)),
    ['thinking', 'task-event-xwait:xw_123:terminal', 'task-event-wx-9'],
  );

  // Trigger upsert merges into existing history card and preserves opened core_projection
  const merged = upsertTriggerTaskEventMessage([regMsg], {
    task_event: { kind: 'external_wait', wait_id: 'xw_123', phase: 'registered' },
    arrival: 'trigger',
  });
  assert.equal(merged.length, 1);
  assert.equal(merged[0].task_event.core_projection.notification.title, '报表已进入队列');

  // Inline block upsert deduplicates repeated SSE delivery
  const upserted = upsertTaskEventBlock(
    [{ type: 'task_event', task_event: { kind: 'external_wait', wait_id: 'xw_9', phase: 'terminal' } }],
    {
      _msg_id: 'task-event-xwait:xw_9:terminal',
      task_event: {
        kind: 'external_wait', wait_id: 'xw_9', phase: 'terminal',
        core_projection: { v: 1, state: 'opened', notification: { title: '完成' } },
      },
    },
  );
  assert.equal(upserted.length, 1);
  assert.equal(upserted[0].task_event.core_projection.notification.title, '完成');
});

test('a pre-output injection already rendered as a user bubble suppresses its replay block', () => {
  const metadata = { client_msg_id: 'ref-only', flops_refs: [{ kind: 'browser_tab_full' }] };
  const saved = { role: 'user', arrival: 'injection', _msg_id: 'msg-ref', content: '', metadata };
  const live = { type: 'user_injection', _msg_id: 'msg-ref', content: '', metadata };
  assert.deepEqual(withoutPersistedInjections([live], [saved]), []);
  assert.deepEqual(withoutPersistedInjections([live], [{ ...saved, arrival: 'trigger' }]), [live]);
});
