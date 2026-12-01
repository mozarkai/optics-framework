"""The clipboard keywords through the Optics facade on the fake phone: get/set, @: secrets, store_as."""

import pytest

from optics_framework.common import utils
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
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


class _HostClipboard(DriverInterface):
    """A driver whose clipboard is ``host``'s or its own; it keeps the clipboard calls that reached it."""

    def __init__(self, host, fail=False):
        self.host, self.fail, self.calls = host, fail, []

    def uses_host_clipboard(self):
        return self.host

    def get_clipboard_text(self):
        self.calls.append("get")
        if self.fail:
            raise OpticsError(Code.E0401, "Could not read the clipboard")
        return "REF-2026"

    def set_clipboard_text(self, text, event_name=None):
        self.calls.append("set")


_HostClipboard.__abstractmethods__ = frozenset()


@pytest.mark.parametrize(("remote", "host", "refused"), [
    (True, True, True),
    (True, False, False),
    (False, True, False),
], ids=["remote, headed", "remote, headless", "local, headed"])
@pytest.mark.parametrize("use", [lambda o: o.get_clipboard_text(), lambda o: o.set_clipboard_text("x")], ids=["get", "set"])
def test_a_remote_session_cannot_reach_the_servers_own_clipboard(optics, remote, host, refused, use):
    _, facade = optics()
    driver = _HostClipboard(host)
    facade.action_keyword.driver = driver
    facade.action_keyword._config.remote_caller = remote

    if refused:
        with pytest.raises(OpticsError) as refusal:
            use(facade)
        assert refusal.value.code == Code.E0501
        assert driver.calls == []
    else:
        use(facade)
        assert len(driver.calls) == 1


@pytest.mark.parametrize("use", [lambda o: o.get_clipboard_text(), lambda o: o.set_clipboard_text("x")], ids=["get", "set"])
def test_a_remote_session_cannot_fall_back_to_a_headed_browser_for_the_clipboard(optics, use):
    _, facade = optics()
    headless, headed = _HostClipboard(False, fail=True), _HostClipboard(True)
    facade.action_keyword.driver = InstanceFallback([headless, headed])
    facade.action_keyword._config.remote_caller = True

    with pytest.raises(OpticsError) as refusal:
        use(facade)

    assert refusal.value.code == Code.E0501
    assert headless.calls == headed.calls == []
