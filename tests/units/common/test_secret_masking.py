import json

import pytest

from optics_framework.common.events import Event, EventStatus, redact_event
from optics_framework.common.logging_config import mask_secrets, redact_secret_values, register_secret
from optics_framework.common.models import ElementData


def test_a_marked_element_stays_masked_after_the_first_stored_value():
    elements = ElementData()
    elements.add_element("pin", "@:5555")
    register_secret(elements.secrets, "title", "Backpack")

    assert mask_secrets("PIN 5555") == "PIN ****"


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
        ("https://hub.example.com/wd/hub?page=2&monkey=1", "https://hub.example.com/wd/hub?page=2&monkey=1"),
        ("http://host:8080/v1", "http://host:8080/v1"),
    ],
)
def test_mask_secrets_masks_url_credentials_including_hash_and_semicolon(raw_url, expected):
    assert mask_secrets(raw_url) == expected


def test_redaction_hides_secret_named_values_at_any_depth_but_not_env_variable_names():
    payload = {
        "outer": {"password": "hunter2", "kept": "hunter2"},
        "api_token": "hunter2",
        "api_key_env": "MY_API_KEY",
    }

    assert redact_secret_values(payload) == {
        "outer": {"password": "****", "kept": "hunter2"},
        "api_token": "****",
        "api_key_env": "MY_API_KEY",
    }
