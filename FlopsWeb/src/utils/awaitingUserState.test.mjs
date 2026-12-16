import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  mergeAwaitingUserFromList,
  reduceAwaitingUserFromEvent,
  removeConversationFromAwaitingUser,
  resolveConversationRowStatus,
} from './awaitingUserState.js';

const __dirname = dirname(fileURLToPath(import.meta.url));
const webSrcRoot = dirname(__dirname);

test('reduceAwaitingUserFromEvent: complete snapshot replaces, null/missing snapshot preserves existing state', () => {
  const initial = { c1: true, c2: true };

  // P1-2: 不完整快照 awaiting_user: null 绝不误清既有等待态
  const afterIncomplete = reduceAwaitingUserFromEvent(initial, {
    type: 'inbox_snapshot',
    running: null,
    awaiting_user: null,
    unread: {},
  });
  assert.equal(afterIncomplete, initial);
  assert.deepEqual(afterIncomplete, { c1: true, c2: true });

  // 兼容旧服务端：inbox_snapshot 缺 awaiting_user 字段同样不误清
  const afterLegacy = reduceAwaitingUserFromEvent(initial, {
    type: 'inbox_snapshot',
    running: { c1: true },
    unread: {},
  });
  assert.equal(afterLegacy, initial);

  // 完整快照：过滤非 true 项并整表替换
  const afterFull = reduceAwaitingUserFromEvent(initial, {
    type: 'inbox_snapshot',
    awaiting_user: { c2: true, c3: false, c4: true },
  });
  assert.deepEqual(afterFull, { c2: true, c4: true });

  // 增量事件：置位与清除
  const afterAdd = reduceAwaitingUserFromEvent(afterFull, {
    type: 'conversation_awaiting_user',
    conversation_id: 'c5',
    awaiting: true,
    kind: 'ask_user_question',
  });
  assert.deepEqual(afterAdd, { c2: true, c4: true, c5: true });

  const afterClear = reduceAwaitingUserFromEvent(afterAdd, {
    type: 'conversation_awaiting_user',
    conversation_id: 'c2',
    awaiting: false,
    reason: 'resolved',
  });
  assert.deepEqual(afterClear, { c4: true, c5: true });
});

test('mergeAwaitingUserFromList & removeConversationFromAwaitingUser: merges list flags, ignores legacy items, cleans on delete', () => {
  const prev = { c1: true, c2: true };
  const merged = mergeAwaitingUserFromList(prev, [
    { id: 'c1', chat_v2_awaiting_user: false },
    { id: 'c2' }, // 旧服务端未带字段 -> 保留原态
    { id: 'c3', chat_v2_awaiting_user: true },
  ]);
  assert.deepEqual(merged, { c2: true, c3: true });

  const afterDelete = removeConversationFromAwaitingUser(merged, 'c2');
  assert.deepEqual(afterDelete, { c3: true });
});

test('resolveConversationRowStatus: strict priority awaiting_user > running > bg_tasks > unread', () => {
  assert.equal(
    resolveConversationRowStatus({ awaitingUser: true, running: true, hasBgTasks: true, unread: true }),
    'awaiting_user',
  );
  assert.equal(
    resolveConversationRowStatus({ awaitingUser: false, running: true, hasBgTasks: true, unread: true }),
    'running',
  );
  assert.equal(
    resolveConversationRowStatus({ awaitingUser: false, running: false, hasBgTasks: true, unread: true }),
    'bg_tasks',
  );
  assert.equal(
    resolveConversationRowStatus({ awaitingUser: false, running: false, hasBgTasks: false, unread: true }),
    'unread',
  );
  assert.equal(
    resolveConversationRowStatus({ awaitingUser: false, running: false, hasBgTasks: false, unread: false }),
    null,
  );
});

test('ConversationList.jsx & CSS wire incomplete-snapshot guard, delete cleanup, and white speech-bubble ellipsis light/dark styling', () => {
  const jsx = readFileSync(join(webSrcRoot, 'components/ConversationList.jsx'), 'utf8');
  const css = readFileSync(join(webSrcRoot, 'components/ConversationList.css'), 'utf8');

  // 确认 ConversationList 使用了 awaitingUserState 并在 delete 时清理本地 awaiting
  assert.match(jsx, /reduceAwaitingUserFromEvent/);
  assert.match(jsx, /mergeAwaitingUserFromList/);
  assert.match(jsx, /removeConversationFromAwaitingUser/);
  assert.match(jsx, /msg\.awaiting_user &&[\s\S]*typeof msg\.awaiting_user === 'object'/);
  assert.match(jsx, /className="inbox-awaiting-user"/);
  assert.match(jsx, /M7\.9 20A9 9 0 1 0 4 16\.1L2 22Z/);
  assert.doesNotMatch(jsx, /M9\.4 9\.2a2\.7/);
  // 打开会话点击 handler 不清 awaiting
  const clickBlock = jsx.slice(jsx.indexOf('const handleConversationClick'), jsx.indexOf('const handleDeleteConversation'));
  assert.doesNotMatch(clickBlock, /setChatV2AwaitingByConv/);

  // CSS：浅色 #52525b 圆形衬底 + #ffffff 白色图标；暗色 transparent + #ffffff
  assert.match(css, /\.inbox-awaiting-user\s*\{[\s\S]*background:\s*#52525b;[\s\S]*color:\s*#ffffff;/);
  assert.match(css, /html\[data-theme='dark'\]\s+\.inbox-awaiting-user\s*\{[\s\S]*background:\s*transparent;[\s\S]*color:\s*#ffffff;/);
});
