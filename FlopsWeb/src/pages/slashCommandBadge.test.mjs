import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { DIRECT_SUBAGENT_COMMANDS } from '../flops-chat-ui/directSubagent.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

test("Web / menu renders lowercase 'command' badge for direct coding agent commands without altering skill badges or command metadata", () => {
  const src = fs.readFileSync(path.join(__dirname, 'Chat.jsx'), 'utf8');
  assert.match(
    src,
    /<span className="slash-skill-menu__badge slash-skill-menu__badge--direct">command<\/span>/,
  );
  assert.match(src, /<span className="slash-skill-menu__desc">\{cmd\.description\}<\/span>/);
  assert.match(src, /<span className="slash-skill-menu__badge">内置<\/span>/);
  assert.match(src, /<span className="slash-skill-menu__badge slash-skill-menu__badge--cloud">云端<\/span>/);
  assert.match(src, /slash-skill-menu__badge slash-skill-menu__badge--local/);

  assert.deepEqual(
    DIRECT_SUBAGENT_COMMANDS.map((c) => [c.command, c.label]),
    [
      ['/codex', 'Codex CLI'],
      ['/cc', 'Claude Code'],
      ['/cursor', 'Cursor'],
      ['/agy', 'Antigravity CLI'],
    ],
  );
});
