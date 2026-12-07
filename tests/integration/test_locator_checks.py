"""``POST /v1/sessions/{id}/locators`` and the MCP locators resource, in Google Chrome against pages served over HTTP."""

import base64
import functools
import io
import json
import os
import pathlib
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from PIL import Image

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


@pytest.fixture
def detector_service(monkeypatch):
    def configure(fail_on):
        requests = []

        def detect(handler):
            requests.append(handler.path)
            handler.rfile.read(int(handler.headers["Content-Length"]))
            if len(requests) == fail_on:
                handler.send_error(503)
                return
            result = b'{"results":[{"center":[140,163],"bbox":[[84,129],[198,197]]}]}'
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(result)))
            handler.end_headers()
            handler.wfile.write(result)

        monkeypatch.setattr(_Quiet, "do_POST", detect, raising=False)
        return requests

    return configure


@pytest.mark.parametrize("fail_on", [1, 2], ids=["first match", "uniqueness check"])
def test_an_image_locator_reports_a_detector_service_failure(client, site, detector_service, fail_on):
    detector_service(fail_on)
    sid = _open(client, f"{site}/locator_checks.html", sources=["playwright_screenshot"],
                image_detection=[{"remote_oir": {"enabled": True, "url": site}}])
    try:
        path = f"/v1/sessions/{sid}"
        png = io.BytesIO()
        Image.new("RGB", (16, 16), "red").save(png, format="PNG")
        uploaded = client.post(f"{path}/templates", json={
            "name": "target.png", "image_base64": base64.b64encode(png.getvalue()).decode("ascii"),
        })
        assert uploaded.status_code == 200, uploaded.text
        checked = client.post(f"{path}/image-locators/target.png")
        if fail_on == 1:
            assert checked.status_code == 500, checked.text
            error = checked.json()["detail"]
            assert "Image detection failed" in error["message"]
            assert "image detection service" in error["hint"]
        else:
            assert checked.status_code == 200, checked.text
            assert checked.json() == {"match": [[84, 129], [198, 197]], "ambiguous": None}
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")


def test_image_uniqueness_uses_the_detector_that_found_the_match(client, site, detector_service):
    requests = detector_service(fail_on=1)
    sid = _open(client, f"{site}/builder_canvas.html?mode=duplicate", sources=["playwright_screenshot"],
                image_detection=[{"remote_oir": {"enabled": True, "url": site}}, "templatematch"])
    path = f"/v1/sessions/{sid}"
    try:
        screenshot = client.get(f"{path}/screenshot").json()["data"]["result"]
        png = io.BytesIO()
        with Image.open(io.BytesIO(base64.b64decode(screenshot))) as frame:
            frame.crop((84, 129, 198, 197)).save(png, format="PNG")
        uploaded = client.post(f"{path}/templates", json={
            "name": "target.png", "image_base64": base64.b64encode(png.getvalue()).decode("ascii"),
        })
        assert uploaded.status_code == 200, uploaded.text
        checked = client.post(f"{path}/image-locators/target.png")
        assert checked.status_code == 200, checked.text
        assert checked.json()["ambiguous"] is True
        assert requests == ["/detect-image"]
    finally:
        client.delete(f"{path}/stop")


