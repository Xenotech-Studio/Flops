import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
const root=fileURLToPath(new URL('../',import.meta.url));
const require=createRequire(`${root}/package.json`);
const {JSDOM}=require('jsdom'),{build}=require('esbuild');
const bundle=(await build({stdin:{contents:`
import React,{act} from 'react';import{createRoot}from'react-dom/client';
import Modal from './src/components/SubagentViewModal.jsx';
import TaskEventCard from './src/components/TaskEventCard.jsx';
import{AuthProvider}from'./src/userSystem/app/index.js';import{DisplaySettingsProvider}from'./src/context/DisplaySettingsContext.jsx';
import * as adapter from './src/utils/subagentViewAdapter.js';
import ToolBlockRenderer from './src/flops-chat-ui/ToolBlock/ToolBlockRenderer.jsx';
window.adapter=adapter;window.IS_REACT_ACT_ENVIRONMENT=true;const r=createRoot(document.getElementById('root'));
const auth=()=>({});const wire=async()=> 'fixture-parent-wire';const noop=()=>{};
window.render=async props=>{await act(()=>r.render(<AuthProvider><DisplaySettingsProvider><Modal open parentConversationId="fixture-parent" targetSessionId="fixture-child" getAuthHeaders={auth} makeKConvWire={wire} onClose={noop} onOpenConversation={noop} {...props}/></DisplaySettingsProvider></AuthProvider>));await act(async()=>{await new Promise(resolve=>setTimeout(resolve,0));});};
window.renderTaskEvent=async props=>{await act(()=>r.render(<AuthProvider><DisplaySettingsProvider><TaskEventCard {...props}/></DisplaySettingsProvider></AuthProvider>));};
window.card=block=>act(()=>r.render(<ToolBlockRenderer block={block} cardKey="fixture" toolCardViewMode={{}} setToolCardMode={noop}/>));
window.flush=act;window.unmount=()=>act(()=>r.unmount());
`,resolveDir:root,loader:'jsx'},bundle:true,write:false,format:'iife',jsx:'automatic',alias:{'@':root+'src','@flops/overlay-events':root+'src/flowtask-core/ui/overlay/overlayEvents.js'},loader:{'.css':'empty'},define:{'process.env.NODE_ENV':'"test"'},plugins:[{name:'unused-attachment-preview',setup(b){b.onResolve({filter:/AttachmentPreviewModal\.jsx$/},()=>({path:'preview',namespace:'unused'}));b.onLoad({filter:/.*/,namespace:'unused'},()=>({contents:'export default () => null'}));}}]})).outputFiles[0].text;
const source='https://x.com/fixture/status/123';
const usage={cost_status:'final',cost_in_usd_ticks:2500000000,x_search_calls:6,x_posts_fetched:44,cost_usd:999,estimated_cost:999};
function assistant(overrides={}){return {role:'assistant',run_id:'fixture-run',content:'**Fixture result**',reasoning_content:'Fixture summary',metadata:{reasoning_kind:'summary',search_performed:true,x_research_usage:usage,responses_display:[
 {event:'hosted_tool',id:'search',type:'x_search_call',status:'searching'},
 {event:'hosted_tool',id:'search',type:'x_search_call',status:'completed'},
 {event:'hosted_tool',id:'custom',type:'custom_tool_call',name:'x_keyword_search',status:'completed'},
 {event:'citations',citations:[{url:source,title:'Source'},{url:'javascript:alert(1)',title:'UNSAFE'}]},
 ],responses_history:{ciphertext:'OPAQUE_NATIVE'},responses_display_ciphertext:'DO_NOT_DECRYPT'},...overrides};}
