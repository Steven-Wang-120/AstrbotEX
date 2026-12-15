"""Single administrator and revocable Dashboard sessions."""
from __future__ import annotations

import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from .decision.config import ManagementError


COOKIE = "astrex_session"
LIFETIME = 30 * 24 * 60 * 60
ITERATIONS = 600_000
AUTH_PREFIX = "/api/auth/"


def _password_hash(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)


def _session_key(value: str) -> bytes:
    return hashlib.sha256(value.encode("ascii")).digest()


class DashboardAuth:
    """Keep only a salted password hash and hashes of random session IDs on disk."""

    def __init__(self, directory: Path):
        path = directory / "dashboard.sqlite3"
        if path.is_symlink():
            raise ManagementError("unsafe_secret_path", 500)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        self._lock = threading.Lock()
        self._closed = False
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS admin (
                id INTEGER PRIMARY KEY CHECK(id=1), username TEXT NOT NULL,
                salt BLOB NOT NULL, password_hash BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                digest BLOB PRIMARY KEY, expires REAL NOT NULL
            );
        """)
        self._failures = {}
        self._workers = threading.BoundedSemaphore(2)

    def close(self):
        with self._lock:
            self._closed = True
            self._db.close()

    @property
    def setup_required(self):
        with self._lock:
            return self._db.execute("SELECT 1 FROM admin").fetchone() is None

    @staticmethod
    def session_key(headers):
        cookies = SimpleCookie()
        try:
            cookies.load(headers.get("Cookie", ""))
        except CookieError:
            return None
        item = cookies.get(COOKIE)
        if item and re.fullmatch(r"[a-f0-9]{64}", item.value):
            return _session_key(item.value)
        return None

    def valid(self, key):
        if key is None:
            return False
        with self._lock:
            if self._closed:
                return False
            row = self._db.execute("SELECT expires FROM sessions WHERE digest=?", (key,)).fetchone()
            return row is not None and row[0] > time.time()

    def _authenticate(self, body, setup, peer, previous):
        username, password = body.get("username"), body.get("password")
        if (not isinstance(username, str) or not 1 <= len(username.strip()) <= 64
                or not username.strip().isprintable() or not isinstance(password, str)
                or not 1 <= len(password) <= 256):
            raise ManagementError("invalid_account", 400)
        username = username.strip()
        # Reject lone UTF-16 surrogates before any DB operation.
        try:
            password.encode()
        except UnicodeError:
            raise ManagementError("invalid_account", 400) from None
        with self._lock:
            account = self._db.execute("SELECT username, salt, password_hash FROM admin").fetchone()
            now = time.monotonic()
            self._failures = {ip: v for ip, v in self._failures.items() if v[1] > now}
            attempts, until = self._failures.get(peer, (0, now + 60))
            if attempts >= 8:
                raise ManagementError("too_many_attempts", 429)
        if setup:
            if account is not None:
                raise ManagementError("already_configured", 409)
            if password != body.get("confirm_password"):
                raise ManagementError("password_mismatch", 400)
            if len(password) < 8 or not all(re.search(pattern, password) for pattern in ("[A-Z]", "[a-z]", r"\d")):
                raise ManagementError("weak_password", 400)
            salt = secrets.token_bytes(16)
            digest = _password_hash(password, salt)
        else:
            if account is None:
                raise ManagementError("setup_required", 409)
            digest = _password_hash(password, account[1])
            if not hmac.compare_digest(digest, account[2]) or username != account[0]:
                with self._lock:
                    count, deadline = self._failures.get(peer, (0, until))
                    self._failures[peer] = (count + 1, deadline)
                raise ManagementError("invalid_login", 401)

        token = secrets.token_hex(32)
        with self._lock, self._db:
            if setup:
                # The singleton constraint also serializes simultaneous first visits.
                try:
                    self._db.execute("INSERT INTO admin VALUES(1, ?, ?, ?)", (username, salt, digest))
                except sqlite3.IntegrityError:
                    raise ManagementError("already_configured", 409) from None
            self._failures.pop(peer, None)
            now = time.time()
            self._db.execute("DELETE FROM sessions WHERE expires <= ? OR digest = ?", (now, previous))
            self._db.execute("INSERT INTO sessions VALUES (?, ?)", (_session_key(token), now + LIFETIME))
        return token

    def handle(self, handler, read_body):
        path = handler._path()
        key = self.session_key(handler.headers)
        if handler.command == "GET" and path == AUTH_PREFIX + "status":
            handler._send_json({"ok": True, "setup_required": self.setup_required,
                                "authenticated": self.valid(key)})
            return
        if handler.command != "POST" or path.removeprefix(AUTH_PREFIX) not in {"setup", "login", "logout"}:
            handler._send_json({"ok": False, "code": "not_found"}, 404)
            return
        try:
            body = read_body(handler)
            if path == AUTH_PREFIX + "logout":
                with self._lock, self._db:
                    self._db.execute("DELETE FROM sessions WHERE digest=?", (key,))
                token = ""
            else:
                if not self._workers.acquire(blocking=False):
                    raise ManagementError("too_many_attempts", 429)
                try:
                    token = self._authenticate(body, path == AUTH_PREFIX + "setup",
                                               handler.client_address[0], key)
                finally:
                    self._workers.release()
        except ManagementError as exc:
            handler._send_json({"ok": False, "code": exc.code}, exc.status)
            return
        except sqlite3.Error:
            handler._send_json({"ok": False, "code": "auth_unavailable"}, 503)
            return
        if key is not None:
            handler.server.close_session_streams(key)
        cookie = f"{COOKIE}={token}; Path=/; Max-Age={LIFETIME if token else 0}; HttpOnly; SameSite=Strict"
        handler._send_json({"ok": True}, cookie=cookie)
