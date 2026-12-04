"""Tests verifying FlowDoc browser read/edit paths force direct connections
without inheriting HTTP(S)_PROXY / ALL_PROXY env vars, never fall back to proxy
on failure, and preserve explicit per-context proxy for other browser uses.
"""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import socket
import socketserver
import threading
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.tools.browser_service import worker as bw_worker
from agent.tools.flowdoc import crawler as flowdoc_crawler
from agent.tools.flowdoc import tools as flowdoc_tools


# ---------------------------------------------------------------------------
# Fast unit tests
# ---------------------------------------------------------------------------


def test_clean_browser_env_strips_all_proxy_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:7890")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7890")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:7890")
    monkeypatch.setenv("all_proxy", "socks5://127.0.0.1:7890")
    monkeypatch.setenv("NO_PROXY", "example.com")
    monkeypatch.setenv("no_proxy", "example.com")
    monkeypatch.setenv("AUTO_PROXY", "http://127.0.0.1:7890/pac")
    monkeypatch.setenv("FLOPS_KEEP_ME", "sentinel_value")

    cleaned = bw_worker._clean_browser_env()  # pyright: ignore[reportPrivateUsage]
    for k in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "AUTO_PROXY",
    ):
        assert k not in cleaned
    assert cleaned.get("FLOPS_KEEP_ME") == "sentinel_value"
    # Parent process env itself must remain untouched by _clean_browser_env()
    assert os.environ.get("HTTP_PROXY") == "http://127.0.0.1:7890"


def test_resolve_context_proxy_precedence() -> None:
    resolve = bw_worker._resolve_context_proxy  # pyright: ignore[reportPrivateUsage]
    # direct=True always forces bypass="*", even if proxy was accidentally supplied
    assert resolve({"direct": True}) == {"server": "http://127.0.0.1:1", "bypass": "*"}
    assert resolve({"direct": True, "proxy": {"server": "http://127.0.0.1:7890"}}) == {
        "server": "http://127.0.0.1:1",
        "bypass": "*",
    }
    # Explicit proxy preserved for other callers (web_reading / search_engine / clawhub)
    assert resolve({"proxy": {"server": "http://127.0.0.1:7890"}}) == {
        "server": "http://127.0.0.1:7890"
    }
    # No proxy -> None (uses browser's --no-proxy-server default)
    assert resolve({}) is None
    assert resolve({"proxy": None}) is None


def test_ensure_browser_launches_with_no_proxy_and_clean_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")

    hub = bw_worker._BrowserHub()  # pyright: ignore[reportPrivateUsage]
    fake_browser = MagicMock()
    fake_browser.is_connected.return_value = True
    fake_launch = AsyncMock(return_value=fake_browser)
    hub._pw = MagicMock()  # pyright: ignore[reportPrivateUsage]
    hub._pw.chromium.launch = fake_launch  # pyright: ignore[reportPrivateUsage]

    asyncio.run(hub._ensure_browser(headless=True, channel_pref="chrome"))  # pyright: ignore[reportPrivateUsage]

    fake_launch.assert_awaited_once()
    kwargs = fake_launch.call_args.kwargs
    assert kwargs["args"] == ["--no-proxy-server"]
    assert "HTTP_PROXY" not in kwargs["env"]
    assert "HTTPS_PROXY" not in kwargs["env"]
    assert "ALL_PROXY" not in kwargs["env"]


