"""AppManagement on a fake phone: window switching and closing over a fake driver."""
import pytest

from tests.units.fakes import Phone, phone_keywords


@pytest.fixture
def app_management(tmp_path):
    def build(*windows):
        phone = Phone([])
        phone.windows = list(windows)
        return phone, phone_keywords(phone, tmp_path).app_management
    return build


class TestSwitchWindow:
    @pytest.mark.parametrize(("event_name", "clear_sdk", "captured"), [
        pytest.param("switched", False, ["switched"], id="captures event_name"),
        pytest.param(None, False, [], id="no event_name"),
        pytest.param("switched", True, None, id="event_sdk is none"),
    ])
    def test_switch_window_event_name(self, app_management, event_name, clear_sdk, captured):
        phone, app = app_management("Main", "Help")
        if clear_sdk:
            app.event_sdk = None
        app.switch_window("Help", **({"event_name": event_name} if event_name else {}))
        assert phone.window_switches == ["Help"]
        if not clear_sdk:
            assert app.event_sdk.captured == captured


class TestCloseWindow:
    @pytest.mark.parametrize(("title", "event_name", "clear_sdk", "closes", "captured"), [
        pytest.param("Help", "closed", False, ["Help"], ["closed"], id="named window captures event"),
        pytest.param(None, "closed", False, [None], ["closed"], id="current window captures event"),
        pytest.param("Help", None, False, ["Help"], [], id="no event_name"),
        pytest.param("Help", "closed", True, ["Help"], None, id="event_sdk is none"),
    ])
    def test_close_window_event_name(self, app_management, title, event_name, clear_sdk, closes, captured):
        phone, app = app_management("Main", "Help")
        if clear_sdk:
            app.event_sdk = None
        kwargs = {}
        if title is not None:
            kwargs["title"] = title
        if event_name is not None:
            kwargs["event_name"] = event_name
        app.close_window(**kwargs)
        assert phone.window_closes == closes
        if not clear_sdk:
            assert app.event_sdk.captured == captured
