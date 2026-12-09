import json
import time
from types import SimpleNamespace

import pytest

from optics_framework.common.config_handler import env_names, mask_env_defaults
from optics_framework.common.events import Event, EventStatus, redact_event
from optics_framework.common.logging_config import mask_secrets, register_secret
from optics_framework.engines.drivers.appium import Appium
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource


@pytest.mark.parametrize(
    "caps",
    [
        {"platformName": "TizenTV"},
        {"platformName": "iOS", "browserName": "Safari"},
    ],
    ids=["tizen_tv_web", "ios_safari_web"],
)
@pytest.mark.parametrize("source_cls", [AppiumPageSource, AppiumFindElement], ids=["page_source", "find_element"])
def test_appium_web_page_source_masks_typed_password(caps, source_cls):
    html = '<html><body><input id="pw" type="password" value="Hunter2"></body></html>'
    field = ["input", {"id": "pw", "type": "password", "value": "Hunter2"}, [0, 0, 300, 40], False, []]
    tv_snapshot = json.dumps(["html", {}, None, False, [["body", {}, None, False, [field]]]])
    wrapper = Appium.__new__(Appium)
    wrapper.capabilities = caps
    wrapper.driver = SimpleNamespace(capabilities=caps, page_source=html, execute_script=lambda _script: tv_snapshot)

    source = source_cls(driver=wrapper)
    returned, _ = source.get_page_source()
    assert "Hunter2" not in returned
    assert "****" in returned


def test_redaction_keeps_lookup_times_valid_json_when_a_secret_matches_its_digits():
    secrets = set()
    register_secret(secrets, "password", "12.5")
    event = Event(
        entity_type="keyword",
        entity_id="step-1",
        name="Press Element",
        status=EventStatus.RUNNING,
        extra={"lookup_times": json.dumps({"Element": 12.5})},
    )

    redacted = redact_event(event)

    assert json.loads(redacted.extra["lookup_times"]) == {"Element": 12.5}


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://user:rawpass@hub.example.com/wd/hub", "https://user:****@hub.example.com/wd/hub"),
        ("https://u:pa#ss@hub.example.com/wd/hub", "https://u:****@hub.example.com/wd/hub"),
        ("https://hub.example.com/wd/hub?api_key=rawkey&page=1", "https://hub.example.com/wd/hub?api_key=****&page=1"),
        ("https://hub.example.com/wd/hub?token=alpha;omega", "https://hub.example.com/wd/hub?token=****"),
        ("https://hub.example.com/wd/hub?token=alpha;page=1", "https://hub.example.com/wd/hub?token=****"),
        ("https://hub.example.com/wd/hub?token=?opaque", "https://hub.example.com/wd/hub?token=****"),
        ("https://hub.example.com/wd/hub?token=alpha?omega", "https://hub.example.com/wd/hub?token=****"),
        ("https://hub.example.com/wd/hub?token=alpha;api_key=secret", "https://hub.example.com/wd/hub?token=****"),
    ],
)
def test_mask_secrets_masks_url_credentials_including_hash_and_semicolon(raw_url, expected):
    assert mask_secrets(raw_url) == expected


def test_env_reference_scans_many_unclosed_references_quickly():
    value = "${a:-" * 8000
    started = time.perf_counter()

    assert env_names(value) == []
    assert mask_env_defaults(value) == "****"
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize(
    "raw_url",
    [
        "${U:-https://h/?token=lit}?password=lit2",
        "https://${U:-a?token=lit}:p@h/",
    ],
)
def test_mask_secrets_redacts_values_after_env_default_braces(raw_url):
    masked = mask_secrets(raw_url)

    assert "lit" not in masked
    assert "lit2" not in masked
    assert ":p@" not in masked
