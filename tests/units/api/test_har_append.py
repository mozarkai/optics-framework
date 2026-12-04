"""``_append_har_entry`` keeps every earlier entry when whitespace around the HAR's trailer has changed."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from optics_framework.api.flow_control import (
    HAR_HEADER,
    HAR_TRAILER,
    FlowControl,
    _append_har_entry,
)
from optics_framework.common.models import (
    ApiCollection,
    ApiData,
    ApiDefinition,
    ElementData,
    RequestDefinition,
)


def _entries(path):
    with open(path, "rb") as f:
        return json.loads(f.read())["log"]["entries"]


def _entry(n):
    return json.dumps({"n": n}).encode("utf-8")


def _har_with_two_entries(path):
    _append_har_entry(str(path), _entry(1))
    _append_har_entry(str(path), _entry(2))


def test_each_call_adds_one_entry(tmp_path):
    path = tmp_path / "api_details.har"
    for n in range(1, 4):
        _append_har_entry(str(path), _entry(n))
    assert _entries(path) == [{"n": 1}, {"n": 2}, {"n": 3}]


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(lambda raw: raw + b"\n", id="extra-final-newline"),
        pytest.param(lambda raw: raw.replace(b"\n", b"\r\n"), id="crlf-line-endings"),
        pytest.param(lambda raw: raw + b"   \t ", id="trailing-spaces"),
        pytest.param(lambda raw: raw.rstrip(b"\n"), id="no-final-newline"),
    ],
)
def test_a_changed_trailer_keeps_the_earlier_entries(tmp_path, edit):
    path = tmp_path / "api_details.har"
    _har_with_two_entries(path)
    path.write_bytes(edit(path.read_bytes()))

    _append_har_entry(str(path), _entry(3))

    assert _entries(path) == [{"n": 1}, {"n": 2}, {"n": 3}]
    assert path.read_bytes().endswith(HAR_TRAILER)


def test_a_file_that_is_not_a_har_is_replaced(tmp_path):
    path = tmp_path / "api_details.har"
    path.write_bytes(b"x" * (len(HAR_HEADER) + 500))

    _append_har_entry(str(path), _entry(1))

    assert path.read_bytes() == HAR_HEADER + _entry(1) + HAR_TRAILER


@pytest.mark.parametrize(
    "blanks",
    [b" " * 5000, b"\n" * 5000, b" \r\n" * 40_000],
    ids=["5000-spaces", "5000-newlines", "120-KB-mixed"],
)
def test_a_long_run_of_trailing_whitespace_keeps_the_earlier_entries(tmp_path, blanks):
    path = tmp_path / "api_details.har"
    _har_with_two_entries(path)
    path.write_bytes(path.read_bytes() + blanks)

    _append_har_entry(str(path), _entry(3))

    assert _entries(path) == [{"n": 1}, {"n": 2}, {"n": 3}]


@pytest.mark.parametrize(
    "reformat",
    [
        pytest.param(lambda raw: raw.replace(b"\n]}}", b"]}}"), id="no-newline-before-closing"),
        pytest.param(lambda raw: json.dumps(json.loads(raw), indent=2).encode(), id="pretty-printed"),
        pytest.param(lambda raw: json.dumps(json.loads(raw), separators=(",", ":")).encode(), id="minified"),
        pytest.param(lambda raw: b"\xef\xbb\xbf" + raw, id="utf8-bom"),
    ],
)
def test_a_reformatted_but_valid_har_keeps_the_earlier_entries(tmp_path, reformat):
    path = tmp_path / "api_details.har"
    _har_with_two_entries(path)
    path.write_bytes(reformat(path.read_bytes()))

    _append_har_entry(str(path), _entry(3))

    assert _entries(path) == [{"n": 1}, {"n": 2}, {"n": 3}]


def test_a_file_cut_off_inside_a_string_holding_the_closing_marker_is_replaced(tmp_path):
    path = tmp_path / "api_details.har"
    _har_with_two_entries(path)
    kept = path.read_bytes().rsplit(b"\n]}}", 1)[0]
    path.write_bytes(kept + b',\n{"text": "prefix ]}}')  # a crash stopped inside a JSON string

    _append_har_entry(str(path), _entry(3))

    assert _entries(path) == [{"n": 3}]


@pytest.mark.parametrize(
    "blanks",
    [b" " * 5000, b"\n" * 5000, b" \r\n" * 40_000],
    ids=["5000-spaces", "5000-newlines", "120-KB-mixed"],
)
def test_a_long_run_of_whitespace_before_the_closing_marker_keeps_the_earlier_entries(tmp_path, blanks):
    path = tmp_path / "api_details.har"
    _har_with_two_entries(path)
    path.write_bytes(path.read_bytes().replace(b"\n]}}", blanks + b"]}}"))

    _append_har_entry(str(path), _entry(3))

    assert _entries(path) == [{"n": 1}, {"n": 2}, {"n": 3}]


def test_millions_of_trailing_blanks_keep_the_earlier_entries(tmp_path):
    path = tmp_path / "api_details.har"
    _har_with_two_entries(path)
    path.write_bytes(path.read_bytes() + b" " * 3_000_000)

    _append_har_entry(str(path), _entry(3))

    assert _entries(path) == [{"n": 1}, {"n": 2}, {"n": 3}]


def test_a_json_file_that_is_not_a_har_is_replaced_not_extended(tmp_path):
    path = tmp_path / "api_details.har"
    path.write_text('{"settings": {"name": "' + "a" * 200 + '", "items": [{"x": 1}]}}\n')

    _append_har_entry(str(path), _entry(3))

    assert _entries(path) == [{"n": 3}]


def test_a_file_cut_off_inside_an_entry_is_replaced_not_corrupted(tmp_path):
    path = tmp_path / "api_details.har"
    _har_with_two_entries(path)
    kept = path.read_bytes().rsplit(b"\n]}}", 1)[0]
    # a crash left half an entry that happens to end in the trailer's own characters
    path.write_bytes(kept + b',\n{"a": {"b": {"c": [1]}}')

    _append_har_entry(str(path), _entry(3))

    assert _entries(path) == [{"n": 3}]


_META = {"version": "1.2", "creator": {"name": "other", "version": "9"}}


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(" " * 100 + json.dumps({"log": {**_META, "entries": [{"n": 1}]}}), id="leading-blanks"),
        pytest.param(json.dumps({"log": {**_META, "entries": [{"n": 1}]}}, separators=(",", ":")), id="compact"),
        pytest.param(json.dumps({"log": {**_META, "entries": []}}, indent=2), id="empty-entries"),
        pytest.param(json.dumps({"log": {**_META, "entries": [{"n": 1}], "pages": [{"id": "p"}]}}), id="pages-last"),
        pytest.param(json.dumps({"log": {**_META, "entries": [{"n": 1}]}}, sort_keys=True), id="sorted-keys"),
        pytest.param(json.dumps({"_note": 1, "log": {**_META, "entries": [{"n": 1}]}}), id="key-before-log"),
    ],
)
def test_any_valid_har_keeps_its_entries_and_metadata(tmp_path, document):
    path = tmp_path / "api_details.har"
    path.write_text(document)
    expected = json.loads(document)
    expected["log"]["entries"] += [{"n": 2}, {"n": 3}]

    _append_har_entry(str(path), _entry(2))
    _append_har_entry(str(path), _entry(3))

    assert json.loads(path.read_bytes()) == expected


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(HAR_HEADER + b'{"comment":"unfinished text } ]}}', id="cut-off-in-string"),
        pytest.param(json.dumps({"log": {**_META, "other": [{"x": 1}]}}).encode(), id="no-entries"),
    ],
)
def test_an_unreadable_har_is_moved_aside_not_lost(tmp_path, raw):
    path = tmp_path / "api_details.har"
    path.write_bytes(raw)

    _append_har_entry(str(path), _entry(3))

    assert _entries(path) == [{"n": 3}]
    assert [p.read_bytes() for p in tmp_path.glob("*.bak")] == [raw]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - the name http.server looks up
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep the test output quiet
        pass


def test_invoke_api_keeps_every_call_when_the_har_is_touched_between_calls(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        session = SimpleNamespace(
            elements=ElementData(),
            modules=SimpleNamespace(),
            apis=ApiData(),
            config_handler=SimpleNamespace(
                config=SimpleNamespace(execution_output_path=str(tmp_path), project_path=None)
            ),
        )
        session.apis.collections = {
            "svc": ApiCollection(
                name="svc",
                base_url=f"http://127.0.0.1:{server.server_port}",
                apis={
                    "ping": ApiDefinition(name="ping", endpoint="/ping", request=RequestDefinition(method="GET"))
                },
            )
        }
        flow_control = FlowControl(session, {})
        har = tmp_path / "api_details.har"

        flow_control.invoke_api("svc.ping")
        har.write_bytes(har.read_bytes() + b"\n")  # an editor saves the file with an extra newline
        flow_control.invoke_api("svc.ping")
        har.write_bytes(har.read_bytes().replace(b"\n", b"\r\n"))  # git autocrlf rewrites the line endings
        flow_control.invoke_api("svc.ping")

        assert len(_entries(har)) == 3
    finally:
        server.shutdown()
        server.server_close()
