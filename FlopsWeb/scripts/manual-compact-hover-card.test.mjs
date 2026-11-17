import assert from 'node:assert/strict';
import path from 'node:path';
import test, { after } from 'node:test';
import vm from 'node:vm';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const webRoot = fileURLToPath(new URL('../', import.meta.url));
const desktopRoot = fileURLToPath(new URL('../../FlopsDesktop/', import.meta.url));
const webRequire = createRequire(path.join(webRoot, 'package.json'));
const desktopRequire = createRequire(path.join(desktopRoot, 'package.json'));

const { JSDOM } = desktopRequire('jsdom');
const dom = new JSDOM('<main id="root"></main><button id="after">下一按钮</button>', {
  url: 'http://localhost/',
});
globalThis.window = dom.window;
globalThis.document = dom.window.document;
globalThis.HTMLElement = dom.window.HTMLElement;
globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const React = desktopRequire('react');
const { act } = React;
const { createRoot } = desktopRequire('react-dom/client');
const { buildSync } = webRequire('esbuild');

after(() => {
  dom.window.close();
});

function loadComponent(entryFile) {
  const result = buildSync({
    entryPoints: [entryFile],
    bundle: true,
    write: false,
    format: 'cjs',
    platform: 'node',
    jsx: 'automatic',
    external: ['react', 'react-dom'],
    loader: { '.css': 'empty' },
  });
  const mod = { exports: {} };
  const ctx = vm.createContext({
    module: mod,
    exports: mod.exports,
    require: (id) => desktopRequire(id),
    console,
    setTimeout,
    clearTimeout,
    window: dom.window,
    document: dom.window.document,
    HTMLElement: dom.window.HTMLElement,
    ResizeObserver: dom.window.ResizeObserver,
  });
  vm.runInContext(result.outputFiles[0].text, ctx, { filename: entryFile });
  return mod.exports.default || mod.exports;
}

const WebHoverCard = loadComponent(
  path.join(webRoot, 'src/components/ContextRingHoverCard.jsx'),
);
const DesktopHoverCard = loadComponent(
  path.join(desktopRoot, 'src/components/ContextRingHoverCard.jsx'),
);

function withRoot(CardComponent, fn) {
  return async () => {
    const container = dom.window.document.getElementById('root');
    container.innerHTML = '';
    const root = createRoot(container);
    const mountElement = async (el) => {
      await act(async () => {
        root.render(el);
      });
    };
    const mountCard = async (props) => mountElement(React.createElement(CardComponent, props));

    try {
      await fn({ window: dom.window, document: dom.window.document, mountCard, mountElement });
    } finally {
      await act(async () => {
        root.unmount();
      });
    }
  };
}

