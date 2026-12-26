"""Camera-only lookups must not oversleep their remaining retry budget."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from optics_framework.api import action_keyword
from optics_framework.common.error import Code, OpticsError


class Clock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.mark.parametrize(
    ("wait_s", "expected_sleeps"),
    [
        pytest.param(0.05, [0.05], id="shorter-than-poll"),
        pytest.param(0.6, [0.3, 0.3], id="two-complete-polls"),
        pytest.param(0.0, [], id="already-expired"),
    ],
)
def test_camera_only_lookup_caps_retry_sleep_at_deadline(monkeypatch, wait_s, expected_sleeps):
    clock = Clock()
    monkeypatch.setattr(action_keyword, "time", clock)
    monkeypatch.setattr(action_keyword, "LOCATE_POLL_S", 0.3)
    drop_frames = Mock()
    monkeypatch.setattr(action_keyword, "drop_held_frames", drop_frames)

    def always_misses(*args, **kwargs):
        yield from ()
        raise OpticsError(Code.E0201, message="Camera target not found")

    monkeypatch.setattr(action_keyword, "_locate_element", always_misses)
    action = object.__new__(action_keyword.ActionKeyword)
    action.strategy_manager = SimpleNamespace(only_vision_finds=lambda element: True)
    monkeypatch.setattr(action, "_capture_screenshot_safe", Mock(return_value=None))
    monkeypatch.setattr(action, "_save_look", Mock())

    deadline = clock.monotonic() + wait_s
    results, _ = action._look(
        "missing-camera-target", "press_element", (0.0, 0.0, 100.0, 100.0), 0, False, wait_s=wait_s
    )

    with pytest.raises(OpticsError) as missed:
        next(results)

    assert missed.value.code == Code.E0201
    assert clock.sleeps == pytest.approx(expected_sleeps)
    assert clock.monotonic() == pytest.approx(deadline)
    assert drop_frames.call_count == len(expected_sleeps)
