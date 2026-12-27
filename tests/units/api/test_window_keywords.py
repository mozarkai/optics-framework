"""Window keyword input validation before a driver receives any command."""
import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Phone, PhoneDriver, phone_keywords


@pytest.mark.parametrize("timeout", ["soon", "", "nan", "inf", "-inf", "1e309", "-1"])
def test_an_invalid_window_timeout_is_refused_before_the_window_lookup(tmp_path, monkeypatch, timeout):
    looked = []
    def window_titles(self):
        looked.append(True)
        raise RuntimeError("An invalid timeout must not start a window lookup")
    monkeypatch.setattr(PhoneDriver, "window_titles", window_titles)
    app = phone_keywords(Phone([]), tmp_path).app_management
    with pytest.raises(OpticsError) as caught:
        app.switch_window("Missing", timeout)
    assert caught.value.code == Code.E0403
    assert looked == []


@pytest.mark.parametrize("timeout", ["0", "0.25", "10"])
def test_a_valid_timeout_still_switches_to_a_matching_window(tmp_path, monkeypatch, timeout):
    switched = []
    monkeypatch.setattr(PhoneDriver, "window_titles", lambda self: ["Home", "Checkout"])
    monkeypatch.setattr(PhoneDriver, "switch_window", lambda self, title: switched.append(title))
    phone_keywords(Phone([]), tmp_path).app_management.switch_window("check", timeout)
    assert switched == ["Checkout"]
