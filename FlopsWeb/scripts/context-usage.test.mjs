import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const root = process.env.FLOPS_WEB_TEST_ROOT || fileURLToPath(new URL('../', import.meta.url));
const require = createRequire(`${root}/package.json`);
const { JSDOM } = require('jsdom');
const { buildSync } = require('esbuild');
const bundle = buildSync({
  stdin: { contents: `import React, { act } from 'react';
    import { createRoot } from 'react-dom/client';
    import * as stats from './src/utils/formatUsage.js';
    import Ring from './src/components/ComposerContextRing.jsx';
    import Tip from './src/flops-chat-ui/UsageHoverTooltip.jsx';
    window.IS_REACT_ACT_ENVIRONMENT = true;
    window.stats=stats;
    const root=createRoot(document.getElementById('root'));
    window.render=(conversation,options={})=>act(()=>root.render(<Tip content={stats.formatContextComposerHoverDetail(conversation,options)} placement="above" align="end" hideDelayMs={0}>
      <span><span className="aria">{stats.formatContextComposerHoverDetail(conversation,options)}</span><Ring percent={stats.getComposerContextRingPercent(conversation,options)}/></span>
    </Tip>));
    window.flush=fn=>act(fn);window.unmount=()=>act(()=>root.unmount());`, resolveDir:root,loader:'jsx' },
  bundle:true,write:false,format:'iife',platform:'browser',jsx:'automatic',loader:{'.css':'empty'},
  define:{'process.env.NODE_ENV':'"test"'},
});
const base = { version:1,conversation_id:'test-c',model_id:'test-owner:siwc/gpt-6.1-sol',selected_model_id:'test-owner:siwc/gpt-6.1-sol',
  basis:'input_usage_plus_estimate',estimated:true,current_tokens:135000,estimated_added_tokens:1000,as_of:100,
  window:{tokens:500000,source:'provider',is_fallback:false},last_input:{tokens:134000,model_id:'test-owner:siwc/gpt-6.1-sol'},streaming:false };
function mount(t,patch={},options={}) {
  const dom = new JSDOM('<div id="root"></div>',{runScripts:'outside-only',pretendToBeVisual:true,url:'https://fixture.invalid'});
  const w=dom.window;w.eval(bundle.outputFiles[0].text);
  const conv={id:'test-c',context_usage:{...base,...patch},context_projection_l1:{total_projection_tokens:615180,verbatim_hard_max_tokens:475000}};
  w.render(conv,options);
  t.after(()=>{w.unmount();w.close();});
  return {w,conv,render:(p={},o=options)=>w.render({...conv,context_usage:{...conv.context_usage,...p}},o),
    hover(){w.flush(()=>w.document.querySelector('.usage-hover-tooltip-trigger').dispatchEvent(new w.MouseEvent('mouseover',{bubbles:true})));},
    get tip(){return w.document.querySelector('[role="tooltip"]');}};
}

test('real ring and tooltip use 134K actual plus 1K estimated over 500K, never 475K/615K',t=>{
  const ui=mount(t);assert.equal(ui.w.stats.getComposerContextRingPercent(ui.conv),27);
  ui.hover();assert.ok(ui.tip);assert.equal(ui.tip.parentElement,ui.w.document.body);
  assert.match(ui.tip.textContent,/当前约 13.5万\/50万 tok · 27%/);
  assert.match(ui.tip.textContent,/上次输入 13.4万 tok（实测）/);
  assert.match(ui.tip.textContent,/后续新增 1000 tok（估算）/);
  assert.match(ui.tip.textContent,/模型窗口 50万 tok/);
  assert.doesNotMatch(ui.tip.textContent,/47.5|61.5|系统|压缩预算/);
  assert.equal(ui.w.document.querySelector('[title]'),null);
});

test('over-window percentages are not clamped even though SVG arc is bounded',t=>{
  const ui=mount(t,{current_tokens:615180});ui.hover();
  assert.ok(Math.abs(ui.w.stats.getComposerContextRingPercent({...ui.conv,context_usage:{...base,current_tokens:615180}})-123.036)<1e-9);
  assert.match(ui.tip.textContent,/123%/);assert.match(ui.tip.textContent,/超过模型窗口/);
  const dash=ui.w.document.querySelector('.composer-context-ring-progress').getAttribute('stroke-dasharray').split(' ').map(Number);
  assert.equal(dash[0],dash[1]);
});

