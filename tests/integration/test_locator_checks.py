"""``POST /v1/sessions/{id}/locators`` and the MCP locators resource, in Google Chrome against pages served over HTTP."""

import functools
import json
import os
import pathlib
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api

pytestmark = pytest.mark.black_box

FIXTURE = pathlib.Path(__file__).parent / "web_fixture"
SOURCES = ["playwright_page_source", "playwright_find_element", "playwright_screenshot"]


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        """No access log in the test output."""


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(FIXTURE)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture(scope="module", autouse=True)
def chrome():
    """Skip where Google Chrome is not installed; in CI a missing Chrome is an error."""
    playwright_api = pytest.importorskip("playwright.sync_api")
    try:
        with playwright_api.sync_playwright() as playwright:
            playwright.chromium.launch(channel="chrome", headless=True).close()
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Google Chrome is not installed: {e}")


@pytest.fixture
def client():
    with TestClient(expose_api.app) as test_client:
        yield test_client


def _open(client, url, sources=SOURCES, **more):
    body = {
        "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True, "channel": "chrome"}}}],
        "elements_sources": sources, **more,
    }
    started = client.post("/v1/sessions/start", json=body)
    assert started.status_code == 200, started.text
    sid = started.json()["session_id"]
    launched = client.post(f"/v1/sessions/{sid}/action", json={"mode": "keyword", "keyword": "Launch App", "params": [url]})
    assert launched.json()["status"] == "SUCCESS", launched.text
    return sid


def _centre(client, sid, **match):
    """The centre of the first listed row whose fields hold ``match``, as a builder click there sends it."""
    rows = client.get(f"/v1/sessions/{sid}/elements", params={"compact": "true"}).json()["data"]["result"]
    row = next(r for r in rows if all(r.get(k) == v for k, v in match.items()))
    x1, y1, x2, y2 = row["bounds"]
    return [(x1 + x2) / 2, (y1 + y2) / 2]


def _check(client, sid, **body):
    reply = client.post(f"/v1/sessions/{sid}/locators", json=body)
    assert reply.status_code == 200, reply.text
    return reply.json()


def _by_locator(report):
    return {c["locator"]: c for c in report["candidates"]}


def _found(candidate):
    return [r["found"] for r in candidate["results"]]


@pytest.mark.parametrize(("label", "looks", "locator", "found", "counts"), [
    # A test attribute keeps naming Blue Mug's button when a reload reorders the list.
    ("Add", ["reread", "reload"], 'xpath=//button[@data-qa="add-blue-mug"]', ["same"] * 3, [1, 1, 1]),
    # Its text matches all three buttons, and after the reorder its first match is another item's.
    ("Add", ["reread", "reload"], "Add", ["same", "same", "other"], [3, 3, 3]),
    # A generated id (React's useId) names the button until a reload gives it a new one.
    ("Pay now", ["reload"], 'xpath=//button[@id=":r1:"]', ["same", "none"], [1, 0]),
    ("Pay now", ["reload"], "Pay now", ["same", "same"], [1, 1]),
    # Two buttons say Submit: the text finds the first, never alone.
    ("Submit", ["reread"], "Submit", ["same", "same"], [2, 2]),
    ("खरीदें", ["reread"], "खरीदें", ["same", "same"], [1, 1]),
], ids=["data-attr-reorder", "text-reorder", "generated-id", "text-reload", "duplicate-text", "hindi"])
def test_each_locator_is_judged_by_what_it_finds_on_every_look(client, site, label, looks, locator, found, counts):
    sid = _open(client, f"{site}/locator_checks.html")
    try:
        report = _check(client, sid, at=_centre(client, sid, label=label), looks=looks)
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    candidate = _by_locator(report)[locator]
    assert (_found(candidate), [r["count"] for r in candidate["results"]]) == (found, counts)
    best = report["candidates"][report["order"][0]]
    assert best["survived"] == len(report["looks"])
    assert all(r["count"] == 1 for r in best["results"])


