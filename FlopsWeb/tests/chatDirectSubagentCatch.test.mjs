import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const WEB_ROOT = path.resolve(__dirname, '..');
const CHAT_JSX_PATH = path.join(WEB_ROOT, 'src', 'pages', 'Chat.jsx');

function extractBraceBlock(source, startIdx) {
  let depth = 0;
  let inSingle = false;
  let inDouble = false;
  let inTemplate = false;
  let inLineComment = false;
  let inBlockComment = false;
  let openIdx = -1;
  for (let i = startIdx; i < source.length; i += 1) {
    const ch = source[i];
    const next = source[i + 1];
    if (inLineComment) {
      if (ch === '\n') inLineComment = false;
      continue;
    }
    if (inBlockComment) {
      if (ch === '*' && next === '/') {
        inBlockComment = false;
        i += 1;
      }
      continue;
    }
    if (inSingle) {
      if (ch === '\\') { i += 1; continue; }
      if (ch === "'") inSingle = false;
      continue;
    }
    if (inDouble) {
      if (ch === '\\') { i += 1; continue; }
      if (ch === '"') inDouble = false;
      continue;
    }
    if (inTemplate) {
      if (ch === '\\') { i += 1; continue; }
      if (ch === '`') inTemplate = false;
      continue;
    }
    if (ch === '/' && next === '/') { inLineComment = true; i += 1; continue; }
    if (ch === '/' && next === '*') { inBlockComment = true; i += 1; continue; }
    if (ch === "'") { inSingle = true; continue; }
    if (ch === '"') { inDouble = true; continue; }
    if (ch === '`') { inTemplate = true; continue; }
    if (ch === '{') {
      if (openIdx === -1) openIdx = i;
      depth += 1;
    } else if (ch === '}') {
      depth -= 1;
      if (depth === 0 && openIdx !== -1) {
        return source.slice(openIdx, i + 1);
      }
    }
  }
  throw new Error(`Unclosed brace block starting at ${startIdx}`);
}

test('FlopsWeb/src/pages/Chat.jsx has zero ESLint no-undef errors (catches durableRecord out-of-scope bug)', () => {
  const eslintBin = path.join(WEB_ROOT, 'node_modules', '.bin', 'eslint');
  let rawOut = '';
  try {
    rawOut = execFileSync(
      eslintBin,
      ['--format', 'json', CHAT_JSX_PATH],
      { cwd: WEB_ROOT, encoding: 'utf8' },
    );
  } catch (err) {
    rawOut = String(err.stdout || '');
  }
  const results = JSON.parse(rawOut);
  assert.equal(results.length, 1);
  const noUndefErrors = (results[0].messages || []).filter((m) => m.ruleId === 'no-undef');
  assert.deepEqual(noUndefErrors, [], `Unexpected no-undef errors in Chat.jsx: ${JSON.stringify(noUndefErrors)}`);
});