function setup(t){const dom=new JSDOM('<!doctype html><div id="root"></div>',{url:'https://fixture.invalid',pretendToBeVisual:true,runScripts:'outside-only'});const w=dom.window;
 w.MessageChannel=class{constructor(){this.port1={onmessage:null};this.port2={postMessage:()=>queueMicrotask(()=>this.port1.onmessage?.())}}};
 w.ResizeObserver=class{observe(){}disconnect(){}};w.matchMedia=()=>({matches:false,addEventListener(){},removeEventListener(){}});
 const timers=new Map();let timerId=10000;const nativeTimeout=w.setTimeout.bind(w),nativeClear=w.clearTimeout.bind(w);w.setTimeout=(cb,ms,...args)=>ms===2000?(timers.set(++timerId,cb),timerId):nativeTimeout(cb,ms,...args);w.clearTimeout=id=>{if(timers.has(id))timers.delete(id);else nativeClear(id);};
 const x={w,calls:[],reply:{success:true,agent_type:'grok',execution_status:'done',is_running:false,research_usage:usage,search_performed:true,messages_full:[{role:'user',content:'Fixture goal'},assistant()],has_more:false},code:200,
 text:()=>w.document.body.textContent,click:label=>w.flush(async()=>{const b=[...w.document.querySelectorAll('button')].find(n=>n.textContent===label);assert(b,label);b.click();await new Promise(resolve=>setTimeout(resolve,0));}),
 poll:()=>w.flush(async()=>{assert(timers.size);const [id,cb]=timers.entries().next().value;timers.delete(id);await cb();})};
 w.fetch=async(path,options={})=>{x.calls.push({path,body:options.body?JSON.parse(options.body):{}});return {ok:x.code===200,status:x.code,json:async()=>x.reply}};
 w.eval(bundle);t.after(()=>{w.unmount();w.close()});return x;}
function adapt(x,raw,data={}){return x.w.adapter.adaptSubagentView({agentType:'grok',data:{...data},rawMessages:raw});}

test('safe display becomes standard blocks; both hosted shapes merge only by supplied identity',t=>{const x=setup(t);const out=adapt(x,[assistant()])[0];assert.deepEqual(Array.from(out.blocks,b=>b.type),['thinking','tool','tool','provider_activity','text']);
 const [summary,search,custom]=out.blocks;assert.equal(summary.label,'研究过程摘要');assert.equal(summary.seconds,undefined);assert.equal(summary.closed,true);assert.equal(search.execution,'server');assert.equal(search.status,'completed');assert.equal(custom.tool_name,'x_keyword_search');
 assert(!('arguments'in search));assert(!('result'in search));assert(!('tool_call_id'in search));assert(!JSON.stringify(out).includes('OPAQUE_NATIVE'));assert(!JSON.stringify(out).includes('DO_NOT_DECRYPT'));assert(!JSON.stringify(out).includes('UNSAFE'));});
test('aggregate usage alone never invents calls, parameters, timing, or success',t=>{const x=setup(t);const raw=assistant({metadata:{x_research_usage:usage},reasoning:'OPAQUE_ALIAS',tool_calls:[{function:{name:'doc_delete',arguments:'SECRET_ARGS'}}]});
 const out=adapt(x,[raw])[0];assert.equal(out.blocks.length,1);assert.equal(out.blocks[0].type,'text');assert(!JSON.stringify(out).includes('OPAQUE'));assert(!JSON.stringify(out).includes('SECRET_ARGS'));
 const blocks=x.w.adapter.researchActivityBlocks([{event:'hosted_tool',id:'unfinished',type:'x_search_call',status:'searching'},{event:'hosted_tool',type:'x_search_call',status:'unrecognized'}]);assert.equal(blocks[0].status,'running');assert.equal(blocks[1].status,'unknown');});
test('anonymous activities are not merged as if they shared a provider identity',t=>{const x=setup(t);const b=x.w.adapter.researchActivityBlocks([{event:'hosted_tool',type:'x_search_call',status:'searching'},{event:'hosted_tool',type:'x_search_call',status:'completed'}]);assert.equal(b.length,2);assert(b.every(v=>!('id'in v.provider_activity)));});
test('hosted parameters/results use safe standard blocks and stable identity aliases',t=>{const x=setup(t);
 const events=[{event:'hosted_tool',id:'item',call_id:'xs_call',output_index:1,type:'custom_tool_call',name:'x_semantic_search',status:'in_progress'},
 {event:'hosted_tool',id:'1',output_index:1,status:'searching',arguments:{query:'Fixture query',usernames:['fixture'],api_key:'SECRET'}},
 {event:'hosted_tool',call_id:'xs_call',status:'completed',arguments:{from_date:'2026-01-01',to_date:'2026-01-03',limit:0},result:{result_count:0,summary:'Explicit fixture summary',raw:'SECRET'}},
 {event:'hosted_tool',id:'item',status:'in_progress',input:'OPAQUE_RAW'}];
 const blocks=x.w.adapter.researchActivityBlocks(events);assert.equal(blocks.length,1);const b=blocks[0];assert.equal(b.status,'completed');
 assert.deepEqual(JSON.parse(b.arguments),{query:'Fixture query',usernames:['fixture'],from_date:'2026-01-01',to_date:'2026-01-03',limit:0});
 assert.deepEqual(JSON.parse(b.result),{result_count:0,summary:'Explicit fixture summary'});assert(!JSON.stringify(b).includes('SECRET'));assert(!JSON.stringify(b).includes('OPAQUE'));
 const invalid=x.w.adapter.researchActivityBlocks([{event:'hosted_tool',name:'x_thread_fetch',arguments:{post_id:'123',url:'https://user:password@fixture',thread_url:'https://fixture/?token=SECRET',query:'Bearer PRIVATE'},result:{content:'PRIVATE'}}])[0];
 assert.deepEqual(JSON.parse(invalid.arguments),{post_id:'123'});assert(!invalid.result);});
