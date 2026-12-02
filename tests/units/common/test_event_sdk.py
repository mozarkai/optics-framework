"""EventSDK reads its event attributes JSON as UTF-8, whatever the platform default is."""

import json
from types import SimpleNamespace

import pytest

from optics_framework.common.eventSDK import EventSDK

ATTRIBUTES = {"city": "\u6771\u4eac", "name": "caf\u00e9"}


def _sdk(path):
    config = SimpleNamespace(event_attributes_json=str(path))
    return EventSDK(SimpleNamespace(config=config))


def _write(path, text, encoding):
    path.write_bytes(text.encode(encoding))
    return path


def test_non_ascii_values_are_read_as_utf8(tmp_path):
    # cp1252, the Windows default, cannot decode the bytes of the Japanese text.
    path = _write(
        tmp_path / "attrs.json", json.dumps(ATTRIBUTES, ensure_ascii=False), "utf-8"
    )
    assert _sdk(path).event_attributes_data == ATTRIBUTES


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_a_byte_order_mark_is_tolerated(tmp_path, encoding):
    # Windows editors such as Notepad save UTF-8 JSON with a BOM, which json.load rejects.
    path = _write(tmp_path / "attrs.json", json.dumps({"city": "Pune"}), encoding)
    assert _sdk(path).event_attributes_data == {"city": "Pune"}


def test_a_missing_file_is_logged_and_ignored(tmp_path):
    assert _sdk(tmp_path / "absent.json").event_attributes_data == {}
