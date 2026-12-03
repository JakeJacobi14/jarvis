"""Tests for the control panel's auth, hardening and health surface.

Run from this directory:  .venv/bin/python -m unittest -v test_server.py

The real HTTP server is started on an ephemeral loopback port (no MQTT broker
needed), so these exercise the actual request path rather than mocks.
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

TEST_PIN = "4821"
_tmp = tempfile.mkdtemp(prefix="jarvis-control-test-")
os.environ.update(
    {
        "JARVIS_CONTROL_PIN": TEST_PIN,
        "JARVIS_CONTROL_TLS": "0",
        "JARVIS_CONTROL_HOST": "127.0.0.1",
        "JARVIS_LOG_DIR": _tmp,
        "JARVIS_LOG_LEVEL": "ERROR",
    }
)

import server  # noqa: E402
from security import LoginThrottle, SessionStore, same_origin  # noqa: E402


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class SessionStoreTest(unittest.TestCase):
    def test_tokens_expire_and_revoke(self):
        clock = FakeClock()
        store = SessionStore(ttl_sec=60, clock=clock)
        token = store.create("1.2.3.4")
        self.assertTrue(store.valid(token))
        self.assertNotEqual(token, TEST_PIN)
        clock.now += 61
        self.assertFalse(store.valid(token))
        token2 = store.create("1.2.3.4")
        store.revoke(token2)
        self.assertFalse(store.valid(token2))
        self.assertFalse(store.valid(None))
        self.assertFalse(store.valid("forged"))


class LoginThrottleTest(unittest.TestCase):
    def test_lockout_escalates_and_resets_on_success(self):
        clock = FakeClock()
        t = LoginThrottle(free_attempts=3, base_lockout_sec=10, max_lockout_sec=25, clock=clock)
        for _ in range(2):
            self.assertEqual(t.record_failure("a"), 0)
        self.assertEqual(t.record_failure("a"), 10)
        self.assertGreater(t.retry_after("a"), 0)
        self.assertEqual(t.retry_after("b"), 0, "lockout is per client")
        self.assertEqual(t.record_failure("a"), 20)
        self.assertEqual(t.record_failure("a"), 25, "capped at max")
        t.record_success("a")
        self.assertEqual(t.retry_after("a"), 0)


class SameOriginTest(unittest.TestCase):
    def test_origin_rules(self):
        self.assertTrue(same_origin("https://10.0.0.5:8740", None, "10.0.0.5:8740"))
        self.assertFalse(same_origin("https://evil.example", None, "10.0.0.5:8740"))
        self.assertFalse(same_origin("null", None, "10.0.0.5:8740"))
        self.assertTrue(same_origin(None, "https://10.0.0.5:8740/avatar", "10.0.0.5:8740"))
        self.assertTrue(same_origin(None, None, "10.0.0.5:8740"), "non-browser client")


class ExposureTest(unittest.TestCase):
    def test_refuses_open_panel_on_lan(self):
        saved = (server.PIN, server.HOST, server.ALLOW_OPEN)
        try:
            server.PIN, server.HOST, server.ALLOW_OPEN = "", "0.0.0.0", False
            self.assertIsNotNone(server.check_exposure())
            server.ALLOW_OPEN = True
            self.assertIsNone(server.check_exposure())
            server.ALLOW_OPEN, server.HOST = False, "127.0.0.1"
            self.assertIsNone(server.check_exposure())
            server.PIN, server.HOST = "1", "0.0.0.0"
            self.assertIsNone(server.check_exposure())
        finally:
            server.PIN, server.HOST, server.ALLOW_OPEN = saved


class _LiveServer(unittest.TestCase):
    ssl_ctx = None

    @classmethod
    def setUpClass(cls):
        cls.httpd = server.Server(("127.0.0.1", 0), server.Handler, ssl_ctx=cls.ssl_ctx)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        server.throttle = LoginThrottle()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = {"Host": f"127.0.0.1:{self.port}", **(headers or {})}
        payload = json.dumps(body).encode() if isinstance(body, dict) else body
        if payload is not None:
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            data = {}
        return resp, data

    def login(self):
        resp, _ = self.request("POST", "/api/login", {"pin": TEST_PIN})
        self.assertEqual(resp.status, 200)
        cookie = resp.getheader("Set-Cookie")
        return cookie.split(";", 1)[0], cookie


class HttpApiTest(_LiveServer):
    def test_security_headers_on_every_response(self):
        resp, _ = self.request("GET", "/api/status")
        for name in ("Content-Security-Policy", "X-Content-Type-Options", "X-Frame-Options"):
            self.assertIsNotNone(resp.getheader(name), name)

    def test_protected_routes_require_auth(self):
        for path in ("/api/transcript", "/api/health", "/api/audit", "/api/logs"):
            resp, _ = self.request("GET", path)
            self.assertEqual(resp.status, 401, path)
        resp, _ = self.request("POST", "/api/stop", {})
        self.assertEqual(resp.status, 401)

    def test_public_routes(self):
        resp, data = self.request("GET", "/healthz")
        self.assertEqual(resp.status, 200)
        self.assertTrue(data["ok"])
        resp, data = self.request("GET", "/api/status")
        self.assertEqual(resp.status, 200)
        self.assertEqual(data["auth"], "pin")

    def test_session_cookie_never_contains_pin(self):
        pair, raw = self.login()
        self.assertNotIn(TEST_PIN, pair)
        self.assertIn("HttpOnly", raw)
        self.assertIn("SameSite=Strict", raw)
        resp, data = self.request("GET", "/api/health", headers={"Cookie": pair})
        self.assertEqual(resp.status, 200)
        self.assertIn("mqtt", data)
        self.assertIn("latency_ms", data["http"])

    def test_old_pin_cookie_is_not_accepted(self):
        resp, _ = self.request("GET", "/api/transcript", headers={"Cookie": f"jarvis_auth={TEST_PIN}"})
        self.assertEqual(resp.status, 401)

    def test_header_auth_for_scripts(self):
        resp, _ = self.request("GET", "/api/audit", headers={"X-Jarvis-Pin": TEST_PIN})
        self.assertEqual(resp.status, 200)
        resp, _ = self.request("GET", "/api/audit", headers={"X-Jarvis-Pin": "0000"})
        self.assertEqual(resp.status, 401)

    def test_logout_revokes_session(self):
        pair, _ = self.login()
        self.request("POST", "/api/logout", {}, headers={"Cookie": pair})
        resp, _ = self.request("GET", "/api/audit", headers={"Cookie": pair})
        self.assertEqual(resp.status, 401)

    def test_brute_force_is_throttled_and_audited(self):
        for _ in range(5):
            resp, _ = self.request("POST", "/api/login", {"pin": "0000"})
            self.assertEqual(resp.status, 401)
        resp, _ = self.request("POST", "/api/login", {"pin": TEST_PIN})
        self.assertEqual(resp.status, 429, "correct PIN is refused while locked out")
        self.assertIsNotNone(resp.getheader("Retry-After"))
        events = server.audit.recent(10)
        self.assertTrue(any(e["action"] == "login" and not e["ok"] for e in events))

    def test_cross_origin_post_refused(self):
        pair, _ = self.login()
        resp, _ = self.request(
            "POST", "/api/say", {"text": "hi"},
            headers={"Cookie": pair, "Origin": "https://evil.example"},
        )
        self.assertEqual(resp.status, 403)

    def test_malformed_content_length_does_not_crash(self):
        resp, _ = self.request(
            "POST", "/api/login", b"{}", headers={"Content-Length": "abc"}
        )
        self.assertIn(resp.status, {400, 401})
        resp, _ = self.request("GET", "/healthz")
        self.assertEqual(resp.status, 200)

    def test_path_traversal_rejected(self):
        pair, _ = self.login()
        resp, _ = self.request("GET", "/photos/..%2F..%2F.env", headers={"Cookie": pair})
        self.assertIn(resp.status, {400, 404})

    def test_oversized_command_rejected(self):
        pair, _ = self.login()
        resp, _ = self.request("POST", "/api/say", {"text": "x" * 5000}, headers={"Cookie": pair})
        self.assertEqual(resp.status, 400)


def _make_tls_ctx() -> ssl.SSLContext | None:
    if not shutil.which("openssl"):
        return None
    d = Path(_tmp)
    cert, key = d / "cert.pem", d / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=test"],
        check=True, capture_output=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    return ctx


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class TlsAcceptLoopTest(_LiveServer):
    ssl_ctx = _make_tls_ctx()

    def test_idle_client_does_not_block_other_clients(self):
        # Regression: the TLS sniff used to run on the accept thread, so a
        # client that connected and sent nothing hung the whole server.
        idle = socket.create_connection(("127.0.0.1", self.port))
        try:
            time.sleep(0.2)
            client_ctx = ssl.create_default_context()
            client_ctx.check_hostname = False
            client_ctx.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=3,
                                               context=client_ctx)
            started = time.monotonic()
            conn.request("GET", "/healthz")
            self.assertEqual(conn.getresponse().status, 200)
            self.assertLess(time.monotonic() - started, 2.0)
            conn.close()
        finally:
            idle.close()


if __name__ == "__main__":
    unittest.main()
