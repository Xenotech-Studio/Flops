// Standalone file:// verification: no Vite, dev server or site build.
import {fileURLToPath, pathToFileURL} from 'node:url';
import path from 'node:path';
import {readFile, writeFile} from 'node:fs/promises';
import assert from 'node:assert/strict';
const {chromium}=await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assets=path.dirname(fileURLToPath(import.meta.url));
const dir=path.join(assets,'figure-1-verification');
const browser=await chromium.launch({headless:true});
const checks=[];
try {
 const page=await browser.newPage({viewport:{width:850,height:550},deviceScaleFactor:2});
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 const codeLines=(await readFile(path.join(assets,'../../FlopsDesktop/python_core/tests/test_terminal_text.py'),'utf8')).split('\n').slice(195,223);
 const log=await readFile(path.join(dir,'terminal-density-output.txt'),'utf8');
 for(const lang of ['zh','en']) for(const theme of ['light','dark']) {
  await page.goto(pathToFileURL(path.join(assets,'figure-1.html')).href+'?lang='+lang+'&theme='+theme);
  await page.evaluate(()=>document.fonts.ready);
  const state=await page.evaluate(()=>{
   const q=s=>document.querySelector(s);
   const box=s=>{const e=q(s),r=e.getBoundingClientRect();return {x:r.x,y:r.y,w:r.width,h:r.height,logicalWidth:e.offsetWidth,logicalHeight:e.offsetHeight}};
   const code=q('.code').cloneNode(true);code.querySelectorAll('.ln').forEach(e=>e.remove());
   const nodes=[...document.querySelectorAll('.tree-node')];const last=q('.code-line:last-child').getBoundingClientRect();const ed=q('.editor').getBoundingClientRect(); const terminalEnd=q('.output pre').getBoundingClientRect();const terminalBox=q('.output').getBoundingClientRect();return {density:{editorLines:document.querySelectorAll('.code-line').length,treeNodes:nodes.length+1,terminalLines:q('.output pre').textContent.split('\n').length,desktopMessages:document.querySelectorAll('.desktop-chat [data-message]').length,phoneMessages:document.querySelectorAll('.messages [data-message]').length,codeVisible:last.bottom<=ed.bottom,terminalVisible:terminalEnd.bottom<=terminalBox.bottom},code:code.textContent.split('\n'),output:q('.output pre').textContent,tree:box('.tree'),main:box('.main'),chat:box('.desktop-chat'),terminal:box('.terminal'),terminalList:box('.tabs'),screen:box('.screen'),phone:box('.phone'),plusOpacity:getComputedStyle(q('.plus')).opacity,transparent:getComputedStyle(document.body).backgroundColor,overflow:document.documentElement.scrollWidth>innerWidth};
  });
  const conversation=await page.evaluate(()=>{
   const read=selector=>{
    const root=document.querySelector(selector),messages=[...root.querySelectorAll('[data-message]')];
    const composer=root.querySelector('.desktop-composer') || document.querySelector('.mobile .composer');
    return {sequence:messages.map(e=>e.dataset.message),labels:messages.map(e=>e.querySelectorAll('small,.role').length),texts:messages.map(e=>e.textContent),cards:root.querySelectorAll('.tool-card-exec').length,collapse:root.querySelectorAll('button[aria-label="收起"]').length,visible:messages.every(e=>e.getBoundingClientRect().bottom<=composer.getBoundingClientRect().top),output:root.querySelector('.tool-card-exec-out').textContent};
   };
   return {desktop:read('.desktop-chat'),phone:read('.messages'),project:[document.querySelector('.conversation-tab').firstChild.textContent.trim(),document.querySelector('.root').firstChild.textContent.replace('⌄ ▱','').trim(),document.querySelector('.mobileheader b').textContent]};
  });
  for(const side of [conversation.desktop,conversation.phone]) {
   assert.deepEqual(side.sequence,['user','assistant','tool','assistant','assistant']);
   assert.deepEqual(side.labels,[0,1,0,0,0]);assert.equal(side.cards,1);assert.equal(side.collapse,1);assert(side.visible);
   assert(log.includes(side.output));
  }
  assert.deepEqual(conversation.desktop.texts,conversation.phone.texts);
  assert.deepEqual(conversation.project,['my-app','my-app','my-app']);
  state.conversation=conversation;
  assert.deepEqual(state.code,codeLines); assert(state.density.editorLines>=20);assert(state.density.treeNodes>=15);assert(state.density.terminalLines>=8);assert(state.density.desktopMessages>=5);assert(state.density.phoneMessages>=5);assert(state.density.codeVisible);assert(state.density.terminalVisible);
  for(const line of state.output.split('\n').filter(Boolean)) assert(log.includes(line),`Missing log line: ${line}`);
  assert.equal(state.tree.logicalWidth,240);assert.equal(state.main.logicalWidth,600);
  assert.equal(state.terminal.logicalHeight,240);assert.equal(state.terminalList.logicalWidth,148);
  assert(state.chat.x>state.main.x+state.main.w);assert.equal(state.plusOpacity,'0');assert(!state.overflow);
  assert.equal(await page.evaluate(()=>document.documentElement.dataset.theme),theme);
  assert.equal(state.transparent,'rgba(0, 0, 0, 0)');
  const palette=await page.evaluate(()=>Object.fromEntries(['.mobile','.screen','.editor','.terminal','.user','.code span[style]'].map(s=>{const c=getComputedStyle(document.querySelector(s));return [s,{background:c.backgroundColor,color:c.color}]})));
  assert.equal(palette['.mobile'].background,theme==='light'?'rgb(249, 250, 251)':'rgb(16, 16, 16)');
  assert.equal(palette['.terminal'].background,theme==='light'?'rgb(255, 255, 255)':'rgb(30, 30, 30)');
  assert.equal(palette['.code span[style]'].color,theme==='light'?'rgb(0, 0, 255)':'rgb(86, 156, 214)');
  state.palette=palette;
  await page.screenshot({path:path.join(dir,`${lang}-${theme}.png`),omitBackground:true});
  checks.push({lang,theme,...state});
 }
 await page.goto(pathToFileURL(path.join(assets,'figure-1.html')).href);
 await page.addStyleTag({content:'.figure{width:1440px;height:900px}.laptop{position:static;padding:0;border:0;box-shadow:none;width:1440px;height:900px;border-radius:0}.screen{transform:none!important}.phone,.base,.camera{display:none}'});
 await page.setViewportSize({width:1440,height:900});
 await page.screenshot({path:path.join(dir,'desktop-detail.png')});
 assert.deepEqual(errors,[]);
 await writeFile(path.join(dir,'checks.json'),JSON.stringify({mode:'standalone file://; real light/dark product palettes with transparent backgrounds',errors,checks},null,2)+'\n');
 console.log('PASS: code lines, real pytest excerpts, three columns, terminal geometry, theme screenshots, no page errors.');
} finally {await browser.close()}
