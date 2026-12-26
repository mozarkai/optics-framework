"""Fixtures that several integration modules share."""
import asyncio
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
from contextlib import contextmanager

import pytest

from tests.integration.android_emulator import APPIUM_URL
from tests.integration.network_shop import serve_shop

# Each browser's capabilities for a headless window. geckodriver gets Firefox's headless switch from
# MOZ_HEADLESS in its environment instead.
WEBDRIVER_BROWSERS = {
    "chrome": {"browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]}},
    "edge": {"browserName": "MicrosoftEdge", "ms:edgeOptions": {"args": ["--headless=new"]}},
    "firefox": {"browserName": "firefox"},
}
# The browsers the Selenium network journeys run on, as OPTICS_TEST_PLAYWRIGHT_ENGINES picks Playwright's.
SELENIUM_BROWSERS = os.environ.get("OPTICS_TEST_SELENIUM_BROWSERS", "chrome").split(",")


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def _webdriver_server(browser):
    """The WebDriver server of ``browser`` (a Selenium Manager name) on a free port, or a skip when it is not installed."""
    selenium_manager = pytest.importorskip("selenium.webdriver.common.selenium_manager")
    try:
        found = selenium_manager.SeleniumManager().binary_paths(["--browser", browser, "--offline"])
    except Exception as e:
        pytest.skip(f"The {browser} WebDriver server is not installed: {e}")
    if not found.get("driver_path"):
        pytest.skip(f"The {browser} WebDriver server is not installed")
    port = _free_port()
    if browser == "firefox":
        # geckodriver serves at the root, opens its own BiDi port and finds a Firefox Selenium Manager downloaded only through --binary.
        command = [found["driver_path"], f"--port={port}", f"--websocket-port={_free_port()}"]
        if found.get("browser_path"):
            command.append(f"--binary={found['browser_path']}")
        url = f"http://127.0.0.1:{port}"
    else:
        command = [found["driver_path"], f"--port={port}", "--url-base=/wd/hub"]
        url = f"http://127.0.0.1:{port}/wd/hub"
    server = subprocess.Popen(
        command, env={**os.environ, "MOZ_HEADLESS": "1"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(50):
            if server.poll() is not None:
                pytest.skip(f"The {browser} WebDriver server exited with code {server.returncode} before it opened port {port}")
            with socket.socket() as ready:
                if ready.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.2)
        else:
            pytest.skip(f"The {browser} WebDriver server did not open port {port} within 10 s")
        yield url
    finally:
        server.kill()
        server.wait()


@pytest.fixture(scope="session")
def chromium_binary() -> str:
    """A Chromium that accepts --load-extension: OPTICS_CHROME_E2E_BIN, else the one Playwright installed."""
    override = os.environ.get("OPTICS_CHROME_E2E_BIN")
    found = override or _playwright_chromium()
    if found and os.path.isfile(found) and os.access(found, os.X_OK):
        return found
    if os.environ.get("CI"):
        pytest.fail(f"no Chromium for the chrome bridge e2e (OPTICS_CHROME_E2E_BIN={override!r}, Playwright: {found!r})")
    pytest.skip("no Chromium that accepts --load-extension: set OPTICS_CHROME_E2E_BIN or run `playwright install chromium`")


def _playwright_chromium() -> str | None:
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        return playwright.chromium.executable_path


@pytest.fixture(scope="module")
def server_url():
    """A chromedriver WebDriver server on a free port, for the Selenium journeys."""
    with _webdriver_server("chrome") as url:
        yield url


@pytest.fixture(scope="module", params=SELENIUM_BROWSERS)
def browser_server(request):
    """The WebDriver server of each browser in SELENIUM_BROWSERS (chrome, edge, firefox), with the capabilities that
    open it headless."""
    with _webdriver_server(request.param) as url:
        yield url, {**WEBDRIVER_BROWSERS[request.param], "timeouts": {"pageLoad": 30000}}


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

    def do_GET(self):
        # Headless Chrome asks for the icon on its own and logs a 404 as a console error, which the log journeys read.
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        super().do_GET()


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


@pytest.fixture
def shop():
    """The local HTTP shop for the network journeys, fresh for each test."""
    with serve_shop() as url:
        yield url


@pytest.fixture(scope="module")
def full_chromium():
    """Skip where only the headless shell is installed: it names itself HeadlessChrome in its client hints."""
    playwright_api = pytest.importorskip("playwright.async_api")

    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True, channel="chromium")
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"the full Chromium build is not installed for Playwright: {e}")


@pytest.fixture
def remote_headless_chromium(tmp_path, full_chromium):
    """A headless Chromium started on its own, and the debugging url a remote browser entry points at."""
    playwright_api = pytest.importorskip("playwright.async_api")

    async def executable():
        async with playwright_api.async_playwright() as pw:
            return pw.chromium.executable_path

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    browser = subprocess.Popen(
        [asyncio.run(executable()), "--headless=new", "--no-sandbox", f"--remote-debugging-port={port}",
         f"--user-data-dir={tmp_path / 'remote-profile'}", "--use-mock-keychain", "--password-store=basic", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            with socket.socket() as ready:
                if ready.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        else:
            if os.environ.get("CI"):
                pytest.fail("a headless Chromium would not open its debugging port")
            pytest.skip("a headless Chromium would not open its debugging port")
        yield f"http://127.0.0.1:{port}"
    finally:
        browser.terminate()
        try:
            browser.wait(timeout=10)
        except subprocess.TimeoutExpired:
            browser.kill()
            browser.wait()
