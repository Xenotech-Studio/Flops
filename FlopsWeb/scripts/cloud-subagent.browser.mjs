// Published app, actual Chat/shared/modal components. ALL API traffic is synthetic and intercepted.
import assert from 'node:assert/strict';
import fs from 'node:fs';
const {chromium}=await import(process.env.FLOPS_BROWSER_TEST_PLAYWRIGHT || 'playwright');
const base=process.env.FLOPS_WEB_TEST_URL || 'https://flops.xenotech.studio';
const output=process.env.FLOPS_BROWSER_TEST_OUTPUT || `/tmp/flops-cloud-subagent-browser-${process.pid}`;
fs.mkdirSync(output,{recursive:true});
const browser=await chromium.launch({executablePath:process.env.FLOPS_BROWSER_EXECUTABLE || '/usr/bin/google-chrome',headless:true,args:['--no-sandbox']});
const report=[];
const parent='fixture-cloud-parent', grok='fixture-grok-session',flops='fixture-flops-session';
const citation='https://x.com/fixture/status/1234567890';
const config={all_models:{'Fixture':'fixture/model'},available_models:{'Fixture':'fixture/model'},selected_model:'fixture/model'};
function delegation(kind,sid){return [
 {role:'user',content:`委托 ${kind} fixture`,run_id:`delegate-${kind}`},
 {role:'assistant',content:'',run_id:`delegate-${kind}`,tool_calls:[{id:`call-${kind}`,type:'function',function:{name:'subagent_start',arguments:JSON.stringify({agent_type:kind,title:`Fixture ${kind}`,prompt:'研究 fixture 问题',track:'notify',device_id:'STALE DEVICE',cwd:'/stale/fixture'})}}]},
 {role:'tool',tool_call_id:`call-${kind}`,content:JSON.stringify({success:true,agent_type:kind,status:'spawned',background:true,session_id:sid,title:`Fixture ${kind}`,track:'notify',device_id:'STALE DEVICE',device_name:'STALE DEVICE',cwd:'/stale/fixture'})},
 {role:'user',content:'Fixture completion notice',kind:'task_event',isMeta:true,arrival:'trigger',task_event:{kind:'subagent_done',subagent_kind:kind,session_id:sid,title:`Fixture ${kind} completion`,summary:'Fixture completion summary',agent_ok:true,device_id:'STALE DEVICE',cwd:'/stale/fixture'}},
];}
function messages(text,run='research-current'){return [
 {role:'user',content:run==='research-current'?'Fixture 研究目标':'Fixture 更早目标',run_id:run},
 {role:'assistant',content:text,run_id:run,reasoning_content:'Fixture 可见研究摘要',metadata:{reasoning_kind:'summary',responses_display:[
   {provider:'xai',event:'hosted_tool',type:'custom_tool_call',name:'x_keyword_search',status:'completed',id:'search-fixture'},
   {provider:'xai',event:'citations',citations:[{url:citation,title:'Fixture 原帖'}]},
 ]}},
];}
try{for(const width of [1280,390]){
 const context=await browser.newContext({viewport:{width,height:width===390?844:900},serviceWorkers:'block'});
 const page=await context.newPage();const errors=[],calls=[];let phase='running';let reads=0;
 page.on('pageerror',e=>errors.push(String(e)));
 await context.route('**/*',async route=>{
  const req=route.request(),url=new URL(req.url());
  if(url.origin!==new URL(base).origin)return route.abort();
  if(!url.pathname.startsWith('/api/'))return route.continue();
  let body={};try{body=req.postDataJSON()||{}}catch{}
  calls.push({path:url.pathname,method:req.method(),body});let value={};
  if(url.pathname.includes('validate_login'))value={ok:true,user_id:'fixture',user:{id:'fixture',user_id:'fixture',nickname:'Fixture'}};
  else if(url.pathname==='/api/models/config')value=config;
  else if(url.pathname===`/api/conversations/${parent}` || url.pathname===`/api/conversations/${parent}/meta`)value={id:parent,title:'Cloud fixture validation',encrypted:false,default_executor_id:'DEFAULT DEVICE',messages:[...delegation('grok',grok),...delegation('flops',flops)],has_more:false};
  else if(url.pathname===`/api/conversations/${parent}/subagent_view`){
   reads++;assert.equal(req.method(),'POST');assert(!body.device_id&&!body.cwd&&!body.executor);
   const isGrok=body.target===grok;assert.equal(body.agent_type,isGrok?'grok':'flops');
   if(phase==='locked'&&isGrok)value={success:true,status:'needs_authorization',agent_type:'grok',session_id:grok};
   else {const older=body.before_round_index!=null;
    value={success:true,session_id:body.target,agent_type:body.agent_type,title:'Fixture research',is_running:isGrok&&phase==='running',execution_status:phase==='running'?'running':'done',search_performed:phase==='done',
     research_usage:phase==='done'?{cost_status:'final',cost_in_usd_ticks:2500000000,x_search_calls:6,x_posts_fetched:44}:null,
     messages_full:messages(older?'Fixture 更早研究结果':phase==='running'?'Fixture 正在形成的研究结果':'Fixture 最终研究结果',older?'research-older':'research-current'),
     round_start_index:older?0:1,has_more:!older,total_rounds:2};
   }
  }
  else if(url.pathname.includes('executor_subagent_view'))throw new Error('cloud routed to executor view');
  else if(url.pathname==='/api/conversations')value=[];
  else if(url.pathname.includes('local_executors'))value={executors:[{device_id:'DEFAULT DEVICE',device_name:'DEFAULT DEVICE',online:true}]};
  else if(url.pathname.includes('send_queue'))value={items:[]};
  else if(url.pathname.includes('/ids'))value={agent_ids:['default']};
  else if(url.pathname.includes('/profile'))value={id:'fixture',nickname:'Fixture'};
  else if(url.pathname.includes('is_admin'))value={is_admin:false};
  return route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(value)});
 });
 try{
  await page.goto(`${base}/c/${parent}`,{waitUntil:'domcontentloaded',timeout:45000});
  const start=page.locator('.cursor-agent-card').filter({hasText:'Fixture grok'}).first();
  // Both tool acknowledgements and terminal notifications must expose the cloud label.
  await page.getByText('Fixture grok completion',{exact:false}).first().waitFor({timeout:25000});
  const done=page.locator('.task-event-trigger-wrap').filter({hasText:'Fixture grok completion'});
  assert.equal(await done.locator('svg.lucide-cloud').count(),1);
  assert((await done.innerText()).includes('云端 Agent'));
  assert.equal(await done.getByRole('button',{name:'打开原对话',exact:true}).count(),0);
  await done.getByRole('button',{name:'展开',exact:true}).click();
  assert(!/STALE DEVICE|\/stale\/fixture|device_id|cwd:/.test(await done.innerText()));
  await done.getByRole('button',{name:'收起',exact:true}).click();
  const cloudCards=page.locator('.cursor-agent-card');
  assert(await cloudCards.count()>=2);
  assert(!/STALE DEVICE|\/stale\/fixture/.test(await cloudCards.allInnerTexts().then(t=>t.join(''))));
  assert(await cloudCards.locator('svg.lucide-cloud').count()>=2);
  await start.scrollIntoViewIfNeeded();
  await page.screenshot({path:`${output}/cloud-cards-${width}.png`,fullPage:true});
  await done.getByRole('button',{name:'查看对话',exact:true}).click();
  const modal=page.getByRole('dialog',{name:'Grok X 研究 子对话'});await modal.waitFor();
  await modal.getByText('Fixture 正在形成的研究结果',{exact:true}).waitFor();
  assert.equal(await modal.getByRole('button',{name:'打开原对话',exact:true}).count(),0);
  assert.equal(await modal.locator(`a[href="${citation}"]`).count(),1);
  await modal.getByText('研究过程摘要',{exact:true}).click();
  assert(await modal.getByText('Fixture 可见研究摘要',{exact:true}).isVisible());
  await modal.getByRole('button',{name:'加载更早对话',exact:true}).click();
  await modal.getByText('Fixture 更早研究结果',{exact:true}).waitFor();
  const before=reads;phase='done';
  await modal.getByText('Fixture 最终研究结果',{exact:true}).waitFor({timeout:10000});
  assert(reads>before);assert(await modal.getByText('Fixture 更早研究结果',{exact:true}).isVisible());
  assert((await modal.innerText()).includes('$0.250000'));
  assert((await modal.innerText()).includes('搜索调用 6'));
  const rect=await modal.boundingBox();assert(rect.x>=0&&rect.x+rect.width<=width+1);
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
  await page.screenshot({path:`${output}/research-modal-${width}.png`,fullPage:true});
  await modal.getByRole('button',{name:'刷新',exact:true}).click();
  await modal.getByText('Fixture 最终研究结果',{exact:true}).waitFor();
  phase='locked';await modal.getByRole('button',{name:'刷新',exact:true}).click();
  await modal.getByText('该加密子对话需在对话中授权后才能查看。',{exact:true}).waitFor();
  assert.equal(await modal.getByText('Fixture 最终研究结果',{exact:true}).count(),0);
  await modal.getByRole('button',{name:'关闭',exact:true}).click();phase='done';
  // The start card uses the same actual Chat callback, not a detached copy.
  await start.getByRole('button',{name:'查看对话',exact:true}).click();
  await modal.getByText('Fixture 最终研究结果',{exact:true}).waitFor();
  await modal.getByRole('button',{name:'关闭',exact:true}).click();
  const flopsDone=page.locator('.task-event-trigger-wrap').filter({hasText:'Fixture flops completion'});
  assert.equal(await flopsDone.getByRole('button',{name:'打开原对话',exact:true}).count(),1);
  await flopsDone.getByRole('button',{name:'查看对话',exact:true}).click();
  const flopsModal=page.getByRole('dialog',{name:'Flops 子对话'});await flopsModal.waitFor();
  assert.equal(await flopsModal.getByRole('button',{name:'打开原对话',exact:true}).count(),1);
  assert(errors.length===0,errors.join('\n'));
  assert(!calls.some(c=>c.path.includes('/responses')||c.path.includes('/executor_subagent_view')||c.path.endsWith('/chat_v2')));
  fs.writeFileSync(`${output}/requests-${width}.json`,JSON.stringify(calls,null,2));
  report.push({width,passed:true,apiMode:'intercepted synthetic fixtures',cloudReads:reads,paidCalls:0,modal:rect,errors});
 }catch(error){await page.screenshot({path:`${output}/failure-${width}.png`,fullPage:true});fs.writeFileSync(`${output}/failure-${width}.txt`,await page.locator('body').innerText());fs.writeFileSync(`${output}/failure-requests-${width}.json`,JSON.stringify(calls,null,2));console.log(errors);throw error;}
 finally{await context.close();}
}}finally{await browser.close();fs.writeFileSync(`${output}/report.json`,JSON.stringify(report,null,2));}
console.log(JSON.stringify(report,null,2));