test('Real Chat.jsx sendMessage catch block recovers HTTP 400/403 before inputAccepted without ReferenceError and respects inputAccepted', () => {
  const src = fs.readFileSync(CHAT_JSX_PATH, 'utf8');
  const marker = 'const recoveryCtx = directSubagentCheck?.recoveryContext;';
  const idx = src.indexOf(marker);
  assert.ok(idx > 0, 'sendMessage catch block marker must exist in Chat.jsx');
  const catchStart = src.lastIndexOf('catch (error)', idx);
  assert.ok(catchStart > 0 && idx - catchStart < 120);
  const catchBlock = extractBraceBlock(src, catchStart);

  // Compile and execute the EXACT extracted catch block in strict mode (no `durableRecord` in scope!)
  const runner = new vm.Script(`'use strict'; (function runCatch(ctx) {
    const {
      error, directSubagentCheck, inputAccepted, clientMessageId,
      pendingInputRecord, setDirectInputs, directSubagentRef,
      isContinueAgent, streamAc, conversationIdRef, streamConvId,
      setMessages, console,
    } = ctx;
    ${catchBlock}
  })`);

  const runWith = ({ error, inputAccepted }) => {
    const discarded = [];
    const recovered = [];
    const errorMessages = [];
    let directInputs = [{ id: 'cmid-1', pending: true, local_pending: false }];
    const fn = runner.runInThisContext();
    fn({
      error,
      directSubagentCheck: {
        recoveryContext: {
          command: { command: '/codex', agent_type: 'codex' },
          background: true,
          rawPrompt: 'verbatim prompt\nline 2',
        },
      },
      inputAccepted,
      clientMessageId: 'cmid-1',
      pendingInputRecord: {
        scope: 'scope-web',
        outbox: { discard: (scope, id) => discarded.push([scope, id]) },
      },
      setDirectInputs: (updater) => { directInputs = updater(directInputs); },
      directSubagentRef: {
        current: { recoverAutoResumeToComposer: (payload) => recovered.push(payload) },
      },
      isContinueAgent: false,
      streamAc: { signal: { aborted: false } },
      conversationIdRef: { current: 'conv-1' },
      streamConvId: 'conv-1',
      setMessages: (updater) => { errorMessages.push(...updater([])); },
      console: { error: () => {} },
    });
    return { discarded, recovered, errorMessages, directInputs };
  };

  // 1) HTTP 400 before inputAccepted -> discards pendingInputRecord.outbox, recovers draft, zero ReferenceError!
  const err400 = Object.assign(new Error('上一轮未调用 codex'), { status: 400 });
  const r400 = runWith({ error: err400, inputAccepted: false });
  assert.deepEqual(r400.discarded, [['scope-web', 'cmid-1']]);
  assert.equal(r400.directInputs.length, 0);
  assert.equal(r400.errorMessages.length, 0);
  assert.equal(r400.recovered.length, 1);
  assert.equal(r400.recovered[0].rawPrompt, 'verbatim prompt\nline 2');
  assert.equal(r400.recovered[0].background, true);

  // 2) HTTP 403 before inputAccepted -> also recovers cleanly
  const err403 = Object.assign(new Error('无权访问设备'), { status: 403 });
  const r403 = runWith({ error: err403, inputAccepted: false });
  assert.deepEqual(r403.discarded, [['scope-web', 'cmid-1']]);
  assert.equal(r403.recovered.length, 1);

  // 3) Mid-stream error AFTER inputAccepted=true -> MUST NOT recover or discard outbox!
  const rAccepted = runWith({ error: err400, inputAccepted: true });
  assert.deepEqual(rAccepted.discarded, []);
  assert.equal(rAccepted.recovered.length, 0);
  assert.equal(rAccepted.errorMessages.length, 1);

  // 4) HTTP 409 Conflict (same client_msg_id with different payload) -> MUST NOT trigger auto_resume recovery!
  const err409 = Object.assign(new Error('client_msg_id already belongs to a different message'), { status: 409 });
  const r409 = runWith({ error: err409, inputAccepted: false });
  assert.deepEqual(r409.discarded, []);
  assert.equal(r409.recovered.length, 0);
  assert.equal(r409.errorMessages.length, 1);
});

test('Real Chat.jsx enqueueMessage catch block recovers HTTP 400/403 cleanly, discards durableRecord, and never recovers on 409 Conflict', () => {
  const src = fs.readFileSync(CHAT_JSX_PATH, 'utf8');
  const marker = 'const recoveryCtx = dsQueueCheck?.recoveryContext;';
  const idx = src.indexOf(marker);
  assert.ok(idx > 0, 'enqueueMessage catch block marker must exist in Chat.jsx');
  const catchStart = src.lastIndexOf('catch (e)', idx);
  assert.ok(catchStart > 0 && idx - catchStart < 120);
  const catchBlock = extractBraceBlock(src, catchStart);

  const runner = new vm.Script(`'use strict'; (function runQueueCatch(ctx) {
    const {
      e, dsQueueCheck, durableRecord, tempId, setSendQueue,
      directSubagentRef, window, console,
    } = ctx;
    ${catchBlock}
  })`);

  const runQueue = (errObj) => {
    const discarded = [];
    const recovered = [];
    const alerts = [];
    let queue = [{ id: 'tmp-q-1', pending: true }];
    const fn = runner.runInThisContext();
    fn({
      e: errObj,
      dsQueueCheck: {
        recoveryContext: {
          command: { command: '/codex', agent_type: 'codex' },
          background: false,
          rawPrompt: 'queued prompt verbatim',
        },
      },
      durableRecord: {
        scope: 'scope-q',
        outbox: { discard: (scope, id) => discarded.push([scope, id]) },
      },
      tempId: 'tmp-q-1',
      setSendQueue: (updater) => { queue = updater(queue); },
      directSubagentRef: {
        current: { recoverAutoResumeToComposer: (payload) => recovered.push(payload) },
      },
      window: { alert: (msg) => alerts.push(msg) },
      console: { warn: () => {} },
    });
    return { discarded, recovered, alerts, queue };
  };

  const r400 = runQueue(Object.assign(new Error('当前对话有正在执行的任务'), { status: 400 }));
  assert.deepEqual(r400.discarded, [['scope-q', 'tmp-q-1']]);
  assert.equal(r400.queue.length, 0);
  assert.equal(r400.alerts.length, 0);
  assert.equal(r400.recovered.length, 1);
  assert.equal(r400.recovered[0].rawPrompt, 'queued prompt verbatim');

  // HTTP 409 Conflict MUST NOT recover or discard outbox!
  const r409 = runQueue(Object.assign(new Error('client_msg_id already belongs to a different message'), { status: 409 }));
  assert.deepEqual(r409.discarded, []);
  assert.equal(r409.recovered.length, 0);
  assert.equal(r409.alerts.length, 1);
});
