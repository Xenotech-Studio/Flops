import test from 'node:test';
import assert from 'node:assert/strict';
import {reduceBackgroundTasks, cloudTaskEntries} from '../FlopsWeb/src/flops-chat-ui/backgroundTasks.js';

const cloud = id => ({kind: 'flops_conversation', conversationId: id, status: 'waiting_notification'});
test('lost completion reconciles only cloud entries; other conversations and executors survive', () => {
  let state = reduceBackgroundTasks({}, {type: 'inbox_snapshot', cloud_revision: '100',
    tasks: {parent: ['codex', 'claude'], other: ['cursor']},
    cloud_tasks: {parent: {'flops:done': cloud('done'), 'flops:live': cloud('live')},
      other: {'flops:other': cloud('other')}}});
  state = reduceBackgroundTasks(state, {type: 'cloud_background', cloud_revision: '102',
    cloud_tasks: {parent: {'flops:live': cloud('live')}, other: {'flops:other': cloud('other')}}});
  assert.deepEqual(Object.keys(state.parent).sort(), ['claude', 'codex', 'flops:live']);
  assert.deepEqual(Object.keys(state.other).sort(), ['cursor', 'flops:other']);
  const before = state;
  state = reduceBackgroundTasks(state, {type: 'cloud_background', cloud_revision: '101',
    cloud_tasks: {parent: {'flops:done': cloud('done')}}});
  assert.deepEqual(state, before);
  assert.deepEqual(cloudTaskEntries(state.parent).map(e => e.task.conversationId), ['live']);
  state = reduceBackgroundTasks(state, {type: 'task_status', conversation_id: 'parent', task_id: 'codex', status: 'exited'});
  assert.deepEqual(Object.keys(state.parent).sort(), ['claude', 'flops:live']);
});

test('reconnect replaces stale tasks and duplicate cloud snapshots remain idempotent', () => {
  let state = reduceBackgroundTasks({}, {type: 'inbox_snapshot', tasks: {}, cloud_revision: '100',
    cloud_tasks: {parent: {'flops:done': cloud('done')}}});
  const reconnect = {type: 'inbox_snapshot', tasks: {other: ['still-running']},
    cloud_revision: '200', cloud_tasks: {other: {'flops:live': cloud('live')}}};
  state = reduceBackgroundTasks(state, reconnect);
  assert.equal(state.parent, undefined);
  assert.deepEqual(reduceBackgroundTasks(state, reconnect), state);
  assert.equal(cloudTaskEntries(state.other).length, 1);
});
