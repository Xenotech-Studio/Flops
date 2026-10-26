import {build} from '../node_modules/esbuild/lib/main.js';
import path from 'node:path';
const root=path.resolve(import.meta.dirname,'../..');
await build({entryPoints:[path.join(import.meta.dirname,'card-entry.jsx')],outfile:path.join(import.meta.dirname,'card-render.cjs'),bundle:true,platform:'node',loader:{'.css':'empty'},nodePaths:[root+'/FlopsWeb/node_modules'],alias:{react:root+'/FlopsWeb/node_modules/react','react-dom':root+'/FlopsWeb/node_modules/react-dom','@flops/overlay-events':root+'/FlopsWeb/src/flowtask-core/ui/overlay/overlayEvents.js'}});
await import('./card-render.cjs');

await (await import('node:fs/promises')).unlink(path.join(import.meta.dirname,'card-render.cjs'));
