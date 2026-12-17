import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const { parse } = require('@babel/parser');
const { transformSync, build } = require('esbuild');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
// Load the same window component used by Settings and the real Admin row.
const componentModule = { exports: {} };
vm.runInNewContext((await build({
  entryPoints: [new URL('../src/components/ContextWindow.jsx', import.meta.url).pathname],
  bundle: true, write: false, platform: 'node', format: 'cjs', jsx: 'automatic',
  external: ['react', 'react-dom', 'react/jsx-runtime'], loader: { '.css': 'empty' },
  plugins: [{
    name: 'stub-display-settings',
    setup(b) {
      b.onResolve({ filter: /DisplaySettingsContext\.jsx$/ }, () => ({ path: 'stub:display', namespace: 'stub' }));
      b.onLoad({ filter: /^stub:display$/, namespace: 'stub' }, () => ({
        contents: 'export function useDisplaySettings() { return { timeZone: "" }; }',
        loader: 'js',
      }));
    },
  }],
})).outputFiles[0].text, { module: componentModule, exports: componentModule.exports, require });
const ContextWindow = componentModule.exports.default;
const source = readFileSync(process.env.FLOPS_ADMIN_VISION_SOURCE || new URL('../src/pages/Admin.jsx', import.meta.url), 'utf8');
const names = [
  'visionTestOutcomeIsSkipped', 'visionTestOutcomeSummaryLine', 'visionTestOutcomeSummaryTone',
  'visionTestOutcomeDetail', 'visionTestThinkingBothSummaryLines', 'VisionTestOutcomeExpanded',
  'visionTestFormatThinking', 'formatThinkingSecondsSuffix', 'formatThinkingKwargsPreview', 'VisionTestThinkingBothExpanded',
];
const functions = parse(source, { sourceType: 'module', plugins: ['jsx'] }).program.body
  .filter(n => n.type === 'FunctionDeclaration' && names.includes(n.id.name))
  .map(n => source.slice(n.start, n.end)).join('\n');
const ctx = vm.createContext({ React });
vm.runInContext(transformSync(functions, { loader: 'jsx', format: 'cjs' }).code, ctx);
const done = data => ({ status: 'done', data });

test('declared unsupported mode is skipped, not a failed call or a failed thinking verdict', () => {
  const st = done({ ok: true, unsupported: true, pass: null, reason: 'Model does not declare adaptive',
    model_thinking_adaptive: { persisted: false, skip_reason: 'unsupported_thinking_mode: adaptive' } });
  assert.equal(ctx.visionTestOutcomeSummaryLine(st), '不支持（跳过）');
  assert.equal(ctx.visionTestOutcomeSummaryTone(st), 'muted');
  assert.equal(ctx.visionTestOutcomeDetail(st), st.data.reason);
  assert.deepEqual(JSON.parse(JSON.stringify(ctx.visionTestThinkingBothSummaryLines(st))), { thk: '未测', thkA: '不支持（跳过）' });
  assert.match(renderToStaticMarkup(React.createElement(ctx.VisionTestOutcomeExpanded, { st })), /Model does not declare adaptive/);
  assert.match(renderToStaticMarkup(React.createElement(ctx.VisionTestThinkingBothExpanded, { st })), /已跳过/);
});

test('summary is visibly distinguished from hidden reasoning; existing reasoning labels remain', () => {
  const render = kind => renderToStaticMarkup(React.createElement(ctx.VisionTestOutcomeExpanded, {
    st: done({ ok: true, subject_reply: 'answer', thinking: 'visible excerpt', reasoning_kind: kind }),
  }));
  assert.match(render('summary'), /可见思考摘要（非隐藏推理全文）/);
  assert.doesNotMatch(render('summary'), /思考过程 \/ reasoning/);
  assert.match(render('reasoning'), /思考过程 \/ reasoning/);
});

