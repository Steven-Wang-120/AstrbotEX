"""Check perception views against a temporary signed-in EX Dashboard."""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from astrbot_ex.core.api_server import build_server


def verify(server):
    url = f"http://127.0.0.1:{server.server_port}"
    path = "/api/v1/ex/worldstate/"
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        assert page.request.get(url + path + "views").status == 401
        assert page.request.post(url + path + "save", data={}).status == 401
        page.goto(url + "/#/worldstate")
        page.locator("#username").fill("fixture")
        page.locator("#password").fill("FixtureOnly123")
        page.locator("#confirmPassword").fill("FixtureOnly123")
        page.locator("#submit").click()
        expect(page.locator("#page-worldstate")).to_be_visible()
        expect(page.locator("#logoutButton")).to_be_visible()
        expect(page.locator("#wsViews")).to_have_text("尚无订阅")
        page.locator("#wsNew").click()
        page.locator("#wsName").fill("室内温度")
        page.locator("#wsSource").select_option(value="ex:sample:sample.state")
        page.locator('#wsFields input[value="temperature"]').check()
        page.locator('#wsConsumers input[value="plugin:sample"]').check()
        page.locator("#wsTTL").fill("60")
        page.locator("#wsSave").click()
        expect(page.locator("#wsNotice")).to_have_text("订阅已保存")
        server.worldstate.bus.publish_payload("sample.state", source="sample", timestamp=time.time(),
                                              seq=1, payload={"temperature": 23, "ignored": 100})
        page.locator("#wsPreview").click()
        expect(page.locator("#wsResult")).to_contain_text("temperature：23")
        expect(page.locator("#wsResult")).not_to_contain_text("ignored")
        page.locator('[data-page="core"]').click()
        page.locator('[data-page="worldstate"]').click()
        expect(page.locator("#wsName")).to_have_value("室内温度")
        page.reload()
        expect(page.locator("#wsName")).to_have_value("室内温度")
        expect(page.locator('#wsConsumers input[value="plugin:sample"]')).to_be_checked()
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#wsDelete").click()
        expect(page.locator("#wsViews")).to_have_text("尚无订阅")
        page.locator("#logoutButton").click()
        expect(page.locator("#username")).to_be_visible()
        assert page.request.get(url + path + "catalog").status == 401
        assert not errors, errors
        browser.close()


def main():
    with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"ASTRBOTEX_DATA_DIR": root}):
        plugin = Path(root) / "plugins/perception/sample"
        plugin.mkdir(parents=True)
        manifest = dict(id="sample", name="Source 1", entry="main.py", version="1",
                        provides=["telemetry_provider"],
                        publishes=[dict(topic="sample.state", fields=["temperature"])])
        (plugin / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        (plugin / "main.py").write_text("class Plugin: pass\n", encoding="utf-8")
        server = build_server("127.0.0.1", 0, 20)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            verify(server)
            print("Dashboard session, unlabelled plugin, save, preview, reload and delete passed")
        finally:
            server.shutdown()
            thread.join(3)
            server.server_close()


if __name__ == "__main__":
    main()