test('a final native item bridges previously separate item and call IDs',t=>{const x=setup(t);const rows=x.w.adapter.researchActivityBlocks([
 {event:'hosted_tool',id:'item-a',status:'in_progress'}, {event:'hosted_tool',call_id:'call-a',arguments:{query:'Fixture query'}},
 {event:'hosted_tool',id:'item-a',call_id:'call-a',status:'completed'}]);assert.equal(rows.length,1);assert.equal(rows[0].status,'completed');assert.equal(JSON.parse(rows[0].arguments).query,'Fixture query');});
test('actual hosted card expands safe arguments and actual result with normal UI',async t=>{const x=setup(t);
 x.reply.messages_full=[assistant({metadata:{responses_display:[{event:'hosted_tool',id:'fixture-tool',type:'custom_tool_call',name:'x_thread_fetch',status:'completed',
 arguments:{post_id:'12345678901234567890',thread_url:source},result:{result_count:2,summary:'Explicit fixture result'}}]}})];
 await x.w.render({agentType:'grok'});assert.match(x.text(),/12345678901234567890/);
 await x.w.flush(()=>x.w.document.querySelector('.tool-card').click());assert.match(x.text(),/args:/);assert.match(x.text(),/thread_url/);assert.match(x.text(),/Explicit fixture result/);
 assert(!x.text().includes('未返回此调用的结果'));assert(!/执行端|授权执行/.test(x.text()));
});
test('actual inclusive ticks are shown once; aggregate fallback belongs only to latest round',t=>{const x=setup(t);const rows=adapt(x,[assistant({run_id:'old',metadata:{}}),{role:'user',content:'Continue'},assistant({run_id:'new',metadata:{}})],{research_usage:usage,search_performed:true});
 assert.equal(rows[0].usageHint,'最终费用未确认');assert.match(rows[2].usageHint,/实际费用 \$0\.250000 · 搜索调用 6/);assert(!rows[2].usageHint.includes('999'));assert.equal((rows[2].usageHint.match(/\$/g)||[]).length,1);
 for(const u of [{cost_status:'unknown',cost_in_usd_ticks:0},{cost_status:'final',cost_in_usd_ticks:null}])assert(!x.w.adapter.researchUsageDisplay(u,false).usageHint.includes('$0'));
 assert.match(x.w.adapter.researchUsageDisplay(null,false).usageHoverTitle,/不保证上游停费/);});
test('native adapter keeps actual blocks without manufacturing enclosing subagent tool',t=>{const x=setup(t);const block={type:'tool',tool_name:'Read',status:'completed',arguments:'{"file_path":"/fixture"}',result:'Actual result'};
 for(const agentType of ['codex','claude','cursor','agy']){const rows=x.w.adapter.adaptSubagentView({agentType,data:{agent_blocks:[{type:'thinking',content:'Summary'},block,{type:'text',content:'Answer'}],prompt_preview:'Only a preview'}});assert.equal(rows.length,2);assert.equal(rows[1].blocks[1].tool_name,'Read');assert.equal(rows[1].blocks[1].result,'Actual result');assert(!JSON.stringify(rows).includes('subagent_start'));assert.equal(rows[0].content,'任务预览：\nOnly a preview');}});
