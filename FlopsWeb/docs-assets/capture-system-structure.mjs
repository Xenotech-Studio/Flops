// Run after npm run build. Uses the actual application and its theme button.
import {writeFile, mkdir} from 'node:fs/promises';
import path from 'node:path';
import assert from 'node:assert/strict';
import {preview} from 'vite';
const {chromium}=await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assets=import.meta.dirname, web=path.resolve(assets,'..');
const server=await preview({root:web,preview:{host:'127.0.0.1',port:0,strictPort:true,open:false}});
const origin=`http://127.0.0.1:${server.httpServer.address().port}`;
const browser=await chromium.launch({headless:true});
await mkdir(path.join(assets, 'system-structure-verification'), {recursive:true});
const evidence=[],requests=[],errors=[];
try {
 for(const lang of ['zh','en']) {
  const context=await browser.newContext({viewport:{width:1440,height:1050},colorScheme:'light'});
  await context.addInitScript(()=>localStorage.setItem('flops.colorTheme','light'));
  const page=await context.newPage();
  page.on('pageerror',e=>errors.push(e.message));
  page.on('response',r=>{if(/docs-img\/system-structure/.test(r.url())) requests.push({url:r.url(),status:r.status()})});
  const route=lang==='en'?'/en/docs/what-is-flops':'/docs/what-is-flops';
  await page.goto(origin+route);
  const img=page.locator('article img[src*="system-structure"]');
  for(const theme of ['light','dark']) {
   if(theme==='dark') await page.locator('.theme-toggle-btn').click();
   const expected=`/docs-img/system-structure${lang==='en'?'-en':''}-${theme}.svg`;
   await page.waitForFunction(src=>document.querySelector(`article img[src="${src}"]`)?.complete,expected);
   await img.evaluate(i=>i.decode());
   assert.equal(await img.getAttribute('src'),expected);
   assert.equal(await page.evaluate(()=>document.documentElement.dataset.theme),theme);
   await page.evaluate(() => document.fonts.ready);
   await img.evaluate(i => i.scrollIntoView({block:'center', behavior:'instant'}));
   await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
   const screenshot=path.join(assets,`system-structure-verification/docs-${lang}-${theme}.png`);
   await page.screenshot({path:screenshot});
   evidence.push({route,theme,src:await img.getAttribute('src'),currentSrc:await img.evaluate(i=>i.currentSrc),screenshot});
  }
  // dark → system, then emulate both OS themes without reloading.
  await page.locator('.theme-toggle-btn').click();
  for(const theme of ['dark','light']) {
   await page.emulateMedia({colorScheme:theme});
   await page.waitForFunction(t=>document.querySelector('article img[src*="system-structure"]')?.getAttribute('src').endsWith(`-${t}.svg`),theme);
   evidence.push({route,mode:'system',theme,src:await img.getAttribute('src')});
  }
  await context.close();
 }
 assert.deepEqual(errors,[]);
 assert(requests.every(r=>r.status===200));
 await writeFile(path.join(assets,'system-structure-verification/docs-theme-evidence.json'),JSON.stringify({origin,mode:'Built app; real theme button and OS media changes; no reload between theme changes',evidence,requests,errors},null,2)+'\n');
 console.log(JSON.stringify({evidence,requests,errors},null,2));
} finally {
 await browser.close();
 await new Promise(resolve=>server.httpServer.close(resolve));
}
