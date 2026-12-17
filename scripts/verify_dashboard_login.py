"""Run the Dashboard login flow in isolated Chromium against a temporary data directory."""
import argparse
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from astrbot_ex.core.api_server import build_server


def verify(url, output):
    errors, requests = [], []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("request", lambda req: requests.append(req.url))
        page.goto(url + "/#/decision")
        expect(page.locator("#confirmPassword")).to_be_visible()
        assert not any("/api/" in u and "/api/auth/" not in u for u in requests)
        assert not page.locator(".app-shell").count()
        assert not page.locator("#motion").count()
        page.screenshot(path=output / "setup.png")
        moon = page.locator("#moon")
        before = moon.evaluate("el => el.toDataURL()")
        page.wait_for_timeout(450)
        assert before != moon.evaluate("el => el.toDataURL()")
        page.emulate_media(reduced_motion="reduce")
        page.wait_for_timeout(200)
        before = moon.evaluate("el => el.toDataURL()")
        page.wait_for_timeout(350)
        assert before == moon.evaluate("el => el.toDataURL()")
        page.emulate_media(reduced_motion="no-preference")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=output / "setup-mobile.png")
        page.locator("#username").fill("测试管理员")
        page.locator("#password").fill("Example12345")
        page.locator("#confirmPassword").fill("Example1234")
        page.locator("#submit").click()
        expect(page.locator("#authError")).to_contain_text("不一致")
        assert not any(u.endswith("/setup") for u in requests)
        page.locator("#confirmPassword").fill("Example12345")
        page.set_viewport_size({"width": 1440, "height": 900})
        page.locator("#submit").click()
        expect(page.locator("#page-decision")).to_be_visible()
        page.wait_for_function("state.eventSource?.readyState === 1")
        page.reload()
        expect(page.locator("#page-decision")).to_be_visible()
        assert "astrex_session" not in page.evaluate("document.cookie")
        assert context.cookies()[0]["httpOnly"]
        page.locator('[data-page="actions"]').click()
        expect(page.locator("#page-actions")).to_be_visible()
        page.locator('[data-page="core"]').click()
        expect(page.locator("#page-core")).to_be_visible()
        page.screenshot(path=output / "dashboard.png")
        page.locator("#logoutButton").click()
        expect(page.locator("#username")).to_be_visible()
        expect(page.locator("#confirmation")).to_be_hidden()
        assert context.request.get(url + "/api/status").status == 401
        page.screenshot(path=output / "login.png")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=output / "login-mobile.png")
        page.locator("#username").fill("测试管理员")
        page.locator("#password").fill("WrongPassword123")
        page.locator("#password").press("Enter")
        expect(page.locator("#authError")).to_contain_text("用户名或密码错误")
        page.locator("#password").fill("Example12345")
        page.locator("#password").press("Enter")
        expect(page.locator("#logoutButton")).to_be_in_viewport()
        context.clear_cookies()
        expect(page.locator("#username")).to_be_visible(timeout=8000)
        assert not errors, errors
        browser.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    output = parser.parse_args().output
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"ASTRBOTEX_DATA_DIR": root}):
        server = build_server("127.0.0.1", 0, 20)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            verify(f"http://127.0.0.1:{server.server_port}", output)
            print("Login and session checks passed")
        finally:
            server.shutdown()
            thread.join(3)
            server.server_close()


if __name__ == "__main__":
    main()
