import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
const root=process.env.FLOPS_WEB_TEST_ROOT||fileURLToPath(new URL('../',import.meta.url));
const require=createRequire(`${process.env.FLOPS_WEB_DEPS_ROOT||root}/package.json`);
const {JSDOM}=require('jsdom'),{buildSync}=require('esbuild');
const bundle=buildSync({stdin:{contents:`
import React,{act,useState} from 'react';import {createRoot} from 'react-dom/client';
import Dialog,{XResearchProviderCard as Card} from './src/components/XResearchProvider.jsx';
import Activity from './src/components/ProviderActivity.jsx';
import {loadSubagentSessionMetadata} from './src/flops-chat-ui/ToolBlock/subagentSessionMetadata.js';
window.loadMeta=loadSubagentSessionMetadata;window.IS_REACT_ACT_ENVIRONMENT=true;
let r=createRoot(document.getElementById('root'));
function Host({initial}) {const [config,setConfig]=useState(initial);const [open,setOpen]=useState(true);return <><Card config={config} onManage={()=>setOpen(true)}/>{open&&<Dialog config={config} keyStatus={{hint:'••••test'}} getAuthHeaders={()=>({})} onConfig={res=>{window.changed++;setConfig(res.specialist_configs.x_research)}} onClose={()=>{window.closed++;setOpen(false)}}/>}</>}
window.render=initial=>act(()=>r.render(<Host initial={initial}/>));
window.activity=a=>act(()=>r.render(<Activity activity={a}/>));window.flush=act;window.unmount=()=>act(()=>r.unmount());
`,resolveDir:root,loader:'jsx'},bundle:true,write:false,format:'iife',jsx:'automatic',loader:{'.css':'empty'},define:{'process.env.NODE_ENV':'"test"'}}).outputFiles[0].text;
const initial={purpose:'x_research',provider:'xai',agent_type:'grok',configured:false,enabled:false,state:'needs_key',model:'fixture:xai/grok-4.7',limits_enforced:false,limits:{max_turns:null,max_output_tokens:null,timeout_seconds:null}};
function setup(t){const dom=new JSDOM('<div id="root"></div>',{url:'https://fixture.invalid/settings/models',pretendToBeVisual:true,runScripts:'outside-only'});const w=dom.window;
 w.MessageChannel=class {constructor(){this.port1={onmessage:null};this.port2={postMessage:()=>queueMicrotask(()=>this.port1.onmessage?.())}}};
 w.changed=0;w.closed=0;let config={...initial};const calls=[];const failures={};
 w.fetch=async(path,options)=>{const body=JSON.parse(options.body);calls.push({path,body});if(failures[path])return {ok:false,status:503,json:async()=>({detail:failures[path]})};
 if(path.endsWith('/test'))return {ok:true,json:async()=>({ok:true,tested:'auth_only',inference_tested:false,message:'鉴权通过；未验证推理。'})};
 if(path.endsWith('/provider_key'))config={...config,configured:!!body.api_key,state:body.api_key?'disabled':'needs_key',enabled:false};
 if(path.endsWith('/specialist_config'))config={...config,enabled:body.enabled,state:body.enabled?'enabled':'disabled'};
 return {ok:true,json:async()=>({all_models:{},provider_key_status:config.configured?{xai:{configured:true,hint:'••••test'}}:{},specialist_configs:{x_research:config}})};};
 w.eval(bundle);t.after(()=>{w.unmount();w.close()});
 const x={w,calls,failures,text:()=>w.document.body.textContent,button:label=>[...w.document.querySelectorAll('button')].find(b=>b.textContent===label),
 click:label=>w.flush(async()=>{const b=x.button(label);assert(b,label);b.click();await new Promise(r=>setTimeout(r,0))}),
 paste:value=>w.flush(()=>{const input=w.document.querySelector('input[type=password]');Object.getOwnPropertyDescriptor(w.HTMLInputElement.prototype,'value').set.call(input,value);input.dispatchEvent(new w.Event('input',{bubbles:true}))}),
 mount:async c=>{config={...initial,...c};await w.render(config)}};return x;
}
test('auth-only never saves, dedicated config can exist with no ordinary models',async t=>{const x=setup(t);await x.mount();await x.paste('xai-fixture');await x.click('检查密钥（无推理）');assert.equal(x.calls.length,1);assert.equal(x.calls[0].body.mode,'auth_only');assert.equal(x.w.changed,0);assert.match(x.text(),/未执行真实检索/);await x.click('仅保存');assert.equal(x.w.closed,1);assert.match(x.text(),/已保存 · 未启用/);assert(!x.w.document.querySelector('[role=dialog]'));assert(x.calls.every(c=>!c.path.includes('/select')));});
test('failed save retains dialog, key, error, and does not enable',async t=>{const x=setup(t);await x.mount();await x.paste('xai-fixture');x.failures['/api/models/provider_key']='保存失败';await x.click('保存并启用 X 检索');assert.equal(x.w.closed,0);assert(x.w.document.querySelector('[role=dialog]'));assert.match(x.w.document.querySelector('[role=alert]').textContent,/保存失败/);assert.equal(x.w.document.querySelector('input[type=password]').value,'xai-fixture');assert.equal(x.calls.length,1);});
test('key saved but enable fails: truthful partial result, retry uses saved key',async t=>{const x=setup(t);await x.mount();await x.paste('xai-fixture');x.failures['/api/models/specialist_config']='配置保存失败';await x.click('保存并启用 X 检索');assert.equal(x.w.closed,0);assert.match(x.text(),/密钥已保存，但研究配置未保存/);delete x.failures['/api/models/specialist_config'];await x.click('保存并启用 X 检索');assert.equal(x.w.closed,1);assert.match(x.text(),/X 检索已启用/);assert.equal(x.calls.filter(c=>c.path.endsWith('/provider_key')).length,1);});
test('save preserves enabled state; disabling and removing are explicit',async t=>{const x=setup(t);await x.mount({configured:true,enabled:true,state:'enabled'});await x.click('保存（保持启用）');assert.equal(x.calls[0].body.enabled,true);await x.click('配置');await x.click('停用 X 检索');assert.equal(x.calls.at(-1).body.enabled,false);await x.click('配置');await x.click('移除密钥并停用');assert.equal(x.calls.at(-1).body.api_key,'');});
test('legacy limits never render controls or get resubmitted; save keeps enabled',async t=>{const x=setup(t);await x.mount({configured:true,enabled:true,limits:{max_turns:3,max_output_tokens:3000,timeout_seconds:120}});assert.equal(x.w.document.querySelectorAll('input[type=number],fieldset').length,0);assert.match(x.text(),/研究将持续到 Grok 正常完成/);assert(!/每次研究上限|搜索轮数|可见输出 tokens|本地超时/.test(x.text()));await x.click('保存（保持启用）');assert.deepEqual(x.calls[0].body,{purpose:'x_research',enabled:true});assert.match(x.text(),/X 检索已启用/);});
test('older server is described truthfully without sending null or zero limits',async t=>{const x=setup(t);await x.mount({configured:true,enabled:false,limits_enforced:undefined,limits:{max_turns:3,max_output_tokens:3000,timeout_seconds:120}});assert.match(x.text(),/服务端尚未声明移除研究限额/);assert(!x.text().includes('研究将持续到 Grok 正常完成'));await x.click('保存并启用 X 检索');assert.deepEqual(x.calls[0].body,{purpose:'x_research',enabled:true});assert.equal(x.w.closed,1);});
test('grok hosted activity and citations use safe source links, metadata uses cloud route',async t=>{const x=setup(t);await x.w.activity({provider:'xai',event:'hosted_tool',type:'custom_tool_call',status:'completed'});assert.match(x.text(),/Grok · X 检索 · 完成/);await x.w.activity({provider:'xai',event:'citations',citations:[{url:'https://x.com/fixture/status/123',title:'Fixture source'},{url:'javascript:alert(1)'}]});assert.equal(x.w.document.querySelectorAll('a').length,1);let calls=0;const api={load:async()=>{calls++;return {title:'Fixture'}}};const meta=await x.w.loadMeta(api,{agent_type:'grok',session_id:'fixture'},'done');assert.equal(meta.title,'Fixture');assert.equal(calls,1);});
