"""The standalone demo over real HTTP, with a fault-injecting upstream."""

import http.client
import json
import runpy
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest


SOURCE = Path(__file__).resolve().parents[2] / "scripts/deploy/browser-wait-demo/service.py"
ORIGIN_HEADERS = {"Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}
START = "/_dev/browser-test/backend-wait"
WAIT_ID = "xw_" + "1" * 32
TOKEN = "fxw_" + "A" * 43


@contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def post(port, path, body, headers):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        conn.request("POST", path, json.dumps(body), headers)
        with conn.getresponse() as rsp:
            assert rsp.getheader("Cache-Control") == "no-store"
            body = rsp.read()
            if rsp.status == 202:
                return json.loads(body)
            assert not body
            return rsp.status
    finally:
        conn.close()


@pytest.fixture
def demo():
    return runpy.run_path(str(SOURCE))


def test_http_request_bounds_and_capacity(demo):
    site = demo["WaitSite"]("http://127.0.0.1:1")
    site.active.update(dict.fromkeys(bytes((i,)) for i in range(demo["CAPACITY"])))
    server = demo["DemoServer"](("127.0.0.1", 0), demo["StartHandler"])
    server.site = site
    headers = {**ORIGIN_HEADERS, "Origin": site.origin}
    claim = {"claimCode": "fxc_" + "a" * 43}
    with serving(server) as port:
        assert post(port, START, claim, {**headers, "Origin": "https://elsewhere.invalid"}) == 403
        assert post(port, START, claim, {**headers, "Sec-Fetch-Site": "same-site"}) == 403
        assert post(port, START, claim, {**headers, "Content-Type": "text/plain"}) == 415
        assert post(port, START, {**claim, "endpoint": "http://127.0.0.1"}, headers) == 400
        assert post(port, START, {"claimCode": "x"}, headers) == 400
        assert post(port, START, {"claimCode": "x" * 300}, headers) == 413
        assert post(port, START + "?q=1", claim, headers) == 404
        assert post(port, START, claim, headers) == 429


def test_retries_use_the_same_credentials_and_completion_id(demo, monkeypatch, capsys):
    calls = []
    done = threading.Event()

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            op = self.path.rsplit("/", 1)[-1]
            calls.append((op, self.headers.get("Authorization"), body))
            # Drop the first response after accepting the registration and completion.
            if op in ("register", "complete") and sum(c[0] == op for c in calls) == 1:
                return
            self.send_response(200)
            self.end_headers()
            value = {"state": "active", "wait_id": WAIT_ID, "wait_token": TOKEN,
                     "lease_seconds": 2, "min_heartbeat_interval_seconds": 0}
            self.wfile.write(json.dumps(value if op == "register" else {}).encode())
            if op == "complete":
                done.set()

    monkeypatch.setitem(demo["WaitSite"].run.__globals__, "DURATION", 1.5)
    with serving(HTTPServer(("127.0.0.1", 0), Upstream)) as upstream_port:
        site = demo["WaitSite"](f"http://127.0.0.1:{upstream_port}")
        server = demo["DemoServer"](("127.0.0.1", 0), demo["StartHandler"])
        server.site = site
        headers = {**ORIGIN_HEADERS, "Origin": site.origin}
        claim = {"claimCode": "fxc_" + "b" * 43}
        with serving(server) as port:
            first = post(port, START, claim, headers)
            duplicate = post(port, START, claim, headers)
            assert set(first) == {"deadlineAtMs", "serverNowMs", "startedAtMs"}
            assert duplicate["deadlineAtMs"] == first["deadlineAtMs"]
            assert 0 < first["deadlineAtMs"] - first["serverNowMs"] <= 1500
            assert done.wait(4)
            deadline = time.monotonic() + 1
            while site.active and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not site.active
    assert [op for op, _, _ in calls] == ["register", "register", "heartbeat", "complete", "complete"]
    assert calls[0] == calls[1] and calls[0][1] is None
    assert len(calls[0][2]["registration_secret"]) == 43
    assert calls[2][1:] == ("Bearer " + TOKEN, {})
    assert calls[3] == calls[4]
    assert capsys.readouterr().out.splitlines() == [
        "demo registered", "demo heartbeat accepted", "demo completion accepted",
    ]


def test_upstream_redirect_is_never_followed(demo):
    paths = []

    class Redirect(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            paths.append(self.path)
            self.send_response(307)
            self.send_header("Location", "/other")
            self.end_headers()

    with serving(HTTPServer(("127.0.0.1", 0), Redirect)) as upstream_port:
        site = demo["WaitSite"](f"http://127.0.0.1:{upstream_port}")
        assert site.start("fxc_" + "c" * 43) == (503, None)
    assert paths == ["/api/external-waits/register"]
    assert not site.active


def test_instance_endpoint_exposes_only_process_start_time(demo):
    site = demo["WaitSite"]("http://127.0.0.1:1")
    server = demo["DemoServer"](("127.0.0.1", 0), demo["StartHandler"])
    server.site = site
    with serving(server) as port:
        for source, status in (("cross-site", 403), ("same-origin", 200)):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
            try:
                conn.request("GET", demo["INSTANCE_PATH"], headers={"Sec-Fetch-Site": source})
                with conn.getresponse() as rsp:
                    assert rsp.status == status
                    assert rsp.getheader("Cache-Control") == "no-store"
                    if status == 200:
                        assert json.load(rsp) == {"startedAtMs": site.started_at_ms}
                    else:
                        assert not rsp.read()
            finally:
                conn.close()


def test_dynamic_completion_plain_sealed_early_natural_and_downgrade_fail_closed(demo, monkeypatch, capsys):
    import secrets
    from subsystems.external_wait_system import hpke

    k_conv = secrets.token_bytes(32)
    uid, cid = "u-demo", "c-demo"

    def run_case(*, mode_kind, early_finish):
        calls = []
        done = threading.Event()
        wait_id = "xw_" + ("a" * 26) + ("111111" if early_finish else "222222")
        pubkey = None
        key_ct = None

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({
                    "state": "active", "wait_id": wait_id,
                    "finish_requested": bool(early_finish),
                }).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                op = self.path.rsplit("/", 1)[-1]
                calls.append((op, body))
                self.send_response(200)
                self.end_headers()
                if op == "register":
                    resp = {
                        "state": "active", "wait_id": wait_id, "wait_token": TOKEN,
                        "lease_seconds": 10, "min_heartbeat_interval_seconds": 0,
                        "finish_requested": False,
                    }
                    if mode_kind == "sealed":
                        resp["notification_seal"] = {
                            "v": 1, "alg": hpke.HPKE_ALG, "pubkey": pubkey,
                            "wait_id": wait_id, "phase": "terminal", "origin": site_origin,
                        }
                    elif mode_kind == "mismatch":
                        wrong_pub, _ = hpke.create_wrapped_completion_key(
                            key=k_conv, user_id=uid, conversation_id=cid, origin=site_origin, request_id="wrong",
                        )
                        resp["notification_seal"] = {
                            "v": 1, "alg": hpke.HPKE_ALG, "pubkey": wrong_pub,
                            "wait_id": wait_id, "phase": "terminal", "origin": site_origin,
                        }
                    self.wfile.write(json.dumps(resp).encode())
                else:
                    self.wfile.write(b"{}")
                    if op == "complete":
                        done.set()

        monkeypatch.setitem(demo["WaitSite"].run.__globals__, "DURATION", 3.0 if early_finish else 0.4)
        with serving(HTTPServer(("127.0.0.1", 0), Upstream)) as upstream_port:
            site_origin = f"http://127.0.0.1:{upstream_port}"
            pubkey, key_ct = hpke.create_wrapped_completion_key(
                key=k_conv, user_id=uid, conversation_id=cid, origin=site_origin, request_id="req-demo",
            )
            site = demo["WaitSite"](site_origin)
            server = demo["DemoServer"](("127.0.0.1", 0), demo["StartHandler"])
            server.site = site
            headers = {**ORIGIN_HEADERS, "Origin": site.origin}
            payload = {"claimCode": "fxc_" + ("e" if early_finish else "n") * 43}
            if mode_kind in ("sealed", "mismatch", "downgrade"):
                payload["sealPubkey"] = pubkey
            with serving(server) as port:
                rsp = post(port, START, payload, headers)
                assert isinstance(rsp, dict) and "deadlineAtMs" in rsp
                assert done.wait(6)
                deadline = time.monotonic() + 1
                while site.active and time.monotonic() < deadline:
                    time.sleep(0.01)
        complete_body = [b for op, b in calls if op == "complete"][0]
        return site_origin, wait_id, pubkey, key_ct, complete_body

    # 1. Plain natural vs early finish are distinguishable
    origin_p, _, _, _, plain_natural = run_case(mode_kind="plain", early_finish=False)
    assert "自然完成" in plain_natural["notification"]["title"]
    assert "自然倒计时" in plain_natural["notification"]["agentText"]
    assert "mode=natural" in plain_natural["notification"]["url"]
    assert plain_natural["result"]["ref"].startswith("demo-natural-")

    _, _, _, _, plain_early = run_case(mode_kind="plain", early_finish=True)
    assert "提前生成" in plain_early["notification"]["title"]
    assert "提前结束" in plain_early["notification"]["agentText"]
    assert "mode=early" in plain_early["notification"]["url"]
    assert plain_early["result"]["ref"].startswith("demo-early-")

    # 2. Sealed mode encrypts with HPKE (no plaintext) and decrypts with backend hpke module
    origin_s, wid_s, pub_s, key_ct_s, sealed_body = run_case(mode_kind="sealed", early_finish=True)
    assert "notification" not in sealed_body
    assert "notification_sealed" in sealed_body
    assert "演示报表" not in json.dumps(sealed_body, ensure_ascii=False)
    opened = hpke.open_completion_notification_raw(
        sealed={**sealed_body["notification_sealed"], "pubkey": pub_s},
        key_ciphertext_b64=key_ct_s,
        key=k_conv,
        user_id=uid,
        conversation_id=cid,
        wait_id=wid_s,
        origin=origin_s,
        request_id="req-demo",
        completion_id=sealed_body["completion_id"],
        outcome=sealed_body["outcome"],
        result_ref=sealed_body["result"]["ref"],
    )
    assert "提前生成" in opened["title"]
    assert "提前结束" in opened["agentText"]
    assert opened["url"].startswith(origin_s + "/_dev/browser-test/target.html")

    # 3. Downgrade / pubkey mismatch fails closed (never falls back to plaintext)
    for bad_mode in ("downgrade", "mismatch"):
        _, _, _, _, bad_body = run_case(mode_kind=bad_mode, early_finish=False)
        assert "notification" not in bad_body
        assert "notification_sealed" not in bad_body

    # 4. Logs never contain dynamic notification copy or credentials
    logs = capsys.readouterr().out
    assert "演示报表" not in logs and "fxc_" not in logs and "fxw_" not in logs
