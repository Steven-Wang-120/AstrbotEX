"""Sign in to an already configured local AstrEX instance for verification."""
from getpass import getpass
from http.cookiejar import CookieJar
import json
from pathlib import Path
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener


def add_login_arguments(parser, *, required=True):
    parser.add_argument("--username", required=required, help="Existing Dashboard administrator")
    parser.add_argument("--password-file", type=Path,
                        help="Read a private UTF-8 password file instead of prompting")


def read_password(path):
    password = path.read_text(encoding="utf-8").rstrip("\r\n") if path else getpass("AstrEX password: ")
    if not password:
        raise ValueError("A password is required")
    return password


def login_opener(url, username, password):
    jar = CookieJar()
    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(jar))
    request = Request(url.rstrip("/") + "/api/auth/login",
                      data=json.dumps({"username": username, "password": password}).encode(),
                      headers={"Content-Type": "application/json"})
    with opener.open(request, timeout=10) as response:
        if not json.load(response).get("ok") or not len(jar):
            raise RuntimeError("Dashboard login failed")
    return opener