test('ordinary errors, pass/fail and infrastructure skips keep their outcomes', () => {
  assert.equal(ctx.visionTestOutcomeSummaryLine(done({ ok: true, pass: true })), '合格');
  assert.equal(ctx.visionTestOutcomeSummaryLine(done({ ok: true, pass: false })), '未通过');
  assert.equal(ctx.visionTestOutcomeSummaryLine(done({ ok: false, error: 'disconnected' })), '调用失败');
  assert.equal(ctx.visionTestOutcomeSummaryLine(done({ model_basic_text: { persisted: false, skip_reason: 'call_failed' } })), '调用失败');
});

test('judge failure renders 评委异常 with judge_error and preserves subject_reply even when ok=false and skipped', () => {
  const errMsg = 'litellm.BadRequestError: DashscopeException - Access denied (overdue-payment)';
  const reply = '木纹桌面上有草莓奶油纸杯蛋糕、白色键盘与黑色鼠标。';
  const st = done({
    ok: false,
    pass: null,
    judge: null,
    judge_error: errMsg,
    judge_model_logical: 'dashscope/qwen-plus',
    subject_reply: reply,
    model_image_understanding: { persisted: false, skip_reason: 'judge_failed' },
  });
  assert.equal(ctx.visionTestOutcomeSummaryLine(st), '评委异常');
  assert.equal(ctx.visionTestOutcomeSummaryTone(st), 'fail');
  assert.equal(ctx.visionTestOutcomeDetail(st), errMsg);
  const html = renderToStaticMarkup(React.createElement(ctx.VisionTestOutcomeExpanded, { st }));
  assert.match(html, /评委异常（dashscope\/qwen-plus）/);
  assert.match(html, /overdue-payment/);
  assert.match(html, /草莓奶油纸杯蛋糕/);
  assert.doesNotMatch(html, /失败：未知/);
});

// Exercise the actual table-row JSX and request callbacks, not a second model-ID implementation.
const { marketIdOf } = await import('../src/utils/models.js');
const ast = parse(source, { sourceType: 'module', plugins: ['jsx'] });
const nodes = [];
function visit(node) {
  if (!node || typeof node !== 'object') return;
  if (Array.isArray(node)) return node.forEach(visit);
  if (node.type) nodes.push(node);
  for (const [key, value] of Object.entries(node)) {
    if (!['loc', 'tokens', 'comments'].includes(key)) visit(value);
  }
}
visit(ast.program);
const slice = node => source.slice(node.start, node.end);
const rowMap = nodes.find(n => n.type === 'CallExpression' && slice(n.callee) === 'visionCatalog.models.map');
assert.ok(rowMap, 'actual capability table row must exist');
const table = nodes.find(n => n.type === 'JSXElement' && n.openingElement.name.name === 'table' &&
  slice(n.openingElement).includes('能力测试模型列表'));
const requestNames = ['runVisionTestsParallelForModel', 'runVisionTestSingleForModel'];
const requestCode = requestNames.map(name => {
  const decl = nodes.find(n => n.type === 'VariableDeclarator' && n.id.name === name);
  return `var ${name} = ${slice(decl.init.arguments[0])};`;
}).join('\n');
const rowCode = [
  ...nodes.filter(n => n.type === 'FunctionDeclaration' &&
    ['visionTestModelLastTestedTitle', 'mergeVisionCatalogCapabilityRow'].includes(n.id.name)).map(slice),
  ...nodes.filter(n => n.type === 'VariableDeclarator' &&
    ['LABEL_BY_KIND', 'BRANCH_BY_KIND'].includes(n.id.name)).map(n => `const ${slice(n)};`),
  `var renderRow = ${slice(rowMap.arguments[0])};`, `var renderTable = () => (${slice(table)});`, requestCode,
].join('\n');
function identityHarness(rows) {
  const calls = [];
  const c = vm.createContext({
    React, marketIdOf, API_BASE: '/api', timeZone: '', visionRowState: {}, visionCatalog: { models: rows, context_window_default_info: { tokens: 200000, source: 'default', is_fallback: true } }, visionCatalogLoading: false,
    visionSimulateFullAgent: false, visionSaveLlmLogs: false,
    flopsShowDocumentAvailable: false, visionSource: null, visionSourceJump: {}, visionSourceDeviceBlocked: false,
    visionSourceDisabledReason: '', getAuthHeaders: () => ({ 'X-Flops-Device-Id': 'test-device' }),
    ContextWindow, ModelCapabilityIcons: () => null, AdminVisionTestModelOutcome: () => null, FileCode2: () => null,
    setVisionCapMenu: menu => { c.menu = menu; },
    setVisionRowState: update => { c.visionRowState = update(c.visionRowState); },
    setVisionCatalog: update => { c.visionCatalog = update(c.visionCatalog); },
    openVisionSource: line => { c.openedLine = line; },
    fetch: async (url, options) => {
      const body = JSON.parse(options.body);
      calls.push({ url, body, headers: options.headers });
      return { ok: true, json: async () => ({
        ok: true, pass: true, model_id: body.model_id, vision_test_kind: body.test_kind,
        model_basic_text: { persisted: true, supports_basic_text: true },
      }) };
    },
  });
  vm.runInContext(transformSync(rowCode, { loader: 'jsx', format: 'cjs' }).code, c);
  return { c, calls };
}
const own = { model_id: 'test-admin-a:siwc/gpt-test', label: 'ChatGPT · GPT Test' };
const other = { model_id: 'test-admin-b:siwc/gpt-test', label: 'ChatGPT · GPT Test' };
const legacy = { model_id: 'deepseek/deepseek-flash', label: 'DeepSeek Flash' };

