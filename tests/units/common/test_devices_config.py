from __future__ import annotations

import json
import pytest

from optics_framework.common.config_handler import (
    Config,
    DeviceEntry,
    config_from,
    is_devices_block,
    resolve_config_file,
)
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import SENSITIVE_PREFIX, mask_secrets
from optics_framework.common.models import ElementData


def _appium_entry(
    url: str = "http://127.0.0.1:4723",
    udid: str | None = None,
    enabled: bool = True,
    extra_caps: dict | None = None,
) -> dict:
    caps = {"platformName": "Android", "appPackage": "com.example", **(extra_caps or {})}
    if udid is not None:
        caps["udid"] = udid
    return {"driver_sources": [{"appium": {"enabled": enabled, "url": url, "capabilities": caps}}]}


def test_element_data_for_device_overrides_and_masks_secrets():
    base = ElementData(elements={"user": ["default"], "btn": ["Submit"]})
    child = base.for_device({"user": ["alice"], "pin": [f"{SENSITIVE_PREFIX}top_secret_99"]})

    assert base.get_element("user") == ["default"]
    assert child.get_element("user") == ["alice"]
    assert child.get_element("btn") == ["Submit"]
    assert mask_secrets("entered top_secret_99 now") == "entered **** now"


def test_is_devices_block_recognizes_config_shapes():
    assert is_devices_block({"devices": {"dev_a": {"values": {"x": "1"}}}}) is True
    assert is_devices_block({"devices": {"dev_a": {}}}) is True
    assert is_devices_block({"devices": {}}) is False
    assert is_devices_block({"devices": {"dev_a": "invalid"}}) is False
    assert is_devices_block({"Elements": {"devices": "//div"}}) is False


@pytest.mark.parametrize("bad_id", ["bad space", "sub/dir", "../escape", "-leading", ""])
def test_invalid_device_id_raises_e0501(bad_id: str):
    payload = {"devices": {bad_id: _appium_entry(udid="emu-1")}}
    with pytest.raises(OpticsError) as exc_info:
        config_from(payload)
    assert exc_info.value.code is Code.E0501


def test_device_ids_that_share_an_output_folder_are_refused():
    payload = {"devices": {"Web": _appium_entry(udid="emu-1"), "web": _appium_entry(udid="emu-2")}}
    with pytest.raises(OpticsError) as exc_info:
        config_from(payload)
    assert exc_info.value.code is Code.E0501
    assert "differ only by case" in str(exc_info.value)


def test_device_entry_normalizes_element_sources_and_values():
    entry = DeviceEntry(
        element_sources=[{"appium_find_element": {"enabled": True}}],
        values={"username": "alice", "cta": ["id:go", "Go"]},
    )
    assert entry.elements_sources is not None
    assert "appium_find_element" in entry.elements_sources[0]
    assert entry.values == {"username": ["alice"], "cta": ["id:go", "Go"]}


def test_device_values_rejects_empty_list_or_nested_dict():
    with pytest.raises(OpticsError) as exc_info:
        config_from({"devices": {"a": {"values": {"bad": []}}}})
    assert exc_info.value.code is Code.E0501


def test_from_inherits_and_deep_merges_driver_sources_and_values(tmp_path):
    apk = tmp_path / "app.apk"
    apk.write_text("apk", encoding="utf-8")
    raw = {
        "devices": {
            "base": {
                "driver_sources": [
                    {
                        "appium": {
                            "enabled": True,
                            "url": "http://127.0.0.1:4723",
                            "capabilities": {"platformName": "Android", "app": "./app.apk"},
                        }
                    }
                ],
                "elements_sources": [{"appium_find_element": {"enabled": True}}],
                "values": {"env": "staging", "user": "base_user"},
            },
            "pixel": {
                "$from": "base",
                "driver_sources": [{"appium": {"capabilities": {"udid": "emu-5554"}}}],
                "values": {"user": "pixel_user"},
            },
        }
    }
    resolved = resolve_config_file(raw, str(tmp_path))
    cfg = config_from(resolved)

    pixel = cfg.for_device("pixel")
    caps = pixel.driver_sources[0]["appium"].capabilities
    assert pixel.driver_sources[0]["appium"].enabled is True
    assert caps["app"] == str(apk.resolve())
    assert caps["udid"] == "emu-5554"
    assert cfg.devices["pixel"].values == {"env": ["staging"], "user": ["pixel_user"]}


def test_from_cycle_and_unknown_target_refuse_loudly():
    cyclic = {"devices": {"a": {"$from": "b"}, "b": {"$from": "a"}}}
    with pytest.raises(OpticsError, match="circular"):
        config_from(cyclic)

    missing = {"devices": {"a": {"$from": "ghost"}}}
    with pytest.raises(OpticsError, match="ghost"):
        config_from(missing)