for (const [label, CardComponent] of [
  ['FlopsWeb', WebHoverCard],
  ['FlopsDesktop', DesktopHoverCard],
]) {
  test(`${label}: hover transition from ring to card stays open and clicks 立刻压缩 with anti-duplicate guard`, withRoot(CardComponent, async ({ window: w, document: doc, mountElement }) => {
    let clicks = 0;
    function StatefulHarness() {
      const [status, setStatus] = React.useState(null);
      return React.createElement(CardComponent, {
        ringPercent: 42,
        hoverDetail: '当前约 8.4万/20万 tok · 42%',
        ariaLabel: '当前约 8.4万/20万 tok',
        canCompact: true,
        disabledReason: '',
        compactStatus: status,
        onCompactNow: () => {
          clicks += 1;
          setStatus({ state: 'running', message: '正在压缩当前对话上下文…' });
        },
      });
    }

    await mountElement(React.createElement(StatefulHarness));

    const trigger = doc.querySelector('.chat-composer-context-ring-tooltip');
    assert.ok(trigger);

    await act(async () => {
      trigger.dispatchEvent(new w.MouseEvent('mouseover', { bubbles: true }));
    });
    let panel = doc.querySelector('.context-ring-hover-panel');
    assert.ok(panel, 'hover card should open on ring mouseover');

    // Leave ring and enter panel within bridge window -> panel must remain open.
    await act(async () => {
      trigger.dispatchEvent(new w.MouseEvent('mouseout', { bubbles: true, relatedTarget: doc.body }));
      panel.dispatchEvent(new w.MouseEvent('mouseover', { bubbles: true }));
    });
    await new Promise((r) => setTimeout(r, 280));
    panel = doc.querySelector('.context-ring-hover-panel');
    assert.ok(panel, 'hover card must not disappear after moving from ring into card');

    const btn = panel.querySelector('.context-ring-compact-btn');
    assert.equal(btn.textContent.trim(), '立刻压缩');
    assert.equal(btn.getAttribute('aria-disabled'), 'false');

    await act(async () => {
      btn.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
    });
    await act(async () => {
      btn.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
    });
    assert.equal(clicks, 1);
    assert.equal(btn.getAttribute('aria-disabled'), 'true');
    assert.match(panel.textContent, /正在压缩当前对话上下文/);
  }));

  test(`${label}: keyboard focus opens card, Tab enters 立刻压缩, Enter triggers, Escape closes`, withRoot(CardComponent, async ({ window: w, document: doc, mountCard }) => {
    let triggered = 0;
    await mountCard({
      ringPercent: 18,
      hoverDetail: '当前约 3.6万/20万 tok · 18%',
      ariaLabel: '当前约 3.6万/20万 tok',
      canCompact: true,
      onCompactNow: () => {
        triggered += 1;
      },
    });

    const trigger = doc.querySelector('.chat-composer-context-ring-tooltip');
    assert.equal(trigger.getAttribute('tabindex'), '0');

    await act(async () => {
      trigger.focus();
    });
    const panel = doc.querySelector('.context-ring-hover-panel');
    assert.ok(panel, 'focusing ring should open hover card');

    await act(async () => {
      trigger.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
    });
    const btn = panel.querySelector('.context-ring-compact-btn');
    assert.equal(doc.activeElement, btn);

    await act(async () => {
      btn.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    });
    assert.equal(triggered, 1);

    await act(async () => {
      btn.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });
    assert.equal(doc.querySelector('.context-ring-hover-panel'), null);
    assert.equal(doc.activeElement, trigger);
  }));

  test(`${label}: disabled and failure states show truthful explanations and never fake success`, withRoot(CardComponent, async ({ window: w, document: doc, mountCard }) => {
    let called = false;
    for (const reason of [
      '尚未创建对话，暂无可压缩内容',
      '对话消息过少，暂无可压缩内容',
      '对话正在运行中，请等待本轮回复结束后再压缩',
    ]) {
      await mountCard({
        ringPercent: null,
        hoverDetail: '当前占用未知',
        ariaLabel: '当前占用未知',
        canCompact: false,
        disabledReason: reason,
        onCompactNow: () => {
          called = true;
        },
      });
      const trigger = doc.querySelector('.chat-composer-context-ring-tooltip');
      await act(async () => {
        trigger.focus();
      });
      const panel = doc.querySelector('.context-ring-hover-panel');
      const btn = panel.querySelector('.context-ring-compact-btn');
      assert.equal(btn.getAttribute('aria-disabled'), 'true');
      assert.match(panel.textContent, new RegExp(reason));
      await act(async () => {
        btn.dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
      });
      assert.equal(called, false);
    }

    await mountCard({
      ringPercent: 95,
      hoverDetail: '当前约 19万/20万 tok · 95%',
      ariaLabel: '当前约 19万/20万 tok',
      canCompact: true,
      compactStatus: {
        state: 'error',
        message: '待压缩历史超出摘要输入上限，无法在不丢失早期约束的前提下生成摘要；已保留原状态。',
      },
      onCompactNow: () => {},
    });
    const trigger = doc.querySelector('.chat-composer-context-ring-tooltip');
    await act(async () => {
      trigger.focus();
    });
    const panel = doc.querySelector('.context-ring-hover-panel');
    assert.ok(panel.querySelector('.context-ring-compact-status--error'));
    assert.match(panel.textContent, /超出摘要输入上限/);
    assert.doesNotMatch(panel.textContent, /已完成上下文压缩/);
  }));
}
