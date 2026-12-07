import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { isPathWithinRoot, rootIdFor } from '../src/cocoder-ui-core/lib/cocoderFs.js';
import {
  formatCocoderOpenErrorMessage,
  mergePickModalDevices,
  normalizeRefLineRange,
  resolvePickedTargetPath,
  revealFileKeyMatches,
  showDocReasonFromError,
  suggestRootDirForRef,
} from '../src/cocoder-ui-core/lib/cocoderRefWorkspacePick.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const chatJsx = fs.readFileSync(path.resolve(__dirname, '../src/pages/Chat.jsx'), 'utf8');

test('FlopsWeb Chat.jsx wires code-ref clicks to Cocoder workspace and CoBrowser-style picker', () => {
  assert.match(chatJsx, /<CocoderRefContext\.Provider\s+value=\{openCocoderRef\}>/);
  assert.match(chatJsx, /<CocoderWorkspaceContext\.Provider\s+value=\{isCocoderPathInWorkspace\}>/);
  assert.match(chatJsx, /onOpenFileAtLine=\{openCocoderRef\}/);
  assert.match(chatJsx, /revealTarget=\{cocoderRevealTarget\}/);
  assert.match(chatJsx, /active:\s*chatLayoutMode === 'cocoder' \|\| cocoderAddOpen \|\| !!cocoderWorkspacePick/);
  assert.match(chatJsx, /title="该路径不在已打开的工作区内 —— 选择要添加为工作区根的目录"/);
  assert.match(chatJsx, /confirmLabel="添加并打开"/);
  assert.match(chatJsx, /onClose=\{\(\) => setCocoderWorkspacePick\(null\)\}/);
  // Picker modal must be rendered outside `{cocoderVisible ? ... : null}` so cancel does not mutate layout mode.
  const modalIdx = chatJsx.indexOf('{cocoderWorkspacePick ? (');
  const mainIdx = chatJsx.indexOf("className={`chat-body-main");
  assert.ok(modalIdx > 0 && mainIdx > modalIdx, 'cocoderWorkspacePick modal should sit beside chat-body-main outside cocoderVisible');
});

test('Shared workspace-pick helpers enforce cross-device isolation, shared device reveal, and error reasons', () => {
  assert.equal(isPathWithinRoot('/repo/src/a.js', '/repo'), true);
  assert.equal(suggestRootDirForRef('/repo/src/a.js', 'file'), '/repo/src');
  assert.deepEqual(normalizeRefLineRange(18, 24), { lineStart: 18, lineEnd: 24 });
  assert.equal(showDocReasonFromError(new Error('Permission denied')), 'not-accessible');
  assert.match(formatCocoderOpenErrorMessage('/repo/src/a.js', 'not-accessible'), /无权访问/);

  const merged = mergePickModalDevices([{ deviceId: 'dev_a', name: 'A', online: true }], 'dev_b', 'B');
  assert.equal(merged[0].deviceId, 'dev_b');
  assert.equal(merged[0].online, true);

  assert.equal(
    resolvePickedTargetPath({
      pickDeviceId: 'dev_b',
      pickedDeviceId: 'dev_a',
      pickedRootPath: '/repo',
      target: { path: '/repo/src/a.js', realPath: '' },
    }).reason,
    'wrong-device',
  );

  const sharedKey = rootIdFor('dev_b@shared:owner_1', '/repo/src/a.js');
  assert.equal(revealFileKeyMatches({ deviceId: 'dev_b@shared:owner_1', path: '/repo/src/a.js' }, sharedKey), true);
});
