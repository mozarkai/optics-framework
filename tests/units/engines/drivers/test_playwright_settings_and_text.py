"""Playwright settings that stop a launch, and what reaches the page's keyboard and fields."""
import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.utils import SpecialKey  # noqa: E402
from optics_framework.engines.drivers import playwright as pw_driver  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402

_HEADLESS_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) HeadlessChrome/149.0.0.0 Safari/537.36"
)


class LaunchedPage:
    """A page the launch double hands back: enough for follow-page wiring."""

    def is_closed(self):
        return False

    def on(self, event, handler):
        return None

    async def bring_to_front(self):
        return None


class PlaywrightProcess:
    """The Playwright process: it starts and stops, and launches a browser of any type that closes when asked."""

    def __init__(self):
        self.log = []
        self.devices = {}
        self.last_context_options = {}
        self.cdp_opened = False
        self.headless_ua = _HEADLESS_CHROME_UA

    async def start(self):
        self.log.append("start")
        return self

    async def stop(self):
        self.log.append("stop")

    def __getattr__(self, browser_type):
        process = self

        class Context:
            def __init__(self):
                self.pages = []

            def set_default_timeout(self, ms):
                return None

            def on(self, event, handler):
                return None

            async def new_page(self):
                page = LaunchedPage()
                self.pages.append(page)
                return page

        class Session:
            async def send(self, method):
                assert method == "Browser.getVersion"
                return {"userAgent": process.headless_ua}

            async def detach(self):
                return None

        class Browser:
            async def close(self):
                process.log.append("close")

            async def new_browser_cdp_session(self):
                process.cdp_opened = True
                return Session()

            async def new_context(self, **options):
                process.last_context_options = dict(options)
                return Context()

        class BrowserType:
            async def launch(self, **options):
                process.log.append(f"launch {browser_type}")
                return Browser()

        return BrowserType()


class Page:
    """A page whose keyboard and fields record what reaches them; every locator is a text field."""

    def __init__(self):
        self.log = []
        self.keyboard = self

    async def press(self, key):
        self.log.append(("press", key))

    async def type(self, text):
        self.log.append(("type", text))

    def locator(self, selector):
        page = self

        class Field:
            async def evaluate(self, script, arg=None):
                return True

            async def fill(self, text):
                page.log.append(("fill", selector, text))

        return Field()


@pytest.fixture
def process(monkeypatch):
    process = PlaywrightProcess()
    monkeypatch.setattr(pw_driver, "async_playwright", lambda: process)
    return process


def on_page():
    driver = Playwright({})
    driver.page = Page()
    return driver


def test_a_missing_storage_state_file_fails_the_launch_and_closes_the_browser(process, tmp_path):
    driver = Playwright({"capabilities": {"browser": "firefox", "storage_state": str(tmp_path / "missing.json")}})
    with pytest.raises(OpticsError) as caught:
        driver.launch_app()
    assert caught.value.code == Code.E0501
    assert process.log == ["start", "launch firefox", "close", "stop"]


def test_storage_state_is_refused_with_the_browsers_own_context(process):
    driver = Playwright({"url": "http://127.0.0.1:9222",
                         "capabilities": {"context": "existing", "storage_state": "auth.json"}})
    with pytest.raises(OpticsError) as caught:
        driver.launch_app()
    assert caught.value.code == Code.E0501
    assert process.log == []


def test_user_agent_is_refused_with_the_browsers_own_context(process):
    driver = Playwright({"url": "http://127.0.0.1:9222",
                         "capabilities": {"context": "existing", "user_agent": "CustomAgent/1.0"}})
    with pytest.raises(OpticsError) as caught:
        driver.launch_app()
    assert caught.value.code == Code.E0501
    assert "user_agent" in str(caught.value)
    assert process.log == []


def test_special_keys_are_pressed_not_typed():
    driver = on_page()
    driver.enter_text_using_keyboard(SpecialKey.ENTER)
    assert driver.page.log == [("press", "Enter")]


def test_secret_prefix_is_not_typed():
    driver = on_page()
    driver.enter_text_element("#password", "@:secret")
    assert driver.page.log == [("fill", "#password", "secret")]


def test_headless_chromium_launch_uses_full_chrome_channel():
    driver = Playwright({"capabilities": {"headless": True}})
    options = driver._launch_options()
    assert options["channel"] == "chromium"
    assert "--disable-blink-features=AutomationControlled" in options["args"]


def test_explicit_channel_is_kept_when_headless():
    driver = Playwright({"capabilities": {"headless": True, "channel": "chrome"}})
    assert driver._launch_options()["channel"] == "chrome"


def test_headed_chromium_does_not_force_a_channel():
    driver = Playwright({"capabilities": {"headless": False}})
    assert "channel" not in driver._launch_options()


def test_headless_firefox_does_not_force_chromium_channel():
    driver = Playwright({"capabilities": {"browser": "firefox", "headless": True}})
    assert "channel" not in driver._launch_options()


def test_headless_chrome_user_agent_drops_headless_label():
    driver = Playwright({"capabilities": {"headless": True}})
    raw = _HEADLESS_CHROME_UA
    assert "HeadlessChrome" not in driver._headless_chrome_user_agent(raw)
    assert "Chrome/149.0.0.0" in driver._headless_chrome_user_agent(raw)


def test_device_pack_keeps_its_own_user_agent():
    driver = Playwright({"capabilities": {"headless": True, "device": "Pixel 7"}})
    assert driver._headless_chrome_user_agent(_HEADLESS_CHROME_UA) is None


def test_explicit_user_agent_capability_is_not_rewritten():
    driver = Playwright({"capabilities": {"headless": True, "user_agent": "CustomAgent/1.0"}})
    assert driver._headless_chrome_user_agent(_HEADLESS_CHROME_UA) is None


def test_launch_app_rewrites_headless_chromium_user_agent(process):
    driver = Playwright({"capabilities": {"headless": True}})
    driver.launch_app()
    assert process.cdp_opened
    assert "HeadlessChrome" not in process.last_context_options["user_agent"]
    assert "Chrome/149.0.0.0" in process.last_context_options["user_agent"]
    assert process.log == ["start", "launch chromium"]


@pytest.mark.parametrize(
    "capabilities",
    [
        {"browser": "firefox", "headless": True},
        {"browser": "webkit", "headless": True},
        {"browser": "chromium", "headless": False},
        {"browser": "chromium", "headless": True, "user_agent": "CustomAgent/1.0"},
    ],
    ids=["firefox-headless", "webkit-headless", "chromium-headed", "chromium-explicit-ua"],
)
def test_launch_app_skips_chromium_cdp_when_ua_mask_does_not_apply(process, capabilities):
    driver = Playwright({"capabilities": capabilities})
    driver.launch_app()
    assert not process.cdp_opened
    if "user_agent" in capabilities:
        assert process.last_context_options["user_agent"] == capabilities["user_agent"]
    else:
        assert "user_agent" not in process.last_context_options
    assert process.log[0] == "start"
    assert process.log[1].startswith("launch ")
