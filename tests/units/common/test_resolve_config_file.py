import re
import time

import pytest

from optics_framework.common.config_handler import config_from, resolve_config_file
from optics_framework.common.error import OpticsError


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("HUB", "hub.example.com")
    monkeypatch.setenv("EMPTY", "")
    monkeypatch.delenv("UNSET", raising=False)


@pytest.mark.parametrize("value", ["$UNSET", "${UNSET}", "${EMPTY}"])
def test_unset_or_empty_variable_stops_with_its_name(env, tmp_path, value):
    folder = str(tmp_path)
    with pytest.raises(OpticsError, match=re.escape(value)):
        resolve_config_file({"key": value}, folder)


def test_a_line_of_unclosed_references_resolves_in_one_read(tmp_path):
    value = "https://h/?token=" + "${a:-" * 16000
    started = time.perf_counter()
    resolved = resolve_config_file({"key": value}, str(tmp_path))
    assert time.perf_counter() - started < 2
    assert resolved == {"key": value}


def test_playwright_url_and_headers_are_left_for_the_driver(env, tmp_path):
    entry = {"enabled": True, "url": "wss://$HUB?token=$${X}",
             "capabilities": {"headers": {"Authorization": "Bearer ${HUB}"}, "browser": "$HUB"}}
    resolved = resolve_config_file({"driver_sources": [{"playwright": entry}]}, str(tmp_path))
    assert resolved["driver_sources"][0]["playwright"] == {
        "enabled": True, "url": "wss://$HUB?token=$${X}",
        "capabilities": {"headers": {"Authorization": "Bearer ${HUB}"}, "browser": "hub.example.com"},
    }


@pytest.mark.parametrize("reference, value", [
    ("$CAPS", '["secret"]'),
    ("$CAPS", "secret"),
    ("$CAPS", '{"udid": "secret", "udid": "secret2"}'),
    ('{"password": "secret", "owner": "$CAPS", "timeout": 1, "timeout": 2}', "qa"),
    ('{"$CAPS": 1, "$CAPS": 2}', "secret"),
], ids=["list", "text", "key written twice", "key written twice beside a reference", "key written from a reference twice"])
def test_from_needs_a_json_object_and_keeps_its_value_out_of_the_error(monkeypatch, tmp_path, reference, value):
    monkeypatch.setenv("CAPS", value)
    folder = str(tmp_path)
    with pytest.raises(OpticsError, match=r"\$from: \$CAPS") as error:
        resolve_config_file({"capabilities": {"$from": reference}}, folder)
    assert "secret" not in error.value.message


def test_without_base_dir_expands_env_and_keeps_relative_paths(env):
    resolved = resolve_config_file(
        {"driver_sources": [{"appium": {"enabled": True, "url": "https://$HUB/wd/hub", "capabilities": {"app": "./app.apk"}}}]}
    )
    assert resolved["driver_sources"][0]["appium"] == {
        "enabled": True,
        "url": "https://hub.example.com/wd/hub",
        "capabilities": {"app": "./app.apk"},
    }


def test_a_device_entry_resolves_as_the_top_level_does(env, tmp_path):
    browser = {"enabled": True, "url": "wss://$HUB", "capabilities": {"browser": "$HUB"}}
    entry = {"driver_sources": [{"playwright": browser}], "element_sources": [{"playwright_find_element": {"enabled": True}}],
             "values": {"username": "rider@$HUB", "folder": "./not-a-file"}}
    resolved = resolve_config_file({"devices": {"PH1": entry}}, str(tmp_path))
    assert resolved["devices"]["PH1"] == {
        "driver_sources": [{"playwright": {"enabled": True, "url": "wss://$HUB", "capabilities": {"browser": "hub.example.com"}}}],
        "elements_sources": [{"playwright_find_element": {"enabled": True}}],
        "values": {"username": "rider@hub.example.com", "folder": "./not-a-file"},
    }


def test_from_device_entry_is_replaced_by_file_entry_ignoring_case(monkeypatch, tmp_path):
    base = '{"ph1": {"driver_sources": [{"playwright": {"enabled": true}}], "values": {"role": "old"}}}'
    monkeypatch.setenv("RUN_DEVICES", base)
    resolved = resolve_config_file(
        {"devices": {"$from": "$RUN_DEVICES", "PH1": {"driver_sources": [{"playwright": {"enabled": True}}], "values": {"role": "new"}}}},
        str(tmp_path),
    )
    cfg = config_from(resolved)
    assert list(cfg.devices) == ["PH1"]
    assert cfg.devices["PH1"].values == {"role": "new"}


def test_default_appium_url_collides_with_explicit_localhost_for_same_udid():
    raw = {
        "devices": {
            "A": {"driver_sources": [{"appium": {"enabled": True, "capabilities": {"platformName": "Android", "udid": "R1"}}}]},
            "B": {"driver_sources": [{"appium": {"enabled": True, "url": "http://127.0.0.1:4723", "capabilities": {"platformName": "Android", "udid": "R1"}}}]},
        }
    }
    with pytest.raises(OpticsError, match="both name udid R1"):
        config_from(raw)