test('real row displays market ID and OAuth channel without displaying credential owner', () => {
  const { c } = identityHarness([own, other, legacy]);
  for (const row of [own, other]) {
    const tree = c.renderRow(row);
    const html = renderToStaticMarkup(tree);
    assert.match(html, /siwc\/gpt-test/);
    assert.match(html, /ChatGPT OAuth · GPT Test/);
    assert.match(html, /当前管理员已连接的账号/);
    assert.doesNotMatch(html, /test-admin-[ab]:/);
    assert.equal(tree.key, row.model_id);
  }
  const html = renderToStaticMarkup(c.renderRow(legacy));
  assert.match(html, /deepseek\/deepseek-flash/);
  assert.match(html, /DeepSeek Flash/);
  assert.doesNotMatch(html, /ChatGPT OAuth/);
});

test('row result and capabilities remain associated with the complete ID', () => {
  const { c } = identityHarness([own, other]);
  c.visionRowState = {
    [own.model_id]: { status: 'done', identity: 'a' },
    [other.model_id]: { status: 'done', identity: 'b' },
    'siwc/gpt-test': { status: 'done', identity: 'wrong market-only detail' },
  };
  for (const row of [own, other]) {
    const cells = c.renderRow(row).props.children;
    assert.equal(cells[3].props.children.props.adminRow, row);
    assert.equal(cells[5].props.children.props.st, c.visionRowState[row.model_id]);
  }
});

test('SIWC row sends six separate tests with one owner-bound batch and updates only its result', async () => {
  const { c, calls } = identityHarness([own, other, legacy]);
  const otherResult = { status: 'done', identity: 'other result' };
  c.visionRowState[other.model_id] = otherResult;
  await c.renderRow(own).props.children[4].props.children.props.onClick();
  assert.equal(calls.length, 6);
  assert.deepEqual(calls.map(c => c.body.test_kind).sort(), ['basic_text','image_understanding','text_reading','thinking','thinking_adaptive','thinking_disabled']);
  assert.equal(c.visionRowState[own.model_id].thinking.data.vision_test_kind, 'thinking');
  assert.ok(calls.every(call => call.url === '/api/admin/vision-test/run' && call.body.model_id === own.model_id));
  assert.equal(new Set(calls.map(call => call.body.click_batch_id)).size, 1);
  assert.match(calls[0].body.click_batch_id, /^test-admin-a_siwc_gpt-test_/);
  assert.ok(calls.every(call => call.headers['X-Flops-Device-Id'] === 'test-device'));
  assert.equal(c.visionRowState[own.model_id].basic.data.model_id, own.model_id);
  assert.equal(c.visionRowState[other.model_id], otherResult);
  assert.equal(c.visionRowState['siwc/gpt-test'], undefined);
  assert.equal(c.visionCatalog.models[0].supports_basic_text, true);
  assert.equal(c.visionCatalog.models[1], other);
  assert.equal(c.visionCatalog.models[2], legacy);
});

