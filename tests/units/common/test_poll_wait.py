from unittest.mock import Mock

import pytest

from optics_framework.common import poll_wait


class Clock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.sleeps.append(duration)
        self.now += duration


@pytest.mark.parametrize(
    ("interval", "remaining", "expected_sleeps"),
    [
        (0.3, 0.05, [0.05]),
        (0.3, 1.0, [0.3, 0.3, 0.3, 0.1]),
        (0.3, 0.6, [0.3, 0.3]),
    ],
)
def test_default_polling_stops_at_deadline(monkeypatch, interval, remaining, expected_sleeps):
    clock = Clock()
    monkeypatch.setattr(poll_wait, "time", clock)
    deadline = clock.monotonic() + remaining
    looks = poll_wait.Looks(interval, deadline)

    attempts = 0
    while not looks.over():
        attempts += 1
        assert attempts <= len(expected_sleeps)

    assert clock.sleeps == pytest.approx(expected_sleeps)
    assert clock.monotonic() == pytest.approx(deadline)
    assert clock.monotonic() <= deadline


def test_expired_deadline_does_not_sleep(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(poll_wait, "time", clock)

    assert poll_wait.Looks(0.3, clock.monotonic()).over() is True
    assert clock.sleeps == []


def test_custom_waiter_receives_clamped_budget_and_ends_lookup(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(poll_wait, "time", clock)
    waiter = Mock(return_value=True)
    looks = poll_wait.Looks(0.3, clock.monotonic() + 0.05)

    with poll_wait.during(waiter):
        assert looks.over() is False  # The caller gets one final page look.
        assert looks.over() is True

    waiter.assert_called_once()
    assert waiter.call_args.args == pytest.approx((0.05, 0.05))
    assert clock.sleeps == []

@pytest.mark.parametrize("use_waiter", [False, True])
@pytest.mark.parametrize("elapsed", [0.02, 0.05, 0.08])
def test_alternate_lookup_consumes_polling_budget(monkeypatch, use_waiter, elapsed):
    clock = Clock()
    monkeypatch.setattr(poll_wait, "time", clock)
    deadline = clock.monotonic() + 0.05
    waiter = Mock(return_value=False)

    def alternate_lookup():
        clock.now += elapsed
        return False

    with poll_wait.ending_when(alternate_lookup):
        if use_waiter:
            with poll_wait.during(waiter):
                over = poll_wait.Looks(0.3, deadline).over()
        else:
            over = poll_wait.Looks(0.3, deadline).over()

    if elapsed >= 0.05:
        assert over is True
        waiter.assert_not_called()
        assert clock.sleeps == []
    elif use_waiter:
        assert over is False
        waiter.assert_called_once()
        assert waiter.call_args.args == pytest.approx((0.03, 0.03))
        assert clock.sleeps == []
    else:
        assert over is False
        assert clock.sleeps == pytest.approx([0.03])
