import {readFile,writeFile} from 'node:fs/promises';
import {pathToFileURL} from 'node:url';
import path from 'node:path';
const {chromium}=await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assets=import.meta.dirname, web=path.resolve(assets,'..');
let html=await readFile(path.join(web,'dist/docs/what-is-flops/index.html'),'utf8');
// Existing pre-rendered route; no application bundle, server or site build.
html=html.replace(/ crossorigin/g,'');
html=html.replace(/<script\b[^>]*>[\s\S]*?<\/script>/g,'');
html=html.replace(/(href|src)="\/(?!\/)([^"]+)"/g,(m,a,p)=>`${a}="${pathToFileURL(path.join(web,p.startsWith('docs-img/')?'public/'+p:'dist/'+p)).href}"`);
html=html.replace('</head>',`<link rel="stylesheet" href="${pathToFileURL(path.join(web,'src/pages/Docs.css'))}"></head>`);
const snapshot=path.join(assets,'figure-1-verification/what-is-flops-static.html');
await writeFile(snapshot,html);
const browser=await chromium.launch({headless:true});
try{
 const page=await browser.newPage({viewport:{width:1440,height:1050},deviceScaleFactor:1});
 await page.goto(pathToFileURL(snapshot).href);
 await page.evaluate(()=>Promise.all([...document.images].map(i=>i.decode().catch(()=>{}))));
 const img=page.locator('img[src*="usage-cross-device.svg"]');
 await img.evaluate(i=>i.scrollIntoView({block:'center'}));
 const measurements=[];
 for(const theme of ['light','dark']){
  await page.evaluate(t=>{document.documentElement.dataset.theme=t;document.documentElement.style.colorScheme=t},theme);
  await page.screenshot({path:path.join(assets,`figure-1-verification/docs-what-is-flops-${theme}.png`)});
  measurements.push({theme,viewport:page.viewportSize(),figure:await img.boundingBox()});
 }
 await writeFile(path.join(assets,'figure-1-verification/docs-measurements.json'),JSON.stringify({source:'Existing dist/docs/what-is-flops/index.html, scripts removed; current Docs.css; updated public image',measurements},null,2)+'\n');
}finally{await browser.close()}