test('context-menu single test preserves owner and static BYOK IDs', async () => {
  for (const row of [own, legacy]) {
    const { c, calls } = identityHarness([row]);
    const icon = c.renderRow(row).props.children[3].props.children;
    icon.props.onContextMenuForKey('basic_text')({ preventDefault() {}, stopPropagation() {}, clientX: 1, clientY: 2 });
    assert.equal(c.menu.modelId, row.model_id);
    await c.runVisionTestSingleForModel(c.menu.modelId, c.menu.testKind);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].body.model_id, row.model_id);
    assert.equal(c.visionRowState[row.model_id].basic.data.model_id, row.model_id);
  }
});

test('static source link still opens its configured line; dynamic OAuth has no invented source', () => {
  const { c } = identityHarness([legacy, own]);
  c.flopsShowDocumentAvailable = true;
  c.visionSource = { model_lines: { [legacy.model_id]: 123 } };
  const cells = c.renderRow(legacy).props.children;
  cells[1].props.children[1].props.onClick();
  assert.equal(c.openedLine, 123);
  assert.equal(c.renderRow(own).props.children[1].props.children[1], null);
});


test('ordinary SIWC verdict and unsupported adaptive render independently including encrypted-only evidence', () => {
  const ordinary = done({ ok:true, pass:true, reasoning_kind:'summary', thinking:null, subject_reply:'answer',
    reasoning_evidence: {sources:['encrypted_content'], reasoning_summary_chars:0, encrypted_content_chars:23} });
  const unsupported = done({ ok:true, pass:null, unsupported:true });
  assert.deepEqual(JSON.parse(JSON.stringify(ctx.visionTestThinkingBothSummaryLines(unsupported, ordinary, true))),
    {thk:'合格', thkA:'不支持（跳过）'});
  const html = renderToStaticMarkup(React.createElement(ctx.VisionTestOutcomeExpanded, {st:ordinary}));
  assert.match(html, /上游加密推理 23 字符/);
  assert.match(html, /仅记录长度；摘要不是隐藏推理全文/);
  assert.deepEqual(JSON.parse(JSON.stringify(ctx.visionTestThinkingBothSummaryLines(done({pass:true,pass_thinking:true}), null, true))),
    {thk:'未测', thkA:'不支持（跳过）'});
  assert.equal(ctx.visionTestThinkingBothSummaryLines(done({pass:false,pass_thinking:true})).thk, '合格');
});

test('ordinary providers retain five calls and their combined two-prompt result', async () => {
  const {c,calls} = identityHarness([legacy]);
  await c.renderRow(legacy).props.children[4].props.children.props.onClick();
  assert.equal(calls.length, 5);
  assert.equal(calls.filter(call => call.body.test_kind === 'thinking').length, 0);
  assert.equal(c.visionRowState[legacy.model_id].thinking, undefined);
  assert.equal(c.visionRowState[legacy.model_id].thinkingBoth.data.vision_test_kind, 'thinking_adaptive');
});

test('thinking right-click selects independent SIWC test and retains other channels combined test', async () => {
  for (const row of [own,legacy]) {
    const {c,calls} = identityHarness([row]);
    const icon = c.renderRow(row).props.children[3].props.children;
    icon.props.onContextMenuForKey('thinking')({preventDefault(){},stopPropagation(){},clientX:1,clientY:2});
    assert.equal(c.menu.testKind, row === own ? 'thinking' : 'thinking_adaptive');
    await c.runVisionTestSingleForModel(c.menu.modelId,c.menu.testKind);
    assert.equal(calls[0].body.model_id,row.model_id);
    assert.equal(calls[0].body.test_kind,c.menu.testKind);
    const branch = row===own ? 'thinking' : 'thinkingBoth';
    assert.equal(c.visionRowState[row.model_id][branch].data.model_id,row.model_id);
  }
});

