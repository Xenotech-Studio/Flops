import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  CURRENT_SESSION_DRAFTS_HELP_TEXT,
  DEFAULT_DRAFT_AGENT_NAME,
  buildCurrentSessionDraftsHelpText,
  normalizeDraftTooltipAgentName,
} from "./currentSessionDraftsHelpText.js";

const dir = path.dirname(fileURLToPath(import.meta.url));

test("Web buildCurrentSessionDraftsHelpText dynamically substitutes Agent name (default Flops) and states exact visibility & deletion behavior", () => {
  assert.equal(DEFAULT_DRAFT_AGENT_NAME, "Flops");
  assert.equal(normalizeDraftTooltipAgentName(""), "Flops");
  assert.equal(normalizeDraftTooltipAgentName(null), "Flops");
  assert.equal(normalizeDraftTooltipAgentName("default"), "Flops");
  assert.equal(normalizeDraftTooltipAgentName("FLOPS"), "Flops");
  assert.equal(normalizeDraftTooltipAgentName("  研究助手  "), "研究助手");

  assert.equal(
    CURRENT_SESSION_DRAFTS_HELP_TEXT,
    "Flops在本次工作中可以自由使用的临时工作区，此处创建的文档不在您的文档目录中，别的对话默认不可见（获得草稿区可见授权后可见），对话删除时也将随对话一起删除；如需将文档转正，可拖拽将文档移动到主目录中。",
  );
  assert.equal(
    buildCurrentSessionDraftsHelpText("Alice"),
    "Alice在本次工作中可以自由使用的临时工作区，此处创建的文档不在您的文档目录中，别的对话默认不可见（获得草稿区可见授权后可见），对话删除时也将随对话一起删除；如需将文档转正，可拖拽将文档移动到主目录中。",
  );
  assert.doesNotMatch(CURRENT_SESSION_DRAFTS_HELP_TEXT, /加密/);
});

test("Web CurrentSessionDraftsHelpHint uses portal, hover/focus, stopPropagation, and wires dynamic agentDisplayName only in session mode", () => {
  const src = fs.readFileSync(path.join(dir, "CurrentSessionDraftsHelpHint.jsx"), "utf8");
  assert.match(src, /buildCurrentSessionDraftsHelpText\(agentName\)/);
  assert.match(src, /createPortal\(/);
  assert.match(src, /role="tooltip"/);
  assert.match(src, /onMouseEnter/);
  assert.match(src, /onFocus/);
  assert.match(src, /e\.stopPropagation\(\)/);
  assert.match(src, /CircleHelp/);

  const sidebarSrc = fs.readFileSync(path.join(dir, "CowriterFlowDocTreeSidebar.jsx"), "utf8");
  const matches = sidebarSrc.match(/<CurrentSessionDraftsHelpHint\b[^>]*\/>/g) || [];
  assert.equal(matches.length, 1);
  assert.match(matches[0], /agentName=\{agentDisplayName\}/);
  assert.match(
    sidebarSrc,
    /data-draft-current-folder="true"[\s\S]*?<CurrentSessionDraftsHelpHint\b[^>]*agentName=\{agentDisplayName\}[^>]*\/>[\s\S]*?data-draft-shared-readonly="true"/,
  );
  assert.doesNotMatch(
    sidebarSrc,
    /className="cowriter-flowdoc-drafts-header"[\s\S]{0,600}CurrentSessionDraftsHelpHint/,
  );

  const paneSrc = fs.readFileSync(path.join(dir, "CowriterDocPane.jsx"), "utf8");
  assert.match(paneSrc, /agentDisplayName\s*=\s*''/);
  assert.match(paneSrc, /agentDisplayName=\{agentDisplayName\}/);

  const chatSrc = fs.readFileSync(path.join(dir, "../pages/Chat.jsx"), "utf8");
  const passed = chatSrc.match(/agentDisplayName=\{composerAgentLabel\}/g) || [];
  assert.equal(passed.length, 3, "Chat.jsx should forward composerAgentLabel to wide-tree, CowriterDocPane, and picker");
});
