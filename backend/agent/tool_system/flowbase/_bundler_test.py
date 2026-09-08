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
from typing import Any, Awaitable, Dict

from agent.tool_system.flowbase import bundler, client, tools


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


async def test_bundler() -> None:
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


# ── in-memory fake of the HTTP client layer ──────────────────────────────────
_BASE: Dict[str, Any] = {"id": "base_1", "name": "B", "description": "", "config": {}}
_APPS: Dict[str, Any] = {}
_SEQ: Dict[str, int] = {"n": 0}


def _install_fake_client() -> None:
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
        setattr(client, n, f)


async def _call(fn: str, **args: Any) -> Dict[str, Any]:
    return await tools.execute_flowbase_tool(
        fn, args, owner_user_id="u1", base_url="http://x", auth_header="Bearer t")


async def test_tools() -> None:
    print("tool layer:")
    _install_fake_client()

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

    # 200KB served-product cap
    r = await _call("flowbase_app_create", base_id="base_1", name="big", sources={
        "index.html": '<script type=module src=./index.js></script>',
        "index.js": 'const s="' + "x" * 250000 + '"; document.title=s;'})
    assert not r["success"] and "过大" in r["error"]
    _ok("bundled-product 200KB cap")


async def main() -> None:
    await test_bundler()
    await test_tools()
    print("\nALL BUNDLER + TOOL TESTS PASSED")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except AssertionError as e:
        print(f"FAILED: {e}")
        sys.exit(1)