test('ordinary thinking result updates only its capability and retains safe evidence', () => {
  const {c} = identityHarness([own]);
  const row = {...own,supports_thinking:false,supports_thinking_adaptive:false,supports_basic_text:true};
  const evidence = {sources:['reasoning_summary'],reasoning_summary_chars:1,encrypted_content_chars:0};
  const data = {model_thinking:{persisted:true,supports_thinking:true,updated_at:'fixture-time',last_vision_test_run_id:'fixture-run',evidence}};
  const next = c.mergeVisionCatalogCapabilityRow(row,data);
  assert.equal(next.supports_thinking,true);
  assert.equal(next.supports_thinking_adaptive,false);
  assert.equal(next.supports_basic_text,true);
  assert.equal(next.thinking_evidence,evidence);
  assert.equal(next.thinking_last_run_id,'fixture-run');
  assert.equal(c.mergeVisionCatalogCapabilityRow(next, {model_thinking_adaptive:{persisted:false},unsupported:true}),next);
});


test('real table has a compact window column immediately before capabilities for every source', () => {
  const variants = [
    { tokens:272000, source:'provider', is_fallback:false, queried_at:1794473040 },
    { tokens:500000, source:'platform_query', is_fallback:true, queried_at:1794473040 },
    { tokens:1000000, source:'manual', is_fallback:true },
    { tokens:32768, source:'default', is_fallback:true },
    undefined,
  ];
  const rows = variants.map((info,i) => ({...own, model_id:`test-admin-a:siwc/window-${i}`, context_window_info:info}));
  const {c} = identityHarness(rows);
  const html = renderToStaticMarkup(c.renderTable());
  const headers = [...html.matchAll(/<th(?:\s[^>]*)?>(.*?)<\/th>/g)].map(m=>m[1].replace(/<[^>]*>/g,''));
  assert.deepEqual(headers, ['显示名','model_id','窗口','后端能力','操作','结果']);
  const sizes = ['272K','500K','1M','32.8K','200K'];
  for (const [i,row] of rows.entries()) {
    const cells = c.renderRow(row).props.children;
    assert.equal(cells.length,6);
    assert.equal(cells[2].props.children.type,ContextWindow);
    const cell = renderToStaticMarkup(cells[2]);
    assert.equal(cell.replace(/<[^>]*>/g,'').trim(),sizes[i]);
    assert.equal(cell.includes('is-fallback'),i!==0);
    assert.match(cell,/tabindex="0"/); assert.doesNotMatch(cell,/ title=/);
    assert.doesNotMatch(renderToStaticMarkup(cells[1]),/窗口|11-12|16:44/);
  }
  assert.doesNotMatch(html,/test-admin-a:|暂无平台查询|11-12|16:44/);
});

test('empty actual table placeholder spans all six columns', () => {
  const {c} = identityHarness([]);
  assert.match(renderToStaticMarkup(c.renderTable()),/<td colSpan="6"/i);
});


test('Codex row uses its own channel, full owner request and independent thinking branch', async () => {
  const row = {model_id:'test-admin-a:codex/fixture-codex',label:'Codex · Fixture'};
  const {c,calls} = identityHarness([row]);
  const tree = c.renderRow(row);
  const html = renderToStaticMarkup(tree);
  assert.match(html,/codex\/fixture-codex/);
  assert.match(html,/Codex · Fixture/);
  assert.doesNotMatch(html,/test-admin-a:|ChatGPT OAuth/);
  tree.props.children[3].props.children.props.onContextMenuForKey('thinking')({preventDefault(){},stopPropagation(){},clientX:1,clientY:2});
  assert.equal(c.menu.testKind,'thinking');
  await c.runVisionTestSingleForModel(c.menu.modelId,c.menu.testKind);
  assert.equal(calls[0].body.model_id,row.model_id);
  calls.length=0;
  await tree.props.children[4].props.children.props.onClick();
  assert.equal(calls.length,6);
  assert(calls.some(v=>v.body.test_kind==='thinking'));
  assert(calls.every(v=>v.body.model_id===row.model_id));
  assert.equal(c.visionRowState[row.model_id].thinking.data.model_id,row.model_id);
  assert.equal(c.visionRowState['codex/fixture-codex'],undefined);
});
