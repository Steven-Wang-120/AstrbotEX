"""Use the real first-run endpoint on isolated HTTP test servers."""
import json
from urllib.request import ProxyHandler, Request, build_opener


def register_admin(server):
    password = "FixtureOnly123"
    request = Request(f"http://127.0.0.1:{server.server_port}/api/auth/setup",
                      data=json.dumps({"username": "fixture", "password": password,
                                       "confirm_password": password}).encode(),
                      headers={"Content-Type": "application/json"})
    with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
        return response.headers["Set-Cookie"].split(";", 1)[0]