test('locked projection always empty even when stale plaintext is present',t=>{const x=setup(t);assert.equal(adapt(x,[assistant()],{status:'needs_authorization'}).length,0);});
test('hosted names cannot invoke local custom cards or local completion side effects',async t=>{const x=setup(t);let changed=0;x.w.addEventListener('flowdocDocTreeChanged',()=>changed++);
 const b={type:'tool',execution:'server',tool_name:'doc_delete',status:'running',provider_activity:{}};await x.w.card(b);await x.w.card({...b,status:'completed'});assert.equal(changed,0);assert.match(x.text(),/供应商托管/);assert(!/args:|执行端/.test(x.text()));
 await x.w.flush(()=>x.w.document.querySelector('.tool-card').dispatchEvent(new x.w.MouseEvent('contextmenu',{bubbles:true})));const menu=[...x.w.document.querySelectorAll('[role=menuitem]')];assert(menu.find(n=>n.textContent==='复制调用参数 JSON').disabled);assert(menu.find(n=>n.textContent==='复制返回结果 JSON').disabled);});
for(const agentType of ['grok','flops','codex','claude','agy'])test(`${agentType} actual modal uses common messages, thinking and tool renderer`,async t=>{const x=setup(t);
 if(['codex','claude','agy'].includes(agentType))x.reply={ok:true,running:false,agent_blocks:[{type:'thinking',content:'Native summary'},{type:'tool',tool_name:'Read',status:'completed',arguments:'{"file_path":"/fixture"}',result:'Actual file'},{type:'text',content:'**Fixture result**'}]};
 else if(agentType==='flops')x.reply.messages_full[1]={role:'assistant',content:'**Fixture result**',tool_calls:[{id:'read-fixture',function:{name:'Read',arguments:'{}'}}]};
 await x.w.render({agentType,deviceId:'fixture-device',cwd:'/fixture'});assert(x.w.document.querySelector('.assistant-bubble'));assert(x.w.document.querySelector('.tool-card'));assert(x.w.document.querySelector('strong'));assert(!x.w.document.querySelector('.x-research-usage'));assert.equal(x.w.document.querySelectorAll('.subagent-view-modal-body > .cursor-agent-card.cursor-agent-card-body').length,1);assert.equal(x.w.document.querySelectorAll('.cursor-agent-card').length,1);
 if(agentType==='grok'){assert(x.w.document.querySelector('.thinking-block'));await x.click('研究过程摘要');assert.match(x.text(),/Fixture summary/);assert(x.w.document.querySelector('.markdown-usage-inline'));assert.equal(x.w.document.querySelectorAll('a[href="'+source+'"]').length,1);const request=x.calls.find(c=>c.path.endsWith('/subagent_view'));assert.equal(request.body.agent_type,'grok');assert.equal(request.body.k_conv_wire,'fixture-parent-wire');assert(!request.body.device_id&&!request.body.cwd);assert(!x.calls.some(c=>c.path.includes('executor_subagent_view')));assert(!x.w.document.querySelector('[aria-label="打开原对话"]'));}
 if(agentType==='flops')assert(x.w.document.querySelector('[aria-label="打开原对话"]'));
 if(['codex','claude','agy'].includes(agentType)){const request=x.calls.find(c=>c.path.endsWith('/executor_subagent_view'));assert.equal(request.body.agent_type,agentType);assert.equal(request.body.device_id,'fixture-device');assert.equal(request.body.cwd,'/fixture');assert(!x.w.document.querySelector('[aria-label="打开原对话"]'));}
 if(agentType==='agy'){assert.match(x.text(),/Antigravity CLI 子对话/);const tb=x.w.document.querySelector('.thinking-block');assert(tb);assert(tb.classList.contains('closed'));assert.equal(tb.querySelector('.thinking-block-body'),null);await x.w.flush(()=>tb.querySelector('.thinking-block-toggle').click());assert.match(tb.querySelector('.thinking-block-body').textContent,/Native summary/);}
});
test('AGY Web modal distinguishes live trailing thinking from closed earlier/historical thinking and never fabricates missing thinking',async t=>{const x=setup(t);
 x.reply={ok:true,running:true,prompt_preview:'核查实时思考',content_source:'agy.acp.live',agent_blocks:[
  {type:'thinking',content:'前置已完成思考'},
  {type:'tool',tool_name:'read_file',status:'completed',arguments:'{"Path":"/fixture"}',result:{stdout:'ok',success:true}},
  {type:'thinking',content:'当前流式思考'},
 ]};
 await x.w.render({agentType:'agy',deviceId:'fixture-device',cwd:'/fixture'});
 const live=[...x.w.document.querySelectorAll('.thinking-block')];
 assert.equal(live.length,2);
 assert(live[0].classList.contains('closed')&&live[0].classList.contains('done'));
 assert.equal(live[0].querySelector('.thinking-block-body'),null);
 assert(live[1].classList.contains('open')&&live[1].classList.contains('live'));
 assert.equal(live[1].querySelector('.thinking-block-body.streaming').textContent,'当前流式思考');
 x.reply={ok:true,running:false,prompt_preview:'核查实时思考',content_source:'agy.transcript',agent_blocks:[
  {type:'thinking',content:'前置已完成思考'},
  {type:'tool',tool_name:'read_file',status:'completed',arguments:'{"Path":"/fixture"}',result:{stdout:'ok',success:true}},
  {type:'thinking',content:'当前流式思考'},
  {type:'text',content:'最终正文'},
 ]};
 await x.click('刷新');
 const done=[...x.w.document.querySelectorAll('.thinking-block')];
 assert.equal(done.length,2);
 assert(done.every(node=>node.classList.contains('closed')&&node.classList.contains('done')&&node.querySelector('.thinking-block-body')===null));
 assert.match(x.text(),/最终正文/);
 x.reply={ok:true,running:false,prompt_preview:'无思考',content_source:'agy.transcript',agent_blocks:[{type:'text',content:'只有正文'}]};
 await x.click('刷新');
 assert.equal(x.w.document.querySelectorAll('.thinking-block').length,0);
 assert.match(x.text(),/只有正文/);
});
test('AGY modal shows honest empty states for live no-events and disconnected history, and TaskEventCard exposes 查看对话',async t=>{const x=setup(t);
 x.reply={ok:true,running:false,prompt_preview:'核查目标',agent_blocks:[],empty_reason:'acp_disconnected_empty'};
 await x.w.render({agentType:'agy',deviceId:'fixture-device',cwd:'/fixture'});
 assert.match(x.text(),/Antigravity CLI 子对话/);
 assert.match(x.text(),/核查目标/);
 assert.match(x.text(),/ACP 连接已断开，未收到可展示的工作内容/);
 const opened=[];
 await x.w.renderTaskEvent({
  taskEvent:{kind:'subagent_done',subagent_kind:'agy',session_id:'agy-sid-1',device_id:'fixture-device',cwd:'/fixture',status:'exited',exit_code:0,agent_ok:true,result_text:'AGY 结论'},
  onOpenSubagentView:payload=>opened.push(payload),
 });
 const btn=x.w.document.querySelector('[aria-label="查看对话"]');
 assert(btn,'AGY TaskEventCard must render 查看对话 button');
 await x.w.flush(()=>btn.click());
 assert.equal(opened.length,1);
 assert.equal(opened[0].agentType,'agy');
 assert.equal(opened[0].sessionId,'agy-sid-1');
});
test('polling errors preserve visible content but authorization failure clears it',async t=>{const x=setup(t);x.reply={...x.reply,is_running:true,execution_status:'running'};await x.w.render({agentType:'grok'});x.code=503;x.reply={detail:'Transient fixture'};await x.poll();assert.match(x.text(),/Transient fixture/);assert.match(x.text(),/Fixture result/);
 x.code=200;x.reply={success:true,is_running:true,execution_status:'running',messages_full:[assistant({content:'Updated fixture'})]};await x.click('刷新');assert.match(x.text(),/Updated fixture/);
 x.code=403;x.reply={detail:'Access fixture denied'};await x.poll();assert(!x.text().includes('Updated fixture'));assert.match(x.text(),/Access fixture denied/);
 x.code=200;x.reply={success:true,status:'needs_authorization',messages_full:[assistant()]};await x.click('刷新');assert.match(x.text(),/需在对话中授权/);assert(!x.text().includes('Fixture result'));});
test('stopped output with no body still shows unknown cost in common footer',async t=>{const x=setup(t);x.reply={success:true,execution_status:'stopped',messages_full:[assistant({content:'',reasoning_content:'',metadata:{}})]};await x.w.render({agentType:'grok'});assert.match(x.text(),/已停止本地执行/);assert.match(x.text(),/最终费用未确认/);assert(!x.text().includes('$0'));assert(x.w.document.querySelector('.markdown-usage-inline'));});
