"""Browser tests for Web and Desktop restore controls with stubbed requests."""

from pathlib import Path
import shutil
import subprocess

from playwright.sync_api import expect, sync_playwright
import pytest


WEB = Path(__file__).resolve().parents[1]
DESKTOP = WEB.parent / "FlopsDesktop"


@pytest.mark.parametrize("platform", ["web", "desktop"])
def test_legacy_summary_preview_and_confirmation(platform):
    project = WEB if platform == "web" else DESKTOP
    component = project / "src/components/LegacySummaryTrust.jsx"
    harness = f"""
        import {{ createRoot }} from 'react-dom/client';
        import LegacySummaryTrust from {str(component)!r};
        const fixture = (request) => {{
          window.calls.push(request);
          if (!request.conversation_id) return {{
            sessions: [{{conversation_id: 'ready-conversation', encrypted: false}},
                       {{conversation_id: 'locked-conversation', encrypted: true}}]
          }};
          if (request.conversation_id === 'locked-conversation') return {{status: 'client_unlock_required'}};
          return {{status: request.apply ? 'migrated' : 'ready', summary_id: 'archive-1',
                   source_verified: false}};
        }};
        window.calls = [];
        window.fetch = async (url, options) => {{
          if (options.headers.get('X-Flops-Expected-User-Id') !== 'test-account') throw Error('missing session');
          const body = options.body ? JSON.parse(options.body) : {{}};
          const conversation_id = options.method === 'POST' ? url.split('/').at(-1) : undefined;
          return {{ok: true, json: () => fixture({{...body, conversation_id}})}};
        }};
        const props = {platform!r} === 'web' ? {{
          apiBase: '/api', userId: 'test-account', getAuthHeaders: () => ({{}}),
          getKUserBytes: () => null,
        }} : {{
          session: {{user_id: 'test-account', server_base_url: 'https://test.invalid'}},
          request: async (request) => fixture(request),
        }};
        createRoot(document.querySelector('main')).render(<LegacySummaryTrust {{...props}} />);
    """
    # Both entry points resolve to the same React instance inside the test page.
    bundle = subprocess.run(
        [str(WEB / "node_modules/.bin/esbuild"), "--bundle", "--loader=jsx", "--jsx=automatic",
         f"--alias:react={WEB / 'node_modules/react'}",
         f"--alias:react-dom={WEB / 'node_modules/react-dom'}"],
        cwd=WEB, input=harness, capture_output=True, text=True, check=True,
    ).stdout
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=shutil.which("google-chrome"))
        try:
            page = browser.new_page()
            page.set_content("<main></main>")
            page.add_script_tag(content=bundle)
            page.get_by_text("恢复旧摘要", exact=True).click()
            apply = page.get_by_role("button", name="信任并迁移账号旧摘要")
            expect(apply).to_be_disabled()
            page.get_by_role("button", name="预检账号旧摘要").click()
            expect(apply).to_be_enabled()
            page.get_by_text("结果（2 个会话）").click()
            expect(page.locator("li").filter(has_text="locked-conversation")).to_contain_text("client_unlock_required")
            expect(page.locator("li").filter(has_text="ready-conversation")).to_contain_text("来源未验证")
            assert page.evaluate("window.calls.filter(call => call.apply)") == []

            def dismiss(dialog):
                assert "摘要来源未经验证" in dialog.message
                dialog.dismiss()

            page.once("dialog", dismiss)
            apply.click()
            assert page.evaluate("window.calls.filter(call => call.apply)") == []
            page.once("dialog", lambda dialog: dialog.accept())
            apply.click()
            expect(apply).to_be_disabled()
            writes = page.evaluate("window.calls.filter(call => call.apply)")
            assert len(writes) == 1
            assert writes[0]["conversation_id"] == "ready-conversation"
            assert writes[0]["accept_unverified_archive"] is True
            assert writes[0]["expected_summary_id"] == "archive-1"
            expect(page.locator("li").filter(has_text="migrated")).to_contain_text("来源未验证")
        finally:
            browser.close()