def test_a_look_where_half_the_locators_disagree_judges_no_locator(client, site):
    sid = _open(client, f"{site}/locator_checks.html")
    try:
        report = _check(client, sid, at=_centre(client, sid, label="Replaced after a scroll"), looks=["scroll"])
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    # The id locators find nothing and the text ones find the new paragraph: no majority names one element.
    assert report["looks"][1] == {"name": "scroll", "ran": True, "target": "lost", "agree": "2 of 4"}
    assert {r["found"] for c in report["candidates"] for r in c["results"][1:]} <= {"none", "not_checked"}


def test_a_saved_fallback_list_is_measured_whole_and_in_order(client, site):
    sid = _open(client, f"{site}/locator_checks.html")
    saved = ["css=li:nth-of-type(1) > button", "xpath=(//button[normalize-space()='Add'])[1]", 'css=[data-qa="add-blue-mug"]']
    elements = "Element_Name,Element_ID,Element_ID_2,Element_ID_3\n" + "add_mug," + ",".join(f'"{s.replace(chr(34), chr(34) * 2)}"' for s in saved)
    try:
        loaded = client.put(f"/v1/sessions/{sid}/modules", json={"modules_csv": "", "elements_csv": elements})
        assert loaded.status_code in (200, 204), loaded.text
        report = _check(client, sid, element="add_mug", looks=["reload"])
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    head = report["candidates"][:3]
    assert [(c["locator"], c["saved"]) for c in head] == [(s, True) for s in saved]
    # After the reorder both positional locators press another item; the test attribute still names Blue Mug.
    assert [_found(c) for c in head] == [["same", "other"], ["same", "other"], ["same", "same"]]
    assert report["candidates"][report["order"][0]]["locator"] in {saved[2], 'xpath=//button[@data-qa="add-blue-mug"]'}


@pytest.mark.parametrize("field", ["#pw", "#code"], ids=["captioned-password", "neutral-placeholder"])
def test_a_typed_password_is_in_no_reply(client, site, field):
    typed = "hunter2-Ünïcode"
    # With an image engine set up, a crop of the field would be offered for any other field.
    sid = _open(client, f"{site}/locator_checks.html", image_detection=["templatematch"])
    try:
        client.post(f"/v1/sessions/{sid}/action", json={"mode": "keyword", "keyword": "Enter Text", "params": [f"css={field}", typed]})
        reply = client.post(f"/v1/sessions/{sid}/locators", json={"locator": f"css={field}", "looks": ["reread"]})
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    assert reply.status_code == 200, reply.text
    report = reply.json()
    assert typed not in reply.text
    assert report["target"]["secret"] is True
    assert report["target"]["label"] == "<redacted>"
    assert {c["kind"] for c in report["candidates"]}.isdisjoint({"ocr", "image", "text"})
    assert _found(_by_locator(report)[f'xpath=//input[@id="{field[1:]}"]']) == ["same", "same"]


def test_what_the_time_limit_leaves_is_not_checked_and_never_survives(client, site):
    sid = _open(client, f"{site}/locator_checks.html")
    try:
        late = _check(client, sid, at=_centre(client, sid, label="Pay now"), looks=["reread"], timeout_s=1e-9)
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    assert {(r["found"], r.get("why")) for c in late["candidates"] for r in c["results"]} == {("not_checked", "out of time")}
    assert [c["survived"] for c in late["candidates"]] == [0] * len(late["candidates"])


def test_a_remote_caller_gets_an_image_by_name_and_cannot_name_a_server_file(client, site, monkeypatch):
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    sid = _open(client, f"{site}/locator_checks.html", image_detection=["templatematch"])
    try:
        report = _check(client, sid, at=_centre(client, sid, label="Pay now"), looks=["reread"])
        duplicate = _check(client, sid, at=_centre(client, sid, label="Submit"), looks=["reread"])
        server_file = client.post(f"/v1/sessions/{sid}/locators", json={"locator": str(FIXTURE / "../../../README.md.png")})
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    image = next(c for c in report["candidates"] if c["kind"] == "image")
    assert "/" not in image["locator"]
    assert "\\" not in image["locator"]
    # Template matching finds it on every look but cannot count it, so it is never taken as one match:
    # a locator its source counted once on every look ranks above it.
    assert [(r["count"], r["found"]) for r in image["results"]] == [(None, "same"), (None, "same")]
    counted = _by_locator(report)["Pay now"]
    assert report["order"].index(report["candidates"].index(counted)) < report["order"].index(report["candidates"].index(image))
    # Even a text that matches twice ranks above an image no source could count.
    text, crop = _by_locator(duplicate)["Submit"], next(c for c in duplicate["candidates"] if c["kind"] == "image")
    assert duplicate["order"].index(duplicate["candidates"].index(text)) < duplicate["order"].index(duplicate["candidates"].index(crop))
    assert server_file.status_code == 404
    assert "README" not in server_file.text


