"""In-memory website wait demo. Only the public external-waits API is used."""

import argparse
import hashlib
import http.client
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit


START_PATH = "/_dev/browser-test/backend-wait"
INSTANCE_PATH = "/_dev/browser-test/backend-wait-instance"
EXTERNAL_PATH = "/api/external-waits"
DURATION = 100
CAPACITY = 4
CLAIM = re.compile(r"fxc_[A-Za-z0-9_-]{40,64}")
TOKEN = re.compile(r"fxw_[A-Za-z0-9_-]{40,64}")
WAIT_ID = re.compile(r"xw_[a-f0-9]{32}")


class WaitSite:
    def __init__(self, origin):
        upstream = urlsplit(origin)
        if (origin != f"{upstream.scheme}://{upstream.netloc}"
                or not upstream.hostname or upstream.username is not None
                or not (upstream.scheme == "https"
                        or (upstream.scheme == "http" and upstream.hostname == "127.0.0.1"))):
            raise ValueError("expected an HTTPS origin or an isolated HTTP loopback origin")
        self.started_at_ms = time.time_ns() // 1_000_000
        self.origin = origin
        self.upstream = upstream
        self.active = {}
        self.lock = threading.Lock()

    def request(self, path, body, token=None):
        connect = http.client.HTTPSConnection if self.upstream.scheme == "https" else http.client.HTTPConnection
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token

        for attempt in range(2):
            # Direct connection to the configured origin. No proxy, cookies or redirects.
            conn = connect(self.upstream.hostname, self.upstream.port, timeout=3)
            try:
                conn.request("GET" if body is None else "POST", EXTERNAL_PATH + path,
                             None if body is None else json.dumps(body), headers)
                with conn.getresponse() as response:
                    status = response.status
                    if status == 429:
                        return status, response.getheader("Retry-After", "")
                    if 200 <= status < 300:
                        data = response.read(4097)
                        if len(data) <= 4096:
                            parsed = json.loads(data)
                            if isinstance(parsed, dict):
                                return status, parsed
                    elif status < 500:
                        return status, {}
            except (OSError, http.client.HTTPException, ValueError, RecursionError):
                pass
            finally:
                conn.close()
            if attempt == 0:
                time.sleep(0.25)
        return 503, {}

    def start(self, claim):
        fingerprint = hashlib.sha256(claim.encode("ascii")).digest()
        # The HTTP server serializes start requests. Only workers remove entries.
        with self.lock:
            if fingerprint in self.active:
                return 202, self.active[fingerprint]
            if len(self.active) >= CAPACITY:
                return 429, None
            self.active[fingerprint] = None

        launched = False
        try:
            status, result = self.request("/register", {
                "claim_code": claim,
                "registration_secret": secrets.token_urlsafe(32),
                "client_finish": True,
            })
            if status != 200:
                if status in (404, 410):
                    return 410, None
                return (429 if status == 429 else 503), None

            wait_id = result.get("wait_id")
            token = result.get("wait_token")
            lease = result.get("lease_seconds")
            minimum = result.get("min_heartbeat_interval_seconds")
            if (not isinstance(wait_id, str) or not WAIT_ID.fullmatch(wait_id)
                    or not isinstance(token, str) or not TOKEN.fullmatch(token)
                    or type(lease) is not int or not 1 <= lease <= 900
                    or type(minimum) is not int or not 0 <= minimum < lease
                    or result.get("state") != "active"):
                return 503, None

            interval = max(lease / 2, minimum + 0.25)
            client_finish = result.get("finish_requested") is not None
            deadline = time.monotonic() + DURATION
            deadline_at_ms = time.time_ns() // 1_000_000 + round(DURATION * 1000)
            with self.lock:
                self.active[fingerprint] = deadline_at_ms
            threading.Thread(target=self.run, args=(fingerprint, wait_id, token, interval, client_finish, deadline),
                             daemon=True).start()
            launched = True
            return 202, deadline_at_ms
        finally:
            if not launched:
                self.release(fingerprint)

    def release(self, fingerprint):
        with self.lock:
            del self.active[fingerprint]

    def run(self, fingerprint, wait_id, token, interval, client_finish, deadline):
        try:
            print("demo registered", flush=True)
            next_heartbeat = time.monotonic() + interval
            next_check = time.monotonic() + 2 if client_finish else deadline
            while time.monotonic() < deadline:
                time.sleep(max(0, min(deadline, next_heartbeat, next_check) - time.monotonic()))
                now = time.monotonic()
                if now >= deadline:
                    break
                if now >= next_check:
                    status, view = self.request(f"/{wait_id}", None, token)
                    if status in (401, 404, 410) or (status == 200 and view.get("state") != "active"):
                        print("demo lease ended", flush=True)
                        return
                    if status == 200 and view.get("finish_requested") is True:
                        break
                    next_check = time.monotonic() + 2
                if time.monotonic() < next_heartbeat:
                    continue
                status, retry_after = self.request(f"/{wait_id}/heartbeat", {}, token)
                delay = interval
                if status == 200:
                    print("demo heartbeat accepted", flush=True)
                elif status == 429:
                    if re.fullmatch(r"[0-9]{1,6}", retry_after):
                        delay = max(interval, int(retry_after))
                elif status != 503:
                    print("demo lease ended", flush=True)
                    return
                next_heartbeat = time.monotonic() + delay

            status, _ = self.request(f"/{wait_id}/complete", {
                "completion_id": "browser-wait-demo",
                "outcome": "succeeded",
                "result": {"ref": "browser-wait-demo"},
            }, token)
            if status == 200:
                print("demo completion accepted", flush=True)
            else:
                print("demo completion unconfirmed", flush=True)
        finally:
            self.release(fingerprint)