def test_persistent_profile_respects_explicit_proxy_and_strips_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")

    hub = bw_worker._BrowserHub()  # pyright: ignore[reportPrivateUsage]
    fake_page = MagicMock()
    fake_page.goto = AsyncMock()
    fake_page.wait_for_load_state = AsyncMock()
    fake_page.content = AsyncMock(return_value="<html>ok</html>")
    fake_page.url = "https://example.com"
    fake_page.close = AsyncMock()

    fake_ctx = MagicMock()
    fake_ctx.new_page = AsyncMock(return_value=fake_page)
    fake_ctx.close = AsyncMock()

    fake_lpc = AsyncMock(return_value=fake_ctx)
    hub._pw = MagicMock()  # pyright: ignore[reportPrivateUsage]
    hub._pw.chromium.launch_persistent_context = fake_lpc  # pyright: ignore[reportPrivateUsage]

    async def _noop_send(_obj: dict[str, Any]) -> None:
        pass

    # Explicit proxy preserved for persistent_profile (e.g. Google search)
    asyncio.run(
        hub.render(
            _noop_send,
            "r1",
            [{"url": "https://example.com"}],
            {
                "persistent_profile": "/tmp/fake-prof",
                "proxy": {"server": "http://127.0.0.1:7890"},
            },
        )
    )
    kw1 = fake_lpc.call_args.kwargs
    assert kw1["proxy"] == {"server": "http://127.0.0.1:7890"}
    assert "args" not in kw1
    assert "HTTP_PROXY" not in kw1["env"]

    # Direct / no proxy gets --no-proxy-server and clean env
    fake_lpc.reset_mock()
    asyncio.run(
        hub.render(
            _noop_send,
            "r2",
            [{"url": "https://example.com"}],
            {"persistent_profile": "/tmp/fake-prof", "direct": True},
        )
    )
    kw2 = fake_lpc.call_args.kwargs
    assert "proxy" not in kw2
    assert kw2["args"] == ["--no-proxy-server"]
    assert "HTTP_PROXY" not in kw2["env"]


def test_crawler_passes_direct_true_and_does_not_fallback_on_error() -> None:
    fake_client = MagicMock()
    fake_client.session = AsyncMock(
        return_value={"results": [{"ok": False, "error": "ERR_CONNECTION_REFUSED"}]}
    )

    with patch.object(flowdoc_crawler, "_get_browser_client", return_value=fake_client):
        res_r = asyncio.run(
            flowdoc_crawler.crawl_export_doc("https://doc.example.invalid", "doc123", "tok")
        )
        assert res_r["success"] is False
        assert fake_client.session.await_count == 1
        opts_r = fake_client.session.call_args.kwargs["opts"]
        assert opts_r["direct"] is True
        assert opts_r["proxy"] is None

        fake_client.session.reset_mock()
        res_w = asyncio.run(
            flowdoc_crawler.crawl_import_to_doc(
                "https://doc.example.invalid",
                "doc123",
                "# hello",
                "tok",
                edit_base_markdown="# old",
            )
        )
        assert res_w["success"] is False
        assert fake_client.session.await_count == 1
        opts_w = fake_client.session.call_args.kwargs["opts"]
        assert opts_w["direct"] is True
        assert opts_w["proxy"] is None


# ---------------------------------------------------------------------------
# Real-browser E2E test with trap proxy env vars (HTTP + WS + snapshot POST + explicit proxy)
# ---------------------------------------------------------------------------


