#!/usr/bin/env python3
"""Exercise the shared local/CI policy using disposable Git objects and identities."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

CHECKER = Path(__file__).resolve().parent / 'git-hooks/lib/commit_msg_check.sh'
AI_NAMES = 'claude cursor codex copilot chatgpt gemini codeium windsurf aider devin tabnine cody'.split()


class CommitMessagePolicyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='flops-commit-policy-')
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(GIT_AUTHOR_NAME='Alex Developer', GIT_AUTHOR_EMAIL='alex@example.com',
                        GIT_COMMITTER_NAME='Robin Maintainer', GIT_COMMITTER_EMAIL='robin@example.com')
        self.git('init', '-q')
        self.tree = self.git('mktree', input='').stdout.strip()
        self.msg = self.repo / 'message'

    def git(self, *args, input=None, env=None):
        return subprocess.run(['git', *args], cwd=self.repo, env=env or self.env,
                              input=input, text=True, capture_output=True, check=True)

    def check_message(self, message, accepted=True, identities=None, parents=()):
        env = dict(self.env, **(identities or {}))
        self.msg.write_text(message)
        parent_args = [arg for parent in parents for arg in ('-p', parent)]
        sha = self.git('commit-tree', self.tree, *parent_args, input=message, env=env).stdout.strip()
        # Cached mode reads pending identities; CI must read the object's identities
        # even though the runner itself has the ordinary human identity above.
        for mode, args, check_env in [('cached', ['--cached'], env),
                                      ('commit', ['--commit', sha], self.env)]:
            if parents and mode == 'cached':
                continue
            with self.subTest(mode=mode, message=message, identities=identities):
                result = subprocess.run(['bash', str(CHECKER), str(self.msg), *args],
                                        cwd=self.repo, env=check_env, text=True, capture_output=True)
                self.assertEqual(result.returncode, 0 if accepted else 1, result.stderr)
        return sha

    def test_product_mentions_and_human_attribution(self):
        self.check_message('feat: add Codex login\n\nCodex 用量说明；支持 Claude、Cursor 和 Copilot。\n')
        self.check_message('docs: describe attribution\n\nExplain Co-authored-by: Codex without adding a signature.\n')
        self.check_message('fix: preserve human credits\n\nCo-authored-by: Taylor Example <taylor@example.com>\nSigned-off-by: Alex Developer <alex@example.com>\n')
        self.check_message('feat: add Codex login\n\nProduct: Codex\n')

    def test_ai_author_and_committer(self):
        for name in AI_NAMES:
            for role in ('AUTHOR', 'COMMITTER'):
                self.check_message('fix: valid title\n', False, {f'GIT_{role}_NAME': name.upper()})
        for email in ('noreply@anthropic.com', 'cursoragent@cursor.com', 'copilot@github.com'):
            for role in ('AUTHOR', 'COMMITTER'):
                self.check_message('fix: valid title\n', False, {f'GIT_{role}_EMAIL': email})

    def test_ai_signature_trailers(self):
        for name in AI_NAMES:
            self.check_message(f'fix: valid title\n\nCo-authored-by: {name} <agent@example.com>\n', False)
        self.check_message('fix: valid title\n\ncO-AuThOrEd-By: CODEX <agent@example.com>\n', False)
        self.check_message('fix: valid title\n\nCo-authored-by: Agent\n <noreply@anthropic.com>\n', False)
        self.check_message('fix: valid title\n\nReviewed-by: Copilot <agent@example.com>\n', False)
        self.check_message('fix: valid title\n\nGenerated with [Claude Code](https://example.com)\n', False)

    def test_existing_title_and_breaking_change_rules(self):
        for title in (
            'bad title',
            'Feat: uppercase',
            'Security: uppercase',
            'security:missing space',
            'security!: missing explanation',
            'feat:add Codex login',
            'feat:  extra space',
            'fix!: missing explanation',
        ):
            self.check_message(title + '\n', False)
        self.check_message('security: harden parser\n')
        self.check_message('security(flops-chat-ui): block unverified card excerpts\n')
        self.check_message('security(api)!: tighten verification\n\nBREAKING CHANGE: reject unsigned tokens\n')
        self.check_message('feat(api)!: add Codex login\n\nBREAKING CHANGE: requires login\n')
        self.check_message('chore(release): bump version\n')

    def test_merge_exemption_still_checks_identity(self):
        first = self.git('commit-tree', self.tree, input='first').stdout.strip()
        second = self.git('commit-tree', self.tree, '-p', first, input='second').stdout.strip()
        self.check_message('Merge topic\n', parents=(first, second))
        self.check_message('Merge topic\n', False, {'GIT_AUTHOR_NAME': 'Codex'}, parents=(first, second))


if __name__ == '__main__':
    unittest.main()
