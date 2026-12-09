"""Public bootstrap and package fallback with trusted, loopback-only HTTPS."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tarfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fastapi import FastAPI

from subsystems.releasing_system import cli


@pytest.fixture
def installer(tmp_path, monkeypatch, request):
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
        "-out", str(cert), "-days", "1", "-subj", "/CN=localhost",
        "-addext", "subjectAltName=DNS:localhost",
    ], check=True, capture_output=True)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    hits = []
    state = {"http_error": {False: None, True: None}, "cut": {False: None, True: None},
             "redirect_package": False, "installed_from": [],
             "windows_ranges": [], "windows_cut_range": False, "windows_changed_tag": False}
    home = tmp_path / "home"
    home.mkdir()
    system, machine, variant = getattr(request, "param", ("Linux", "x86_64", "linux-x64"))
    filename = "bundle.tar.gz"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    uname = binaries / "uname"
    uname.write_text(f'#!/bin/sh\ncase "$1" in -s) echo {system} ;; -m) echo {machine} ;; esac\n')
    uname.chmod(0o755)
    package_path = f"/api/cli/download/1.2.3/{variant}/{filename}"
    script_path = "/api/cli/install"
    executable = b"#!/bin/bash\nprintf 'fixture\\n'\n"
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        entry = tarfile.TarInfo(f"flops-headless-{variant}/bin/flops")
        entry.mode, entry.size = 0o755, len(executable)
        tar.addfile(entry, io.BytesIO(executable))

    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as bundle:
        bundle.writestr("fixture.txt", "fixture")
    windows_meta = "/api/cli/meta-beta/windows-x64"
    windows_package = "/api/cli/download/1.2.3/windows-x64/fixture.zip"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            relay = self.server.server_port == relay_server.server_port
            hits.append((relay, self.path))
            if state["http_error"][relay] == self.path:
                self.send_error(403)
                return
            if state["cut"][relay] == self.path:
                # A valid intermediate shell command that a streamed bootstrap
                # could execute before detecting the truncated HTTP response.
                body = f"touch '{home / 'partial-ran'}'\n".encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body) + 300))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == script_path + "?variant=windows-x64":
                body = (cli._ps_fetch(primary) + f"""
