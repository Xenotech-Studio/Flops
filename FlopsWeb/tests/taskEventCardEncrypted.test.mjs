/** R1 regression: verify ACTUAL Web TaskEventCard renders encrypted subagent_done cards (success, failure, locked) and legacy plaintext cards. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';

const rootDir = fileURLToPath(new URL('../', import.meta.url));
const desktopJsdom = createRequire(new URL('../../FlopsDesktop/package.json', import.meta.url));
const { JSDOM } = desktopJsdom('jsdom');

const bundled = await build({
  stdin: {
    contents: `
      export { default as TaskEventCard } from './src/components/TaskEventCard.jsx';
    `,
    resolveDir: rootDir,
    loader: 'jsx',
  },
  jsx: 'automatic',
  bundle: true,
  format: 'cjs',
  platform: 'node',
  external: ['react', 'react-dom', 'react/jsx-runtime', 'lucide-react'],
  plugins: [
    {
      name: 'resolve-aliases-and-stub-css',
      setup(b) {
        b.onResolve({ filter: /\.css$/ }, () => ({ path: 'empty.css', namespace: 'stub' }));
        b.onLoad({ filter: /.*/, namespace: 'stub' }, () => ({ contents: '', loader: 'js' }));
        b.onResolve({ filter: /\?url$/ }, () => ({ path: 'asset-url', namespace: 'url-stub' }));
        b.onLoad({ filter: /.*/, namespace: 'url-stub' }, () => ({ contents: 'export default "";', loader: 'js' }));
        b.onResolve({ filter: /^@\// }, (args) => ({
          path: fileURLToPath(new URL(`./src/${args.path.slice(2)}`, import.meta.url.replace(/tests\/.*$/, ''))),
        }));
        b.onResolve({ filter: /^@flops\/overlay-events$/ }, () => ({
          path: fileURLToPath(new URL('./src/flowtask-core/ui/overlay/overlayEvents.js', import.meta.url.replace(/tests\/.*$/, ''))),
        }));
      },
    },
  ],
  write: false,
});

const require = createRequire(import.meta.url);
const mod = { exports: {} };
new Function('require', 'module', 'exports', bundled.outputFiles[0].text)(require, mod, mod.exports);
const { TaskEventCard } = mod.exports;

function mountAndOpen(props) {
  const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost/' });
  globalThis.window = dom.window;
  globalThis.document = dom.window.document;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = dom.window.document.getElementById('root');
  const root = createRoot(container);
  act(() => {
    root.render(React.createElement(TaskEventCard, props));
  });
  const headBtn = container.querySelector('button.task-event-head');
  assert.ok(headBtn, 'TaskEventCard head button must render');
  act(() => {
    headBtn.click();
  });
  const text = container.textContent || '';
  act(() => {
    root.unmount();
  });
  dom.window.close();
  return text;
}

test('Web TaskEventCard renders decrypted conclusion & title for encrypted_content_only subagent_done', () => {
  const decryptedContent = [
    '【子 agent 完成 · Codex CLI】',
    '- 标题: Web 加密任务标题',
    '- session_id: sess-web-enc-1  (agent_type=codex)',
    '- 完成时间: 2026-12-15T00:00:00Z',
    '',
    '【它的结论（末条回复摘要 / 输出尾部）】',
    'WEB_ENCRYPTED_CONCLUSION_VISIBLE_123',
    '',
    '要看完整过程/结果：subagent_get_session(agent_type="codex", session_id="sess-web-enc-1")；要它继续做：subagent_continue(agent_type="codex", session_id=…, prompt=…)。',
  ].join('\n');

  const text = mountAndOpen({
    conversationId: 'conv-web-enc-1',
    conversationLocked: false,
    variant: 'trigger',
    taskEvent: {
      kind: 'subagent_done',
      subagent_kind: 'codex',
      session_id: 'sess-web-enc-1',
      task_id: 'task-web-enc-1',
      status: 'done',
      agent_ok: true,
      exit_code: 0,
      encrypted_content_only: true,
    },
    content: decryptedContent,
  });

  assert.ok(text.includes('Web 加密任务标题'), `Expected decrypted title in rendered card: ${text}`);
  assert.ok(text.includes('WEB_ENCRYPTED_CONCLUSION_VISIBLE_123'), `Expected decrypted conclusion in rendered card: ${text}`);
});

test('Web TaskEventCard renders decrypted terminal_error for failed encrypted_content_only subagent_done', () => {
  const decryptedFail = [
    '【子 agent 完成 · Cursor】',
    '- session_id: sess-web-fail-2  (agent_type=cursor)',
    '- 状态: failed (exit_code=1)',
    '【原始终止错误】',
    '{"code":"cli_crash","message":"WEB_SECRET_FAIL_ERROR_456"}',
    '',
    '要看完整过程/结果：subagent_get_session(agent_type="cursor", session_id="sess-web-fail-2")；要它继续做：subagent_continue(agent_type="cursor", session_id=…, prompt=…)。',
  ].join('\n');

  const text = mountAndOpen({
    conversationId: 'conv-web-enc-2',
    conversationLocked: false,
    variant: 'trigger',
    taskEvent: {
      kind: 'subagent_done',
      subagent_kind: 'cursor',
      session_id: 'sess-web-fail-2',
      task_id: 'task-web-fail-2',
      status: 'failed',
      agent_ok: false,
      exit_code: 1,
      encrypted_content_only: true,
    },
    content: decryptedFail,
  });

  assert.ok(text.includes('WEB_SECRET_FAIL_ERROR_456'), `Expected decrypted failure message in rendered card: ${text}`);
});

test('Web TaskEventCard renders unlock notice when locked and keeps non-encrypted legacy card intact', () => {
  const lockedText = mountAndOpen({
    conversationId: 'conv-web-locked',
    conversationLocked: true,
    variant: 'trigger',
    taskEvent: {
      kind: 'subagent_done',
      subagent_kind: 'agy',
      session_id: 'sess-web-locked',
      status: 'done',
      agent_ok: true,
      encrypted_content_only: true,
    },
    content: '',
  });
  assert.ok(lockedText.includes('解锁后可查看加密完成内容'), `Expected unlock notice: ${lockedText}`);

  const plainText = mountAndOpen({
    conversationId: 'conv-web-plain',
    conversationLocked: false,
    variant: 'trigger',
    taskEvent: {
      kind: 'subagent_done',
      subagent_kind: 'codex',
      session_id: 'sess-web-plain',
      status: 'done',
      agent_ok: true,
      title: 'Legacy Plain Title',
      summary: 'LEGACY_PLAIN_SUMMARY_789',
    },
    content: 'raw fallback',
  });
  assert.ok(plainText.includes('Legacy Plain Title'));
  assert.ok(plainText.includes('LEGACY_PLAIN_SUMMARY_789'));
});
