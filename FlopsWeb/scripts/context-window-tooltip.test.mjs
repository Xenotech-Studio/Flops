// NODE_PATH=/tmp/flops-strength-test-deps/node_modules node --test scripts/context-window-tooltip.test.mjs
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
    import ContextWindow from './src/components/ContextWindow.jsx';
    window.IS_REACT_ACT_ENVIRONMENT = true;
    const root = createRoot(document.getElementById('root'));
    window.render = props => act(() => root.render(<div id="overflow-host" style={{overflow:'hidden'}}><ContextWindow {...props} /></div>));
    window.flush = fn => act(fn);
    window.unmount = () => act(() => root.unmount());`,
    resolveDir: root, loader: 'jsx' },
  bundle: true, write: false, format: 'iife', platform: 'browser', jsx: 'automatic', loader: { '.css': 'empty' },
  define: { 'process.env.NODE_ENV': '"test"' },
});
const defaults = { tokens: 200000, source: 'default', is_fallback: true };
function mount(t, info) {
  const dom = new JSDOM('<div id="root"></div>', { url:'https://fixture.invalid', runScripts:'outside-only', pretendToBeVisual:true });
  const w = dom.window;
  Object.defineProperty(w, 'innerWidth', { configurable:true, value:320 });
  Object.defineProperty(w, 'innerHeight', { configurable:true, value:220 });
  w.anchorBox = { left:100, top:100, width:40, height:16 };
  w.tipSize = { width:220, height:44 };
  w.HTMLElement.prototype.getBoundingClientRect = function () {
    const b = this.classList.contains('context-window-tooltip')
      ? { left:parseFloat(this.style.left) || 0, top:parseFloat(this.style.top) || 0, ...w.tipSize }
      : w.anchorBox;
    return { ...b, x:b.left, y:b.top, right:b.left+b.width, bottom:b.top+b.height };
  };
  w.eval(bundle.outputFiles[0].text);
  w.render({ info, defaultInfo:defaults });
  t.after(() => { w.unmount(); w.close(); });
  return {
    w, render: props => w.render(props),
    get trigger() { return w.document.querySelector('.allowlist-context-window'); },
    get tip() { return w.document.querySelector('[role="tooltip"]'); },
    hover() { w.flush(() => this.trigger.dispatchEvent(new w.MouseEvent('mouseover',{bubbles:true}))); },
    leave() { w.flush(() => this.trigger.dispatchEvent(new w.MouseEvent('mouseout',{bubbles:true,relatedTarget:w.document.body}))); },
    focus() { w.flush(() => this.trigger.focus()); },
    blur() { w.flush(() => this.trigger.blur()); },
  };
}
function timezone(t, zone) {
  const old=process.env.TZ; process.env.TZ=zone;
  t.after(() => { if(old === undefined) delete process.env.TZ; else process.env.TZ=old; });
}

test('hover renders one portal using capability tooltip styling, without a native title', t => {
  const ui=mount(t,{tokens:272000,source:'provider',is_fallback:false});
  assert.equal(ui.tip,null); assert.equal(ui.trigger.getAttribute('title'),null);
  assert.equal(ui.trigger.tabIndex,0);
  ui.hover();
  assert.equal(ui.tip.parentElement,ui.w.document.body);
  assert.ok(ui.tip.classList.contains('cap-icon-tooltip'));
  assert.equal(ui.tip.textContent,'上下文窗口 272,000 tokens\n官方查询 · 时间未记录');
  assert.equal(ui.trigger.getAttribute('aria-describedby'),ui.tip.id);
  assert.equal(ui.w.document.querySelectorAll('[role="tooltip"]').length,1);
  assert.equal(ui.w.document.querySelectorAll('[title]').length,0);
  ui.leave(); assert.equal(ui.tip,null);
});

test('keyboard focus shows tooltip; pointer leave retains focus; Escape and blur dismiss', t => {
  const ui=mount(t,{tokens:1000000,source:'manual',is_fallback:true});
  ui.focus(); assert.match(ui.tip.textContent,/估算 · 本地配置表/);
  ui.hover(); ui.leave(); assert.ok(ui.tip);
  ui.w.flush(() => ui.trigger.dispatchEvent(new ui.w.KeyboardEvent('keydown',{key:'Escape',bubbles:true})));
  assert.equal(ui.tip,null);
  ui.blur(); ui.focus(); assert.ok(ui.tip);
  ui.blur(); assert.equal(ui.tip,null);
});

test('admin and node never claim official; every fallback source is explicitly estimated', t => {
  const cases = [
    ['admin',false,'管理员设置'],['node',false,'节点上报'],
    ['manual',true,'估算 · 本地配置表'],['litellm',true,'估算 · LiteLLM 配置表'],
    ['default',true,'估算 · 默认值'],['unrecognized',false,'估算 · 来源未记录'],
  ];
  const ui=mount(t,{});
  for (const [source,is_fallback,text] of cases) {
    ui.render({info:{tokens:1000000,source,is_fallback,queried_at:1794470000},defaultInfo:defaults});
    ui.hover();
    assert.equal(ui.tip.textContent,`上下文窗口 1,000,000 tokens\n${text}`);
    assert.equal(ui.trigger.classList.contains('is-fallback'),is_fallback);
    assert.doesNotMatch(ui.tip.textContent,/官方|查询/);
    ui.leave();
  }
});

for (const [zone,time] of [['Asia/Shanghai','16:44'],['America/Los_Angeles','00:44'],['UTC','08:44']]) {
  test(`UNIX seconds use client local time in ${zone}`,t => {
    timezone(t,zone);
    const year=new Date().getFullYear();
    const queried_at=Date.UTC(year,10,12,8,44)/1000;
    const ui=mount(t,{tokens:272000,source:'provider',is_fallback:false,queried_at});
    ui.hover(); assert.ok(ui.tip.textContent.endsWith(`官方查询 · 11-12 ${time}`));
  });
}

test('cross-year prefix and missing/invalid timestamps never substitute page time',t => {
  timezone(t,'Asia/Shanghai');
  const year=new Date().getFullYear()-1;
  const ui=mount(t,{tokens:272000,source:'provider',is_fallback:false,queried_at:new Date(year,11,31,23,59).getTime()/1000});
  ui.hover(); assert.ok(ui.tip.textContent.endsWith(`官方查询 · ${String(year%100).padStart(2,'0')}-12-31 23:59`));
  ui.leave();
  for (const queried_at of [undefined,null,0,-1,true,'1794470000',Infinity,NaN,1e99]) {
    ui.render({info:{tokens:272000,source:'provider',is_fallback:false,queried_at},defaultInfo:defaults});
    ui.hover(); assert.ok(ui.tip.textContent.endsWith('官方查询 · 时间未记录')); ui.leave();
  }
});

test('measured portal clamps both edges, flips below at top, tracks scroll and resize',t => {
  const ui=mount(t,{tokens:272000,source:'provider',is_fallback:false});
  ui.w.anchorBox={left:4,top:4,width:40,height:16};
  ui.hover();
  assert.equal(ui.tip.style.left,'8px'); assert.equal(ui.tip.style.top,'26px');
  ui.w.anchorBox={left:296,top:190,width:20,height:16};
  ui.w.dispatchEvent(new ui.w.Event('scroll'));
  const rect=ui.tip.getBoundingClientRect();
  assert.ok(rect.left>=8 && rect.right<=312 && rect.top>=8 && rect.bottom<=212);
  assert.ok(rect.bottom<ui.w.anchorBox.top);
  Object.defineProperty(ui.w,'innerWidth',{configurable:true,value:240});
  ui.w.dispatchEvent(new ui.w.Event('resize'));
  assert.ok(ui.tip.getBoundingClientRect().right<=232);
  ui.w.anchorBox={left:100,top:-80,width:20,height:16};
  ui.w.dispatchEvent(new ui.w.Event('scroll')); assert.equal(ui.tip.style.visibility,'hidden');
});

test('missing model metadata uses server default; completely missing data does not crash',t => {
  const ui=mount(t,undefined);
  ui.hover(); assert.equal(ui.trigger.textContent,'200K'); assert.match(ui.tip.textContent,/估算 · 默认值/);
  ui.render({}); assert.equal(ui.trigger,null); assert.equal(ui.tip,null);
});


test('platform directory query remains gray with its real query time and distinct source', t => {
  timezone(t,'Asia/Shanghai');
  const queried_at=Date.UTC(new Date().getFullYear(),10,12,8,44)/1000;
  const ui=mount(t,{tokens:272000,source:'platform_query',is_fallback:true,queried_at});
  assert.ok(ui.trigger.classList.contains('is-fallback'));
  ui.focus();
  assert.equal(ui.tip.textContent,'上下文窗口 272,000 tokens\n平台查询 · 11-12 16:44\n供应商目录 · 共享回退值');
  assert.doesNotMatch(ui.tip.textContent,/官方查询|实测/);
  assert.equal(ui.trigger.getAttribute('title'),null);
});
