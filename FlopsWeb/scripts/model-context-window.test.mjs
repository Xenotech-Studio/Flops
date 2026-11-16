import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const root = process.env.FLOPS_WEB_TEST_ROOT || fileURLToPath(new URL('../', import.meta.url));
const require = createRequire(`${root}/package.json`);
const { parse } = require('@babel/parser');
const { buildSync, transformSync } = require('esbuild');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const settings = readFileSync(`${root}/src/pages/Settings.jsx`, 'utf8');
const nodes = new Map();
let initialEffect;
function walk(n) {
  if (!n || typeof n !== 'object') return;
  if (n.type === 'VariableDeclarator' && n.id?.name) nodes.set(n.id.name, n.init);
  if (n.type === 'CallExpression' && n.callee?.name === 'useEffect'
    && settings.slice(n.start, n.end).includes("activeSection !== 'models'")) initialEffect = n.arguments[0];
  for (const child of Object.values(n)) {
    if (Array.isArray(child)) child.forEach(walk);
    else if (child && typeof child === 'object') walk(child);
  }
}
walk(parse(settings, { sourceType: 'module', plugins: ['jsx'] }));
const code = n => settings.slice(n.start, n.end);
const bundle = buildSync({
  stdin: { contents: `export { default as ContextWindow } from './src/components/ContextWindow.jsx';
    export { default as ModelCapabilityIcons } from './src/components/ModelCapabilityIcons.jsx';`,
    resolveDir: root, loader: 'jsx' },
  bundle: true, write: false, format: 'cjs', platform: 'node', jsx: 'automatic',
  external: ['react', 'react-dom', 'react/jsx-runtime', 'lucide-react'], loader: { '.css': 'empty' },
});
const module = { exports: {} };
vm.runInNewContext(bundle.outputFiles[0].text, { module, exports: module.exports, require });
const { ContextWindow, ModelCapabilityIcons } = module.exports;
const defaults = { tokens: 200_000, source: 'default', is_fallback: true };
const render = (info, defaultInfo = defaults) => renderToStaticMarkup(React.createElement(ContextWindow, { info, defaultInfo }));
const view = markup => markup.match(/>([^<>]*)<\/span>$/)?.[1];

test('compact decimal formatting, exact tooltip, default for missing or invalid entry', () => {
  for (const [tokens, text] of [[272000,'272K'],[500000,'500K'],[1000000,'1M'],[32768,'32.8K'],[128000,'128K'],[1500000,'1.5M'],[999,'999']]) {
    const markup = render({ tokens, source: 'provider', is_fallback: false });
    assert.equal(view(markup), text);
    assert.ok(markup.includes(`${tokens.toLocaleString('zh-CN')} tokens`));
    assert.doesNotMatch(markup, /is-fallback/);
  }
  for (const info of [undefined, null, {}, { tokens: 0 }, { tokens: -1 }, { tokens: '300000' }]) {
    assert.equal(view(render(info, { ...defaults, tokens: 32768 })), '32.8K');
    assert.match(render(info), /is-fallback/);
  }
});

