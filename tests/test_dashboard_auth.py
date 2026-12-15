"""End-to-end authentication against isolated AstrEX HTTP servers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from astrbot_ex.core.api_server import build_server
from astrbot_ex.core.dashboard_auth import LIFETIME
from astrbot_ex.core.decision.management import ManagementSettings
from scripts.dashboard_login import login_opener

ACCOUNT = {"username": "测试管理员", "password": "Moonlight2026"}
SETUP = {**ACCOUNT, "confirm_password": ACCOUNT["password"]}
REMOTE = "http://192.0.2.1:8765"


@contextmanager
def running(root):
    with patch.dict(os.environ, {"ASTRBOTEX_DATA_DIR": root}):
        server = build_server("127.0.0.1", 0, 20, management_settings=ManagementSettings(public_origin=REMOTE))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        yield url
    finally:
        server.shutdown()
        thread.join(3)
        server.server_close()


def request(url, path, data=None, cookie=None, **headers):
    if cookie:
        headers["Cookie"] = cookie
    headers.setdefault("Content-Type", "application/json")
    req = Request(url + path, data=json.dumps(data).encode() if data is not None else None, headers=headers)
    try:
        response = build_opener(ProxyHandler({})).open(req, timeout=5)
    except HTTPError as exc:
        response = exc
    with response:
        body = response.read().decode()
        if response.headers.get_content_type() == "application/json":
            body = json.loads(body)
        return response.status, body, response.headers


class DashboardAuthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def test_initial_page_singleton_setup_and_logout(self):
        with running(self.root) as url:
            for path in ("/", "/index.html", "/dashboard/index.html", "/login"):
                code, html, headers = request(url, path)
                self.assertEqual(code, 200)
                self.assertIn('id="authForm"', html)
                self.assertNotIn("app-shell", html)
                self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertTrue(request(url, "/api/auth/status")[1]["setup_required"])
            self.assertEqual(request(url, "/api/auth/login", ACCOUNT)[0], 409)
            for password in ("Short1", "lowercase123", "UPPERCASE123", "NoDigitsHere"):
                code, result, _ = request(url, "/api/auth/setup", dict(SETUP, password=password, confirm_password=password))
                self.assertEqual((code, result["code"]), (400, "weak_password"))
            for data in (ACCOUNT, dict(SETUP, confirm_password="mismatch")):
                self.assertEqual(request(url, "/api/auth/setup", data)[1]["code"], "password_mismatch")
            self.assertEqual(request(url, "/api/auth/setup", SETUP, Origin="http://other.test")[0], 403)
            self.assertEqual(request(url, "/api/auth/setup", SETUP, **{"Content-Type": "text/plain"})[0], 400)
            code, result, headers = request(url, "/api/auth/setup", SETUP, Host=REMOTE[7:], Origin=REMOTE)
            self.assertEqual((code, result), (200, {"ok": True}))
            for flag in ("HttpOnly", "SameSite=Strict", "Max-Age=2592000", "Path=/"):
                self.assertIn(flag, headers["Set-Cookie"])
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            status = request(url, "/api/auth/status", cookie=cookie)[1]
            self.assertEqual(status, {"ok": True, "authenticated": True, "setup_required": False})
            self.assertIn("app-shell", request(url, "/", cookie=cookie)[1])
            self.assertEqual(request(url, "/api/auth/setup", SETUP, cookie)[0], 409)
            self.assertEqual(request(url, "/api/status", cookie=cookie)[0], 200)
            self.assertEqual(request(url, "/api/auth/logout", {}, cookie, Origin="null")[0], 403)
            self.assertIn("Max-Age=0", request(url, "/api/auth/logout", {}, cookie)[2]["Set-Cookie"])
            self.assertEqual(request(url, "/api/status", cookie=cookie)[0], 401)
            self.assertFalse((Path(self.root) / "secrets/admin.token").exists())
            path = Path(self.root) / "secrets/dashboard.sqlite3"
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            for value in (ACCOUNT["password"], cookie.split("=")[1]):
                self.assertNotIn(value.encode(), path.read_bytes())

    def test_session_survives_restart_expires_and_legacy_token_is_ignored(self):
        directory = Path(self.root) / "secrets"
        directory.mkdir()
        old = "retired-test-credential-" * 3
        (directory / "admin.token").write_text(old)
        with running(self.root) as url:
            self.assertEqual(request(url, "/api/status", Authorization="Bearer " + old)[0], 401)
            cookie = request(url, "/api/auth/setup", SETUP)[2]["Set-Cookie"].split(";", 1)[0]
        with running(self.root) as url:
            self.assertEqual(request(url, "/api/status", cookie=cookie)[0], 200)
            self.assertEqual(request(url, "/api/auth/setup", SETUP)[0], 409)
            for change in ({"username": "incorrect"}, {"password": "WrongPass123"}):
                self.assertEqual(request(url, "/api/auth/login", {**ACCOUNT, **change})[0], 401)
            with patch("astrbot_ex.core.dashboard_auth.time.time", return_value=time.time() + LIFETIME + 1):
                self.assertEqual(request(url, "/api/status", cookie=cookie)[0], 401)
            client = login_opener(url, **ACCOUNT)
            with client.open(url + "/api/status", timeout=5) as response:
                self.assertEqual(response.status, 200)
            self.assertEqual((directory / "admin.token").read_text(), old)

    def test_logout_revokes_only_this_browser_and_closes_live_events(self):
        with running(self.root) as url:
            cookie = request(url, "/api/auth/setup", SETUP)[2]["Set-Cookie"].split(";", 1)[0]
            other = request(url, "/api/auth/login", ACCOUNT)[2]["Set-Cookie"].split(";", 1)[0]
            self.assertNotEqual(cookie, other)
            req = Request(url + "/api/events", headers={"Cookie": cookie})
            with build_opener(ProxyHandler({})).open(req, timeout=3) as events:
                self.assertEqual(events.status, 200)
                self.assertEqual(request(url, "/api/auth/logout", {}, cookie)[0], 200)
                # Even an idle subscription must reach EOF within the socket timeout.
                events.read()
            self.assertEqual(request(url, "/api/status", cookie=cookie)[0], 401)
            self.assertEqual(request(url, "/api/status", cookie=other)[0], 200)

    def test_simultaneous_registration_creates_one_admin(self):
        with running(self.root) as url, ThreadPoolExecutor(max_workers=2) as pool:
            accounts = [dict(SETUP, username=name) for name in ("first", "second")]
            results = list(pool.map(lambda body: request(url, "/api/auth/setup", body)[0], accounts))
            self.assertEqual(sorted(results), [200, 409])
            for body, status in zip(accounts, results):
                login = {key: body[key] for key in ("username", "password")}
                self.assertEqual(request(url, "/api/auth/login", login)[0], 200 if status == 200 else 401)

    def test_repeated_failures_have_a_cooldown(self):
        with running(self.root) as url:
            request(url, "/api/auth/setup", SETUP)
            for _ in range(8):
                self.assertEqual(request(url, "/api/auth/login", dict(ACCOUNT, password="wrong"))[0], 401)
            self.assertEqual(request(url, "/api/auth/login", ACCOUNT)[0], 429)