def _non_loopback_local_ip() -> str | None:
    """Return a non-loopback local IPv4 address (so Chromium does not skip proxy via implicit localhost bypass)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return None


def test_real_browser_flowdoc_read_edit_ws_direct_under_trap_proxy_and_explicit_proxy_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full end-to-end verification using real BrowserServiceClient + worker subprocess + Chromium:
    1. Trap HTTP/HTTPS/ALL_PROXY env vars set in parent BEFORE browser_service lazy startup.
    2. crawl_export_doc (read) & crawl_import_to_doc (edit + snapshot POST) traverse HTTP + WS directly with 0 trap hits.
    3. Direct failure fails cleanly with 0 trap hits (no fallback to proxy).
    4. Same shared browser's render() and scrape() with explicit opts['proxy'] route through explicit proxy.
    5. Parent process os.environ is not mutated.
    """
    pytest.importorskip("playwright.async_api")
    websockets = pytest.importorskip("websockets")

    host_ip = _non_loopback_local_ip()
    if not host_ip:
        pytest.skip("no non-loopback local IPv4 address available for Chromium proxy test")

    trap_hits: List[tuple[str, str]] = []
    explicit_hits: List[tuple[str, str]] = []
    doc_store: Dict[str, str] = {"iso_doc_1": "initial line 1\n\ninitial line 2"}
    server_events: List[str] = []

    class ReusableTCP(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    class TrapProxyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            trap_hits.append(("GET", self.path))
            self.send_response(502)
            self.end_headers()

        def do_POST(self) -> None:
            trap_hits.append(("POST", self.path))
            self.send_response(502)
            self.end_headers()

        def do_CONNECT(self) -> None:
            trap_hits.append(("CONNECT", self.path))
            self.send_response(502)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    class ExplicitProxyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            explicit_hits.append(("GET", self.path))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"<html><body><a class='item' href='/s/ok'>EXPLICIT_PROXY_REACHED</a></body></html>"
            )

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    trap_srv = ReusableTCP(("127.0.0.1", 0), TrapProxyHandler)
    exp_srv = ReusableTCP(("127.0.0.1", 0), ExplicitProxyHandler)
    for srv in (trap_srv, exp_srv):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    trap_port = trap_srv.server_address[1]
    exp_port = exp_srv.server_address[1]

    # Set trap proxy env vars in parent BEFORE BrowserServiceClient lazily starts forkserver/worker.
    # Disable litellm's import-time remote cost-map fetch so trap_hits stays strictly clean.
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    trap_url = f"http://127.0.0.1:{trap_port}"
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(k, trap_url)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    async def _run() -> None:
        from agent.tools.browser_service.client import BrowserServiceClient

        # Local WebSocket server on host_ip
        async def ws_handler(ws: Any) -> None:
            req_path = getattr(getattr(ws, "request", None), "path", None) or getattr(ws, "path", "/api/ws/iso_doc_1")
            doc_id = req_path.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
            server_events.append(f"ws_connect:{doc_id}")
            await ws.send(json.dumps({"type": "sync", "markdown": doc_store.get(doc_id, "")}))
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("type") == "update" and isinstance(msg.get("markdown"), str):
                        server_events.append(f"ws_update:{doc_id}")
                        doc_store[doc_id] = msg["markdown"]
                        await ws.send(json.dumps({"type": "ack"}))
            except Exception:
                pass

        ws_srv = await websockets.serve(ws_handler, "0.0.0.0", 0)
        ws_port = ws_srv.sockets[0].getsockname()[1]

        class FakeFlowDocHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path_only = self.path.split("?", 1)[0]
                if path_only.startswith("/api/tree/item/"):
                    doc_id = path_only.rsplit("/", 1)[-1]
                    server_events.append(f"http_get_item:{doc_id}")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(
                        json.dumps({"ok": True, "item": {"id": doc_id, "type": "document", "name": "IsoDoc"}}).encode("utf-8")
                    )
                elif path_only == "/tools_for_backend/export_doc":
                    server_events.append("http_get:export_doc")
                    html = f"""<!doctype html><html><body>
                    <div id="tools-export-status" data-status="loading">loading</div>
                    <pre id="tools-export-result" data-markdown=""></pre>
                    <script>
                      const p = new URLSearchParams(location.search);
                      const docId = p.get("doc_id");
                      const ws = new WebSocket("ws://{host_ip}:{ws_port}/api/ws/" + docId);
                      ws.onmessage = (ev) => {{
                        const d = JSON.parse(ev.data);
                        if (d.type === "sync") {{
                          document.getElementById("tools-export-result").setAttribute("data-markdown", d.markdown);
                          document.getElementById("tools-export-status").setAttribute("data-status", "ok");
                          ws.close();
                        }}
                      }};
                      ws.onerror = () => {{
                        document.getElementById("tools-export-status").textContent = "错误: ws error";
                        document.getElementById("tools-export-status").setAttribute("data-status", "error");
                      }};
                    </script></body></html>""".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(html)
                elif path_only == "/tools_for_backend/import_to_doc":
                    server_events.append("http_get:import_to_doc")
                    html = f"""<!doctype html><html><body>
                    <div id="tools-import-status" data-status="idle">idle</div>
                    <script>
                      const p = new URLSearchParams(location.search);
                      const docId = p.get("doc_id");
                      const st = document.getElementById("tools-import-status");
                      window.addEventListener("import-markdown-ready", async () => {{
                        try {{
                          const edit = window.__IMPORT_EDIT__;
                          const full = window.__IMPORT_MARKDOWN__;
                          const ws = new WebSocket("ws://{host_ip}:{ws_port}/api/ws/" + docId);
                          let nextMd = full || "";
                          await new Promise((resolve, reject) => {{
                            ws.onerror = () => reject(new Error("ws failed"));
                            ws.onmessage = (ev) => {{
                              const d = JSON.parse(ev.data);
                              if (d.type === "sync") {{
                                if (edit && typeof edit.base_markdown === "string" && Array.isArray(edit.replacements)) {{
                                  let cur = d.markdown;
                                  for (const r of [...edit.replacements].reverse()) {{
                                    cur = cur.slice(0, r.start) + r.new_string + cur.slice(r.end);
                                  }}
                                  nextMd = cur;
                                }}
                                ws.send(JSON.stringify({{type: "update", markdown: nextMd}}));
                              }} else if (d.type === "ack") {{
                                resolve();
                              }}
                            }};
                          }});
                          ws.close();
                          const resp = await fetch("/api/doc/" + docId + "/snapshot?flops=1", {{
                            method: "POST",
                            headers: {{"Content-Type": "application/octet-stream"}},
                            body: nextMd,
                          }});
                          const j = await resp.json();
                          st.setAttribute("data-affected-block-ids", JSON.stringify(["blk_1"]));
                          st.setAttribute("data-affected-blocks", JSON.stringify([]));
                          st.setAttribute("data-snapshot-id", j.snapshot_id);
                          st.setAttribute("data-status", "ok");
                        }} catch (e) {{
                          st.textContent = "错误: " + String(e);
                          st.setAttribute("data-status", "error");
                        }}
                      }});
                    </script></body></html>""".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(html)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self) -> None:
                path_only = self.path.split("?", 1)[0]
                if path_only == "/api/tree/item":
                    length = int(self.headers.get("Content-Length") or "0")
                    _ = self.rfile.read(length)
                    server_events.append("http_post_create_item")
                    doc_store["iso_doc_created"] = ""
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(
                        json.dumps({"ok": True, "item": {"id": "iso_doc_created", "type": "document"}}).encode("utf-8")
                    )
                elif path_only.startswith("/api/doc/") and path_only.endswith("/snapshot"):
                    length = int(self.headers.get("Content-Length") or "0")
                    body = self.rfile.read(length).decode("utf-8")
                    doc_id = path_only.split("/")[3]
                    server_events.append(f"http_post_snapshot:{doc_id}")
                    doc_store[doc_id] = body
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"ok": True, "snapshot_id": "snap_iso_1"}).encode("utf-8"))
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        flowdoc_srv = ReusableTCP(("0.0.0.0", 0), FakeFlowDocHandler)
        threading.Thread(target=flowdoc_srv.serve_forever, daemon=True).start()
        flowdoc_port = flowdoc_srv.server_address[1]
        base_url = f"http://{host_ip}:{flowdoc_port}"

        # Closed port for failure-no-fallback check
        dead_sock = socket.socket()
        dead_sock.bind((host_ip, 0))
        dead_port = dead_sock.getsockname()[1]
        dead_sock.close()

        client = BrowserServiceClient()
        try:
            with patch.object(flowdoc_crawler, "_get_browser_client", return_value=client):
                trap_hits.clear()

                # 1) Formal doc_read_handler (get_item REST + crawl_export_doc HTTP/WS)
                r1 = await flowdoc_tools.doc_read_handler(
                    doc_id="iso_doc_1",
                    base_url=base_url,
                    auth_header="Bearer iso_tok",
                    timeout_ms=15000,
                )
                assert r1["success"] is True
                assert r1["markdown"] == "initial line 1\n\ninitial line 2"
                assert trap_hits == [], f"Read hit trap proxy: {trap_hits}"

                # 2) Formal doc_edit_as_md_handler (export + edit + import WS + snapshot POST)
                e1 = await flowdoc_tools.doc_edit_as_md_handler(
                    doc_id="iso_doc_1",
                    old_string="initial line 2",
                    new_string="edited line 2",
                    base_url=base_url,
                    auth_header="Bearer iso_tok",
                    export_timeout_ms=15000,
                    import_timeout_ms=15000,
                )
                assert e1["success"] is True
                assert e1.get("snapshot_id") == "snap_iso_1"
                assert trap_hits == [], f"Edit hit trap proxy: {trap_hits}"

                # 3) Re-read confirms edit persisted over direct path
                r2 = await flowdoc_tools.doc_read_handler(
                    doc_id="iso_doc_1",
                    base_url=base_url,
                    auth_header="Bearer iso_tok",
                    timeout_ms=15000,
                )
                assert r2["success"] is True
                assert r2["markdown"] == "initial line 1\n\nedited line 2"

                # 4) Formal doc_write_as_md_handler & doc_create_from_md_handler
                w_full = await flowdoc_tools.doc_write_as_md_handler(
                    doc_id="iso_doc_1",
                    markdown="rewritten body",
                    base_url=base_url,
                    auth_header="Bearer iso_tok",
                )
                assert w_full["success"] is True
                assert doc_store["iso_doc_1"] == "rewritten body"

                created = await flowdoc_tools.doc_create_from_md_handler(
                    parent_id="root",
                    title="CreatedIso",
                    initial_content_from_md="hello created",
                    base_url=base_url,
                    auth_header="Bearer iso_tok",
                )
                assert created["success"] is True
                assert created["doc_id"] == "iso_doc_created"
                assert doc_store["iso_doc_created"] == "hello created"

                assert "http_get_item:iso_doc_1" in server_events
                assert "http_post_create_item" in server_events
                assert "http_get:export_doc" in server_events
                assert "ws_connect:iso_doc_1" in server_events
                assert "http_get:import_to_doc" in server_events
                assert "ws_update:iso_doc_1" in server_events
                assert "http_post_snapshot:iso_doc_1" in server_events
                assert trap_hits == [], f"Formal read/edit/write/create hit trap proxy: {trap_hits}"

                # 5) Failure on unreachable direct target MUST NOT fall back to trap proxy
                r_fail = await flowdoc_crawler.crawl_export_doc(
                    f"http://{host_ip}:{dead_port}", "iso_doc_1", "iso_tok", timeout_ms=5000
                )
                assert r_fail["success"] is False
                w_fail = await flowdoc_crawler.crawl_import_to_doc(
                    f"http://{host_ip}:{dead_port}", "iso_doc_1", "x", "iso_tok", timeout_ms=5000
                )
                assert w_fail["success"] is False
                assert trap_hits == [], f"Failed direct calls fell back to trap proxy: {trap_hits}"

            # 6) Other shared-browser callers passing explicit proxy MUST still use explicit proxy
            explicit_hits.clear()
            pages = await client.render(
                [{"url": f"http://{host_ip}:{flowdoc_port}/proxied-check"}],
                opts={
                    "headless": True,
                    "proxy": {"server": f"http://127.0.0.1:{exp_port}"},
                    "timeout_ms": 10000,
                },
            )
            assert len(pages) == 1
            assert "EXPLICIT_PROXY_REACHED" in (pages[0].get("html") or "")
            assert len(explicit_hits) >= 1
            assert trap_hits == []

            explicit_hits.clear()
            scraped = await client.scrape(
                f"http://{host_ip}:{flowdoc_port}/proxied-scrape",
                opts={
                    "headless": True,
                    "proxy": {"server": f"http://127.0.0.1:{exp_port}"},
                    "goto_timeout_ms": 10000,
                    "render_wait_ms": 2000,
                    "scroll_rounds": 1,
                    "extract_js": "() => [{href: '/s/ok', slug: 'ok'}]",
                },
            )
            assert len(scraped.get("rows") or []) == 1
            assert len(explicit_hits) >= 1
            assert trap_hits == []

            # 7) Parent process env vars remain untouched (no global env wipe side effect)
            assert os.environ.get("HTTP_PROXY") == trap_url
            assert os.environ.get("HTTPS_PROXY") == trap_url
            assert os.environ.get("ALL_PROXY") == trap_url
        finally:
            await client.stop()
            ws_srv.close()
            await ws_srv.wait_closed()
            flowdoc_srv.shutdown()
            flowdoc_srv.server_close()

    try:
        asyncio.run(_run())
    finally:
        for srv in (trap_srv, exp_srv):
            srv.shutdown()
            srv.server_close()
