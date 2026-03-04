/**
 * 从 src/assets/Icon_Flops_Thin_original.png 生成 256、128、64 精确尺寸的 favicon
 * 运行: node scripts/gen-favicons.mjs
 */
import sharp from 'sharp';
import { readFileSync, existsSync } from 'fs';
import { dirname, join } from 'path';
import { fileURLToPath } from 'url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = join(__dirname, '..');
const srcIcon = join(root, 'src/assets/Icon_Flops_Thin_original.png');
const outDir = join(root, 'public');

const sizes = [256, 128, 64];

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

// 64 作为默认 favicon 复制为 favicon.png，便于未指定 sizes 时使用
await sharp(buffer)
  .resize(64, 64)
  .png()
  .toFile(join(outDir, 'favicon.png'));
console.log('生成: favicon.png (64x64, 默认)');

console.log('完成。');