def test_each_locator_is_judged_by_what_it_finds_on_every_look(client, site):
    sid = _open(client, f"{site}/locator_checks.html")
    try:
        add = _check(client, sid, at=_centre(client, sid, label="Add"), looks=["reread", "reload"])
        pay = _check(client, sid, at=_centre(client, sid, label="Pay now"), looks=["reload"])
        hindi = _check(client, sid, at=_centre(client, sid, label="खरीदें"), looks=["reread"])
        late = _check(client, sid, at=_centre(client, sid, label="Pay now"), looks=["reread"], timeout_s=1e-9)
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    pay_id = next(c["locator"] for c in pay["candidates"] if c["kind"] == "id")
    checks = [
        (add, 'xpath=//button[@data-qa="add-blue-mug"]', ["same"] * 3, [1, 1, 1]),
        (add, "Add", ["same", "same", "other"], [3, 3, 3]),
        (pay, pay_id, ["same", "none"], [1, 0]),
        (pay, "Pay now", ["same", "same"], [1, 1]),
        (hindi, "खरीदें", ["same", "same"], [1, 1]),
    ]
    for report, locator, found, counts in checks:
        candidate = _by_locator(report)[locator]
        assert (_found(candidate), [r["count"] for r in candidate["results"]]) == (found, counts)
        best = report["candidates"][report["order"][0]]
        assert best["survived"] == len(report["looks"])
        assert all(r["count"] == 1 for r in best["results"])
    assert {(r["found"], r.get("why")) for c in late["candidates"] for r in c["results"]} == {("not_checked", "out of time")}
    assert [c["survived"] for c in late["candidates"]] == [0] * len(late["candidates"])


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


def test_a_typed_password_is_in_no_reply(client, site):
    typed = "hunter2-Ünïcode"
    # With an image engine set up, a crop of the field would be offered for any other field.
    sid = _open(client, f"{site}/locator_checks.html", image_detection=["templatematch"])
    try:
        for field in ("#pw", "#code", "#entry"):
            client.post(f"/v1/sessions/{sid}/action", json={"mode": "keyword", "keyword": "Enter Text", "params": [f"css={field}", typed]})
            reply = client.post(f"/v1/sessions/{sid}/locators", json={"locator": f"css={field}", "looks": ["reread"]})
            assert reply.status_code == 200, reply.text
            report = reply.json()
            assert typed not in reply.text
            assert (report["target"]["secret"], report["target"]["label"]) == (True, "<redacted>")
            assert {c["kind"] for c in report["candidates"]}.isdisjoint({"ocr", "image", "text"})
            assert _found(_by_locator(report)[f'xpath=//input[@id="{field[1:]}"]']) == ["same", "same"]
        # A plain text input marked secret by the caller never exposes its typed value or text/image candidates.
        client.post(f"/v1/sessions/{sid}/action", json={"mode": "keyword", "keyword": "Enter Text", "params": ["css=#pin_plain", typed]})
        marked = client.post(f"/v1/sessions/{sid}/locators", json={"locator": "css=#pin_plain", "looks": ["reread"], "secret": True})
        assert marked.status_code == 200, marked.text
        marked_report = marked.json()
        assert typed not in marked.text
        assert (marked_report["target"]["secret"], marked_report["target"]["label"]) == (True, "<redacted>")
        assert {c["kind"] for c in marked_report["candidates"]}.isdisjoint({"ocr", "image", "text"})
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")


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
        bad_requests = [
            (client.post(f"/v1/sessions/{sid}/locators", json=body), status)
            for body, status in [
                ({"at": [1, 1], "locator": "Pay now"}, 422),
                ({"locator": "Pay now", "looks": ["zoom"]}, 422),
                ({"locator": "Pay now", "looks": [{"name": "viewport"}]}, 200),
                ({"locator": "Nothing has this text"}, 404),
            ]
        ]
    finally:
        client.delete(f"/v1/sessions/{sid}/stop")

    # A dark scheme hides the light-theme button; the viewport look finds it again once the scheme is back.
    test_attr = _by_locator(report)['xpath=//button[@data-qa="light-theme"]']
    assert [(r["look"], r["found"]) for r in test_attr["results"]] == [("now", "same"), ("color_scheme", "none"), ("viewport", "same")]
    assert [look["ran"] for look in report["looks"]] == [True, True, True]
    assert after == at
    for reply, status in bad_requests:
        assert reply.status_code == status, reply.text
        if status == 404:
            assert reply.json()["detail"]["code"] == "E0201"
        if status == 200:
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
