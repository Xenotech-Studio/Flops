"""Self-contained tests for the FlowBase app bundler + multi-file tool layer.

Unlike ``_e2e_test`` (which needs a live flowdoc-server), everything here is pure:
the bundler shells out to the vendored esbuild binary, and the app tool handlers
run against an in-memory fake of ``tools.flowbase.client``. So it is safe to run
unconditionally.

Run:  python -m tools.flowbase._bundler_test   (from backend/)
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Dict, List, cast

import pytest

from agent.tools.flowbase import bundler, client, tools


def _ok(msg: str) -> None:
    print(f"  ✓ {msg}")


async def _assert_jailed(sources: Dict[str, str], secret: str, label: str) -> None:
    """``bundle_app(sources)`` must reject an out-of-tree import with the generic
    jail message and WITHOUT echoing ``secret`` (the target file's bytes). If it
    somehow bundles, the secret must at least not be inlined."""
    try:
        out = await bundler.bundle_app(sources)
    except bundler.BundleError as e:
        assert secret not in str(e), f"{label}: secret leaked in error: {e!r}"
        assert "越出 app 目录" in str(e), f"{label}: not a jail rejection: {e!r}"
        _ok(f"{label} → jailed, no leak")
        return
    assert secret not in out, f"{label}: escape NOT blocked — secret inlined into bundle"
    raise AssertionError(f"{label}: expected a jail BundleError but bundling succeeded")


async def _expect_error(coro: Awaitable[Any], needle: str, label: str) -> None:
    try:
        await coro
    except bundler.BundleError as e:
        assert needle in str(e), f"{label}: expected {needle!r} in {e!r}"
        _ok(f"{label} → rejected ({needle})")
        return
    raise AssertionError(f"{label}: expected BundleError containing {needle!r}")


async def _test_bundler() -> None:
    print("bundler:")
    assert bundler.bundler_available(), "esbuild binary not resolved (vendor/esbuild?)"

    # multi-file JS import, module entry, non-ASCII preserved, no leftover src ref
    out = await bundler.bundle_app({
        "index.html": '<!doctype html><meta charset=utf-8><body><div id=out></div>'
                      '<script type="module" src="./index.js"></script>',
        "index.js": 'import {greet} from "./util.js"; import "./sub/deep.js";'
                    ' document.getElementById("out").textContent = greet("世界");',
        "util.js": 'export const greet = (n) => "你好 " + n + "!";',
        "sub/deep.js": 'console.log("deep");',
    })
    assert "你好" in out and "<script src" not in out and 'type="module"' in out
    _ok("multi-file JS bundled + inlined, 中文 preserved")

    # CSS link + @import → single <style>
    out = await bundler.bundle_app({
        "index.html": '<link rel="stylesheet" href="./main.css"><body>hi',
        "main.css": '@import "./base.css"; body{color:red}',
        "base.css": 'body{margin:0}',
    })
    assert "<style>" in out and "margin: 0" in out and "<link" not in out
    _ok("CSS @import bundled + inlined")

    # unquoted src attribute still inlines
    out = await bundler.bundle_app({
        "index.html": '<body><script type=module src=./index.js></script>',
        "index.js": 'import{a}from"./m.js";document.title=a;',
        "m.js": 'export const a="OK";',
    })
    assert "OK" in out and "src=./index.js" not in out
    _ok("unquoted src inlined")

    # </script> inside a JS string is neutralized
    out = await bundler.bundle_app({
        "index.html": '<script type="module" src="./index.js"></script>',
        "index.js": 'document.title = "</script><b>x</b>";',
    })
    assert "</script><b>" not in out and "<\\/script" in out
    _ok("</script> in string neutralized")

    # error / rejection paths
    await _expect_error(
        bundler.bundle_app({"index.html": '<script type="module" src="./i.js"></script>',
                            "i.js": 'import R from "react"; console.log(R);'}),
        "react", "bare import")
    await _expect_error(
        bundler.bundle_app({"index.html": '<script type="module" src="./i.js"></script>',
                            "i.js": 'const x = = ;'}),
        "i.js", "syntax error (clean path)")
    await _expect_error(bundler.bundle_app({"../evil.js": "x", "index.html": "y"}), "..", "path escape")
    await _expect_error(bundler.bundle_app({"/abs.js": "x", "index.html": "y"}), "相对路径", "absolute path")
    await _expect_error(bundler.bundle_app({"foo.js": "x"}), "index.html", "missing entry")
    await _expect_error(
        bundler.bundle_app({"index.html": '<script src="./missing.js"></script>', "index.js": "x"}),
        "不存在", "dangling ref")

    # no temp path leakage in errors
    try:
        await bundler.bundle_app({"index.html": '<script type="module" src="./i.js"></script>', "i.js": "let ="})
    except bundler.BundleError as e:
        assert "/tmp/flowbase" not in str(e), f"temp path leaked: {e}"
    _ok("no temp-path leakage in errors")

    # import jail — esbuild resolves import statements itself (cwd = app tree), so an
    # escape (relative ../ or absolute) must be blocked WITHOUT leaking the foreign
    # file's bytes: success path → metafile catch; failure path → stderr scrub.
    valid_fd, valid_path = tempfile.mkstemp(suffix=".js")     # valid JS → esbuild succeeds
    os.write(valid_fd, b'export default "OUTSIDE_SECRET_XYZ";'); os.close(valid_fd)
    junk_fd, junk_path = tempfile.mkstemp(suffix=".txt")      # not JS → esbuild fails
    os.write(junk_fd, b'LEAK_TOKEN_123 %%% not<>valid js {{{'); os.close(junk_fd)
    try:
        def _app(spec: str) -> Dict[str, str]:
            return {"index.html": '<script type="module" src="./i.js"></script>',
                    "i.js": f'import x from "{spec}"; document.title = x;'}
        await _assert_jailed(_app(valid_path), "OUTSIDE_SECRET_XYZ",
                             "import escape (abs, valid-JS → success/metafile)")
        await _assert_jailed(_app(junk_path), "LEAK_TOKEN_123",
                             "import escape (abs, non-JS → failure/stderr)")
        await _assert_jailed(_app("../" * 25 + "etc/passwd"), "root:",
                             "import escape (relative ../ to /etc/passwd)")
    finally:
        os.remove(valid_path)
        os.remove(junk_path)


def test_bundler() -> None:
    asyncio.run(_test_bundler())


# ── in-memory fake of the HTTP client layer ──────────────────────────────────
_BASE: Dict[str, Any] = {"id": "base_1", "name": "B", "description": "", "config": {}}
_APPS: Dict[str, Any] = {}
_SEQ: Dict[str, int] = {"n": 0}


def _install_fake_client(monkeypatch: pytest.MonkeyPatch) -> None:
    async def get_base(bu: Any, ah: Any, bid: Any) -> Any:
        return _BASE if bid in ("base_1", "node_1") else None

    async def list_tables(bu: Any, ah: Any, bid: Any) -> Any:
        return [{"id": "tbl_1", "name": "记录",
                 "schema": [{"id": "field_1", "name": "步数", "type": "number"}], "row_count": 3}]

    async def get_app(bu: Any, ah: Any, bid: Any, aid: Any) -> Any:
        return _APPS.get(aid)

    async def create_app(bu: Any, ah: Any, bid: Any, name: Any, config: Any) -> Any:
        _SEQ["n"] += 1
        aid = f"app_{_SEQ['n']}"
        _APPS[aid] = {"id": aid, "base_id": bid, "name": name, "config": config}
        return _APPS[aid]

    async def update_app(bu: Any, ah: Any, bid: Any, aid: Any, **kw: Any) -> Any:
        a = _APPS[aid]
        if "name" in kw:
            a["name"] = kw["name"]
        if "config" in kw:
            a["config"] = kw["config"]
        return a

    for n, f in [("get_base", get_base), ("list_tables", list_tables), ("get_app", get_app),
                 ("create_app", create_app), ("update_app", update_app)]:
        monkeypatch.setattr(client, n, f)


async def _call(fn: str, **args: Any) -> Dict[str, Any]:
    return await tools.execute_flowbase_tool(
        fn, args, owner_user_id="u1", base_url="http://x", auth_header="Bearer t")


async def _test_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    print("tool layer:")
    _install_fake_client(monkeypatch)

    r = await _call("flowbase_app_create", base_id="base_1", name="仪表", sources={
        "index.html": '<body><div id=out></div><script type="module" src="./index.js"></script>',
        "index.js": 'import {fmt} from "./util.js"; document.getElementById("out").textContent = fmt(42);',
        "util.js": 'export const fmt = (n) => "步数：" + n;'})
    assert r["success"]
    aid = r["app_id"]
    cfg = _APPS[aid]["config"]
    assert set(cfg["sources"]) == {"index.html", "index.js", "util.js"} and "步数：" in cfg["source"]
    _ok("create multi-file → bundled + sources stored")

    r = await _call("flowbase_app_read", base_id="base_1", app_id=aid)
    assert r["multi_file"] and "source" not in r["app"]["config"] and r["tables"][0]["id"] == "tbl_1"
    _ok("read multi-file → tree only")

    r = await _call("flowbase_app_read", base_id="base_1", app_id=aid, paths=["util.js"])
    assert r["file_contents"]["util.js"].startswith("export const fmt")
    _ok("read paths=[…] → file bodies")

    r = await _call("flowbase_app_edit", base_id="base_1", app_id=aid,
                    edits=[{"path": "util.js", "old_string": "步数：", "new_string": "今日步数："}])
    assert r["files_changed"] == ["util.js"] and "今日步数：" in _APPS[aid]["config"]["source"]
    _ok("edit anchor file + re-bundle")

    r = await _call("flowbase_app_edit", base_id="base_1", app_id=aid, edits=[
        {"path": "extra.js", "content": 'export const tag=()=>"[v2]";'},
        {"path": "index.js", "old_string": 'import {fmt} from "./util.js";',
         "new_string": 'import {fmt} from "./util.js"; import {tag} from "./extra.js"; console.log(tag());'}])
    assert "extra.js" in _APPS[aid]["config"]["sources"] and "[v2]" in _APPS[aid]["config"]["source"]
    _ok("edit add-file + wire import")

    r = await _call("flowbase_app_edit", base_id="base_1", app_id=aid,
                    edits=[{"path": "extra.js", "delete": True},
                           {"path": "index.js",
                            "old_string": ' import {tag} from "./extra.js"; console.log(tag());',
                            "new_string": ""}])
    assert "extra.js" not in _APPS[aid]["config"]["sources"]
    _ok("edit delete file")

    # legacy single-file lifecycle untouched
    r = await _call("flowbase_app_create", base_id="base_1", name="旧",
                    source="<!doctype html><body><script>document.body.textContent='hi'</script>")
    lid = r["app_id"]
    assert "sources" not in _APPS[lid]["config"]
    r = await _call("flowbase_app_edit", base_id="base_1", app_id=lid, old_string="hi", new_string="hello")
    assert r["replaced_count"] == 1 and "hello" in _APPS[lid]["config"]["source"]
    r = await _call("flowbase_app_read", base_id="base_1", app_id=lid)
    assert "multi_file" not in r and r["app"]["config"]["source"]
    _ok("legacy single-file create/edit/read unchanged")

    # guardrails
    r = await _call("flowbase_app_edit", base_id="base_1", app_id=aid, source="<x>")
    assert not r["success"] and "多文件" in r["error"]
    r = await _call("flowbase_app_edit", base_id="base_1", app_id=aid,
                    edits=[{"path": "util.js", "content": "export const fmt=n=>''+n;"}], source="<x>")
    assert not r["success"] and "混用" in r["error"]
    r = await _call("flowbase_app_create", base_id="base_1", name="empty")
    assert not r["success"] and "二者之一" in r["error"]
    _ok("mode-mixing + empty create rejected")

    # a failing bundle must not mutate the stored app
    before = _APPS[aid]["config"]["source"]
    r = await _call("flowbase_app_edit", base_id="base_1", app_id=aid,
                    edits=[{"path": "util.js", "content": 'import x from "lodash"; export const fmt=()=>x;'}])
    assert not r["success"] and "lodash" in r["error"] and _APPS[aid]["config"]["source"] == before
    _ok("failed bundle → write rejected, app unchanged")

    # Large legitimate apps fit; extreme generated output still has a guardrail.
    r = await _call("flowbase_app_create", base_id="base_1", name="large", sources={
        "index.html": '<script type=module src=./index.js></script>',
        "index.js": 'document.title="' + "x" * 250_000 + '";'})
    assert r["success"]
    r = await _call("flowbase_app_create", base_id="base_1", name="big", sources={
        "index.html": '<script type=module src=./index.js></script>',
        "index.js": 'const s="' + "x" * 2_000_000 + '"; document.title=s;'})
    assert not r["success"] and "2000000 字符" in r["error"]
    _ok("bundled-product 2M character cap")


def test_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_test_tools(monkeypatch))


@pytest.mark.parametrize("shell", [
    '<!doctype html><html><head><style>body{margin:0}</style></head><body>{scripts}</body></html>',
    '<!doctype html><html><body>{scripts}</body></html>',
    '<!doctype html><body>{scripts}',
    '{scripts}',
])
def test_css_imports_inlined_in_order(shell: str) -> None:
    async def run() -> None:
        scripts = '<script type="module" src="./a.js"></script><script src="./b.js"></script>'
        html = await bundler.bundle_app({
            "index.html": shell.replace("{scripts}", scripts),
            "a.js": 'import "./a.css"; import styles from "./button.module.css"; console.log(styles.button);',
            "a.css": '@import "./base.css"; body { color: red; }',
            "base.css": 'body { padding: 7px; }',
            "button.module.css": '.button { border-width: 3px; }',
            "b.js": 'import "./b.css"; console.log("second");',
            "b.css": 'body { color: blue; }',
        })
        assert html.index("padding: 7px") < html.index("color: red") < html.index("color: blue")
        assert html.index("<head>") < html.index("padding: 7px") < html.index("</head>")
        assert "border-width: 3px" in html and "button_button" in html
        assert '<script src=' not in html and 'src="./a.js"' not in html
        await tools._validate_app_source(html)  # pyright: ignore[reportPrivateUsage] -- save-time validator regression
    asyncio.run(run())


def test_bundle_tag_literals_pass_validation() -> None:
    async def run() -> None:
        html = await bundler.bundle_app({
            "index.html": '<head><!-- <link rel="stylesheet" href="./ghost.css"> --></head>'
                          '<body><script src="./main.js"></script>',
            "main.js": '''document.title = '<script src="./not-a-file.js">';
                          console.log('<style', '</head>'); import './style.css';''',
            "style.css": 'body::before { content: "<script"; }',
        })
        assert '<script src="./not-a-file.js">' in html
        await tools._validate_app_source(html)  # pyright: ignore[reportPrivateUsage] -- save-time validator regression
    asyncio.run(run())


def test_bundle_cleans_all_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    async def run() -> None:
        await bundler.bundle_app({
            "index.html": '<script src="./a.js"></script>',
            "a.js": 'import "./a.css"; console.log(1)',
            "a.css": 'body { color:red }',
        })
        assert not list(tmp_path.iterdir())
        with pytest.raises(bundler.BundleError):
            await bundler.bundle_app({
                "index.html": '<script src="./a.js"></script>',
                "a.js": 'import "./missing.css";',
            })
        assert not list(tmp_path.iterdir())
    asyncio.run(run())


def test_single_file_tag_literals_pass_validation() -> None:
    async def run() -> None:
        source = '''<!-- <script><style> -->
    <SCRIPT>console.log("<script", "<style");</SCRIPT>
    <style>body::before { content: "<script"; }</style>
    <div title="<script">OK</div>'''
        await tools._validate_app_source(source)  # pyright: ignore[reportPrivateUsage] -- raw-text regression
    asyncio.run(run())


@pytest.mark.parametrize("source, expected", [
    ('<div>ok</div>\n<script>console.log(1)', '第 2 行第 1 列 <script> 未闭合'),
    ('<style>body { color:red }', '<style> 未闭合'),
    ('</script>', '</script> 没有对应'),
    ('</style>', '</style> 没有对应'),
    ('<script src="./main.js"/>', '<script/> 不能自闭合'),
])
def test_unbalanced_html_rejected_before_bundle(source: str, expected: str) -> None:
    async def run() -> None:
        with pytest.raises(ValueError, match=expected):
            await tools._validate_app_source(source)  # pyright: ignore[reportPrivateUsage] -- save-time validator regression
        with pytest.raises(bundler.BundleError, match=expected):
            await bundler.bundle_app({"index.html": source, "main.js": 'console.log(1)'})
    asyncio.run(run())


@pytest.mark.parametrize("multi_file", [False, True])
def test_invalid_html_edit_preserves_app(monkeypatch: pytest.MonkeyPatch, multi_file: bool) -> None:
    async def run() -> None:
        _install_fake_client(monkeypatch)
        valid = '<script>console.log("<script");</script>'
        args = {"sources": {"index.html": valid}} if multi_file else {"source": valid}
        result = await _call("flowbase_app_create", base_id="base_1", name="HTML", **args)
        assert result["success"]
        aid = result["app_id"]
        before = dict(_APPS[aid]["config"])
        edit = {"edits": [{"path": "index.html", "content": '<script>console.log(1)'}]} if multi_file else {
            "source": '<script>console.log(1)'}
        result = await _call("flowbase_app_edit", base_id="base_1", app_id=aid, **edit)
        assert not result["success"] and "<script> 未闭合" in result["error"]
        assert _APPS[aid]["config"] == before
    asyncio.run(run())


def test_source_limits_are_character_based() -> None:
    source = "中" * 2_000_000
    assert tools._normalize_app_config(source=source)["source"] == source  # pyright: ignore[reportPrivateUsage] -- boundary regression
    with pytest.raises(ValueError, match="2000000 字符"):
        tools._normalize_app_config(source=source + "中")  # pyright: ignore[reportPrivateUsage] -- boundary regression
    assert bundler.normalize_sources({"index.html": "中" * 4_000_000})
    with pytest.raises(bundler.BundleError, match="4000000 字符"):
        bundler.normalize_sources({"index.html": "中" * 4_000_000, "more.js": "x"})


def _react_sources(*, package: str = "react") -> Dict[str, str]:
    return {
        "main.jsx": (
            'import React, {useState} from "' + package + '";'
            'import {createRoot} from "react-dom/client";'
            'import Button from "./Button.jsx"; import "./global.css";'
            'createRoot(document.getElementById("root")).render(<Button/>);'
        ),
        "Button.jsx": (
            'import {useState} from "react"; import styles from "./Button.module.css";'
            'import logo from "./logo.svg"; export default function Button(){'
            'const [count,setCount]=useState(0); return <button className={styles.card} '
            'onClick={()=>setCount(count+1)}><img src={logo}/>Count {count}</button>}'
        ),
        "Button.module.css": ".card { color: rgb(1, 2, 3); }",
        "global.css": "body { margin: 0; }",
        "logo.svg": '<svg xmlns="http://www.w3.org/2000/svg"><circle r="4"/></svg>',
    }


def test_react_v1_bundle_is_self_contained() -> None:
    async def run() -> None:
        html = await bundler.bundle_app(_react_sources(), runtime="react-v1", name="计数 <应用>")
        assert "<title>计数 &lt;应用&gt;</title>" in html
        assert '<div id="root"></div>' in html and "createRoot" in html
        assert "<style>" in html and "color:#010203" in html and "margin:0" in html
        assert "data:image/svg+xml" in html
        assert "react-dom" not in html.lower() or len(html) > 100_000
        assert "src=\"./" not in html and "href=\"./" not in html
        assert len(html) < 800_000
        await tools._validate_app_source(html)  # pyright: ignore[reportPrivateUsage] -- generated artifact regression
    asyncio.run(run())


def test_react_v1_tools_create_edit_whitelist_and_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        _install_fake_client(monkeypatch)
        made = await _call(
            "flowbase_app_create", base_id="base_1", name="Counter",
            runtime="react-v1", sources=_react_sources(),
        )
        assert made["success"]
        aid = made["app_id"]
        cfg = _APPS[aid]["config"]
        assert cfg["runtime"] == "react-v1" and "<title>Counter</title>" in cfg["source"]

        edited = await _call(
            "flowbase_app_edit", base_id="base_1", app_id=aid,
            edits=[{"path": "Button.jsx", "old_string": "Count ", "new_string": "Clicks "}],
        )
        assert edited["success"] and "Clicks " in _APPS[aid]["config"]["source"]

        rejected = await _call(
            "flowbase_app_create", base_id="base_1", name="Bad",
            runtime="react-v1", sources=_react_sources(package="lodash"),
        )
        assert not rejected["success"] and "lodash" in rejected["error"]
        assert "react-dom/client" in rejected["error"]

        missing = await _call(
            "flowbase_app_create", base_id="base_1", name="Missing",
            runtime="react-v1", sources={"App.jsx": "export default 1"},
        )
        assert not missing["success"] and "main.jsx" in missing["error"]

        with pytest.raises(ValueError, match="800000 字符"):
            tools._normalize_app_config(  # pyright: ignore[reportPrivateUsage] -- runtime cap boundary
                source="x" * 800_001, runtime="react-v1",
            )
    asyncio.run(run())


def test_react_v1_counter_mounts_in_sandbox_iframe(monkeypatch: pytest.MonkeyPatch) -> None:
    playwright = pytest.importorskip("playwright.sync_api")

    async def create() -> str:
        _install_fake_client(monkeypatch)
        made = await _call(
            "flowbase_app_create", base_id="base_1", name="Counter",
            runtime="react-v1", sources=_react_sources(),
        )
        assert made["success"]
        return cast(str, _APPS[made["app_id"]]["config"]["source"])

    source = asyncio.run(create())
    with playwright.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Playwright Chromium unavailable: {exc}")
        page = browser.new_page()
        requests: List[str] = []
        def record_request(request: Any) -> None:
            requests.append(cast(str, request.url))
        page.on("request", record_request)
        page.set_content("<iframe sandbox=allow-scripts></iframe>")
        page.locator("iframe").evaluate("(frame, html) => frame.srcdoc = html", source)
        button = page.frame_locator("iframe").get_by_role("button")
        assert button.inner_text() == "Count 0"
        button.click()
        assert button.inner_text() == "Count 1"
        assert button.evaluate("el => getComputedStyle(el).color") == "rgb(1, 2, 3)"
        assert requests == []
        browser.close()


def main() -> None:
    test_bundler()
    with pytest.MonkeyPatch.context() as monkeypatch:
        test_tools(monkeypatch)
    print("\nALL BUNDLER + TOOL TESTS PASSED")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        print(f"FAILED: {e}")
        sys.exit(1)
