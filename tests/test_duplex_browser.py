"""Optional Node Playwright smoke test on an isolated EX server. Never starts capture."""
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from astrbot_ex.core.api_server import build_server
from tests.dashboard_session import register_admin


@pytest.mark.skipif(not os.getenv("DUPLEX_BROWSER"), reason="set DUPLEX_BROWSER to a Chromium executable")
def test_voice_page(tmp_path, monkeypatch):
    name = "astrbotex_voice_duplex"
    shutil.copytree(Path(__file__).parents[1] / "plugins/special" / name, tmp_path / "plugins/special" / name)
    monkeypatch.setenv("ASTRBOTEX_DATA_DIR", str(tmp_path))
    server = build_server("127.0.0.1", 0, 20)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        server.local_plugins.set_enabled(name, True)
        server.local_plugins.records[name].plugin._report("transcript", {
            "role": "assistant", "source": "task", "text": "任务已完成，全部2个步骤都已核实。"})
        key, value = register_admin(server).split("=", 1)
        url = f"http://127.0.0.1:{server.server_port}"
        code = """
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const browser = await chromium.launch({executablePath: process.env.DUPLEX_BROWSER, headless: true});
  try {
    const context = await browser.newContext({ viewport: {width: 1440, height: 960} });
    const cookie = JSON.parse(process.env.EX_TEST_SESSION);
    await context.addCookies([cookie]);
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    page.setDefaultTimeout(7000);
    await page.goto(cookie.url + "/#/voice", {waitUntil: "domcontentloaded"});
    await page.locator("#voiceDuplexEndpoint").waitFor();
    assert.equal(await page.locator("#voiceLegacySettings").isVisible(), false);
    assert.equal(await page.locator("#voiceDuplexProposal").isVisible(), false);
    assert.equal(await page.locator("#voiceDuplexInterrupt").isDisabled(), true);
    assert.equal(await page.locator("#voiceLiveStart").isDisabled(), true);
    assert.equal(await page.locator("#voiceDuplexMetrics").isVisible(), false);
    await page.locator("#voiceChat .voice-meta").filter({hasText: "任务通知"}).waitFor();
    assert.equal(await page.locator("#voiceChat .voice-msg.ai .voice-bubble").count(), 1);
    if (process.env.DUPLEX_SCREENSHOT) {
      await page.locator(".voice-live-panel").screenshot({path: process.env.DUPLEX_SCREENSHOT});
    }
    await page.locator("#voiceDuplexEndpoint").fill("tcp://localhost:8775");
    const duck = page.locator("#voiceDuplexDuck");
    assert.equal(await duck.inputValue(), "on");
    await duck.selectOption("off");
    await page.locator("#voiceDuplexAec").selectOption("off");
    assert.equal(await duck.isDisabled(), true);
    await page.locator("#voiceLiveSave").click();
    await page.getByText("双工设置已保存").waitFor();
    await page.reload({waitUntil: "domcontentloaded"});
    await page.locator("#voiceDuplexEndpoint").waitFor();
    assert.equal(await page.locator("#voiceDuplexEndpoint").inputValue(), "tcp://localhost:8775");
    assert.equal(await page.locator("#voiceDuplexAec").inputValue(), "off");
    assert.equal(await duck.inputValue(), "off");
    assert.equal(await duck.isDisabled(), true);
    await page.locator("#voiceDuplexAec").selectOption("on");
    assert.equal(await duck.isEnabled(), true);
    await duck.selectOption("on");
    await page.locator("#voiceLiveSave").click();
    await page.getByText("双工设置已保存").waitFor();
    await page.reload({waitUntil: "domcontentloaded"});
    await page.locator("#voiceDuplexEndpoint").waitFor();
    assert.equal(await duck.inputValue(), "on");
    assert.equal(await duck.isEnabled(), true);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        env = {**os.environ, "EX_TEST_SESSION": json.dumps(dict(name=key, value=value, url=url))}
        subprocess.run(["node", "-e", code], timeout=35, check=True, env=env)
        assert not server.voice_dashboard.status(name)["status"]["worker_running"]
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()
