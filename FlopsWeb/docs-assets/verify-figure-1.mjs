import {fileURLToPath} from 'node:url';
import path from 'node:path';
import {writeFile} from 'node:fs/promises';
const {chromium}=await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const dir=path.join(path.dirname(fileURLToPath(import.meta.url)),'figure-1-verification');
const browser=await chromium.launch({headless:true});
const checks=[];
try{
 for(const lang of ['zh','en']) for(const theme of ['light','dark']){
 const context=await browser.newContext({viewport:{width:1440,height:1100},deviceScaleFactor:2,colorScheme:theme});
 await context.addInitScript(t=>localStorage.setItem('flops.colorTheme',t),theme);
 const page=await context.newPage();
 await page.goto(`http://127.0.0.1:5187/${lang==='en'?'en/':''}docs/what-is-flops`,{waitUntil:'networkidle'});
 const img=page.locator('img[src*="usage-cross-device"]');
 await img.waitFor();
 await img.evaluate(async el=>{await el.decode();el.scrollIntoView({block:'center'})});
 await page.evaluate(()=>document.fonts.ready);
 await page.screenshot({path:path.join(dir,`${lang}-${theme}.png`)});
 const result=await img.evaluate(el=>({src:el.getAttribute('src'),width:el.naturalWidth,height:el.naturalHeight,displayWidth:el.getBoundingClientRect().width,theme:document.documentElement.dataset.theme,complete:el.complete,overflow:document.documentElement.scrollWidth>innerWidth}));
 if(result.displayWidth>1000 || result.displayWidth<500 || result.theme!==theme || !result.complete || result.overflow)throw Error(JSON.stringify(result));
 checks.push({lang,...result});await context.close();
 }
 await writeFile(path.join(dir,'checks.json'),JSON.stringify(checks,null,2)+'\n');
 console.log(checks);
}finally{await browser.close()}
