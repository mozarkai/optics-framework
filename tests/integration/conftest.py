import socket
import subprocess
import time

import pytest


@pytest.fixture
def servers(monkeypatch):
    """The Appium server of PH1 and of PH2."""
    appium_webdriver = pytest.importorskip("appium.webdriver")
    from tests.units.fake_appium import AppiumServer

    servers = {name: AppiumServer() for name in ("PH1", "PH2")}

    def remote(server_url, options=None, **rest):
        return servers[options.to_capabilities()["appium:udid"]].remote(server_url, options=options, **rest)
    monkeypatch.setattr(appium_webdriver, "Remote", remote)
    return servers


@pytest.fixture(scope="module")
def server_url():
    """The URL of a local chromedriver WebDriver server, for the module's Selenium sessions."""
    selenium_manager = pytest.importorskip("selenium.webdriver.common.selenium_manager")
    try:
        chromedriver = selenium_manager.SeleniumManager().binary_paths(["--browser", "chrome", "--offline"])["driver_path"]
    except Exception as e:
        pytest.skip(f"chromedriver is not installed: {e}")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [chromedriver, f"--port={port}", "--url-base=/wd/hub"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(50):
            with socket.socket() as ready:
                if ready.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        yield f"http://127.0.0.1:{port}/wd/hub"
    finally:
        server.kill()
        server.wait()