for(const [tokens,known] of [[null,false],[undefined,false],[0,true]]){
  test(`current ${tokens} stays distinct from a measured zero`,t=>{
    const ui=mount(t,{current_tokens:tokens});ui.hover();
    assert.equal(Boolean(ui.w.document.querySelector('.composer-context-ring-progress')),known);
    assert.equal(ui.w.stats.getComposerContextRingPercent(ui.conv),known?0:null);
    assert.match(ui.tip.textContent,known?/0\/50万/:/当前占用未知/);
  });
}

test('compression estimate does not add or label prior input as current measured value',t=>{
  const ui=mount(t,{basis:'wire_estimate',current_tokens:20000,estimated_added_tokens:null,reason:'projection_changed'});ui.hover();
  assert.match(ui.tip.textContent,/当前约 2万\/50万/);
  assert.match(ui.tip.textContent,/实测，仅供对照/);
  assert.match(ui.tip.textContent,/未沿用旧输入基准/);
  assert.doesNotMatch(ui.tip.textContent,/后续新增/);
});

test('new input reanchors instead of adding run output totals',t=>{
  const ui=mount(t);ui.render({current_tokens:136040,estimated_added_tokens:40,last_input:{tokens:136000}});ui.hover();
  assert.match(ui.tip.textContent,/上次输入 13.6万/);assert.match(ui.tip.textContent,/后续新增 40/);
});

test('cache preserves new streamed state but accepts history invalidation, never another conversation',t=>{
  const ui=mount(t);const choose=ui.w.stats.chooseContextUsageSnapshot;
  assert.equal(choose({...base,as_of:99},base,'test-c').as_of,100);
  const invalid={...base,as_of:101,basis:'unknown',current_tokens:null,reason:'history_changed'};
  assert.equal(choose(invalid,base,'test-c').current_tokens,null);
  assert.equal(choose(null,base,'test-other-c'),null);
  const refreshed={...base,as_of:99,window:{tokens:272000}};
  assert.equal(choose(refreshed,base,'test-c').window.tokens,272000);
});

test('legacy compression projection alone cannot masquerade as context occupancy',t=>{
  const ui=mount(t);const legacy={id:'test-c',context_projection_l1:ui.conv.context_projection_l1};
  assert.equal(ui.w.stats.getComposerContextRingPercent(legacy),null);
  assert.match(ui.w.stats.formatContextComposerHoverDetail(legacy),/未知/);
});

test('streaming output is identified as temporary and foreign conversation data ignored',t=>{
  const ui=mount(t,{streaming:true});ui.hover();assert.match(ui.tip.textContent,/尚未落库/);
  assert.equal(ui.w.stats.getComposerContextRingPercent({...ui.conv,id:'another'}),null);
});

test('unreconstructable final wire shows unknown and explains the pending transform',t=>{
  const ui=mount(t,{basis:'unknown',current_tokens:null,estimated_added_tokens:null,reason:'final_wire_unavailable'});ui.hover();
  assert.match(ui.tip.textContent,/等待下一请求的最终投影/);
  assert.match(ui.tip.textContent,/实测，仅供对照/);
  assert.equal(ui.w.document.querySelector('.composer-context-ring-progress'),null);
});

test('closed or failed local stream cannot retain unconfirmed partial increments',t=>{
  const ui=mount(t,{streaming:true},{streamActive:false});ui.hover();
  assert.equal(ui.w.document.querySelector('.composer-context-ring-progress'),null);
  assert.match(ui.tip.textContent,/当前占用未知/);
  assert.match(ui.tip.textContent,/等待已保存统计/);
  assert.doesNotMatch(ui.tip.textContent,/后续新增/);
  ui.render({streaming:false,current_tokens:134200,estimated_added_tokens:200});
  assert.ok(ui.w.document.querySelector('.composer-context-ring-progress'));
  assert.match(ui.tip.textContent,/后续新增 200/);
});

