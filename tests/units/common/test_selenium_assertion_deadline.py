import pytest

from optics_framework.engines.drivers import selenium_locator


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.mark.parametrize(
    ("timeout", "expected_sleeps"),
    [
        (0.0, []),
        (0.05, [0.05]),
        (0.5, [0.25, 0.25]),
    ],
)
def test_assertion_sleep_respects_remaining_deadline(monkeypatch, timeout, expected_sleeps):
    clock = Clock()
    monkeypatch.setattr(selenium_locator, "time", clock)
    monkeypatch.setattr(selenium_locator, "check", lambda *args: [False])

    with pytest.raises(TimeoutError, match="Timeout reached"):
        selenium_locator.wait_for(None, ["missing"], timeout, "any")

    assert clock.sleeps == pytest.approx(expected_sleeps)
    assert clock.now == pytest.approx(timeout)


@pytest.mark.parametrize(
    ("rule", "result"),
    [
        ("any", [False, True]),
        ("all", [True, True]),
    ],
)
def test_assertion_returns_without_sleep_when_rule_holds(monkeypatch, rule, result):
    clock = Clock()
    monkeypatch.setattr(selenium_locator, "time", clock)
    monkeypatch.setattr(selenium_locator, "check", lambda *args: result)

    assert selenium_locator.wait_for(None, ["first", "second"], 1.0, rule) is None
    assert clock.sleeps == []


def test_assertion_can_succeed_after_one_poll(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(selenium_locator, "time", clock)
    attempts = iter([[False], [True]])
    monkeypatch.setattr(selenium_locator, "check", lambda *args: next(attempts))

    assert selenium_locator.wait_for(None, ["target"], 0.05, "any") is None
    assert clock.sleeps == pytest.approx([0.05])
    assert clock.now == pytest.approx(0.05)
