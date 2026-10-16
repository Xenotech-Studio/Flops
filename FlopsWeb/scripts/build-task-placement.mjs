// A self-contained, offline copy of the SAME core DOM measurer/placement code.
// The Python gateway evaluates this in its existing isolated browser service.
import { build } from 'esbuild';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { readFile, writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
await build({
  entryPoints: [path.join(root, 'src/flowtask-core/graph/geometryService.jsx')],
  outfile: path.join(root, 'dist/task-placement/placement.js'),
  alias: { '@flops/overlay-events': path.join(root, 'src/cocoder-ui-core/git-util-ui-core/overlayEvents.js') },
  bundle: true, format: 'iife', globalName: 'FlowtaskPlacement', minify: true,
  define: { 'process.env.NODE_ENV': '"production"' },
  loader: { '.js': 'jsx' },
});

const core = path.join(root, 'src/flowtask-core');
const git = (...args) => execFileSync('git', args, {cwd:core,encoding:'utf8'}).trim();
const sha = async name => createHash('sha256').update(await readFile(path.join(root,'dist/task-placement',name))).digest('hex');
await writeFile(path.join(root,'dist/task-placement/manifest.json'), JSON.stringify({
  schemaVersion:1, coreCommit:git('rev-parse','HEAD'), sourceDirty:Boolean(git('status','--porcelain')),
  bundleSha256:await sha('placement.js'), cssSha256:await sha('placement.css'), builtAt:new Date().toISOString(),
  renderProfile:'core-default', measurementContext:'isolated-flowchart-dom', viewportStatus:'not-user-viewport',
},null,2));
