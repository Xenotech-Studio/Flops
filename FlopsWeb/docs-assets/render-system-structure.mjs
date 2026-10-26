// PLAYWRIGHT_MODULE=/absolute/path/to/playwright/index.mjs node docs-assets/render-system-structure.mjs
// Export real vector SVGs from the shared HTML source (no raster embedding).
import {pathToFileURL} from 'node:url';
import path from 'node:path';
import {writeFile} from 'node:fs/promises';
const {chromium} = await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(import.meta.dirname, '..');
const browser = await chromium.launch({headless:true});
try {
  const page = await browser.newPage();
  for (const lang of ['zh', 'en']) for (const theme of ['light', 'dark']) {
    await page.goto(`${pathToFileURL(path.join(root, 'docs-assets/system-structure.html'))}?lang=${lang}&theme=${theme}`);
    const svg = await page.locator('svg').evaluate(el => el.outerHTML);
    const name = `system-structure${lang === 'en' ? '-en' : ''}-${theme}.svg`;
    await writeFile(path.join(root, 'public/docs-img', name), svg + '\n');
    console.log(name);
  }
} finally {
  await browser.close();
}
