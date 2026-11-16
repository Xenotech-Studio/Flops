// Real served app and components; every API request is intercepted with synthetic fixtures.
const {chromium}=await import(process.env.FLOPS_BROWSER_TEST_PLAYWRIGHT || 'playwright');
import assert from 'node:assert/strict';
import fs from 'node:fs';
const base=process.env.FLOPS_WEB_TEST_URL || 'https://flops.xenotech.studio';
const output=process.env.FLOPS_BROWSER_TEST_OUTPUT || `/tmp/flops-x-research-browser-${process.pid}`;
fs.mkdirSync(output,{recursive:true});
const browser=await chromium.launch({...(process.env.FLOPS_BROWSER_EXECUTABLE ? {executablePath:process.env.FLOPS_BROWSER_EXECUTABLE}:{}),headless:true,args:['--no-sandbox']});
const report=[];
try {for(const width of [1280,390]){
 const context=await browser.newContext({viewport:{width,height:width===390?844:900},serviceWorkers:'block'});const page=await context.newPage();const errors=[];page.on('pageerror',e=>errors.push(String(e)));page.on('requestfailed',r=>errors.push('NETWORK '+r.url()+' '+r.failure()?.errorText));page.on('console',m=>{if(m.type()==='error')errors.push(m.text())});
 let config={all_models:{'Fixture Chat':'fixture:openrouter/fixture'},available_models:{'Fixture Chat':'fixture:openrouter/fixture'},selected_model:'fixture:openrouter/fixture',allowlist_ids:['fixture:openrouter/fixture'],allowlist_provider_keys:['openrouter'],allowlist_provider_catalog:[{key:'openrouter',label:'OpenRouter'},{key:'xai',label:'Grok / xAI',purposes:['x_research'],auth_type:'api_key',test_modes:['auth_only']}],provider_key_status:{},specialist_configs:{x_research:{purpose:'x_research',provider:'xai',agent_type:'grok',configured:false,enabled:false,state:'needs_key',model:'fixture:xai/grok-4.7',limits_enforced:false,limits:{max_turns:null,max_output_tokens:null,timeout_seconds:null}}}};
 const calls=[];let failSave=true;
 await context.route('**/*',async route=>{const req=route.request(),url=new URL(req.url());
  if(url.pathname.startsWith('/api/')||url.origin!==new URL(base).origin){
   if(!url.pathname.startsWith('/api/'))return route.abort();
   let body={};try{body=req.postDataJSON()||{}}catch{}
   calls.push({path:url.pathname,method:req.method(),body});let result={},status=200;
   if(url.pathname.includes('validate_login'))result={ok:true,user:{id:'fixture',user_id:'fixture',nickname:'X Research Fixture'},user_id:'fixture'};
   else if(url.pathname==='/api/models/config')result=config;
   else if(url.pathname==='/api/models/provider_key/test')result={ok:true,tested:'auth_only',inference_tested:false,billable_inference:false,message:'密钥鉴权通过，尚未执行检索测试；不代表余额充足或检索功能已验证。'};
   else if(url.pathname==='/api/models/provider_key'){
    if(failSave){status=503;result={detail:'Fixture 保存失败'};}else{config={...config,provider_key_status:{xai:{configured:true,hint:'••••test'}},specialist_configs:{x_research:{...config.specialist_configs.x_research,configured:true,state:'disabled'}}};result=config;}
   }else if(url.pathname==='/api/models/specialist_config'){config={...config,specialist_configs:{x_research:{...config.specialist_configs.x_research,enabled:body.enabled,state:body.enabled?'enabled':'disabled'}}};result=config;}
   else if(url.pathname==='/api/conversations')result=[];
   else if(url.pathname.includes('usage'))result={by_model:[],daily:[],totals:{}};
   else if(url.pathname.includes('/profile'))result={id:'fixture',nickname:'X Research Fixture'};
   else if(url.pathname.includes('is_admin'))result={is_admin:false};
   else if(url.pathname.includes('/ids'))result={agent_ids:['default']};
   return route.fulfill({status,contentType:'application/json',body:JSON.stringify(result)});
  }return route.continue();
 });
 await page.goto(base+'/settings/models',{waitUntil:'domcontentloaded',timeout:45000});
 try{
 await page.getByRole('button',{name:'添加订阅',exact:true}).click({timeout:20000});
 await page.getByRole('button',{name:'Grok / xAI',exact:true}).click();
 const dialog=page.getByRole('dialog',{name:'配置 Grok / xAI'});await dialog.waitFor();
 assert((await dialog.innerText()).includes('仅用于 X 信息研究 subagent，不作为主对话模型'));
 assert.equal(await dialog.locator('input[type=number],fieldset').count(),0);
 assert((await dialog.innerText()).includes('研究将持续到 Grok 正常完成'));
 await dialog.locator('input[type=password]').fill('xai-browser-fixture-not-a-real-key');
 await dialog.getByRole('button',{name:'检查密钥（无推理）',exact:true}).click();
 await dialog.getByText('未执行真实检索。',{exact:false}).waitFor();
 await dialog.getByRole('button',{name:'保存并启用 X 检索',exact:true}).click();
 await dialog.getByRole('alert').filter({hasText:'Fixture 保存失败'}).waitFor();
 assert(await dialog.isVisible());
 const rect=await dialog.boundingBox();assert(rect.x>=0 && rect.x+rect.width<=width+1);
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1));
 await page.screenshot({path:`${output}/settings-${width}.png`,fullPage:true});
 failSave=false;await dialog.getByRole('button',{name:'仅保存',exact:true}).click();await dialog.waitFor({state:'detached'});
 const card=page.getByRole('region',{name:'Grok / xAI X 研究'});await card.getByText('已保存 · 未启用',{exact:true}).waitFor();
 await card.getByRole('button',{name:'配置',exact:true}).click();await page.getByRole('button',{name:'保存并启用 X 检索',exact:true}).click();
 await card.getByText('X 检索已启用',{exact:true}).waitFor();
 assert(!await page.locator('select option').evaluateAll(options=>options.some(o=>/xai|grok/i.test(o.value))));
 const test=calls.find(c=>c.path.endsWith('/provider_key/test'));assert.equal(test.body.mode,'auth_only');assert.equal(test.body.purpose,'x_research');
 assert(!calls.some(c=>c.path.includes('/responses')));
 assert(calls.filter(c=>c.path.endsWith('/specialist_config')).every(c=>!Object.hasOwn(c.body,'limits')));
 assert(errors.every(e=>e.includes('503 (Service Unavailable)')));
 report.push({width,height:width===390?844:900,passed:true,dialog:rect,expectedMockSaveError:true,unexpectedErrors:[],authOnlyChecks:calls.filter(c=>c.path.endsWith('/test')).length,paidInferenceCalls:0});
 }catch(error){console.log('ERRORS',errors);console.log('API',calls.map(c=>c.path));await page.screenshot({path:`${output}/failure-${width}.png`,fullPage:true});fs.writeFileSync(`${output}/failure-${width}.txt`,await page.locator('body').innerText());throw error;}
 finally{await context.close();}
}}finally{await browser.close();fs.writeFileSync(`${output}/browser-report.json`,JSON.stringify(report,null,2));}
console.log(JSON.stringify(report,null,2));