const original = base.model_id;
const smaller = 'test-owner:siwc/gpt-6-astra';
const larger = 'test-owner:other/model-1m';
const otherOwner = 'other-owner:siwc/gpt-6.1-sol';
const windows = {
  [original]: {tokens:500000,source:'provider',is_fallback:false},
  [smaller]: {tokens:272000,source:'provider',is_fallback:false},
  [larger]: {tokens:1000000,source:'manual',is_fallback:true},
  [otherOwner]: {tokens:300000,source:'platform_query',is_fallback:true},
};
const opts = (selectedModelId, extra={}) => ({selectedModelId,modelContextWindowInfo:windows,...extra});

test('same 200K history immediately derives 40%, 73.5%, 20%, then original basis without mutating raw stats',t=>{
  const ui=mount(t,{current_tokens:200000,estimated_added_tokens:66000},opts(original));
  const raw=JSON.stringify(ui.conv.context_usage);ui.hover();
  for (const [id,percent] of [[original,40],[smaller,200000/272000*100],[larger,20],[original,40]]) {
    ui.render({},opts(id));
    const view=ui.w.stats.deriveContextUsageView(ui.conv,opts(id));
    assert.equal(view.percent,percent);
    assert.equal(view.usage,ui.conv.context_usage);
    assert.equal(view.selected,id);
    assert.equal(view.basis,id===original?'input_usage_plus_estimate':'model_switch_estimate');
    assert.match(ui.tip.textContent,new RegExp(`${Number(percent.toFixed(1))}%`));
    if (id===original) assert.doesNotMatch(ui.tip.textContent,/切换模型后的预估|仅供对照/);
    else {
      assert.match(ui.tip.textContent,/切换模型后的预估，尚无该模型实测/);
      assert.match(ui.tip.textContent,/输入来自 siwc\/gpt-6.1-sol/);
      assert.match(ui.tip.textContent,/分词与投影可能不同/);
      assert.match(ui.tip.textContent,/实测，仅供对照/);
    }
    assert.equal(JSON.stringify(ui.conv.context_usage),raw);
  }
});

test('target lookup keeps full owner identity; another owner uses only its entry or explicit default',t=>{
  const ui=mount(t,{current_tokens:200000},opts(otherOwner));ui.hover();
  assert.match(ui.tip.textContent,/当前选择 other-owner:siwc\/gpt-6.1-sol/);
  assert.match(ui.tip.textContent,/输入来自 test-owner:siwc\/gpt-6.1-sol/);
  assert.match(ui.tip.textContent,/平台查询，回退值/);
  assert.equal(ui.w.stats.deriveContextUsageView(ui.conv,opts(otherOwner)).window.tokens,300000);
  const missing=opts('absent-owner:siwc/gpt-6.1-sol',{modelContextWindowDefaultInfo:{tokens:200000,source:'default',is_fallback:true}});
  ui.render({},missing);
  assert.match(ui.tip.textContent,/模型窗口 20万 tok（配置估算）/);
  assert.equal(ui.w.stats.getComposerContextRingPercent(ui.conv,missing),100);
  const absent=opts('absent-owner:siwc/gpt-6.1-sol');ui.render({},absent);
  assert.equal(ui.w.stats.getComposerContextRingPercent(ui.conv,absent),null);
  assert.match(ui.tip.textContent,/目标模型窗口待加载/);
});

test('catalog refresh immediately changes both target and original-model denominator/source',t=>{
  const ui=mount(t,{current_tokens:200000},opts(smaller));ui.hover();
  const refreshed={...windows,[smaller]:{tokens:400000,source:'admin',is_fallback:false}};
  ui.render({},opts(smaller,{modelContextWindowInfo:refreshed}));
  assert.match(ui.tip.textContent,/20万\/40万 tok · 50%/);
  assert.match(ui.tip.textContent,/管理员设置/);
  refreshed[original]={tokens:800000,source:'node',is_fallback:false};
  ui.render({},opts(original,{modelContextWindowInfo:refreshed}));
  assert.match(ui.tip.textContent,/20万\/80万 tok · 25%/);assert.match(ui.tip.textContent,/节点上报/);
});

