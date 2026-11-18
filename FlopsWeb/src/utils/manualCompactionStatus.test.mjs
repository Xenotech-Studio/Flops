import assert from 'node:assert/strict';
import test from 'node:test';

import { manualCompactionStatusForUi } from './manualCompactionStatus.js';

test('maps recovered running and terminal compaction states', () => {
  assert.equal(manualCompactionStatusForUi({ status: 'idle' }), null);
  assert.deepEqual(
    manualCompactionStatusForUi({ status: 'running', message: '正在压缩当前对话上下文…' }),
    { state: 'running', message: '正在压缩当前对话上下文…' },
  );
  assert.deepEqual(
    manualCompactionStatusForUi({ status: 'compacted', compacted: true, generation: 3 }),
    { state: 'compacted', message: '已完成上下文压缩（第 3 代）' },
  );
  assert.deepEqual(
    manualCompactionStatusForUi({ status: 'failed', message: '摘要请求超时，请稍后重试。' }),
    { state: 'error', message: '摘要请求超时，请稍后重试。' },
  );
});

test('keeps duplicate conflict busy and unknown explicit', () => {
  assert.equal(
    manualCompactionStatusForUi({ status: 'conflict', code: 'compaction_in_progress' }).state,
    'running',
  );
  assert.deepEqual(manualCompactionStatusForUi({ status: 'unknown' }), {
    state: 'error',
    message: '暂时无法确认压缩状态，请稍后刷新。',
  });
});
