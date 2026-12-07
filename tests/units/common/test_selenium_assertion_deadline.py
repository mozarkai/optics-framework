import pytest

from optics_framework.engines.drivers import selenium_locator


def test_assertion_sleep_respects_remaining_deadline(monkeypatch):
    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr(selenium_locator, "time", clock)
    monkeypatch.setattr(
        selenium_locator, "check", lambda *args: [False]
    )

    with pytest.raises(TimeoutError):
        selenium_locator.wait_for(None, ["missing"], 0.05, "any")

    assert clock.now == pytest.approx(0.05)
