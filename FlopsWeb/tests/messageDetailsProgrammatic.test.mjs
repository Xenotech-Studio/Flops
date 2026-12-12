/** Verify Web MessageDetailsModal displays programmatic rounds without fake model and with '—' metrics. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { cacheHitPct } from '../src/utils/messageCache.js';

const root = fileURLToPath(new URL('../', import.meta.url));
const bundled = await build({
  stdin: {
    contents: `
      import React from 'react';
      import { renderToStaticMarkup } from 'react-dom/server';
      import MessageDetailsModal from './src/components/MessageDetailsModal.jsx';
      export { coalesceAssistantTurn } from './src/utils/messageTransform.js';
      export function renderModal(message) {
        globalThis.document = { body: {} };
        return renderToStaticMarkup(
          React.createElement(MessageDetailsModal, { open: true, onClose: () => {}, message }),
        );
      }
    `,
    resolveDir: root,
    loader: 'jsx',
  },
  jsx: 'automatic',
  bundle: true,
  format: 'cjs',
  platform: 'node',
  external: ['react', 'react-dom/server', 'react/jsx-runtime'],
  plugins: [
    {
      name: 'stub-css-and-portal',
      setup(b) {
        b.onResolve({ filter: /\.css$/ }, () => ({ path: 'empty.css', namespace: 'stub' }));
        b.onLoad({ filter: /.*/, namespace: 'stub' }, () => ({ contents: '', loader: 'js' }));
        b.onResolve({ filter: /^react-dom$/ }, () => ({ path: 'react-dom', namespace: 'portal' }));
        b.onLoad({ filter: /.*/, namespace: 'portal' }, () => ({
          contents: 'export const createPortal = (node) => node;',
          loader: 'js',
        }));
        b.onResolve({ filter: /DisplaySettingsContext\.jsx$/ }, () => ({ path: 'display-settings', namespace: 'ds' }));
        b.onLoad({ filter: /.*/, namespace: 'ds' }, () => ({
          contents: "export const useDisplaySettings = () => ({ timeZone: 'UTC' });",
          loader: 'js',
        }));
      },
    },
  ],
  write: false,
});

const require = createRequire(import.meta.url);
const mod = { exports: {} };
new Function('require', 'module', 'exports', bundled.outputFiles[0].text)(require, mod, mod.exports);
const { renderModal, coalesceAssistantTurn } = mod.exports;

test('Web MessageDetailsModal: programmatic step has no fake model and shows em-dash metrics', () => {
  const progCall = {
    kind: 'programmatic',
    programmatic: true,
    source: 'ref_auto_open_tool_packages',
    model: null,
    prompt_tokens: null,
    completion_tokens: null,
    total_tokens: null,
    cached_tokens: null,
    step: 1,
    duration_ms: 12,
    request_id: 'req-prog-1',
    run_id: 'run-1',
    attempt: 1,
  };
  assert.equal(cacheHitPct(progCall), '—');

  const realCall = {
    model: 'u:deepseek/deepseek-v4-pro',
    prompt_tokens: 1000,
    completion_tokens: 50,
    total_tokens: 1050,
    cached_tokens: 250,
    step: 2,
    duration_ms: 800,
    request_id: 'req-llm-2',
    run_id: 'run-1',
    attempt: 1,
  };

  const coalesced = coalesceAssistantTurn([
    {
      role: 'assistant',
      content: null,
      run_id: 'run-1',
      tool_calls: [{ id: 'tc1', type: 'function', function: { name: 'open_tool_packages', arguments: '{"package_paths":["/tools/planning"]}' } }],
      metadata: { llm: progCall },
    },
    { role: 'tool', tool_call_id: 'tc1', content: '{"success":true,"opened_tool_packages":["/tools/planning"]}' },
    { role: 'assistant', content: '处理完成', run_id: 'run-1', metadata: { llm: realCall } },
  ]);

  // Single-call view of programmatic step
  const singleProgHtml = renderModal({ ...coalesced, _llmIndex: 0 });
  assert.match(singleProgHtml, /系统自动执行 · 工具包预激活/);
  assert.doesNotMatch(singleProgHtml, /message-details-model/);
  assert.doesNotMatch(singleProgHtml, /deepseek/);
  // All 5 token/cache rows show — (never 未知 or 0)
  assert.equal((singleProgHtml.match(/<dd>—<\/dd>/g) || []).length, 5);

  // Full-turn view includes both programmatic step and real LLM step without corrupting real call
  const allHtml = renderModal({ ...coalesced, _llmIndex: null });
  assert.match(allHtml, /系统自动执行 · 工具包预激活/);
  assert.match(allHtml, /u:deepseek\/deepseek-v4-pro/);
  assert.match(allHtml, /25\.0%/);
});
