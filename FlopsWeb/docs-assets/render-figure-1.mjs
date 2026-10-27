// PLAYWRIGHT_MODULE=/absolute/path/to/playwright/index.mjs node docs-assets/render-figure-1.mjs
import { pathToFileURL, fileURLToPath } from 'node:url';
import path from 'node:path';
import { readFile, writeFile } from 'node:fs/promises';
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const browser = await chromium.launch({headless:true});
try {
 const page = await browser.newPage({viewport:{width:850,height:550},deviceScaleFactor:2});
 for(const lang of ['zh','en']) for(const theme of ['light','dark']) {
  await page.goto(pathToFileURL(path.join(root,'docs-assets/figure-1.html')).href+'?lang='+lang+'&theme='+theme);
  await page.evaluate(()=>document.fonts.ready);
  const stem=path.join(root,'public/docs-img/usage-cross-device'+(lang==='en'?'-en':'')+'-'+theme);
  await page.screenshot({path:stem+'.png',omitBackground:true});
  const png=(await readFile(stem+'.png')).toString('base64');
  await writeFile(stem+'.svg', `<svg xmlns="http://www.w3.org/2000/svg" width="100%" viewBox="0 0 1700 1100"><title>Product UI illustration — example conversation, not a remote session recording</title><image width="1700" height="1100" href="data:image/png;base64,${png}"/></svg>\n`);
 }
} finally {await browser.close();}
