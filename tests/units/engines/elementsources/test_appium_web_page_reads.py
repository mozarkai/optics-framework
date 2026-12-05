"""A WebView page and the app's native tree are two reads, each held once per screen, and never one for the other."""
from appium import webdriver as appium_webdriver
import pytest

from optics_framework.common.page_reads import one_page_read
from optics_framework.optics import Optics
from tests.units.fake_appium import AppiumServer

APPIUM = {"enabled": True, "url": "http://appium.test:4723", "capabilities": {
    "platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}}
NATIVE = "NATIVE_APP"
SCREEN = ('<hierarchy rotation="0"><android.widget.Button class="android.widget.Button" text="Screen 1" '
          'resource-id="in.app:id/s1" clickable="true" enabled="true" displayed="true" bounds="[0,0][200,50]"/>'
          "</hierarchy>")


@pytest.fixture
def optics(monkeypatch):
    sessions = []

    def on(server, sources):
        monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
        session = Optics()
        sessions.append(session)
        session.setup(config={"driver_sources": [{"appium": APPIUM}],
                              "elements_sources": [{name: {"enabled": True}} for name in sources]})
        session.launch_app()
        server.log.clear()
        return session
    yield on
    for session in sessions:
        session.quit()


def test_a_held_native_screen_never_answers_for_the_web_page(optics):
    """A native read and a WebView read held in one look stay apart, and each is read once."""
    contexts, reads = [], []

    def page_source():
        web = bool(contexts) and contexts[-1] != NATIVE
        reads.append("web" if web else "native")
        return '<html><body><button id="pay">Pay now</button></body></html>' if web else SCREEN

    server = AppiumServer({
        "page_source": page_source,
        "context": contexts.append,
        "window_handles": ["tab"], "current_window_handle": "tab", "contexts": [NATIVE, "CHROMIUM"],
        "mobile: getContexts": [{"webviewName": "CHROMIUM", "pages": [{"url": "https://shop.test"}],
                                 "info": {"Android-Package": "com.android.chrome"}}],
    })
    session = optics(server, ("appium_page_source", "appium_web"))
    server.answers["current_package"] = "com.android.chrome"
    with one_page_read():
        native_source = session.capture_pagesource()["page_source"]
        for _ in range(2):
            session.get_interactive_elements()
    assert ("Pay now" in native_source, reads) == (False, ["native", "web"])
