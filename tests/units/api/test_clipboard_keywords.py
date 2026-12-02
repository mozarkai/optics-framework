"""ActionKeyword clipboard keywords on the fake phone: get/set, @: secrets, store_as."""

import pytest

from optics_framework.common import utils
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import SENSITIVE_PREFIX, use_secrets
from optics_framework.common.models import ElementData
from optics_framework.optics import Optics
from tests.units.fakes import Node, Phone, phone_keywords

pytestmark = pytest.mark.white_box

APPIUM_ONLY = {
    "driver_sources": [
        {"appium": {"enabled": True, "capabilities": {"platformName": "Android"}}}
    ],
    "elements_sources": [],
}


@pytest.fixture
def keywords(tmp_path, fake_time):
    def build(phone=None, **options):
        phone = phone or Phone([Node("Home", (10, 10))])
        return phone, phone_keywords(phone, tmp_path, **options).action_keyword

    return build


def test_get_and_set_clipboard_text_round_trip(keywords):
    phone, action = keywords()
    action.set_clipboard_text("WELCOME2026")
    assert phone.clipboard == "WELCOME2026"
    assert action.get_clipboard_text() == "WELCOME2026"


def test_set_clipboard_text_strips_secret_prefix(keywords):
    phone, action = keywords()
    secrets: set[str] = set()
    use_secrets(secrets)

    action.set_clipboard_text(f"{SENSITIVE_PREFIX}invite-token")

    assert phone.clipboard == "invite-token"
    assert "invite-token" in secrets


def test_get_clipboard_text_store_as_registers_secret_named_values(keywords):
    phone, action = keywords()
    phone.clipboard = "tokensecret"
    elements = ElementData()

    result, stored = utils.call_and_store(
        elements, action.get_clipboard_text, [], {}, "api_token"
    )

    assert result == "tokensecret"
    assert "api_token" in stored
    assert elements.get_element("api_token") == ["tokensecret"]
    assert "tokensecret" in elements.secrets


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("get_clipboard_text", ()),
        ("set_clipboard_text", ("paste-me",)),
    ],
)
def test_optics_clipboard_keywords_raise_e0105_when_driver_lacks_them(method, args):
    class _Bare(DriverInterface):
        pass

    _Bare.__abstractmethods__ = frozenset()
    optics = Optics()
    optics.setup(config=APPIUM_ONLY)
    try:
        optics.action_keyword.driver = _Bare()
        call = getattr(optics, method)
        with pytest.raises(OpticsError) as excinfo:
            call(*args)
        assert excinfo.value.code == Code.E0105
    finally:
        optics.quit()
