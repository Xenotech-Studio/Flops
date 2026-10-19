/**
 * 生成保留的品牌图标尺寸，以及主题自适应的网站 favicon
 * 运行: node scripts/gen-favicons.mjs
 */
import sharp from 'sharp';
import { readFileSync, existsSync, writeFileSync } from 'fs';
import { dirname, join } from 'path';
import { fileURLToPath } from 'url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = join(__dirname, '..');
const srcIcon = join(root, 'src/assets/Icon_Flops_Thin_original.png');
const outDir = join(root, 'public');

const sizes = [256, 128, 64];

const faviconSvg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <style>
    .tile { fill: #171717; }
    .glyph { fill: #fff; }
    @media (prefers-color-scheme: dark) {
      .tile { fill: #f5f5f5; }
      .glyph { fill: #171717; }
    }
  </style>
  <rect class="tile" x="4" y="4" width="56" height="56" rx="14" />
  <path class="glyph" d="M20 16h26v9H30v7h14v9H30v15H20z" />
</svg>`;

const pngSvg = (background, foreground) => Buffer.from(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect fill="${background}" x="4" y="4" width="56" height="56" rx="14" />
  <path fill="${foreground}" d="M20 16h26v9H30v7h14v9H30v15H20z" />
</svg>`);

if (!existsSync(srcIcon)) {
  console.error('源图标不存在:', srcIcon);
  process.exit(1);
}

const buffer = readFileSync(srcIcon);

for (const size of sizes) {
  const outPath = join(outDir, `favicon-${size}.png`);
  await sharp(buffer)
    .resize(size, size)
    .png()
    .toFile(outPath);
  console.log(`生成: favicon-${size}.png (${size}x${size})`);
}

writeFileSync(join(outDir, 'favicon.svg'), faviconSvg);
console.log('生成: favicon.svg (自适应亮暗主题)');

await sharp(pngSvg('#171717', '#ffffff')).png().toFile(join(outDir, 'favicon.png'));
console.log('生成: favicon.png (64x64, 亮色主题兜底)');

await sharp(pngSvg('#f5f5f5', '#171717')).png().toFile(join(outDir, 'favicon-dark.png'));
console.log('生成: favicon-dark.png (64x64, 暗色主题兜底)');

console.log('完成。');
