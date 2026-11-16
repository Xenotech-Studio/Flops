// From the workspace root (test dependencies stay outside the application):
// npm install --prefix /tmp/flops-strength-test-deps --no-package-lock --ignore-scripts jsdom@26
// NODE_PATH=/tmp/flops-strength-test-deps/node_modules node --test FlopsWeb/scripts/thinking-strength-picker.test.mjs
import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { resolve } from 'node:path';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const { JSDOM } = require('jsdom');
const { build } = require('esbuild');
const { parse } = require('@babel/parser');
const workspace = fileURLToPath(new URL('../../', import.meta.url));

for (const app of ['FlopsWeb', 'FlopsDesktop']) {
  test(`${app}: real picker options, selection and request values`, async (t) => {
    const root = resolve(workspace, app);
    const { outputFiles } = await build({
      stdin: {
        contents: `import React from 'react';
          import { createRoot } from 'react-dom/client';
          import { flushSync } from 'react-dom';
          import Picker from './src/components/ThinkingStrengthPicker.jsx';
          const root = createRoot(document.getElementById('root'));
          window.renderPicker = (options, value = null) => {
            function App() {
              const [selected, setSelected] = React.useState(value);
              return <Picker options={options} value={selected} onChange={v => {
                window.selectedStrength = v; setSelected(v);
              }} />;
            }
            flushSync(() => root.render(<App />));
          };
          window.clickPicker = el => flushSync(() => el.click());
          window.unmountPicker = () => flushSync(() => root.unmount());`,
        resolveDir: root, loader: 'jsx',
      }, bundle: true, write: false, format: 'iife', platform: 'browser', jsx: 'automatic',
      define: { 'process.env.NODE_ENV': '"test"' },
    });
    const dom = new JSDOM('<div id="root"></div>', { runScripts: 'outside-only', url: 'http://localhost' });
    const { window } = dom;
    t.after(() => { window.unmountPicker(); window.close(); });
    window.eval(outputFiles[0].text);
    const labels = () => [...window.document.querySelectorAll('[role="option"] .model-option-label')].map(el => el.textContent);
    const open = (options, value) => {
      window.renderPicker(options, value);
      const trigger = window.document.querySelector('.model-trigger');
      if (trigger) window.clickPicker(trigger);
      return trigger;
    };
    for (const [options, expected] of [
      [['max', 'high', 'low', 'xhigh', 'medium', 'ultra'], app === 'FlopsWeb' ? ['低', '中', '高', '极高', '最高', 'Ultra'] : ['低', '中', '高', '极高', '最高']],
      [['high', 'low', 'medium'], ['低', '中', '高']],
      [['disabled', 'adaptive', 'high'], ['自动', '高', '关']],
      [['xhigh', 'max'], ['极高', '最高']],
      [['adaptive'], ['自动']],
    ]) {
      assert.ok(open(options));
      assert.deepEqual(labels(), expected);
    }
    for (const options of [[], undefined, ['enabled', 'disabled'], ['disabled'], ['always-on (不可关)'], ...(app === 'FlopsWeb' ? [] : [['ultra']])]) {
      assert.equal(open(options), null);
    }

    if (app === 'FlopsWeb') {
      assert.ok(open(['ultra']));
      assert.deepEqual(labels(), ['Ultra']);
    }

    // Exercise the real request spreads from every chat send/retry entry, not a copied mapping.
    const chatPath = app === 'FlopsWeb' ? 'src/pages/Chat.jsx' : 'src/components/ChatConversationPanel.jsx';
    const source = readFileSync(resolve(root, chatPath), 'utf8');
    const ast = parse(source, { sourceType: 'module', plugins: ['jsx'] });
    const spreads = [];
    function visit(node) {
      if (!node || typeof node !== 'object') return;
      if (node.type === 'SpreadElement' && node.argument.type === 'ConditionalExpression') {
        const properties = node.argument.consequent.properties || [];
        if (properties.some(p => p.key?.name === 'thinking_strength')) spreads.push(source.slice(node.argument.start, node.argument.end));
      }
      for (const child of Object.values(node)) {
        if (Array.isArray(child)) child.forEach(visit);
        else if (child && typeof child === 'object') visit(child);
      }
    }
    visit(ast);
    assert.ok(spreads.length >= 1, 'chat request strength spreads must be found');
    const { createRegenerateRequest, regenerateRequestBody } = await import(pathToFileURL(resolve(root, 'src/utils/regenerateRequest.mjs')));
    for (const [value, label] of [['low', '低'], ['medium', '中'], ['high', '高'], ['xhigh', '极高'], ['max', '最高']]) {
      open(['low', 'medium', 'high', 'xhigh', 'max']);
      const option = [...window.document.querySelectorAll('[role="option"]')].find(el => el.querySelector('.model-option-label').textContent === label);
      window.clickPicker(option);
      assert.equal(window.selectedStrength, value);
      assert.equal(window.document.querySelector('.model-value').textContent, `思考·${label}`);
      assert.equal(window.document.querySelector('[role="listbox"]'), null);
      for (const expression of spreads) {
        const body = vm.runInNewContext(`JSON.stringify({...(${expression})})`, {
          thinkingStrength: window.selectedStrength, sendThinkingStrength: window.selectedStrength,
        });
        assert.equal(JSON.parse(body).thinking_strength, value);
      }
      const request = createRegenerateRequest({ convId: 'test-conversation', thinkingStrength: window.selectedStrength, afterUserIndex: 0 });
      assert.equal(regenerateRequestBody(request).thinking_strength, value);
    }
    for (const expression of spreads) {
      assert.equal(vm.runInNewContext(`JSON.stringify({...(${expression})})`, { thinkingStrength: null, sendThinkingStrength: null }), '{}');
    }
  });
}
