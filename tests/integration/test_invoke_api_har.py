"""``api_details.har`` keeps every Invoke API call of a run, whatever happens to the file between two calls.

The project calls one API twice. When the second request arrives, the backend changes the HAR the first call
wrote, as an editor, git or another tool might, and the run then records the second call.
"""

import json
import os
import stat
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from optics_framework.api.flow_control import HAR_HEADER, HAR_TRAILER
from optics_framework.helper.execute import run_project

_CONFIG = """\
driver_sources:
  - selenium:
      enabled: false
      capabilities: {}
elements_sources:
  - selenium_find_element:
      enabled: false
      capabilities: {}
"""

_OTHER_TOOL = {"version": "1.2", "creator": {"name": "Browser DevTools", "version": "131"}, "pages": [{"id": "page_1"}]}


class _Server(ThreadingHTTPServer):
    har: Path
    edit: Callable[[Path], None]
    calls: int
    first_entries: list


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def do_GET(self):  # noqa: N802 - the name http.server looks up
        self.server.calls += 1
        if self.server.calls == 2:  # the first call's entry is on disk now
            self.server.first_entries = json.loads(self.server.har.read_bytes())["log"]["entries"]
            self.server.edit(self.server.har)
        body = json.dumps({"call": self.server.calls}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _run(tmp_path: Path, edit: Callable[[Path], None]) -> tuple[_Server, Path]:
    server = _Server(("127.0.0.1", 0), _Backend)
    server.har, server.edit, server.calls = tmp_path / "execution_output" / "api_details.har", edit, 0
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        ping = {"name": "Ping", "endpoint": "/ping", "request": {"method": "GET"}, "expected_result": {"expected_status": 200}}
        collection = {"name": "Demo", "base_url": f"http://127.0.0.1:{server.server_port}", "apis": {"ping": ping}}
        (tmp_path / "test_cases").mkdir()
        (tmp_path / "modules").mkdir()
        (tmp_path / "config.yaml").write_text(_CONFIG)
        (tmp_path / "api.yaml").write_text(json.dumps({"api": {"collections": {"demo": collection}}}))
        (tmp_path / "modules" / "modules.csv").write_text(
            "module_name,module_step,param_1\nPing Twice,Invoke API,demo.ping\nPing Twice,Invoke API,demo.ping\n"
        )
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nPing,Ping Twice\n")
        run_project(str(tmp_path), use_printer=False)
    finally:
        server.shutdown()
        server.server_close()
    assert server.calls == 2
    return server, server.har


def _rewrite(change: Callable[[bytes], bytes]) -> Callable[[Path], None]:
    return lambda har: har.write_bytes(change(har.read_bytes()))


def _reformat(**dumps) -> Callable[[Path], None]:
    return _rewrite(lambda raw: json.dumps(json.loads(raw), **dumps).encode())


def _from_other_tool(har: Path) -> None:
    document = json.loads(har.read_bytes())
    document["log"] = {**_OTHER_TOOL, "entries": document["log"]["entries"]}
    har.write_text(json.dumps(document, indent=2))


def _called_twice(entries: list) -> bool:
    return [e["response"]["content"]["text"] for e in entries] == ['{"call": 1}', '{"call": 2}']


@pytest.mark.black_box
@pytest.mark.parametrize("edit", [
    pytest.param(lambda har: None, id="untouched"),
    pytest.param(_rewrite(lambda raw: raw + b"\n"), id="extra-final-newline"),
    pytest.param(_rewrite(lambda raw: raw.rstrip(b"\n")), id="no-final-newline"),
    pytest.param(_rewrite(lambda raw: raw.replace(b"\n", b"\r\n")), id="crlf-line-endings"),
    pytest.param(_rewrite(lambda raw: raw + b"   \t "), id="trailing-spaces"),
    pytest.param(_rewrite(lambda raw: raw.replace(b"\n]}}", b"\n" * 5000 + b"]}}")), id="blanks-before-closing"),
    pytest.param(_rewrite(lambda raw: b"\xef\xbb\xbf" + raw), id="utf8-bom"),
    pytest.param(_reformat(indent=2), id="pretty-printed"),
    pytest.param(_reformat(separators=(",", ":")), id="minified"),
])
def test_a_reformatted_har_keeps_the_earlier_call(tmp_path, edit):
    server, har = _run(tmp_path, edit)

    entries = json.loads(har.read_bytes())["log"]["entries"]
    assert _called_twice(entries)
    assert entries[0] == server.first_entries[0]
    assert har.read_bytes().startswith(HAR_HEADER)
    assert har.read_bytes().endswith(HAR_TRAILER)
    assert sorted(p.name for p in har.parent.glob("*.har*")) == ["api_details.har"]


@pytest.mark.black_box
def test_a_har_from_another_tool_keeps_its_metadata_and_the_earlier_call(tmp_path):
    _, har = _run(tmp_path, _from_other_tool)

    log = json.loads(har.read_bytes())["log"]
    assert _called_twice(log.pop("entries"))
    assert log == _OTHER_TOOL


@pytest.mark.black_box
@pytest.mark.parametrize("damage", [
    pytest.param(lambda raw: raw[: len(raw) // 2], id="cut-off-entry"),
    pytest.param(lambda raw: raw.rsplit(b"\n]}}", 1)[0] + b',\n{"a": {"b": {"c": [1]}}', id="half-entry-ending-like-the-trailer"),
    pytest.param(lambda raw: b'{"settings": {"items": [1]}}\n', id="json-that-is-not-a-har"),
])
def test_an_unreadable_har_is_kept_as_a_backup(tmp_path, damage):
    damaged = {}

    def edit(har: Path) -> None:
        damaged["raw"] = damage(har.read_bytes())
        har.write_bytes(damaged["raw"])

    _, har = _run(tmp_path, edit)

    entries = json.loads(har.read_bytes())["log"]["entries"]
    assert [e["response"]["content"]["text"] for e in entries] == ['{"call": 2}']
    assert [p.read_bytes() for p in har.parent.glob("api_details.har.*.bak")] == [damaged["raw"]]


@pytest.mark.black_box
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.parametrize("change", [
    pytest.param(lambda raw: raw, id="extended-in-place"),
    pytest.param(lambda raw: raw.replace(b"\n", b"\r\n"), id="rewritten"),
    pytest.param(lambda raw: json.dumps({"log": {**_OTHER_TOOL, **json.loads(raw)["log"]}}).encode(), id="rewritten-other-tool"),
])
def test_a_private_har_stays_private(tmp_path, change):
    def edit(har: Path) -> None:
        har.write_bytes(change(har.read_bytes()))
        os.chmod(har, 0o600)

    _, har = _run(tmp_path, edit)

    assert _called_twice(json.loads(har.read_bytes())["log"]["entries"])
    assert stat.S_IMODE(har.stat().st_mode) == 0o600
