import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const chatUiDir = path.resolve(__dirname, '../flops-chat-ui');
const require = createRequire(import.meta.url);
const esbuild = require('esbuild');

function loadAskCard() {
  const cardPath = path.join(chatUiDir, 'ToolBlock/cards/AskUserQuestionCard.jsx');
  const compiled = esbuild.buildSync({
    entryPoints: [cardPath],
    bundle: false,
    format: 'cjs',
    loader: { '.jsx': 'jsx' },
    jsx: 'transform',
    jsxFactory: 'React.createElement',
    jsxFragment: 'React.Fragment',
    write: false,
  }).outputFiles[0].text;

  const states = [];
  const refs = [];
  let sIdx = 0;
  let rIdx = 0;
  const ReactMock = {
    Fragment: Symbol.for('react.fragment'),
    createElement(type, props, ...children) {
      const flat = children
        .flat(Infinity)
        .filter((c) => c !== null && c !== undefined && typeof c !== 'boolean');
      return { type, props: { ...(props || {}), children: flat.length <= 1 ? flat[0] : flat } };
    },
    useState(init) {
      const i = sIdx++;
      if (!(i in states)) states[i] = typeof init === 'function' ? init() : init;
      return [states[i], (v) => { states[i] = typeof v === 'function' ? v(states[i]) : v; }];
    },
    useRef(init) {
      const i = rIdx++;
      if (!(i in refs)) refs[i] = { current: init };
      return refs[i];
    },
    useEffect(fn) {
      if (typeof fn === 'function') fn();
    },
  };
  const mod = { exports: {} };
  new Function('require', 'module', 'exports', 'React', compiled)(
    (spec) => {
      if (spec === 'react') return ReactMock;
      throw new Error(`Unexpected require: ${spec}`);
    },
    mod,
    mod.exports,
    ReactMock,
  );
  const Card = mod.exports.default;
  return (props) => {
    sIdx = 0;
    rIdx = 0;
    return Card(props);
  };
}

function collect(node, pred, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (Array.isArray(node)) {
    for (const item of node) collect(item, pred, out);
    return out;
  }
  if (pred(node)) out.push(node);
  if (node.props?.children !== undefined) collect(node.props.children, pred, out);
  return out;
}