test('async target directory arrival replaces an explicitly estimated default, never the old model window',t=>{
  const initial=opts(smaller,{modelContextWindowInfo:{},modelContextWindowDefaultInfo:{tokens:200000,source:'default',is_fallback:true}});
  const ui=mount(t,{current_tokens:200000},initial);ui.hover();
  assert.match(ui.tip.textContent,/20万\/20万 tok · 100%/);assert.match(ui.tip.textContent,/配置估算/);
  assert.doesNotMatch(ui.tip.textContent,/官方查询/);
  ui.render({},opts(smaller));
  assert.match(ui.tip.textContent,/20万\/27.2万 tok · 73.5%/);assert.match(ui.tip.textContent,/官方查询/);
});

test('unknown, invalid history and missing final wire cannot become valid through switching models',t=>{
  const ui=mount(t,{},opts(smaller));ui.hover();
  for (const reason of ['history_changed','legacy_boundary_unavailable','final_wire_unavailable']) {
    ui.render({basis:'unknown',current_tokens:null,reason});
    assert.equal(ui.w.document.querySelector('.composer-context-ring-progress'),null);
    assert.match(ui.tip.textContent,/当前占用未知/);assert.doesNotMatch(ui.tip.textContent,/切换模型后的预估/);
    assert.match(ui.tip.textContent,/模型窗口 27.2万 tok/);
  }
  ui.render({basis:'unknown',current_tokens:200000});
  assert.equal(ui.w.document.querySelector('.composer-context-ring-progress'),null);
  const conv={...ui.conv,history_revision_seq:4,context_usage:{...base,current_tokens:200000,history_boundary:{history_revision:3}}};
  assert.equal(ui.w.stats.deriveContextUsageView(conv,opts(smaller)).reason,'history_changed');
  assert.equal(ui.w.stats.getComposerContextRingPercent(conv,opts(smaller)),null);
  assert.equal(ui.w.stats.getComposerContextRingPercent({...conv,history_revision_seq:3},opts(smaller)),200000/272000*100);
});

test('closing a streaming observation invalidates its cross-model estimate until confirmed saved',t=>{
  const ui=mount(t,{current_tokens:200000,streaming:true},opts(smaller,{streamActive:true}));ui.hover();
  assert.match(ui.tip.textContent,/73.5%/);assert.match(ui.tip.textContent,/生成中/);
  ui.render({},opts(smaller,{streamActive:false}));
  assert.equal(ui.w.document.querySelector('.composer-context-ring-progress'),null);
  assert.match(ui.tip.textContent,/等待已保存统计/);assert.doesNotMatch(ui.tip.textContent,/切换模型后的预估/);
  ui.render({streaming:false},opts(smaller,{streamActive:false}));assert.match(ui.tip.textContent,/73.5%/);
});

test('valid wire estimates and explicit zero can be reused but missing current counts cannot',t=>{
  const ui=mount(t,{basis:'wire_estimate',current_tokens:200000},opts(smaller));ui.hover();
  assert.match(ui.tip.textContent,/切换模型后的预估/);assert.match(ui.tip.textContent,/未沿用旧输入基准/);
  ui.render({current_tokens:0});assert.match(ui.tip.textContent,/0%/);assert.ok(ui.w.document.querySelector('.composer-context-ring-progress'));
  ui.render({current_tokens:null});assert.equal(ui.w.document.querySelector('.composer-context-ring-progress'),null);
});

test('target over-window ratio remains truthful while its SVG stays within one circle',t=>{
  const ui=mount(t,{current_tokens:400000},opts(smaller));ui.hover();
  assert.match(ui.tip.textContent,/147.1%/);assert.match(ui.tip.textContent,/超过模型窗口/);
  const dash=ui.w.document.querySelector('.composer-context-ring-progress').getAttribute('stroke-dasharray').split(' ').map(Number);
  assert.equal(dash[0],dash[1]);
});


test('conversation target remains authoritative while the model directory is still loading',t=>{
  const ui=mount(t,{current_tokens:200000});
  const pending={...ui.conv,model:smaller};
  const view=ui.w.stats.deriveContextUsageView(pending,{selectedModelId:''});
  assert.equal(view.selected,smaller);assert.equal(view.window,null);assert.equal(view.percent,null);
  assert.equal(view.basis,'model_switch_estimate');
  assert.match(ui.w.stats.formatContextComposerHoverDetail(pending,{selectedModelId:''}),/目标模型窗口待加载/);
});
