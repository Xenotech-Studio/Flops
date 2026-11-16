// Actual published Chat -> SubagentViewModal -> shared renderer. All API traffic is intercepted fixtures.
import assert from 'node:assert/strict';
import fs from 'node:fs';
const {chromium}=await import(process.env.FLOPS_BROWSER_TEST_PLAYWRIGHT || 'playwright');
const base=process.env.FLOPS_WEB_TEST_URL || 'https://flops.xenotech.studio';
const output=process.env.FLOPS_BROWSER_TEST_OUTPUT || `/tmp/flops-adapter-browser-${process.pid}`;
fs.mkdirSync(output,{recursive:true});
const browser=await chromium.launch({executablePath:process.env.FLOPS_BROWSER_EXECUTABLE || '/usr/bin/google-chrome',headless:true,args:['--no-sandbox']});
const widths=(process.env.FLOPS_BROWSER_TEST_WIDTHS || '1280,390,320').split(',').map(Number);
const parent='fixture-adapter-parent', kinds=['grok','flops','codex','claude'],report=[];
const labels={grok:'Grok X 研究',flops:'Flops',codex:'Codex',claude:'Claude'};
const citation='https://x.com/fixture/status/123';
const body='## Fixture 研究结论\n\n**事实**：这是隔离测试中的可见正文。\n\n- 已提供的来源与结论分开呈现。\n- 没有逐工具结果时，不推测搜索过程。\n\n> 这是测试数据，不是真实 X 检索。';
const tool={type:'tool',tool_name:'Read',status:'completed',arguments:'{"file_path":"/fixture/source.md"}',result:'Fixture 原始资料'};
const usage={cost_status:'final',cost_in_usd_ticks:2500000000,x_search_calls:6,x_posts_fetched:44};
function delegation(kind){return [
 {role:'user',content:`查看 ${kind} fixture`,run_id:`delegate-${kind}`},
 {role:'assistant',run_id:`delegate-${kind}`,content:'',tool_calls:[{id:`call-${kind}`,function:{name:'subagent_start',arguments:JSON.stringify({agent_type:kind,title:`Fixture ${kind}`,prompt:'检查相同的 UI 与真实字段转换',track:'notify',device_id:'fixture-device',cwd:'/fixture'})}}]},
 {role:'tool',tool_call_id:`call-${kind}`,content:JSON.stringify({success:true,ok:true,agent_type:kind,status:'spawned',background:true,session_id:`fixture-${kind}`,title:`Fixture ${kind}`,device_id:'fixture-device',device_name:'Fixture CLI',cwd:'/fixture',track:'notify'})},
 {role:'assistant',run_id:`delegate-${kind}`,content:`Fixture ${kind} main details`,metadata:{llm:{model:`fixture-owner:${kind}/fixture-model`,prompt_tokens:1000,completion_tokens:200,total_tokens:1200,cached_tokens:100,finish_reason:'stop'}}},
];}
function cloud(kind,phase){const live=phase==='running';return {success:true,agent_type:kind,session_id:`fixture-${kind}`,is_running:live,execution_status:live?'running':'done',search_performed:!live,research_usage:live?null:usage,has_more:false,
 messages_full:[{role:'user',content:'Fixture 研究目标',run_id:'fixture-run'},
 {role:'assistant',run_id:'fixture-run',content:live?'Fixture 研究进行中':body,reasoning_content:'Fixture 摘要：对照来源，并检查与结论不一致的证据。',reasoning_seconds:kind==='flops'?6:undefined,
 metadata:{reasoning_kind:'summary',live_research:live,search_performed:!live,x_research_usage:live?null:usage,responses_display:kind==='grok'?[
 {event:'hosted_tool',id:'fixture-x',output_index:1,type:'x_search_call',status:live?'searching':'completed',arguments:{query:'Legacy fixture query',mode:'Latest'}},
 {event:'hosted_tool',id:'fixture-keyword',call_id:'xs_keyword',output_index:2,type:'custom_tool_call',name:'x_keyword_search',status:'in_progress',arguments:{query:'fixture research',mode:'Latest',limit:20}},
 {event:'hosted_tool',call_id:'xs_keyword',output_index:2,type:'custom_tool_call',name:'x_keyword_search',status:'completed',result:{result_count:2,summary:'Explicit per-tool fixture summary'}},
 {event:'hosted_tool',id:'fixture-semantic',type:'custom_tool_call',name:'x_semantic_search',status:'completed',arguments:{query:'Alternative fixture evidence',usernames:['fixture'],exclude_usernames:['excluded'],from_date:'2026-01-01',to_date:'2026-01-03'}},
 {event:'hosted_tool',id:'fixture-user',type:'custom_tool_call',name:'x_user_search',status:'completed',arguments:{query:'fixture researcher',count:3}},
 {event:'hosted_tool',id:'fixture-thread',type:'custom_tool_call',name:'x_thread_fetch',status:'completed',arguments:{post_id:'12345678901234567890',thread_url:citation}},
 {event:'hosted_tool',id:'fixture-sparse',type:'custom_tool_call',name:'x_keyword_search',status:'incomplete'},
 {event:'citations',citations:[{url:citation,title:'Fixture 原始帖子'}]},
 ]:[]},...(kind==='flops'?{tool_calls:[{id:'fixture-read',function:{name:'Read',arguments:tool.arguments}}]}:{})},
 ...(kind==='flops'?[{role:'tool',tool_call_id:'fixture-read',content:tool.result}]:[])]};}
