import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
const root = process.env.FLOPS_WEB_TEST_ROOT || fileURLToPath(new URL('../', import.meta.url));
const require = createRequire(`${root}/package.json`);
const { JSDOM } = require('jsdom');
const { buildSync } = require('esbuild');
const bundle = buildSync({stdin:{contents:`import React, {act,useState} from 'react';
 import {createRoot} from 'react-dom/client';
 import Query from './src/components/AdminContextWindowQuery.jsx';
 import ContextWindow from './src/components/ContextWindow.jsx';
 window.IS_REACT_ACT_ENVIRONMENT=true;
 function App({channels,initial}) {
  const [catalog,setCatalog]=useState(initial);
  return <><Query channels={channels} getAuthHeaders={()=>({'Authorization':'Bearer fixture-session','X-Flops-Device-Id':'fixture-device'})}
   onCatalog={data=>{window.catalog=data;setCatalog(data)}}/>
   <div id="results">{catalog.models.map(row=><ContextWindow key={row.model_id} info={row.context_window_info} defaultInfo={catalog.context_window_default_info}/>)}</div></>;
 }
 const root=createRoot(document.getElementById('root'));
 window.render=props=>act(()=>root.render(<App {...props}/>));window.flush=fn=>act(fn);window.unmount=()=>act(()=>root.unmount());`,
 resolveDir:root,loader:'jsx'},bundle:true,write:false,platform:'browser',format:'iife',jsx:'automatic',loader:{'.css':'empty'},define:{'process.env.NODE_ENV':'"test"'}});
const channel={provider:'siwc',label:'ChatGPT OAuth',connected:true};
const record={market_id:'siwc/model',tokens:272000,source:'platform_query',is_fallback:true,queried_at:1794473040};
const initial={context_window_default_info:{tokens:200000,source:'default',is_fallback:true},models:[
 {model_id:'test-owner:siwc/model',platform_context_window:record,context_window_info:record},
 {model_id:'deepseek/fixture',context_window_info:{tokens:1000000,source:'manual',is_fallback:true}},
 {model_id:'unknown/fixture'}]};
function mount(t,handler,channels=[channel]) {
 const dom=new JSDOM('<div id="root"></div>',{url:'https://fixture.invalid',runScripts:'outside-only',pretendToBeVisual:true});
 const w=dom.window,calls=[];let notifications=0;
 w.MessageChannel=class { constructor() { this.port1={onmessage:null};this.port2={postMessage:()=>setImmediate(()=>this.port1.onmessage?.())}; } };
 w.fetch=async(url,options={})=>{calls.push({url,options});assert.ok(['/api/admin/vision-test/context-windows/refresh','/api/admin/vision-test/catalog'].includes(url));return handler(url,options)};
 w.addEventListener('flops-models-config-refresh',()=>notifications++);
 w.eval(bundle.outputFiles[0].text);w.render({channels,initial});
 t.after(()=>{w.unmount();w.close()});
 return {w,calls,get button(){return w.document.querySelector('button')},get notifications(){return notifications},
  get text(){return w.document.body.textContent},click(){return w.flush(async()=>w.document.querySelector('button').click())}};
}
const reply=(data,ok=true,status=200)=>({ok,status,json:async()=>data});

test('actual control makes one directory POST then catalog GET, preserves device header and notifies settings',async t=>{
 const ui=mount(t,async(url)=>url.endsWith('/refresh')?reply({updated_count:1,missing_window_models:[]}):reply({...initial,models:[{model_id:'test-owner:siwc/model',platform_context_window:{...record,tokens:500000},context_window_info:{...record,tokens:500000}}]}));
 await ui.click();
 assert.deepEqual(ui.calls.map(c=>c.options.method||'GET'),['POST','GET']);
 assert.deepEqual(JSON.parse(ui.calls[0].options.body),{provider:'siwc'});
 assert.ok(ui.calls.every(c=>c.options.headers['X-Flops-Device-Id']==='fixture-device'));
 assert.equal(ui.notifications,1);assert.match(ui.text,/已更新 1 个平台查询窗口/);assert.match(ui.text,/500K/);
 assert.ok(ui.w.document.querySelector('.allowlist-context-window.is-fallback'));
 assert.equal(ui.w.catalog.models[0].model_id,'test-owner:siwc/model');
 assert.doesNotMatch(ui.text,/test-owner|fixture-session|fixture-device/);
});

test('double click while request pending sends once and exposes progress',async t=>{
 let release;const pending=new Promise(resolve=>{release=resolve});
 const ui=mount(t,async url=>url.endsWith('/refresh')?pending:reply(initial));
 await ui.w.flush(async()=>{ui.button.click();ui.button.click()});
 assert.equal(ui.calls.length,1);assert.equal(ui.button.disabled,true);assert.match(ui.text,/查询窗口中/);
 await ui.w.flush(async()=>release(reply({updated_count:1})));
 assert.equal(ui.calls.length,2);assert.equal(ui.button.disabled,false);
});

test('provider error retains prior row data, reports failure and never claims unsupported',async t=>{
 const ui=mount(t,async()=>reply({detail:'供应商目录查询失败；旧平台记录已保留'},false,502));
 await ui.click();assert.equal(ui.calls.length,1);assert.equal(ui.notifications,0);
 assert.match(ui.text,/272K/);assert.match(ui.w.document.querySelector('[role=alert]').textContent,/查询失败/);
 assert.doesNotMatch(ui.text,/不支持|已更新/);
});

test('successful directory with no windows preserves previous result and makes its status explicit',async t=>{
 const ui=mount(t,async url=>url.endsWith('/refresh')?reply({updated_count:0,missing_window_models:['siwc/model']}):reply(initial));
 await ui.click();assert.match(ui.text,/目录未返回可用窗口，旧平台记录已保留/);assert.match(ui.text,/272K/);
 assert.match(ui.text,/1M/);assert.match(ui.text,/200K/);
 assert.doesNotMatch(ui.w.document.querySelector('#results').textContent,/暂无|窗口|查询|11-12|16:44/);
});

test('disconnected account has disabled control and no request',async t=>{
 const ui=mount(t,()=>{throw Error('must not call')},[{...channel,connected:false}]);
 assert.equal(ui.button.disabled,true);await ui.click();assert.equal(ui.calls.length,0);
 assert.match(ui.button.title,/请先在设置中连接/);
});

test('catalog read failure after successful save is distinguished, still notifies consumers',async t=>{
 const ui=mount(t,async url=>url.endsWith('/refresh')?reply({updated_count:1}):reply({},false,500));
 await ui.click();assert.match(ui.text,/目录查询已完成，但列表刷新失败/);assert.match(ui.text,/272K/);assert.equal(ui.notifications,1);
});
