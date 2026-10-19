/** Preserve the original transparent brand artwork; generate theme-aware favicons.
 * Run: node scripts/gen-favicons.mjs
 */
import sharp from 'sharp';
import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const out = join(root, 'public');
// Byte-identical to FlopsDesktop/assets/icon-thin.png (377 × 372).
const source = readFileSync(join(root, 'src/assets/Icon_Flops_Thin_no_border.png'));
await sharp(source).resize(64, 64, { fit: 'contain', background: '#00000000' })
  .png().toFile(join(out, 'favicon.png'));
const { data, info } = await sharp(join(out, 'favicon.png'))
  .ensureAlpha().raw().toBuffer({ resolveWithObject: true });
// Whiten only RGB. Preserve every alpha sample, including antialiased edges.
for (let i = 0; i < data.length; i += 4) data[i] = data[i + 1] = data[i + 2] = 255;
await sharp(data, { raw: { width: info.width, height: info.height, channels: 4 } })
  .png().toFile(join(out, 'favicon-dark.png'));

// No vector original exists. Embed the original high-resolution PNG rather
// than tracing/redrawing it; the filter changes RGB only and retains alpha.
const embedded = source.toString('base64');
writeFileSync(join(out, 'favicon.svg'), `<svg xmlns="http://www.w3.org/2000/svg" width="377" height="377" viewBox="0 0 377 377">
  <style>
    @media (prefers-color-scheme: dark) {
      .artwork { filter: brightness(0) invert(1); }
    }
  </style>
  <image class="artwork" x="0" y="2.5" width="377" height="372" href="data:image/png;base64,${embedded}" />
</svg>
`);
console.log('Generated Desktop borderless light favicon, white transparent dark PNG, and adaptive SVG.');
