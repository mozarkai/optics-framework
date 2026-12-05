"""A password typed into a page never leaves optics serve, whichever driver and source read the page."""

import functools
import html
import pathlib
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytestmark = pytest.mark.black_box

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
CHROME = {"headless": True}
SELENIUM_CHROME = {"browserName": "chrome", "goog:chromeOptions": {"args": ["--headless=new"]}}


@pytest.fixture(scope="module")
def site():
    """The fixture pages over HTTP, so the session is an ordinary remote caller's."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(SimpleHTTPRequestHandler, directory=FIXTURE))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _playwright(sources):
    def config(request):
        request.getfixturevalue("chromium")
        return {"driver_sources": [{"playwright": {"capabilities": CHROME}}], "elements_sources": sources}
    return config


def _selenium(sources):
    def config(request):
        url = request.getfixturevalue("server_url")
        return {"driver_sources": [{"selenium": {"url": url, "capabilities": SELENIUM_CHROME}}], "elements_sources": sources}
    return config


def _texts(reply):
    """Every string in a JSON reply as a page would show it, so an HTML-escaped password still counts."""
    assert reply.status_code == 200, reply.text
    stack = [reply.json()]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
        elif isinstance(value, str):
            yield html.unescape(value)


# The second password holds every character HTML escapes in an attribute value, which a plain substring check misses.
@pytest.mark.parametrize("password", ["Hunter2-Sekret!", "Hun\"ter&2<Se>k'ret"], ids=["plain", "html special"])
@pytest.mark.parametrize("session_config", [
    pytest.param(_playwright(["playwright_page_source", "playwright_find_element"]), id="playwright page source"),
    pytest.param(_playwright(["playwright_find_element"]), id="playwright find element"),
    pytest.param(_selenium(["selenium_page_source", "selenium_find_element"]), id="selenium page source"),
    pytest.param(_selenium(["selenium_find_element"]), id="selenium find element"),
])
def test_serve_never_returns_a_typed_password(request, site, session_config, password):
    """The page writes each typed value back to its HTML, as React does for a controlled input."""
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api

    config = session_config(request)
    lists_elements = any(source.endswith("page_source") for source in config["elements_sources"])
    playwright = "playwright" in config["driver_sources"][0]
    # A running Selenium session's Launch App opens its configured browserURL; Launch Other App opens the one given.
    launch = "Launch App" if playwright else "Launch Other App"
    form = [
        (launch, [f"{site}/controlled_form.html"]),
        ("Enter Text", ["css=#email", "ann@example.com"]),
        ("Enter Text", ["css=#password", password]),
        ("Enter Text", ["css=#confirm", password]),
    ]
    # Its only password field is nested deeper than lxml keeps, so the parse never holds the field it must mask.
    deep = [("Launch Other App", [f"{site}/controlled_deep.html"]), ("Enter Text", ["css=#pin", password])]
    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json=config)
        assert started.status_code == 200, started.text
        session = f"/v1/sessions/{started.json()['session_id']}"

        def read_after(steps):
            for keyword, params in steps:
                ran = client.post(f"{session}/action", json={"mode": "keyword", "keyword": keyword, "params": params})
                assert ran.status_code == 200, ran.text
            lists = [
                list(_texts(client.get(f"{session}/{path}", params=params)))
                for path, params in (("elements", {}), ("elements", {"compact": "true"}), ("screen_elements", {}))
            ] if lists_elements else []
            return list(_texts(client.get(f"{session}/source"))), lists

        try:
            source, lists = read_after(form)
            deep_source, deep_lists = read_after(deep)
        finally:
            client.delete(f"{session}/stop")

    for texts in (deep_source, *deep_lists):
        assert not any(password in text for text in texts)
    assert any("Unlock" in text for text in deep_source)
    for texts in (source, *lists):
        assert not any(password in text for text in texts)
    assert any("ann@example.com" in text for text in source)
    assert all(any("ann@example.com" in text for text in texts) for texts in lists)


_WEB_FORM = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><body><form>'
    '<input id="email" type="email" value="ann@example.com"/><input id="password" type="PassWord" value="{0}"/>'
    "</form></body></html>"
)
_ANDROID_FORM = (
    '<hierarchy><android.widget.EditText resource-id="com.example.app:id/email" text="ann@example.com" '
    'bounds="[0,0][500,100]"/><android.widget.EditText resource-id="com.example.app:id/password" password="true" '
    'text="{0}" bounds="[0,100][500,200]"/></hierarchy>'
)
_IOS_FORM = (
    '<XCUIElementTypeApplication name="App"><XCUIElementTypeTextField name="email" value="ann@example.com" '
    'x="0" y="0" width="500" height="100"/><XCUIElementTypeSecureTextField name="password" value="{0}" '
    'x="0" y="100" width="500" height="100"/></XCUIElementTypeApplication>'
)


def _appium_reads(servers, capabilities, page, sources):
    """The page source, and the element lists when a page source lists them, as serve returns them for ``page``."""
    from fastapi.testclient import TestClient
    from optics_framework.common import expose_api

    servers["PH1"].page = page
    config = {
        "driver_sources": [{"appium": {"url": "http://appium.test:4723", "capabilities": {**capabilities, "udid": "PH1"}}}],
        "elements_sources": sources,
    }
    with TestClient(expose_api.app) as client:
        started = client.post("/v1/sessions/start", json=config)
        assert started.status_code == 200, started.text
        session = f"/v1/sessions/{started.json()['session_id']}"
        try:
            source = list(_texts(client.get(f"{session}/source")))
            lists = [
                list(_texts(client.get(f"{session}/{path}", params=params)))
                for path, params in (("elements", {}), ("elements", {"compact": "true"}), ("screen_elements", {}))
            ] if sources == ["appium_page_source"] else []
        finally:
            client.delete(f"{session}/stop")
    return source, lists


# Each device shows the typed password in its page source: a web page as the DOM, a native app on a field it marks secret.
@pytest.mark.parametrize("password", ["Hunter2-Sekret!", "Hun\"ter&2<Se>k'ret"], ids=["plain", "html special"])
@pytest.mark.parametrize("sources", [["appium_page_source"], ["appium_find_element"]], ids=["page source", "find element"])
@pytest.mark.parametrize("capabilities, form", [
    pytest.param({"platformName": "iOS", "browserName": "Safari"}, _WEB_FORM, id="ios safari"),
    pytest.param({"platformName": "iOS", "bundleId": "com.example.app", "autoWebview": True}, _WEB_FORM, id="ios web view"),
    pytest.param({"platformName": "TizenTV", "appPackage": "example.tv"}, _WEB_FORM, id="tizen tv"),
    pytest.param({"platformName": "LGTV", "appId": "com.example.tv"}, _WEB_FORM, id="lg tv"),
    pytest.param({"platformName": "Android", "appPackage": "com.example.app", "appActivity": ".Main"}, _ANDROID_FORM, id="android"),
    pytest.param({"platformName": "iOS", "bundleId": "com.example.app"}, _IOS_FORM, id="ios"),
])
def test_serve_never_returns_a_password_from_an_appium_page_source(servers, capabilities, form, sources, password):
    source, lists = _appium_reads(servers, capabilities, form.format(html.escape(password)), sources)

    for texts in (source, *lists):
        assert not any(password in text for text in texts)
    assert any("ann@example.com" in text for text in source)


# An empty field shows its hint as its text on Android and its placeholder as its value on iOS, and a step finds it by that.
@pytest.mark.parametrize("capabilities, field, shown", [
    pytest.param({"platformName": "Android", "appPackage": "com.example.app", "appActivity": ".Main"},
                 '<hierarchy><android.widget.EditText password="true" text="Password" hint="Password" '
                 'bounds="[0,0][500,100]"/></hierarchy>', 'text="Password"', id="android"),
    pytest.param({"platformName": "iOS", "bundleId": "com.example.app"},
                 '<XCUIElementTypeApplication name="App"><XCUIElementTypeSecureTextField value="Password" '
                 'placeholderValue="Password" x="0" y="0" width="500" height="100"/></XCUIElementTypeApplication>',
                 'value="Password"', id="ios"),
])
def test_an_empty_password_field_keeps_its_hint(servers, capabilities, field, shown):
    source, _ = _appium_reads(servers, capabilities, field, ["appium_page_source"])
    assert any(shown in text for text in source)