def test_from_env_json_and_relative_paths_in_resolve_config_file(monkeypatch, tmp_path):
    extra = json.dumps({"values": {"token": "abc"}, "elements_sources": [{"playwright_find_element": {"enabled": True}}]})
    monkeypatch.setenv("DEV_BASE_JSON", extra)
    monkeypatch.setenv("SECRET_PATH", "p")
    monkeypatch.setenv("SECRET_HDR", "h")
    raw = {
        "devices": {
            "web": {
                "$from": "$DEV_BASE_JSON",
                "driver_sources": [
                    {
                        "playwright": {
                            "enabled": True,
                            "url": "ws://localhost:9222/$SECRET_PATH",
                            "capabilities": {"headers": {"Authorization": "Bearer $SECRET_HDR"}},
                        }
                    }
                ],
            }
        }
    }
    resolved = resolve_config_file(raw, str(tmp_path))
    pw = resolved["devices"]["web"]["driver_sources"][0]["playwright"]
    assert pw["url"] == "ws://localhost:9222/$SECRET_PATH"
    assert pw["capabilities"]["headers"]["Authorization"] == "Bearer $SECRET_HDR"
    assert resolved["devices"]["web"]["values"] == {"token": "abc"}


def test_hardware_uniqueness_checks_across_drivers():
    # Same UDID across different ports -> refuse
    same_udid = {
        "devices": {
            "a": _appium_entry(url="http://localhost:4723", udid="emu-1"),
            "b": _appium_entry(url="http://localhost:4725", udid="emu-1"),
        }
    }
    with pytest.raises(OpticsError, match="same hardware"):
        config_from(same_udid)

    # Same loopback Appium without UDID -> refuse
    same_local_no_udid = {
        "devices": {
            "a": _appium_entry(url="http://127.0.0.1:4723/wd/hub"),
            "b": _appium_entry(url="http://localhost:4723"),
        }
    }
    with pytest.raises(OpticsError, match="same hardware"):
        config_from(same_local_no_udid)

    # UDID inside appium:options collides with top-level UDID
    nested_udid = {
        "devices": {
            "a": _appium_entry(url="http://localhost:4723", udid="dev-9"),
            "b": _appium_entry(url="http://localhost:4725", extra_caps={"appium:options": {"udid": "dev-9"}}),
        }
    }
    with pytest.raises(OpticsError, match="same hardware"):
        config_from(nested_udid)

    # Same Appium server with DIFFERENT UDIDs -> allowed
    diff_udid = config_from({
        "devices": {
            "a": _appium_entry(url="http://localhost:4723", udid="emu-1"),
            "b": _appium_entry(url="http://127.0.0.1:4723", udid="emu-2"),
        }
    })
    assert list(diff_udid.devices) == ["a", "b"]

    # Cloud grid with distinct bstack:options deviceName -> allowed
    cloud_cfg = config_from({
        "devices": {
            "a": _appium_entry(url="https://hub.browserstack.com/wd/hub", extra_caps={"bstack:options": {"deviceName": "Pixel 8"}}),
            "b": _appium_entry(url="https://hub.browserstack.com/wd/hub", extra_caps={"bstack:options": {"deviceName": "Galaxy S24"}}),
        }
    })
    assert len(cloud_cfg.devices) == 2

    # Playwright headless instances need no hardware id, remote CDP endpoints collide
    pw_ok = config_from({
        "devices": {
            "c1": {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"browser": "chromium", "headless": True}}}]},
            "c2": {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"browser": "chromium", "headless": True}}}]},
        }
    })
    assert len(pw_ok.devices) == 2

    with pytest.raises(OpticsError, match="same hardware"):
        config_from({
            "devices": {
                "c1": {"driver_sources": [{"playwright": {"enabled": True, "url": "http://127.0.0.1:9222"}}]},
                "c2": {"driver_sources": [{"playwright": {"enabled": True, "url": "http://localhost:9222"}}]},
            }
        })

    # BLE without distinct dongle -> refuse
    with pytest.raises(OpticsError, match="same hardware"):
        config_from({
            "devices": {
                "b1": {"driver_sources": [{"ble": {"enabled": True, "capabilities": {"platform": "ios"}}}]},
                "b2": {"driver_sources": [{"ble": {"enabled": True, "capabilities": {"platform": "android"}}}]},
            }
        })

    # Selenium grid sharing URL -> allowed
    sel_ok = config_from({
        "devices": {
            "s1": {"driver_sources": [{"selenium": {"enabled": True, "url": "http://hub:4444/wd/hub"}}]},
            "s2": {"driver_sources": [{"selenium": {"enabled": True, "url": "http://hub:4444/wd/hub"}}]},
        }
    })
    assert len(sel_ok.devices) == 2


def test_for_device_filters_mismatched_top_level_elements_sources():
    cfg = Config(
        elements_sources=[
            {"appium_find_element": {"enabled": True}},
            {"playwright_find_element": {"enabled": True}},
            {"easyocr": {"enabled": True}},
        ],
        devices={
            "web": {
                "driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}],
            },
            "phone": {
                "driver_sources": [{"appium": {"enabled": True, "url": "http://localhost:4723", "capabilities": {"udid": "u1"}}}],
            },
        },
    )
    web_cfg = cfg.for_device("web")
    assert web_cfg.devices == {}
    assert [next(iter(item)) for item in web_cfg.elements_sources] == ["playwright_find_element", "easyocr"]

    phone_cfg = cfg.for_device("phone")
    assert [next(iter(item)) for item in phone_cfg.elements_sources] == ["appium_find_element", "easyocr"]

    with pytest.raises(OpticsError, match="Unknown device"):
        cfg.for_device("missing")
