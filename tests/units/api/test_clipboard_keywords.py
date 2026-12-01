"""The clipboard keywords through the Optics facade on the fake phone: get/set, @: secrets, store_as."""

import pytest

from optics_framework.common import utils
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.logging_config import SENSITIVE_PREFIX, use_secrets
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
def optics(tmp_path, fake_time):
    """The Optics facade over a session on the fake phone, so each call goes through its wrapper."""
    def build(phone=None, **options):
        phone = phone or Phone([Node("Home", (10, 10))])
        facade = Optics()
        facade.action_keyword = phone_keywords(phone, tmp_path, **options).action_keyword
        return phone, facade

    return build


def test_get_and_set_clipboard_text_round_trip(optics):
    phone, facade = optics()
    facade.set_clipboard_text("WELCOME2026")
    assert phone.clipboard == "WELCOME2026"
    assert facade.get_clipboard_text() == "WELCOME2026"


def test_set_clipboard_text_strips_secret_prefix(optics):
    phone, facade = optics()
    secrets: set[str] = set()
    use_secrets(secrets)

    facade.set_clipboard_text(f"{SENSITIVE_PREFIX}invite-token")

    assert phone.clipboard == "invite-token"
    assert "invite-token" in secrets


def test_get_clipboard_text_store_as_registers_secret_named_values(optics):
    phone, facade = optics()
    phone.clipboard = "tokensecret"
    elements = ElementData()

    returned, kept = utils.call_and_store(elements, facade.get_clipboard_text, [], {}, "api_token")

    assert returned == "tokensecret"
    assert elements.get_element("api_token") == ["tokensecret"]
    assert "tokensecret" in elements.secrets
    assert "tokensecret" not in str(kept)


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
