"""A password typed into a page never leaves optics serve, whichever web driver and source read the page."""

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
