"""In-memory website wait demo. Only the public external-waits API is used."""

import argparse
import base64
import binascii
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import json
import re
import secrets
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


START_PATH = "/_dev/browser-test/backend-wait"
INSTANCE_PATH = "/_dev/browser-test/backend-wait-instance"
EXTERNAL_PATH = "/api/external-waits"
DURATION = 100
CAPACITY = 4
CLAIM = re.compile(r"fxc_[A-Za-z0-9_-]{40,64}")
TOKEN = re.compile(r"fxw_[A-Za-z0-9_-]{40,64}")
WAIT_ID = re.compile(r"xw_[a-f0-9]{32}")
SEAL_PUBKEY = re.compile(r"[A-Za-z0-9_-]{43}")

HPKE_VERSION = 1
HPKE_ALG = "HPKE-X25519-HKDF-SHA256-AES256GCM"
HPKE_INFO = b"flops:external-wait:completion-notification:v1"
_SUITE_ID_KEM = b"KEM" + struct.pack(">H", 0x0020)
_SUITE_ID_HPKE = b"HPKE" + struct.pack(">HHH", 0x0020, 0x0001, 0x0002)


def _b64url_encode(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode_32(value):
    if not isinstance(value, str) or not SEAL_PUBKEY.fullmatch(value):
        return None
    try:
        raw = base64.urlsafe_b64decode((value + "=").encode("ascii"))
    except (ValueError, binascii.Error):
        return None
    if len(raw) != 32 or not any(raw) or _b64url_encode(raw) != value:
        return None
    return raw


def _canonical_json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _hkdf_extract(salt, ikm):
    return hmac.digest(salt if salt else (b"\x00" * 32), ikm, "sha256")


def _hkdf_expand(prk, info, length):
    out = bytearray()
    t = b""
    counter = 1
    while len(out) < length:
        t = hmac.digest(prk, t + info + bytes((counter,)), "sha256")
        out.extend(t)
        counter += 1
    return bytes(out[:length])


def _labeled_extract(suite_id, salt, label, ikm):
    return _hkdf_extract(salt, b"HPKE-v1" + suite_id + label + ikm)


def _labeled_expand(suite_id, prk, label, info, length):
    return _hkdf_expand(prk, struct.pack(">H", length) + b"HPKE-v1" + suite_id + label + info, length)


def seal_completion_notification(*, pubkey_b64url, wait_id, origin, completion_id, outcome, result_ref, notification):
    pk_r = _b64url_decode_32(pubkey_b64url)
    if pk_r is None:
        raise ValueError("invalid recipient pubkey")
    sk_e = X25519PrivateKey.generate()
    enc = sk_e.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    dh = sk_e.exchange(X25519PublicKey.from_public_bytes(pk_r))
    if len(dh) != 32 or not any(dh):
        raise ValueError("low-order x25519 point")
    eae_prk = _labeled_extract(_SUITE_ID_KEM, b"", b"eae_prk", dh)
    shared_secret = _labeled_expand(_SUITE_ID_KEM, eae_prk, b"shared_secret", enc + pk_r, 32)
    psk_id_hash = _labeled_extract(_SUITE_ID_HPKE, b"", b"psk_id_hash", b"")
    info_hash = _labeled_extract(_SUITE_ID_HPKE, b"", b"info_hash", HPKE_INFO)
    ks_context = b"\x00" + psk_id_hash + info_hash
    secret = _labeled_extract(_SUITE_ID_HPKE, shared_secret, b"secret", b"")
    key = _labeled_expand(_SUITE_ID_HPKE, secret, b"key", ks_context, 32)
    nonce = _labeled_expand(_SUITE_ID_HPKE, secret, b"base_nonce", ks_context, 12)
    aad = _canonical_json_bytes({
        "v": HPKE_VERSION,
        "alg": HPKE_ALG,
        "wait_id": wait_id,
        "phase": "terminal",
        "origin": origin,
        "completion_id": completion_id,
        "outcome": outcome,
        "result_ref": result_ref,
    })
    plaintext = _canonical_json_bytes({
        "v": HPKE_VERSION,
        "wait_id": wait_id,
        "phase": "terminal",
        "origin": origin,
        "completion_id": completion_id,
        "outcome": outcome,
        "result_ref": result_ref,
        "notification": notification,
    })
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    return {
        "v": HPKE_VERSION,
        "alg": HPKE_ALG,
        "enc": _b64url_encode(enc),
        "ciphertext": _b64url_encode(ct),
    }


def _validated_seal(raw, *, wait_id, origin, expected_pubkey=None):
    """Validate register's notification_seal; fail closed on any downgrade or pubkey mismatch."""
    if raw is None:
        if expected_pubkey is not None:
            return None, True  # browser expected encryption, server omitted seal -> never fall back to plaintext
        return None, False
    if not isinstance(raw, dict):
        return None, True
    pubkey = raw.get("pubkey")
    if (raw.get("v") != HPKE_VERSION or type(raw.get("v")) is not int
            or raw.get("alg") != HPKE_ALG
            or raw.get("wait_id") != wait_id
            or raw.get("phase") != "terminal"
            or raw.get("origin") != origin
            or _b64url_decode_32(pubkey) is None):
        return None, True
    if expected_pubkey is not None and not hmac.compare_digest(pubkey, expected_pubkey):
        return None, True
    return pubkey, False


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

    def start(self, claim, expected_seal_pubkey=None):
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

            seal_pubkey, seal_blocked = _validated_seal(
                result.get("notification_seal"),
                wait_id=wait_id,
                origin=self.origin,
                expected_pubkey=expected_seal_pubkey,
            )
            interval = max(lease / 2, minimum + 0.25)
            client_finish = result.get("finish_requested") is not None
            started_mono = time.monotonic()
            deadline = started_mono + DURATION
            deadline_at_ms = time.time_ns() // 1_000_000 + round(DURATION * 1000)
            with self.lock:
                self.active[fingerprint] = deadline_at_ms
            threading.Thread(
                target=self.run,
                args=(fingerprint, wait_id, token, interval, client_finish, started_mono, deadline,
                      seal_pubkey, seal_blocked),
                daemon=True,
            ).start()
            launched = True
            return 202, deadline_at_ms
        finally:
            if not launched:
                self.release(fingerprint)

    def release(self, fingerprint):
        with self.lock:
            del self.active[fingerprint]

    def _build_completion_payload(self, *, wait_id, early_finish, elapsed_seconds, seal_pubkey, seal_blocked):
        finished_utc = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
        run_tag = wait_id[-6:]
        elapsed_display = max(1, round(elapsed_seconds))
        if early_finish:
            completion_id = f"browser-wait-demo-early-{run_tag}"
            result_ref = f"demo-early-{run_tag}"
            notification = {
                "title": "演示报表已提前生成",
                "subtitle": f"后台于 {finished_utc} 按提前结束完成（用时 {elapsed_display} 秒）",
                "agentText": (
                    f"站点后台任务 {run_tag} 于 {finished_utc} 按提前结束指令完成，"
                    f"实际运行 {elapsed_display} 秒，共生成 3 行演示数据（不含真实订单）。"
                ),
                "url": f"{self.origin}/_dev/browser-test/target.html?visit=backend&mode=early&ref={result_ref}",
            }
        else:
            completion_id = f"browser-wait-demo-natural-{run_tag}"
            result_ref = f"demo-natural-{run_tag}"
            notification = {
                "title": "演示报表已自然完成",
                "subtitle": f"后台于 {finished_utc} 跑满 {elapsed_display} 秒自动完成",
                "agentText": (
                    f"站点后台任务 {run_tag} 于 {finished_utc} 自然倒计时完成，"
                    f"实际运行 {elapsed_display} 秒，共生成 3 行演示数据（不含真实订单）。"
                ),
                "url": f"{self.origin}/_dev/browser-test/target.html?visit=backend&mode=natural&ref={result_ref}",
            }
        payload = {
            "completion_id": completion_id,
            "outcome": "succeeded",
            "result": {"ref": result_ref},
        }
        if seal_pubkey is not None and not seal_blocked:
            payload["notification_sealed"] = seal_completion_notification(
                pubkey_b64url=seal_pubkey,
                wait_id=wait_id,
                origin=self.origin,
                completion_id=completion_id,
                outcome="succeeded",
                result_ref=result_ref,
                notification=notification,
            )
        elif not seal_blocked:
            payload["notification"] = notification
        return payload

    def run(self, fingerprint, wait_id, token, interval, client_finish, started_mono, deadline,
            seal_pubkey=None, seal_blocked=False):
        try:
            print("demo registered", flush=True)
            next_heartbeat = time.monotonic() + interval
            next_check = time.monotonic() + 2 if client_finish else deadline
            early_finish = False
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
                        early_finish = True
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

            completion_payload = self._build_completion_payload(
                wait_id=wait_id,
                early_finish=early_finish,
                elapsed_seconds=max(0.0, time.monotonic() - started_mono),
                seal_pubkey=seal_pubkey,
                seal_blocked=seal_blocked,
            )
            status, _ = self.request(f"/{wait_id}/complete", completion_payload, token)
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
        if not isinstance(body, dict) or not set(body) in ({"claimCode"}, {"claimCode", "sealPubkey"}):
            return self.reply(400)
        claim = body["claimCode"]
        if not isinstance(claim, str) or not CLAIM.fullmatch(claim):
            return self.reply(400)
        seal_pubkey = body.get("sealPubkey")
        if seal_pubkey is not None and _b64url_decode_32(seal_pubkey) is None:
            return self.reply(400)
        status, deadline_at_ms = site.start(claim, expected_seal_pubkey=seal_pubkey)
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
