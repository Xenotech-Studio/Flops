import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";

import * as webChatUi from "../flops-chat-ui/utils/midGenerationSendShortcut.js";
import * as desktopShortcut from "../../../FlopsDesktop/src/utils/composerInterjectionShortcut.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(here, "../../..");

const key = (extra = {}) => ({
  key: "Enter",
  altKey: false,
  ctrlKey: false,
  metaKey: false,
  shiftKey: false,
  repeat: false,
  defaultPrevented: false,
  ...extra,
});

test("Web, Desktop, and Mobile agree on default (no saved preference) and all three explicit preferences", () => {
  // Web & Desktop constants and normalization parity
  assert.equal(webChatUi.DEFAULT_MID_GEN_SEND_MODE, "enter_interject");
  assert.equal(desktopShortcut.DEFAULT_MID_GEN_SEND_MODE, "enter_interject");

  for (const raw of [undefined, null, "", "unknown", "enter_queue", "enter_interject", "both_interject"]) {
    assert.equal(
      webChatUi.normalizeMidGenerationSendMode(raw),
      desktopShortcut.normalizeMidGenerationSendMode(raw),
      `mismatch for raw=${String(raw)}`,
    );
    assert.equal(
      webChatUi.resolveMidGenerationPrimaryAction(raw),
      desktopShortcut.resolveMidGenerationPrimaryAction(raw),
      `primary action mismatch for raw=${String(raw)}`,
    );
  }
  assert.equal(webChatUi.normalizeMidGenerationSendMode(undefined), "enter_interject");
  assert.equal(webChatUi.normalizeMidGenerationSendMode("enter_queue"), "enter_queue");
  assert.equal(webChatUi.normalizeMidGenerationSendMode("enter_interject"), "enter_interject");
  assert.equal(webChatUi.normalizeMidGenerationSendMode("both_interject"), "both_interject");
  assert.equal(webChatUi.resolveMidGenerationPrimaryAction("both_interject"), "interject");
  assert.equal(webChatUi.resolveMidGenerationPrimaryAction("enter_interject"), "interject");
  assert.equal(webChatUi.resolveMidGenerationPrimaryAction("enter_queue"), "queue");

  // Mobile helper defines the exact same constants and default
  const mobileSrc = readFileSync(resolve(repoRoot, "FlopsMobile/src/utils/midGenerationSendMode.ts"), "utf8");
  assert.match(mobileSrc, /DEFAULT_MID_GEN_SEND_MODE\s*:\s*MidGenerationSendMode\s*=\s*MID_GEN_SEND_MODE_ENTER_INTERJECT/);
  assert.match(mobileSrc, /if\s*\(\s*value\s*===\s*MID_GEN_SEND_MODE_ENTER_QUEUE\s*\)\s*return\s*MID_GEN_SEND_MODE_ENTER_QUEUE/);
  assert.match(mobileSrc, /if\s*\(\s*value\s*===\s*MID_GEN_SEND_MODE_ENTER_INTERJECT\s*\)\s*return\s*MID_GEN_SEND_MODE_ENTER_INTERJECT/);
  assert.match(mobileSrc, /if\s*\(\s*value\s*===\s*MID_GEN_SEND_MODE_BOTH_INTERJECT\s*\)\s*return\s*MID_GEN_SEND_MODE_BOTH_INTERJECT/);

  // Backend validator allows all three explicit values without coercing unset users
  const backendSrc = readFileSync(resolve(repoRoot, "backend/subsystems/user_prefs_system/api.py"), "utf8");
  assert.match(backendSrc, /mid_generation_send_mode/);
  assert.match(backendSrc, /\("enter_queue",\s*"enter_interject",\s*"both_interject"\)/);
});

test("Web and Desktop resolve identical actions across Mac/Windows/Linux, all three modes, unset default, and IME", () => {
  const platforms = ["darwin", "win32", "linux"];
  const modes = [undefined, null, "enter_interject", "enter_queue", "both_interject"];
  const events = [
    key(),
    key({ metaKey: true }),
    key({ ctrlKey: true }),
    key({ altKey: true }),
    key({ ctrlKey: true, altKey: true }),
    key({ shiftKey: true }),
    key({ repeat: true }),
    key({ metaKey: true, repeat: true }),
    key({ ctrlKey: true, repeat: true }),
    key({ isComposing: true }),
    key({ nativeEvent: { isComposing: true } }),
    key({ nativeEvent: { keyCode: 229 } }),
    key({ key: "Process" }),
    key({ defaultPrevented: true }),
  ];

  for (const platform of platforms) {
    for (const mode of modes) {
      for (const ev of events) {
        assert.deepEqual(
          webChatUi.resolveMidGenerationEnterAction(ev, { mode, platform }),
          desktopShortcut.resolveMidGenerationEnterAction(ev, { mode, platform }),
          `parity mismatch platform=${platform} mode=${String(mode)} ev=${JSON.stringify(ev)}`,
        );
      }
    }
  }
});

test("Non-generating (idle) path in Web Chat.jsx and Desktop ChatConversationPanel.jsx only intercepts mid-generation", () => {
  const webChat = readFileSync(resolve(repoRoot, "FlopsWeb/src/pages/Chat.jsx"), "utf8");
  assert.match(webChat, /if\s*\(\(streaming \|\| loading\)\s*&&\s*conversationIdRef\.current\)\s*\{\s*const resolved = resolveMidGenerationEnterAction/);

  const desktopPanel = readFileSync(resolve(repoRoot, "FlopsDesktop/src/components/ChatConversationPanel.jsx"), "utf8");
  assert.match(desktopPanel, /if\s*\(loading\s*&&\s*String\(panelId \|\| ""\)\.trim\(\)\)\s*\{\s*const resolved = resolveMidGenerationEnterAction/);
});
