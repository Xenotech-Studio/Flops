import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const dir = path.dirname(fileURLToPath(import.meta.url));

test("Web CurrentSessionDraftsHelpHint uses non-clipped portal, concise copy without encryption/cleanup claims, and stops folder toggle", () => {
  const src = fs.readFileSync(path.join(dir, "CurrentSessionDraftsHelpHint.jsx"), "utf8");
  assert.match(src, /用于存放本对话研究过程中的临时资料，正式文档仍放在正式目录。/);
  assert.doesNotMatch(src, /加密|自动清理|自动删除/);
  assert.match(src, /createPortal\(/);
  assert.match(src, /role="tooltip"/);
  assert.match(src, /onMouseEnter/);
  assert.match(src, /onFocus/);
  assert.match(src, /e\.stopPropagation\(\)/);
  assert.match(src, /CircleHelp/);
});

test("Web CowriterFlowDocTreeSidebar mounts CurrentSessionDraftsHelpHint only on session current draft folder and not Docs mode", () => {
  const sidebarSrc = fs.readFileSync(path.join(dir, "CowriterFlowDocTreeSidebar.jsx"), "utf8");
  const matches = sidebarSrc.match(/<CurrentSessionDraftsHelpHint\s*\/>/g) || [];
  assert.equal(matches.length, 1);
  assert.match(
    sidebarSrc,
    /data-draft-current-folder="true"[\s\S]*?<CurrentSessionDraftsHelpHint\s*\/>[\s\S]*?data-draft-shared-readonly="true"/,
  );
  assert.doesNotMatch(
    sidebarSrc,
    /className="cowriter-flowdoc-drafts-header"[\s\S]{0,600}CurrentSessionDraftsHelpHint/,
  );
});