function textOf(node) {
  if (node == null || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(textOf).join('');
  if (typeof node === 'object' && node.props) return textOf(node.props.children);
  return '';
}

function hasClass(el, cls) {
  return typeof el?.props?.className === 'string' && el.props.className.split(/\s+/).includes(cls);
}

test('Web Chat.jsx and Desktop ChatConversationPanel.jsx only overlay answered state after host confirms receipt and guard in-flight duplicates', () => {
  const webSrc = fs.readFileSync(path.join(repoRoot, 'FlopsWeb/src/pages/Chat.jsx'), 'utf8');
  const webIdx = webSrc.indexOf("window.addEventListener('flopsAskUserAnswer'");
  assert.ok(webIdx > 0, 'Web flopsAskUserAnswer listener must exist');
  const webBlock = webSrc.slice(Math.max(0, webIdx - 4200), webIdx + 120);
  assert.match(webBlock, /askAnswerInFlightRef\.current/);
  assert.match(webBlock, /ack\?\.\(submitPromise\)/);
  assert.ok(
    webBlock.indexOf('await fetch(') < webBlock.indexOf('applyAnsweredAskAnswers('),
    'Web must NOT apply answered overlay before fetch succeeds',
  );
  assert.ok(
    webBlock.indexOf('if (!res.ok)') < webBlock.indexOf('applyAnsweredAskAnswers('),
    'Web must check res.ok before applying answered overlay',
  );

  const desktopSrc = fs.readFileSync(
    path.join(repoRoot, 'FlopsDesktop/src/components/ChatConversationPanel.jsx'),
    'utf8',
  );
  const deskIdx = desktopSrc.indexOf('window.addEventListener("flopsAskUserAnswer"');
  assert.ok(deskIdx > 0, 'Desktop flopsAskUserAnswer listener must exist');
  const deskBlock = desktopSrc.slice(Math.max(0, deskIdx - 4500), deskIdx + 120);
  assert.match(deskBlock, /askAnswerInFlightRef\.current/);
  assert.match(deskBlock, /ack\?\.\(submitPromise\)/);
  assert.ok(
    deskBlock.indexOf('await coreApi.submitAskAnswer(') < deskBlock.indexOf('applyLocalAskAnswerOverlay('),
    'Desktop must NOT apply answered overlay before coreApi.submitAskAnswer succeeds',
  );
});

test('AskUserQuestionCard + real host event bridge: HTTP 500 rolls back without poisoning messages, retry succeeds, in-flight duplicates blocked', async () => {
  const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
  const listeners = new Set();
  const origWindow = globalThis.window;
  const origCustomEvent = globalThis.CustomEvent;
  globalThis.CustomEvent = class MockCustomEvent {
    constructor(type, init) {
      this.type = type;
      this.detail = init?.detail;
    }
  };
  globalThis.window = {
    addEventListener(type, fn) {
      if (type === 'flopsAskUserAnswer') listeners.add(fn);
    },
    removeEventListener(type, fn) {
      if (type === 'flopsAskUserAnswer') listeners.delete(fn);
    },
    dispatchEvent(ev) {
      for (const fn of listeners) fn(ev);
      return true;
    },
  };

  try {
    const renderCard = loadAskCard();
    const block = {
      type: 'tool',
      tool_name: 'ask_user_question',
      status: 'awaiting_user',
      arguments: JSON.stringify({
        questions: [
          {
            header: '保存位置',
            question: '希望保存在哪个正式目录？',
            options: [{ label: '工作-项目A' }, { label: '文档根目录' }],
          },
        ],
      }),
      result: null,
    };

    let fetchCalls = 0;
    let overlayApplied = null;
    let inFlight = false;
    let resolveFirst;

    const hostListener = (e) => {
      if (e?.detail?.conversationId !== 'conv-bridge') return;
      const ack = e.detail.ack;
      if (inFlight) {
        ack?.({ ok: false, error: '正在提交中，请稍候' });
        return;
      }
      inFlight = true;
      const p = (async () => {
        try {
          fetchCalls += 1;
          if (fetchCalls === 1) {
            const res = await new Promise((r) => { resolveFirst = r; });
            if (!res.ok) return { ok: false, error: res.error };
          }
          overlayApplied = e.detail.answers;
          return { ok: true };
        } finally {
          inFlight = false;
        }
      })();
      ack?.(p);
    };
    window.addEventListener('flopsAskUserAnswer', hostListener);

    let tree = renderCard({ block, conversationId: 'conv-bridge' });
    const input = collect(tree, (el) => el.type === 'input' && hasClass(el, 'auq-other'))[0];
    input.props.onChange({ target: { value: '自定义目录/方案' } });
    tree = renderCard({ block, conversationId: 'conv-bridge' });
    let submitBtn = collect(tree, (el) => el.type === 'button' && hasClass(el, 'auq-other-submit'))[0];

    // Click twice rapidly -> only 1 fetch call fires
    submitBtn.props.onClick();
    submitBtn.props.onClick();
    assert.equal(fetchCalls, 1);
    tree = renderCard({ block, conversationId: 'conv-bridge' });
    assert.match(textOf(tree), /提交中…/);
    assert.doesNotMatch(textOf(tree), /已回应/);
    assert.equal(overlayApplied, null);

    // First attempt returns HTTP 500 -> overlay untouched, error shown, card retryable
    resolveFirst({ ok: false, error: 'HTTP 500' });
    await flush();
    assert.equal(overlayApplied, null, 'failed request must NOT overlay messages as answered');
    tree = renderCard({ block, conversationId: 'conv-bridge' });
    assert.doesNotMatch(textOf(tree), /已回应/);
    assert.match(textOf(collect(tree, (el) => hasClass(el, 'auq-error-note'))[0]), /HTTP 500/);

    // Second attempt retries with preserved custom input -> succeeds
    submitBtn = collect(tree, (el) => el.type === 'button' && hasClass(el, 'auq-other-submit'))[0];
    assert.equal(submitBtn.props.disabled, false);
    submitBtn.props.onClick();
    await flush();
    assert.equal(fetchCalls, 2);
    assert.equal(overlayApplied?.[0]?.answer, '自定义目录/方案');
    tree = renderCard({ block, conversationId: 'conv-bridge' });
    assert.match(textOf(tree), /已回应/);
    assert.equal(collect(tree, (el) => hasClass(el, 'auq-error-note')).length, 0);
  } finally {
    globalThis.window = origWindow;
    globalThis.CustomEvent = origCustomEvent;
  }
});
