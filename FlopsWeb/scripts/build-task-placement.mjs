// A self-contained, offline copy of the SAME core DOM measurer/placement code.
// The Python gateway evaluates this in its existing isolated browser service.
import { build } from 'esbuild';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
await build({
  entryPoints: [path.join(root, 'src/flowtask-core/graph/geometryService.jsx')],
  outfile: path.join(root, 'dist/task-placement/placement.js'),
  alias: { '@flops/overlay-events': path.join(root, 'src/cocoder-ui-core/git-util-ui-core/overlayEvents.js') },
  bundle: true, format: 'iife', globalName: 'FlowtaskPlacement', minify: true,
  define: { 'process.env.NODE_ENV': '"production"' },
  loader: { '.js': 'jsx' },
});
