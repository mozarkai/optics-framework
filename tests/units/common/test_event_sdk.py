import json

import pytest

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.eventSDK import EventSDK


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_event_sdk_reads_non_ascii_and_bom_event_attributes(tmp_path, encoding):
    attrs_path = tmp_path / "event_attrs.json"
    attrs_path.write_text(
        json.dumps({"city": "東京", "note": "café"}, ensure_ascii=False),
        encoding=encoding,
    )
    sdk = EventSDK(ConfigHandler(Config(event_attributes_json=str(attrs_path))))
    assert sdk.get_json_attribute("city") == "東京"
    assert sdk.get_json_attribute("note") == "café"


def test_event_sdk_returns_empty_dict_when_file_missing(tmp_path):
    sdk = EventSDK(ConfigHandler(Config(event_attributes_json=str(tmp_path / "missing.json"))))
    assert sdk.event_attributes_data == {}
    assert sdk.get_json_attribute("city") is None
