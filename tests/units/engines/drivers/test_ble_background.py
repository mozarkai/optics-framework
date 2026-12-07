"""Background-and-resume commands over a recording HID transport, on every host OS."""
from types import SimpleNamespace

import pytest

pytest.importorskip("airhand")
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.agent_core import runs_on  # noqa: E402
from optics_framework.api.action_keyword import ActionKeyword  # noqa: E402
from optics_framework.engines.drivers import ble  # noqa: E402


class Dongle:
    identity = "recording transport"

    def __init__(self, trace):
        self.trace = trace

    def media(self, key):
        self.trace.append(("media", key))

    def key(self, key):
        self.trace.append(("key", key))

    def tap(self, x, y):
        self.trace.append(("tap", x, y))

    def move(self, x, y):
        self.trace.append(("move", x, y))


class Clock:
    def __init__(self, trace):
        self.now, self.trace = 0.0, trace

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.trace.append(("wait", seconds))
        self.now += seconds


@pytest.mark.parametrize(("platform", "expected"), [
    ("android", [("event", "away"), ("media", "home"), ("wait", 1.0), ("wait", 4.0),
                 ("key", "meta+tab"), ("wait", 1.2), ("tap", 0.5, 0.5), ("wait", 1.5)]),
    ("ios", [("event", "away"), ("media", "home"), ("wait", 1.0), ("media", "home"), ("wait", 2.5),
             ("wait", 1.5), ("media", "home"), ("wait", 0.15), ("media", "home"), ("wait", 1.2),
             ("tap", 0.5, 0.5), ("move", 1.0, 0.0), ("wait", 1.5)]),
    ("macos", None), ("windows", None), ("linux", None),
])
def test_only_phones_can_leave_the_app_and_resume_its_last_switcher_card(monkeypatch, platform, expected):
    trace = []
    dongle = Dongle(trace)
    monkeypatch.setattr(ble.airhand, "Dongle", lambda *args, **kwargs: dongle)
    monkeypatch.setattr(ble, "time", Clock(trace))
    driver = ble.BLEDriver(config={"capabilities": {
        "platform": platform, "brightness": None, "frame": {"width": 1080, "height": 2340},
    }}, event_sdk=SimpleNamespace(capture_event=lambda name: trace.append(("event", name))))
    assert driver.supports("background_app") is (expected is not None)
    assert runs_on(ActionKeyword.send_app_to_background, driver.supports) is (expected is not None)
    if expected is None:
        with pytest.raises(OpticsError) as caught:
            driver.background_app(5, event_name="away")
        assert caught.value.code == Code.E0105
        assert trace == []
    else:
        driver.background_app(5, event_name="away")
        assert trace == expected