try {for(const theme of ['light','dark'])for(const width of widths){
 const context=await browser.newContext({viewport:{width:width<600?1280:width,height:width<=390?844:900},colorScheme:theme,serviceWorkers:'block'});
 await context.addInitScript(theme=>localStorage.setItem('flops.colorTheme',theme),theme);
 const page=await context.newPage(),calls=[],errors=[],layouts=[];let phase='done';
 page.on('pageerror',e=>errors.push(String(e)));
 await context.route('**/*',async route=>{
  const req=route.request(),url=new URL(req.url());
  if(url.origin!==new URL(base).origin)return route.abort();
  if(!url.pathname.startsWith('/api/'))return route.continue();
  let input={};try{input=req.postDataJSON()||{}}catch{}
  calls.push({path:url.pathname,method:req.method(),body:input});let value={},status=200;
  if(url.pathname.includes('validate_login'))value={ok:true,user_id:'fixture',user:{id:'fixture',user_id:'fixture',nickname:'Fixture'}};
  else if(url.pathname==='/api/models/config')value={all_models:{Fixture:'fixture/model'},available_models:{Fixture:'fixture/model'},selected_model:'fixture/model'};
  else if(url.pathname===`/api/conversations/${parent}`||url.pathname===`/api/conversations/${parent}/meta`)value={id:parent,title:'Adapter fixture validation',encrypted:false,default_executor_id:'fixture-device',messages:kinds.flatMap(delegation),has_more:false};
  else if(url.pathname===`/api/conversations/${parent}/subagent_view`){
   assert(['grok','flops'].includes(input.agent_type));assert.equal(input.target,`fixture-${input.agent_type}`);assert(!('device_id'in input)&&!('cwd'in input)&&!('executor'in input));
   if(phase==='locked')value={success:true,status:'needs_authorization'};
   else if(phase==='error'){status=503;value={detail:'Fixture 读取失败，请刷新重试。'};}
   else value=cloud(input.agent_type,phase);
  }
  else if(url.pathname===`/api/conversations/${parent}/executor_subagent_view`){
   assert(['codex','claude'].includes(input.agent_type));assert.equal(input.session_id,`fixture-${input.agent_type}`);assert.equal(input.device_id,'fixture-device');
   value={ok:true,agent_type:input.agent_type,session_id:input.session_id,running:false,prompt_preview:'Fixture 研究目标（预览）',agent_blocks:[{type:'thinking',content:'Fixture 摘要：对照来源，并检查与结论不一致的证据。',seconds:6},tool,{type:'text',content:body}]};
  }
  else if(url.pathname==='/api/conversations')value=[];
  else if(url.pathname.includes('local_executors'))value={executors:[{device_id:'fixture-device',device_name:'Fixture CLI',online:true}]};
  else if(url.pathname.includes('send_queue'))value={items:[]};
  else if(url.pathname.includes('/ids'))value={agent_ids:['default']};
  else if(url.pathname.includes('/profile'))value={id:'fixture',nickname:'Fixture'};
  else if(url.pathname.includes('is_admin'))value={is_admin:false};
  else if(url.pathname.includes('layout-preferences'))value={color_theme:theme};
  return route.fulfill({status,contentType:'application/json',body:JSON.stringify(value)});
 });
 try {
  await page.goto(`${base}/c/${parent}`,{waitUntil:'domcontentloaded',timeout:45000});
  await page.locator('.cursor-agent-card').filter({hasText:'Fixture claude'}).first().waitFor({timeout:25000});
  assert.equal(await page.locator('html').getAttribute('data-theme'),theme);
  for(const kind of kinds){
   // Open using the actual card at desktop width, then test the modal at the target width.
   // The unrelated fixed main-chat sidebar is outside the modal layout scope.
   if(width<600)await page.setViewportSize({width:1280,height:844});
   const card=page.locator('.cursor-agent-card').filter({hasText:`Fixture ${kind}`}).first();
   if(['grok','flops'].includes(kind)){assert((await card.innerText()).includes('云端 Agent'));assert.equal(await card.locator('svg.lucide-cloud').count(),1);assert(!/fixture-device|Fixture CLI|cwd:/.test(await card.innerText()));}
   else assert.equal(await card.locator('svg.lucide-cloud').count(),0);
   await card.getByRole('button',{name:'查看对话',exact:true}).click();
   const modal=page.getByRole('dialog',{name:`${labels[kind]} 子对话`});await modal.waitFor();
   if(width<600)await page.setViewportSize({width,height:844});
   await modal.getByRole('heading',{name:'Fixture 研究结论'}).waitFor();
   assert.equal(await modal.locator('.assistant-bubble').count(),1);
   assert.equal(await modal.locator('.thinking-block').count(),1);
   assert(await modal.locator('.tool-card').count()>0);
   assert.equal(await modal.locator('.subagent-view-modal-body > .cursor-agent-card.cursor-agent-card-body').count(),1);
   assert.equal(await modal.locator('.cursor-agent-card').count(),1);
   assert.equal(await modal.locator('.x-research-usage,.agent-subblocks').count(),0);
   const thinking=modal.locator('.thinking-block-toggle');if(await thinking.getAttribute('aria-expanded')!=='true')await thinking.click();
   assert(await modal.getByText('Fixture 摘要：对照来源，并检查与结论不一致的证据。',{exact:true}).isVisible());
   if(kind==='grok'){
    assert.equal(await modal.getByRole('button',{name:'打开原对话',exact:true}).count(),0);assert.equal(await modal.locator(`a[href="${citation}"]`).count(),1);
    assert.equal(await modal.locator('.markdown-usage-inline').count(),1);assert((await modal.innerText()).includes('$0.250000'));
    assert.equal(await modal.locator('.tool-card').count(),6);
    const hosted=modal.locator('.tool-card').filter({hasText:'x_keyword_search'}).first();await hosted.click();await modal.getByText('Explicit per-tool fixture summary',{exact:false}).waitFor();
    assert((await hosted.innerText()).includes('args:'));assert((await hosted.innerText()).includes('result_count'));
    const semantic=modal.locator('.tool-card').filter({hasText:'x_semantic_search'});await semantic.click();assert((await semantic.innerText()).includes('2026-01-01'));assert((await semantic.innerText()).includes('usernames'));
    const thread=modal.locator('.tool-card').filter({hasText:'x_thread_fetch'});await thread.click();assert((await thread.innerText()).includes('12345678901234567890'));assert((await thread.innerText()).includes(citation));
    assert(!/opaque|encrypted_content|SECRET/.test(await modal.innerText()));
    const hint=modal.locator('.markdown-usage-inline');await hint.scrollIntoViewIfNeeded();await hint.hover();const tip=page.getByRole('tooltip');await tip.waitFor();
    const tooltip=await tip.evaluate(el=>{const s=getComputedStyle(el),r=el.getBoundingClientRect();return {color:s.color,background:s.backgroundColor,bodyPortal:el.parentElement===document.body,x:r.x,right:r.right,width:r.width,height:r.height,maxTextHeight:el.textContent.split('\n').length*parseFloat(s.lineHeight)+parseFloat(s.paddingTop)+parseFloat(s.paddingBottom)+2,viewport:innerWidth};});
    assert(tooltip.bodyPortal);assert(tooltip.x>=0&&tooltip.right<=width);assert(tooltip.height<=tooltip.maxTextHeight+1);assert.equal(tooltip.color,theme==='dark'?'rgb(229, 229, 229)':'rgb(38, 38, 38)');
    fs.writeFileSync(`${output}/usage-theme-${theme}-${width}.json`,JSON.stringify(tooltip,null,2));await page.screenshot({path:`${output}/usage-${theme}-${width}.png`,fullPage:true});await modal.locator('.subagent-view-modal-header h2').hover();
    // Shared portal fallback remains readable even if the optional chat body token is absent.
    if(theme==='dark'){await page.evaluate(()=>document.body.style.setProperty('--color-text-body','initial'));await hint.hover();await tip.waitFor();assert.equal(await tip.evaluate(el=>getComputedStyle(el).color),'rgb(229, 229, 229)');await page.evaluate(()=>document.body.style.removeProperty('--color-text-body'));await modal.locator('.subagent-view-modal-header h2').hover();}
    await modal.locator('.subagent-view-modal-body').evaluate(el=>{el.scrollTop=0});
   }
   const box=await modal.boundingBox();assert(box.x>=0&&box.x+box.width<=width+1);assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
   const layout=await modal.evaluate(element=>{
    const body=element.querySelector('.subagent-view-modal-body');
    const card=body.querySelector(':scope > .cursor-agent-card.cursor-agent-card-body');
    const reference=document.querySelector('.chat-messages .cursor-agent-card');
    const bs=getComputedStyle(body),cs=getComputedStyle(card),rs=getComputedStyle(reference);
    const rect=card.getBoundingClientRect(),br=body.getBoundingClientRect();
    const style=s=>({borderColor:s.borderColor,borderWidth:s.borderWidth,borderRadius:s.borderRadius,background:s.backgroundColor});
    return {outerPadding:[bs.paddingTop,bs.paddingRight,bs.paddingBottom,bs.paddingLeft],innerPadding:[cs.paddingTop,cs.paddingRight,cs.paddingBottom,cs.paddingLeft],cardStyle:style(cs),referenceStyle:style(rs),leftInset:rect.left-br.left,rightInset:br.right-rect.right,
     noOverflow:[element,body,card,...card.querySelectorAll('.assistant-bubble,.user-bubble,.tool-card')].every(e=>e.scrollWidth<=e.clientWidth+1),innerCards:body.querySelectorAll(':scope > .cursor-agent-card').length};
   });
   assert.deepEqual(layout.outerPadding,['14px','16px','18px','16px']);
   assert.deepEqual(layout.innerPadding,['12px','12px','12px','12px']);
   assert.deepEqual(layout.cardStyle,layout.referenceStyle);
   assert.equal(layout.innerCards,1);assert.equal(layout.leftInset,16);assert.equal(layout.rightInset,16);assert(layout.noOverflow,JSON.stringify(layout));
   layouts.push({kind,...layout});

   await page.screenshot({path:`${output}/${kind}-${theme}-${width}.png`,fullPage:true});
   const scrolled=await modal.locator('.subagent-view-modal-body').evaluate(body=>{const more=body.scrollHeight>body.clientHeight+1;body.scrollTop=body.scrollHeight;return more;});
   if(scrolled){
    await page.screenshot({path:`${output}/${kind}-${theme}-${width}-bottom.png`,fullPage:true});
    const bottom=await modal.evaluate(element=>{const body=element.querySelector('.subagent-view-modal-body'),card=body.querySelector(':scope > .cursor-agent-card');return body.getBoundingClientRect().bottom-card.getBoundingClientRect().bottom;});
    assert(Math.abs(bottom-18)<=1,`bottom inset ${bottom}`);
   }
   await modal.getByRole('button',{name:'关闭',exact:true}).click();
  }
  // Same actual Grok reader: live -> terminal, manual refresh, locked and error.
  if(width<600)await page.setViewportSize({width:1280,height:844});
  phase='running';await page.locator('.cursor-agent-card').filter({hasText:'Fixture grok'}).first().getByRole('button',{name:'查看对话',exact:true}).click();
  const modal=page.getByRole('dialog',{name:'Grok X 研究 子对话'});if(width<600)await page.setViewportSize({width,height:844});await modal.getByText('Fixture 研究进行中',{exact:true}).waitFor();
  assert((await modal.innerText()).includes('最终费用未确认'));assert(!/\$0/.test(await modal.innerText()));
  phase='done';await modal.getByRole('heading',{name:'Fixture 研究结论'}).waitFor({timeout:10000});
  phase='error';await modal.getByRole('button',{name:'刷新',exact:true}).click();await modal.getByRole('alert').waitFor();assert(!await modal.getByRole('heading',{name:'Fixture 研究结论'}).count());
  phase='done';await modal.getByRole('button',{name:'刷新',exact:true}).click();await modal.getByRole('heading',{name:'Fixture 研究结论'}).waitFor();
  phase='locked';await modal.getByRole('button',{name:'刷新',exact:true}).click();await modal.getByText('该加密子对话需在对话中授权后才能查看。',{exact:true}).waitFor();assert.equal(await modal.locator('.assistant-bubble').count(),0);
  await page.screenshot({path:`${output}/locked-${theme}-${width}.png`,fullPage:true});
  await modal.getByRole('button',{name:'关闭',exact:true}).click();
  for(const ordinary of ['flops','codex']){
   if(width<600)await page.setViewportSize({width:1280,height:844});
   await page.getByText(`Fixture ${ordinary} main details`,{exact:true}).click({button:'right'});await page.getByRole('menuitem',{name:'显示消息详情',exact:true}).click();
   const details=page.getByRole('dialog',{name:'消息详情 助手'});await details.waitFor();if(width<600)await page.setViewportSize({width,height:844});
   assert((await details.innerText()).includes('1,000'));assert((await details.innerText()).includes('10.0%'));
   const evidence=await details.evaluate(el=>{const text=el.querySelector('.message-details-text'),s=getComputedStyle(text),r=el.getBoundingClientRect();return {color:s.color,background:s.backgroundColor,bodyPortal:el.parentElement.parentElement===document.body,left:r.left,right:r.right,noOverflow:[el,...el.querySelectorAll('pre,dl,dd')].every(e=>e.scrollWidth<=e.clientWidth+1)};});
   assert(evidence.bodyPortal&&evidence.noOverflow);assert(evidence.left>=0&&evidence.right<=width);assert.equal(evidence.color,theme==='dark'?'rgb(229, 229, 229)':'rgb(17, 17, 17)');
   fs.writeFileSync(`${output}/details-${ordinary}-${theme}-${width}.json`,JSON.stringify(evidence,null,2));await page.screenshot({path:`${output}/details-${ordinary}-${theme}-${width}.png`,fullPage:true});await details.getByRole('button',{name:'关闭',exact:true}).click();
  }
  assert(errors.length===0,errors.join('\n'));assert(!calls.some(c=>c.path.endsWith('/responses')||c.path.endsWith('/chat_v2')));
  fs.writeFileSync(`${output}/requests-${theme}-${width}.json`,JSON.stringify(calls,null,2));
  report.push({theme,width,passed:true,agents:kinds,layouts,apiMode:'synthetic intercepted fixtures',paidCalls:0,errors});
 }catch(error){await page.screenshot({path:`${output}/failure-${theme}-${width}.png`,fullPage:true});fs.writeFileSync(`${output}/failure-${theme}-${width}.txt`,await page.locator('body').innerText());fs.writeFileSync(`${output}/failure-requests-${theme}-${width}.json`,JSON.stringify(calls,null,2));throw error;}
 finally{await context.close();}
}}finally{await browser.close();fs.writeFileSync(`${output}/report.json`,JSON.stringify(report,null,2));}
console.log(JSON.stringify(report,null,2));
