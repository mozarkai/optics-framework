"""What ``_append_har_entry`` does that a run cannot show: two writers meeting on a rewrite, and a rewrite that fails.

The file layouts a run meets (changed whitespace, BOM, pretty-printing, another tool's HAR, a cut-off entry, a
private file) are covered through ``run_project`` in ``tests/integration/test_invoke_api_har.py``.
"""

import json
import os

import pytest

from optics_framework.api import flow_control
from optics_framework.api.flow_control import HAR_HEADER, HAR_TRAILER, _append_har_entry, _rewrite_har


def _entries(path):
    return json.loads(path.read_bytes())["log"]["entries"]


def _entry(n):
    return json.dumps({"n": n}).encode("utf-8")


def _crlf_har(path, *numbers):
    """A HAR whose line endings git changed, so the next append takes the rewrite path."""
    path.write_bytes((HAR_HEADER + b",\n".join(_entry(n) for n in numbers) + HAR_TRAILER).replace(b"\n", b"\r\n"))


def test_a_har_written_here_is_extended_without_a_rewrite(tmp_path, monkeypatch):
    path = tmp_path / "api_details.har"
    monkeypatch.setattr(flow_control, "_rewrite_har", lambda *a: pytest.fail("rewrote a HAR it could extend"))

    for n in range(1, 4):
        _append_har_entry(str(path), _entry(n))

    assert path.read_bytes() == HAR_HEADER + b",\n".join(_entry(n) for n in range(1, 4)) + HAR_TRAILER


def test_millions_of_trailing_blanks_keep_the_earlier_entries(tmp_path):
    path = tmp_path / "api_details.har"
    _append_har_entry(str(path), _entry(1))
    path.write_bytes(path.read_bytes() + b" " * 3_000_000)

    _append_har_entry(str(path), _entry(2))

    assert _entries(path) == [{"n": 1}, {"n": 2}]


def test_a_file_cut_off_inside_a_string_holding_the_closing_marker_is_kept_aside(tmp_path):
    path = tmp_path / "api_details.har"
    _append_har_entry(str(path), _entry(1))
    cut = path.read_bytes().rsplit(b"\n]}}", 1)[0] + b',\n{"text": "prefix ]}}'  # a crash stopped inside a string
    path.write_bytes(cut)

    _append_har_entry(str(path), _entry(2))

    assert _entries(path) == [{"n": 2}]
    assert [p.read_bytes() for p in tmp_path.glob("*.bak")] == [cut]


def test_two_rewrites_at_once_never_share_a_temporary_file(tmp_path, monkeypatch):
    """Writer A has written its temporary file when writer B rewrites the same HAR and renames its own.

    With one shared ``<har>.tmp``, B renamed A's file away, A's rename raised ``FileNotFoundError``, and the
    handler for a missing HAR then truncated the file, losing every entry. Which writer's entry survives two
    writers is the concurrent-writer follow-up; here neither may fail or lose what was there before.
    """
    path = tmp_path / "api_details.har"
    _crlf_har(path, 1, 2)
    real_replace = os.replace
    seen = []

    def replace(src, dst):
        if not seen and str(src).endswith(".tmp"):
            seen.append(src)
            _append_har_entry(str(path), _entry(4))  # writer B, while A's file waits to be renamed
        real_replace(src, dst)

    monkeypatch.setattr(flow_control.os, "replace", replace)

    _append_har_entry(str(path), _entry(3))  # writer A

    assert seen
    assert _entries(path)[:2] == [{"n": 1}, {"n": 2}]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["api_details.har"]


def test_a_failed_rewrite_leaves_the_har_as_it_was(tmp_path, monkeypatch):
    path = tmp_path / "api_details.har"
    _crlf_har(path, 1, 2)
    before = path.read_bytes()

    def no_rename(src, dst):
        raise FileNotFoundError(src)

    monkeypatch.setattr(flow_control.os, "replace", no_rename)

    har, entry = str(path), _entry(3)
    with pytest.raises(FileNotFoundError):
        _append_har_entry(har, entry)

    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["api_details.har"]


def test_a_har_that_disappears_before_its_rewrite_is_started_again(tmp_path):
    path = tmp_path / "api_details.har"

    _rewrite_har(str(path), _entry(1))

    assert path.read_bytes() == HAR_HEADER + _entry(1) + HAR_TRAILER


def test_a_har_created_by_another_writer_after_the_first_look_is_extended(tmp_path, monkeypatch):
    path = tmp_path / "api_details.har"
    real_open = open
    looks = []

    def racing_open(file, mode="r", *args, **kwargs):
        if file == str(path) and mode == "r+b" and not looks:
            looks.append(mode)
            path.write_bytes(HAR_HEADER + _entry(1) + HAR_TRAILER)  # another writer creates the HAR now
            raise FileNotFoundError(file)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", racing_open)

    _append_har_entry(str(path), _entry(2))

    assert _entries(path) == [{"n": 1}, {"n": 2}]