$meta = Join-Path $env:HOME 'meta.json'
$zip = Join-Path $env:HOME 'fixture.zip'
Get-FlopsFile '{windows_meta}' $meta 10
if ((Get-Content $meta -Raw | ConvertFrom-Json).version -ne '1.2.3') {{ throw 'Bad metadata' }}
Get-FlopsFile '{windows_package}' $zip 10
Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $env:HOME 'installed')
""").encode()
            elif self.path == windows_meta:
                body = b'{"version":"1.2.3"}'
            elif self.path == windows_package:
                body = zip_bytes.getvalue()
                if requested_range := self.headers.get("Range"):
                    first, requested_last = map(int, requested_range.removeprefix("bytes=").split("-"))
                    last = min(requested_last, len(body) - 1)
                    state["windows_ranges"].append((first, self.headers.get("If-Match")))
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {first}-{last}/{len(body)}")
                    self.send_header("Content-Length", str(last - first + 1))
                    tag = '"changed"' if first and state["windows_changed_tag"] else '"fixture"'
                    self.send_header("ETag", tag)
                    self.end_headers()
                    cut = state["windows_cut_range"] and first == 0
                    self.wfile.write(body[first:first + 40] if cut else body[first:last + 1])
                    return
            elif self.path.startswith(script_path):
                body = cli._install_bash_script(primary).encode()
                if self.path.endswith("?pinned"):
                    body = cli._install_bash_script_pinned(primary, "1.2.3", variant, filename, "tgz").encode()
            elif self.path in (f"/api/cli/meta/{variant}", f"/api/cli/meta-beta/{variant}"):
                body = json.dumps({"version": "1.2.3", "archive_ext": "tar.gz", "filename": filename}).encode()
            elif self.path == package_path:
                if not relay and state["redirect_package"]:
                    self.send_response(302)
                    self.send_header("Location", f"https://localhost:{refused.getsockname()[1]}/cos")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                state["installed_from"].append(relay)
                body = archive.getvalue()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with socket.socket() as refused:
        refused.bind(("127.0.0.1", 0))
        servers = [ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        primary_server, relay_server = servers
        primary = f"https://localhost:{primary_server.server_port}"
        relay = f"https://localhost:{relay_server.server_port}"
        monkeypatch.setattr(cli, "_PRIMARY", primary)
        monkeypatch.setattr(cli, "_RELAY", relay)
        for server in servers:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            threading.Thread(target=server.serve_forever, daemon=True).start()
        env = {**os.environ, "HOME": str(home), "SHELL": "/bin/bash",
               "CURL_CA_BUNDLE": str(cert), "NO_PROXY": "localhost", "no_proxy": "localhost",
               "PATH": os.pathsep.join((str(binaries), str(Path(sys.executable).parent), os.environ["PATH"]))}

        def run(*, beta=False, pinned=False, trust=True, primary_up=True, powershell=None):
            if not primary_up:
                primary_server.shutdown()
                primary_server.server_close()
            if not trust:
                env["CURL_CA_BUNDLE"] = str(tmp_path / "missing.pem")
            command = cli._bash_bootstrap(primary, script_path + ("?pinned" if pinned else ""), beta)
            if powershell:
                env["SSL_CERT_FILE"] = str(cert if trust else tmp_path / "missing.pem")
                command = cli._ps_bootstrap(primary, script_path + "?variant=windows-x64")
                return subprocess.run([powershell, "-NoLogo", "-NoProfile", "-Command", command],
                                      env=env, timeout=30, capture_output=True, text=True)
            return subprocess.run(["bash", "-c", command], env=env, timeout=20, capture_output=True, text=True)

        try:
            yield state, hits, home, run
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()


def test_install_primary_and_exact_package(installer):
    _, hits, home, run = installer
    result = run()
    assert result.returncode == 0, result.stderr
    assert [path for relay, path in hits if not relay] == [
        "/api/cli/install", "/api/cli/meta/linux-x64", "/api/cli/download/1.2.3/linux-x64/bundle.tar.gz",
    ]
    assert all(not relay for relay, _ in hits)
    assert (home / ".local/bin/flops").is_symlink()


@pytest.mark.parametrize("installer", [
    ("Linux", "aarch64", "linux-arm64"),
    ("Darwin", "x86_64", "darwin-x64"),
    ("Darwin", "arm64", "darwin-arm64"),
], indirect=True)
def test_unix_platform_selection_and_relay(installer):
    _, hits, home, run = installer
    result = run(primary_up=False)
    assert result.returncode == 0, result.stderr
    assert len(hits) == 3 and all(relay for relay, _ in hits)
    assert (home / ".local/bin/flops").is_symlink()


def test_primary_unreachable_for_bootstrap_metadata_and_package(installer):
    _, hits, home, run = installer
    result = run(beta=True, primary_up=False)
    assert result.returncode == 0, result.stderr
    assert hits == [(True, "/api/cli/install"), (True, "/api/cli/meta-beta/linux-x64"),
                    (True, "/api/cli/download/1.2.3/linux-x64/bundle.tar.gz")]
    assert (home / ".local/bin/flops").is_symlink()


def test_pinned_install_when_cos_is_unreachable(installer):
    state, hits, home, run = installer
    state["redirect_package"] = True
    result = run(pinned=True)
    assert result.returncode == 0, result.stderr
    assert state["installed_from"] == [True]
    assert not any("/meta" in path for _, path in hits)
    assert (home / ".local/bin/flops").is_symlink()


def test_truncated_script_is_never_executed_even_when_both_fail(installer):
    state, hits, home, run = installer
    state["cut"] = {False: "/api/cli/install", True: "/api/cli/install"}
    assert run().returncode != 0
    assert hits == [(False, "/api/cli/install"), (True, "/api/cli/install")]
    assert not (home / "partial-ran").exists()


@pytest.mark.parametrize("case", ["http", "tls", "artifact"])
def test_install_failure_is_observable(installer, case):
    state, hits, home, run = installer
    if case == "http":
        state["http_error"][False] = "/api/cli/install"
    if case == "artifact":
        state["http_error"][False] = "/api/cli/download/1.2.3/linux-x64/bundle.tar.gz"
    assert run(trust=case != "tls").returncode != 0
    assert all(not relay for relay, _ in hits)
    assert not (home / ".local/bin/flops").exists()


@pytest.mark.asyncio
async def test_pinned_archive_preserves_cos_redirect_and_release_state():
    url = "https://fixture.cos.example/flops-cli/1.2.3/fixture.zip"
    record = {"filename": "fixture.zip", "cos_url": url}

    class RedisFixture:
        def get(self, key):
            assert key == "cli_release:1.2.3:windows-x64"
            return json.dumps(record)

    app = FastAPI()
    app.state.redis_user = RedisFixture()
    cli.register_cli_release_routes(app, lambda: "fixture", lambda: None)

    async def relay_app(scope, receive, send):
        await app({**scope, "server": None}, receive, send)

    route = "/api/cli/download/1.2.3/windows-x64/fixture.zip"
    for host, entry in ((cli._PRIMARY, app), (cli._RELAY, relay_app)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=entry), base_url=host) as client:
            for headers in ({}, {"Range": "bytes=0-2"}):
                response = await client.get(route, headers=headers)
                assert response.status_code == 302
                assert response.headers["Location"] == url
            record["closed"] = True
            assert (await client.get(route)).status_code == 410
            record["closed"] = False


def test_powershell_bootstrap_and_archive_transfer(installer):
    powershell = os.environ.get("FLOPS_TEST_PWSH")
    if not powershell:
        pytest.skip("Set FLOPS_TEST_PWSH to an isolated PowerShell executable")
    state, hits, home, run = installer
    result = run(primary_up=False, powershell=powershell)
    assert result.returncode == 0, result.stderr
    assert hits == [(True, "/api/cli/install?variant=windows-x64"),
                    (True, "/api/cli/meta-beta/windows-x64"),
                    (True, "/api/cli/download/1.2.3/windows-x64/fixture.zip")]
    assert (home / "installed/fixture.txt").read_text() == "fixture"
    assert state["windows_ranges"] == [(0, None)]


@pytest.mark.parametrize("changed_tag", [False, True])
def test_powershell_relay_resumes_truncated_archive(installer, changed_tag):
    powershell = os.environ.get("FLOPS_TEST_PWSH")
    if not powershell:
        pytest.skip("Set FLOPS_TEST_PWSH to an isolated PowerShell executable")
    state, _, home, run = installer
    state["windows_cut_range"] = True
    state["windows_changed_tag"] = changed_tag
    result = run(primary_up=False, powershell=powershell)
    assert state["windows_ranges"] == [(0, None), (40, '"fixture"')], result.stderr
    if changed_tag:
        assert result.returncode != 0
        assert not (home / "installed").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert (home / "installed/fixture.txt").read_text() == "fixture"


@pytest.mark.parametrize("failure", ["business", "certificate"])
def test_powershell_rejects_business_error_and_untrusted_source(installer, failure):
    powershell = os.environ.get("FLOPS_TEST_PWSH")
    if not powershell:
        pytest.skip("Set FLOPS_TEST_PWSH to an isolated PowerShell executable")
    state, hits, home, run = installer
    if failure == "business":
        state["http_error"][False] = "/api/cli/install?variant=windows-x64"
    result = run(powershell=powershell, trust=failure != "certificate")
    assert result.returncode != 0
    assert all(not relay for relay, _ in hits)
    assert not (home / "installed").exists()
