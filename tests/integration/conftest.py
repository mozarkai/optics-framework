"""Fixtures that several integration modules share."""
import socket
import subprocess
import time

import pytest

from tests.integration.network_shop import serve_shop


@pytest.fixture(scope="module")
def server_url():
    """A chromedriver WebDriver server on a free port, for the Selenium journeys."""
    selenium_manager = pytest.importorskip("selenium.webdriver.common.selenium_manager")
    try:
        chromedriver = selenium_manager.SeleniumManager().binary_paths(["--browser", "chrome", "--offline"])["driver_path"]
    except Exception as e:
        pytest.skip(f"chromedriver is not installed: {e}")
    if not chromedriver:
        pytest.skip("chromedriver is not installed")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [chromedriver, f"--port={port}", "--url-base=/wd/hub"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(50):
            if server.poll() is not None:
                pytest.skip(f"chromedriver exited with code {server.returncode} before it opened port {port}")
            with socket.socket() as ready:
                if ready.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        else:
            pytest.skip(f"chromedriver did not open port {port} within 10 s")
        yield f"http://127.0.0.1:{port}/wd/hub"
    finally:
        server.kill()
        server.wait()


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


@pytest.fixture
def shop():
    """The local HTTP shop for the network journeys, fresh for each test."""
    with serve_shop() as url:
        yield url