class StartHandler(BaseHTTPRequestHandler):
    # Nginx buffers the entire (bounded) body before forwarding. Also bound local reads.
    timeout = 3

    def log_message(self, *_args):
        pass

    def reply(self, status, payload=None):
        body = json.dumps(payload).encode("ascii") if payload is not None else b""
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        if self.path != INSTANCE_PATH:
            return self.reply(404)
        if self.headers.get_all("Sec-Fetch-Site") != ["same-origin"]:
            return self.reply(403)
        return self.reply(200, {"startedAtMs": self.server.site.started_at_ms})

    def do_POST(self):
        site = self.server.site
        if self.path != START_PATH:
            return self.reply(404)
        if (self.headers.get_all("Origin") != [site.origin]
                or self.headers.get_all("Sec-Fetch-Site") != ["same-origin"]):
            return self.reply(403)
        if (self.headers.get_all("Content-Type") != ["application/json"]
                or self.headers.get("Transfer-Encoding") is not None):
            return self.reply(415)
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,3}", lengths[0]):
            return self.reply(400)
        length = int(lengths[0])
        if not 1 <= length <= 256:
            return self.reply(413)
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, OSError, RecursionError):
            return self.reply(400)
        if not isinstance(body, dict) or set(body) != {"claimCode"}:
            return self.reply(400)
        claim = body["claimCode"]
        if not isinstance(claim, str) or not CLAIM.fullmatch(claim):
            return self.reply(400)
        status, deadline_at_ms = site.start(claim)
        if status != 202:
            return self.reply(status)
        return self.reply(202, {"deadlineAtMs": deadline_at_ms, "serverNowMs": time.time_ns() // 1_000_000,
                                "startedAtMs": site.started_at_ms})


class DemoServer(HTTPServer):
    def handle_error(self, _request, _client_address):
        # No exception/request dumps, including malformed local requests.
        print("demo request interrupted", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--port", type=int, default=18477)
    args = parser.parse_args()
    with DemoServer(("127.0.0.1", args.port), StartHandler) as server:
        server.site = WaitSite(args.origin)
        print("browser wait demo ready", flush=True)
        server.serve_forever()
