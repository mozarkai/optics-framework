import pytest
from selenium.common.exceptions import InvalidSessionIdException, UnknownMethodException, WebDriverException
from selenium.webdriver.remote.command import Command

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers.selenium import SeleniumDriver


class _RecordingRemote:
    def __init__(self, browser: str = "chrome", fail_actions: bool = False) -> None:
        self.capabilities = {"browserName": browser}
        self.fail_actions = fail_actions
        self.calls: list[tuple[str, dict | None]] = []

    def execute(self, command: str, params: dict | None = None) -> None:
        self.calls.append((command, params))
        if command == Command.W3C_ACTIONS and self.fail_actions:
            raise RuntimeError("remote refused the actions")


class _EventSDK:
    def __init__(self) -> None:
        self.events: list[str] = []

    def get_current_time_for_events(self) -> str:
        return "2026-01-01T00:00:00"

    def capture_event_with_time_input(self, event_name: str, _ts: str) -> None:
        self.events.append(event_name)


def _driver(browser: str = "chrome", fail_actions: bool = False, started: bool = True):
    sdk = _EventSDK()
    driver = SeleniumDriver({"capabilities": {"browserName": browser}}, event_sdk=sdk)  # type: ignore[arg-type]
    remote = _RecordingRemote(browser, fail_actions)
    if started:
        driver.driver = remote  # type: ignore[assignment]
    return driver, remote, sdk


def _failing_execute(error: Exception):
    def execute(*_args, **_kwargs):
        raise error

    return execute


def _actions(remote: _RecordingRemote) -> list[dict]:
    [(command, payload)] = [c for c in remote.calls if c[0] == Command.W3C_ACTIONS]
    assert payload is not None
    [chain] = payload["actions"]
    return chain["actions"]


def test_long_press_holds_the_mouse_down_for_the_duration():
    driver, remote, sdk = _driver()
    driver.long_press_coordinates(30, 40, duration_ms=1500, event_name="held")

    assert [a["type"] for a in _actions(remote)] == ["pointerMove", "pointerDown", "pause", "pointerUp"]
    assert _actions(remote)[2]["duration"] == 1500
    assert _actions(remote)[0]["origin"] == "viewport"
    assert sdk.events == ["held"]


def test_drag_holds_before_moving_in_steps_to_the_end():
    driver, remote, _ = _driver()
    driver.drag_coordinates(0, 0, 100, 200, duration_ms=200, hold_ms=500)

    actions = _actions(remote)
    types = [a["type"] for a in actions]
    assert types[:3] == ["pointerMove", "pointerDown", "pause"]
    assert actions[2]["duration"] == 500
    moves = [a for a in actions[3:] if a["type"] == "pointerMove"]
    assert len(moves) >= 10
    assert [(m["x"], m["y"]) for m in moves][-1] == (100, 200)
    assert types[-1] == "pointerUp"


def _elapsed_ms(actions: list[dict]) -> int:
    return sum(a["duration"] for a in actions if a["type"] in ("pause", "pointerMove"))


@pytest.mark.parametrize("duration_ms, hold_ms", [(800, 500), (100, 0), (2000, 250)])
def test_drag_takes_exactly_the_hold_plus_the_duration(duration_ms, hold_ms):
    driver, remote, _ = _driver()
    driver.drag_coordinates(0, 0, 10, 10, duration_ms=duration_ms, hold_ms=hold_ms)

    actions = _actions(remote)
    assert _elapsed_ms(actions) == hold_ms + duration_ms
    assert len([a for a in actions if a["type"] == "pointerMove"]) >= 10


def test_long_press_takes_exactly_the_duration():
    driver, remote, _ = _driver()
    driver.long_press_coordinates(5, 5, duration_ms=1500)

    assert _elapsed_ms(_actions(remote)) == 1500


@pytest.mark.parametrize("gesture", [
    lambda d: d.long_press_coordinates(1, 2, event_name="held"),
    lambda d: d.drag_coordinates(1, 2, 30, 40, event_name="held"),
], ids=["long press", "drag"])
def test_failed_gesture_releases_the_pointer_and_raises_e0405_so_it_is_not_retried(gesture):
    driver, remote, sdk = _driver(fail_actions=True)

    with pytest.raises(OpticsError) as raised:
        gesture(driver)

    assert raised.value.code == Code.E0405
    assert "remote refused the actions" in raised.value.message
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert remote.calls[-1][0] == Command.W3C_CLEAR_ACTIONS
    assert sdk.events == []


@pytest.mark.parametrize("gesture", [
    lambda d: d.long_press_coordinates(1, 2),
    lambda d: d.drag_coordinates(1, 2, 30, 40),
    lambda d: d.pinch_coordinates(1, 2, "out", 2.0),
], ids=["long press", "drag", "pinch"])
def test_a_dead_session_during_a_gesture_is_raised_as_it_is(gesture):
    driver, remote, _ = _driver()
    remote.execute = _failing_execute(InvalidSessionIdException("invalid session id"))  # type: ignore[method-assign]

    with pytest.raises(InvalidSessionIdException):
        gesture(driver)


def test_chrome_pinch_sends_the_ratio_through_cdp():
    driver, remote, sdk = _driver("chrome")
    driver.pinch_coordinates(100, 200, "out", 2.5, spread=300, event_name="zoomed")

    assert remote.calls == [(
        "executeCdpCommand",
        {"cmd": "Input.synthesizePinchGesture",
         "params": {"x": 100, "y": 200, "scaleFactor": 2.5, "gestureSourceType": "mouse"}},
    )]
    assert sdk.events == ["zoomed"]


@pytest.mark.parametrize("browser, pinch", [
    ("chrome", True), ("MicrosoftEdge", True), ("msedge", True), ("chromium", True), ("firefox", False),
])
def test_pinch_is_supported_only_on_chromium(browser, pinch):
    started, _, _ = _driver(browser)
    configured, _, _ = _driver(browser, started=False)

    assert started.supports("pinch_coordinates") is pinch
    assert configured.supports("pinch_coordinates") is pinch
    assert started.supports("long_press_coordinates") is True
    assert started.supports("drag_coordinates") is True


def test_firefox_pinch_raises_e0105_naming_the_browser():
    driver, remote, _ = _driver("firefox")

    with pytest.raises(OpticsError) as raised:
        driver.pinch_coordinates(1, 2, "in", 0.5)

    assert raised.value.code == Code.E0105
    assert "firefox" in raised.value.message
    assert remote.calls == []


@pytest.mark.parametrize("error, code", [
    (KeyError("executeCdpCommand"), Code.E0105),
    (UnknownMethodException("unknown command: executeCdpCommand"), Code.E0105),
    (WebDriverException("unknown command: Input.synthesizePinchGesture wasn't found"), Code.E0105),
    (TimeoutError("timed out"), Code.E0405),
    (WebDriverException("invalid argument: scaleFactor"), Code.E0405),
])
def test_pinch_failure_is_unsupported_for_an_unknown_command_and_not_retried_otherwise(error, code):
    driver, remote, _ = _driver("chrome")
    remote.execute = _failing_execute(error)  # type: ignore[method-assign]

    with pytest.raises(OpticsError) as raised:
        driver.pinch_coordinates(1, 2, "out", 2.0)

    assert raised.value.code == code
    assert raised.value.__cause__ is error