test('source labels distinguish administrator setting from provider, fallback tables are gray', () => {
  for (const source of ['provider', 'node', 'admin', 'manual', 'litellm', 'default']) {
    const fallback = ['manual', 'litellm', 'default'].includes(source);
    const markup = render({ tokens: 500000, source, is_fallback: fallback });
    assert.doesNotMatch(markup, /title=/);
    assert.match(markup, /tabindex="0"/);
    assert.equal(markup.includes('is-fallback'), fallback);
  }
  const css = readFileSync(`${root}/src/pages/Settings.css`, 'utf8');
  assert.match(css, /\.allowlist-context-window\s*\{[^}]*font-variant-numeric: tabular-nums/s);
  assert.match(css, /\.allowlist-context-window\.is-fallback\s*\{\s*color: var\(--color-text-muted,/);
});

test('actual Settings row uses the full id, before capability icons, including absent capability data', () => {
  const a = 'fixture-a:siwc/same', b = 'fixture-b:siwc/same';
  const ctx = vm.createContext({ React, ContextWindow, ModelCapabilityIcons,
    marketIdOf: id => id.slice(id.indexOf(':') + 1), getAllowlistProviderKeyFromModelId: () => 'siwc',
    allowlistSelectedIds: [a], allowlistProviderKeys: ['siwc'], priceRefMap: {},
    capsMap: {}, strengthsMap: {}, handleAllowlistModelToggle() {},
    modelConfigForSettings: { model_context_window_info: {
      [a]: { tokens: 500000, source: 'provider', is_fallback: false },
      [b]: { tokens: 272000, source: 'provider', is_fallback: false },
    }, model_context_window_default_info: defaults },
  });
  vm.runInContext(transformSync(`globalThis.renderRow = ${code(nodes.get('renderRow'))}`, { loader: 'jsx' }).code, ctx);
  for (const [mid, text] of [[a, '500K'], [b, '272K'], ['fixture-c:unknown/model', '200K']]) {
    const markup = renderToStaticMarkup(ctx.renderRow('Fixture', mid));
    assert.ok(markup.includes(`>${text}</span>`));
    assert.ok(markup.indexOf('allowlist-context-window') < markup.indexOf('allowlist-row-caps'));
  }
  ctx.ModelCapabilityIcons = () => null;
  assert.match(renderToStaticMarkup(ctx.renderRow('No icons', a)), />500K<\/span>/);
});

function refreshFixture() {
  let config = { all_models:{Old:'fixture:old'} };
  const requests=[], notices=[];
  const ctx=vm.createContext({useCallback:f=>f,settingsUserId:'fixture-user',modelConfigUserRef:{current:'fixture-user'},
    API_MODELS_CONFIG:'/api/models/config',getAuthHeaders:()=>({'X-Flops-Device-Id':'fixture-device'}),
    fetch:async(url,opts)=>{requests.push({url,...opts});return {ok:true,json:async()=>({all_models:{New:'fixture:new'},allowlist_ids:['fixture:new']})}},
    setModelConfigForSettings:value=>{config=value;},notifyModelsConfigChanged:()=>notices.push('models-config-changed'),
    providerKeysFromConfigResponse:()=>['siwc'],
    setAllowlistSelectedIds:()=>assert.fail('metadata refresh must preserve model selections'),
    setAllowlistProviderKeys:()=>assert.fail('metadata refresh must preserve provider selections')});
  vm.runInContext(`globalThis.refresh = ${code(nodes.get('reloadModelConfig'))}`,ctx);
  return {ctx,requests,notices,config:()=>config};
}

test('detail refresh config callback preserves checkbox edits and notifies other views',async()=>{
  const f=refreshFixture();await f.ctx.refresh('refresh-models');
  assert.deepEqual(f.requests.map(r=>r.url),['/api/models/config']);
  assert.equal(f.requests[0].headers['X-Flops-Device-Id'],'fixture-device');
  assert.deepEqual(f.notices,['models-config-changed']);assert.ok(f.config().all_models.New);
});

test('config GET failure after directory refresh preserves existing rows and notification state',async()=>{
  const f=refreshFixture(),before=f.config();f.ctx.fetch=async()=>({ok:false,status:503,text:async()=>''});
  await assert.rejects(f.ctx.refresh('refresh-models'),/HTTP 503/);
  assert.equal(f.config(),before);assert.deepEqual(f.notices,[]);
});

test('late config reload cannot overwrite another account',async()=>{
  const f=refreshFixture(),before=f.config();let resolve;
  f.ctx.fetch=()=>new Promise(r=>{resolve=r;});const pending=f.ctx.refresh('refresh-models');
  f.ctx.modelConfigUserRef.current='other-user';resolve({ok:true,json:async()=>({all_models:{Other:'private'}})});
  await pending;assert.equal(f.config(),before);assert.deepEqual(f.notices,[]);
});

test('initial Settings fetch normalization preserves both provenance fields', async () => {
  const f = refreshFixture(false);
  const body = { all_models: { Sample: 'fixture:sample' }, allowlist_ids: ['fixture:sample'],
    model_context_window_info: { 'fixture:sample': { tokens: 32768, source:'default', is_fallback:true } },
    model_context_window_default_info: defaults };
  Object.assign(f.ctx, { activeSection:'models', authenticated:true, setAllowlistSaveError() {}, setModelAllowlistLoading() {},
    providerKeysFromConfigResponse: () => [], setAllowlistSelectedIds() {}, setAllowlistProviderKeys() {},
    fetch: async () => ({ ok:true, json:async () => body }) });
  vm.runInContext(`(${code(initialEffect)})()`, f.ctx);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.config().model_context_window_info, body.model_context_window_info);
  assert.equal(f.config().model_context_window_default_info, defaults);
});
