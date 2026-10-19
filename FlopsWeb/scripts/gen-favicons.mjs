/** Preserve the original transparent brand artwork; generate theme-aware favicons.
 * Run: node scripts/gen-favicons.mjs
 */
import sharp from 'sharp';
import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const out = join(root, 'public');
const source = readFileSync(join(root, 'src/assets/Icon_Flops_Thin_original.png'));

for (const size of [256, 128, 64]) {
  await sharp(source).resize(size, size).png().toFile(join(out, `favicon-${size}.png`));
}

// Restore the original default favicon byte for byte.
writeFileSync(join(out, 'favicon.png'), readFileSync(join(out, 'favicon-64.png')));
const { data, info } = await sharp(join(out, 'favicon-64.png'))
  .ensureAlpha().raw().toBuffer({ resolveWithObject: true });
// Whiten only RGB. Preserve every alpha sample, including antialiased edges.
for (let i = 0; i < data.length; i += 4) data[i] = data[i + 1] = data[i + 2] = 255;
await sharp(data, { raw: { width: info.width, height: info.height, channels: 4 } })
  .png().toFile(join(out, 'favicon-dark.png'));

// No vector original exists. Embed the original high-resolution PNG rather
// than tracing/redrawing it; the filter changes RGB only and retains alpha.
const embedded = readFileSync(join(out, 'favicon-256.png')).toString('base64');
writeFileSync(join(out, 'favicon.svg'), `<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 256 256">
  <style>
    @media (prefers-color-scheme: dark) {
      .artwork { filter: url(#white-lines); }
    }
  </style>
  <defs>
    <filter id="white-lines" color-interpolation-filters="sRGB" x="0" y="0" width="100%" height="100%">
      <feColorMatrix type="matrix" values="0 0 0 0 1  0 0 0 0 1  0 0 0 0 1  0 0 0 1 0" />
    </filter>
  </defs>
  <image class="artwork" width="256" height="256" href="data:image/png;base64,${embedded}" />
</svg>
`);
console.log('Generated original light favicon, white transparent dark PNG, and adaptive SVG.');