def test_screen_changes_are_measured_and_undone(client, site):
    sid = _open(client, f"{site}/locator_checks.html")
    try:
        at = _centre(client, sid, label="Use light theme")
        report = _check(client, sid, at=at, looks=["color_scheme", {"name": "viewport", "size": [390, 844]}])
        after = _centre(client, sid, label="Use light theme")
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    # A dark scheme hides the light-theme button; the viewport look finds it again once the scheme is back.
    test_attr = _by_locator(report)['xpath=//button[@data-qa="light-theme"]']
    assert [(r["look"], r["found"]) for r in test_attr["results"]] == [("now", "same"), ("color_scheme", "none"), ("viewport", "same")]
    assert [look["ran"] for look in report["looks"]] == [True, True, True]
    assert after == at


def test_a_scroll_look_at_the_bottom_restores_the_saved_position(client, site):
    sid = _open(client, f"{site}/locator_checks.html")
    session = expose_api.session_manager.get_session(sid)

    def position(bottom=False):
        driver = session.driver.active_instance
        script = "bottom => { if (bottom) scrollTo(0, document.body.scrollHeight); return scrollY; }"
        return driver.run(driver.page.evaluate(script, bottom))

    try:
        before = session.on_device(position, True)
        _check(client, sid, locator="Pay now", looks=["scroll"])
        after = session.on_device(position)
        assert before > 0
        assert after == before
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")


@pytest.mark.parametrize(("body", "status"), [
    ({"at": [1, 1], "locator": "Pay now"}, 422),
    ({"locator": "Pay now", "looks": ["zoom"]}, 422),
    ({"locator": "Pay now", "looks": [{"name": "viewport"}]}, 200),
    ({"locator": "Nothing has this text"}, 404),
], ids=["two-picks", "unknown-look", "viewport-without-size", "nothing-there"])
def test_a_request_that_names_no_one_element_or_no_known_look_is_refused(client, site, body, status):
    sid = _open(client, f"{site}/locator_checks.html")
    try:
        reply = client.post(f"/v1/sessions/{sid}/locators", json=body)
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    assert reply.status_code == status, reply.text
    if status == 404:
        assert reply.json()["detail"]["code"] == "E0201"
    if status == 200:
        # A look the driver refuses is listed with why, and counts for no locator.
        assert reply.json()["looks"][1] == {"name": "viewport", "ran": False, "why": "A viewport change needs a width and a height."}


async def test_mcp_reads_the_locators_of_an_observed_row(site):
    fastmcp = pytest.importorskip("fastmcp")
    from fastmcp.exceptions import McpError
    from optics_framework.helper.mcp_server import build_server
    async with fastmcp.Client(build_server("core")) as mcp:
        started = await mcp.call_tool("start_session", {
            "driver": "playwright", "app": f"{site}/locator_checks.html",
            "capabilities": {"headless": True, "channel": "chrome"},
        })
        sid = started.content[0].text.split()[1]
        try:
            seen = await mcp.call_tool("observe", {"query": "Pay now", "session_id": sid})
            ref = seen.content[0].text.splitlines()[1].split()[0]
            report = json.loads((await mcp.read_resource(f"optics://session/{sid}/locators/{ref}"))[0].text)
            with pytest.raises(McpError, match="e999"):
                await mcp.read_resource(f"optics://session/{sid}/locators/e999")
        finally:
            await mcp.call_tool("terminate_session", {"session_id": sid})

    assert report["target"]["label"] == "Pay now"
    assert [look["name"] for look in report["looks"]] == ["now", "reread 1", "scroll"]
    assert _found(_by_locator(report)["Pay now"]) == ["same"] * 3
