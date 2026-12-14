"""Fixtures that several integration modules share."""
import functools
import http.server
import os
import pathlib
import shutil
import socket
import subprocess
import threading
import time
import urllib.request

import pytest

from tests.integration.android_emulator import APPIUM_URL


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
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
    monkeypatch.setattr(appium_webdriver, "Remote", remote)
    return servers


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


@pytest.fixture(scope="module")
def fixture_site():
    """The web fixture pages over http://localhost, an origin a browser trusts with the clipboard as it trusts https."""
    folder = pathlib.Path(__file__).parent / "web_fixture"
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(folder)))
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield f"http://localhost:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture(scope="module")
def emulator():
    """The serial of a booted Android emulator, with an Appium server and adb to reach it, for the emulator journeys."""
    serial = os.environ.get("OPTICS_E2E_EMULATOR")
    if not serial:
        pytest.skip("Set OPTICS_E2E_EMULATOR to a booted emulator's serial, such as emulator-5554")
    try:
        urllib.request.urlopen(f"{APPIUM_URL}/status", timeout=3)  # nosec
    except OSError as e:
        pytest.skip(f"No Appium server at {APPIUM_URL}: {e}")
    if shutil.which("adb") is None:
        pytest.skip("adb is not on PATH")
    return serial
