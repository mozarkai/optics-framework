import contextvars
import json
import logging

import pytest

from optics_framework.common.events import Event, EventStatus, redact_event
from optics_framework.common.logging_config import SecretMaskingFilter, mask_secrets, register_secret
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
    ],
)
def test_mask_secrets_masks_url_credentials_including_hash_and_semicolon(raw_url, expected):
    assert mask_secrets(raw_url) == expected


def test_a_secret_no_url_can_hold_is_masked_without_failing_the_log_call():
    lone_surrogate = "s3cr\ud800t"
    lines: list[str] = []
    logger = logging.getLogger("test.lone_surrogate_secret")
    logger.addFilter(SecretMaskingFilter())
    logger.addHandler(_Collect(lines))
    logger.propagate = False

    def log() -> None:
        register_secret(set(), "password", lone_surrogate)
        logger.warning("password %s at 50%% and %r", lone_surrogate, lone_surrogate)

    contextvars.copy_context().run(log)

    assert lines == ["password **** at 50% and '****'"]


class _Collect(logging.Handler):
    def __init__(self, lines: list[str]):
        super().__init__()
        self.lines = lines

    def emit(self, record):
        self.lines.append(record.getMessage())
