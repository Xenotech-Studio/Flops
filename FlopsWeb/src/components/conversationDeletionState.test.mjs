import test from 'node:test';
import assert from 'node:assert/strict';
import {
  isConversationDeleting,
  markConversationDeletingInList,
  parseDeleteConversationError,
} from './conversationDeletionState.js';
import { conversationListFingerprint } from '../utils/sidebarSnapshotCache.js';

test('conversationListFingerprint reflects deleting state and deletion_error changes', () => {
  const base = [{ id: 'c1', updated_at: '2026-12-24T00:00:00Z', title: 'T1' }];
  const deleting = [{
    id: 'c1',
    updated_at: '2026-12-24T00:00:00Z',
    title: 'T1',
    deleting: true,
    deletion_state: 'deleting',
    deletion_error: 'FlowDoc 503',
  }];
  const deletingErr2 = [{ ...deleting[0], deletion_error: 'FlowDoc 409' }];
  assert.notEqual(conversationListFingerprint(base), conversationListFingerprint(deleting));
  assert.notEqual(conversationListFingerprint(deleting), conversationListFingerprint(deletingErr2));
});

test('isConversationDeleting detects deleting boolean and deletion_state', () => {
  assert.equal(isConversationDeleting({ id: 'c1' }), false);
  assert.equal(isConversationDeleting({ id: 'c1', deleting: true }), true);
  assert.equal(isConversationDeleting({ id: 'c1', deletion_state: 'deleting' }), true);
});

test('parseDeleteConversationError identifies pending recovery and in-progress responses', () => {
  const r503 = parseDeleteConversationError(503, {
    detail: {
      code: 'conversation_delete_pending_recovery',
      deletion_state: 'deleting',
      retryable: true,
      message: '草稿清理暂时失败，后台将自动重试',
    },
  });
  assert.equal(r503.pendingRecovery, true);
  assert.equal(r503.retryable, true);
  assert.equal(r503.code, 'conversation_delete_pending_recovery');
  assert.match(r503.message, /后台将自动重试/);

  const r409 = parseDeleteConversationError(409, {
    detail: { code: 'conversation_run_active', message: '有正在运行的任务' },
  });
  assert.equal(r409.pendingRecovery, false);
  assert.equal(r409.retryable, false);
});

test('markConversationDeletingInList marks only the target conversation as deleting', () => {
  const next = markConversationDeletingInList(
    [{ id: 'a', title: 'A' }, { id: 'b', title: 'B' }],
    'a',
    'FlowDoc 503',
  );
  assert.equal(isConversationDeleting(next[0]), true);
  assert.equal(next[0].deletion_error, 'FlowDoc 503');
  assert.equal(isConversationDeleting(next[1]), false);
});
