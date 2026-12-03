import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

test('SubagentViewModal memoizes ChatMessageList with stable hoisted callbacks and context value', () => {
  const src = fs.readFileSync(new URL('./SubagentViewModal.jsx', import.meta.url), 'utf8');
  assert.match(src, /const EMPTY_OBJECT = Object\.freeze\(\{\}\);/);
  assert.match(src, /const NOOP = \(\) => \{\};/);
  assert.match(src, /const NOOP_DIAG = \(\) => undefined;/);
  assert.match(src, /const MemoChatMessageList = memo\(ChatMessageList\);/);
  assert.match(src, /<ToolCardDiagContext\.Provider value=\{NOOP_DIAG\}>/);
  assert.match(src, /<MemoChatMessageList[\s\S]*?stickyExpandVisibleByKey=\{EMPTY_OBJECT\}[\s\S]*?fileCardScrollRefs=\{EMPTY_OBJECT\}/);
  assert.doesNotMatch(src, /ToolCardDiagContext\.Provider value=\{\(\) => undefined\}/);
});
