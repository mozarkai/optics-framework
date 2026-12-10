"""Polling schedule for simple browser CSS assertions, with a deterministic clock."""

import pytest

from optics_framework.common import poll_wait
from tests.units.fakes import Phone, PhoneDriver, PhoneSource, phone_screen


_CSS = ["css=#saved"]


@pytest.mark.parametrize(("driver", "elements", "timeout", "first_delay", "appears_at", "observed"), [
    pytest.param("playwright", _CSS, 2, 0, 0.06, [0, 0.10], id="delayed-dom-uses-early-retry"),
    pytest.param("playwright", _CSS, 2, 0, 0.35, [0, 0.10, 0.50], id="regular-slot-does-not-move"),
    pytest.param("playwright", _CSS, 2, 0.15, 0.35, [0, 0.50], id="skip-expired-early-slot"),
    pytest.param("playwright", _CSS, 2, 0.8, 0.85, [0, 0.80, 1.30], id="slow-first-miss-keeps-cadence"),
    pytest.param("playwright", _CSS, 0.075, 0, 0.06, [0, 0.075], id="deadline-before-early-slot"),
    pytest.param("playwright", ["#saved"], 2, 0, 0.06, [0, 0.50], id="no-explicit-css"),
    pytest.param("playwright", ["css=#saved", "css=#other"], 2, 0, 0.06, [0, 0.50], id="multiple-elements"),
    pytest.param("selenium", _CSS, 2, 0, 0.06, [0, 0.50], id="non-playwright-source"),
])
def test_assertion_poll_schedule(fake_time, driver, elements, timeout, first_delay, appears_at, observed):
    class TimedBrowserSource(PhoneSource):
        REQUIRED_DRIVER_TYPE = driver

        def check_elements(self, elements, visible=False):
            calls.append(fake_time.now)
            present = fake_time.now - started >= appears_at
            if len(calls) == 1:
                fake_time.sleep(first_delay)
            return [present for _ in elements]

    calls = []
    started = fake_time.now
    phone = Phone([])
    screen = phone_screen(phone, sources=[TimedBrowserSource(phone, PhoneDriver(phone))])
    misses = []
    with poll_wait.checking_rounds(lambda: misses.append(fake_time.now)):
        assert screen.assert_presence(elements, "CSS", timeout=timeout)[0] is True
    assert len(misses) == len(observed) - 1
    elapsed = [call - calls[0] for call in calls]
    assert elapsed == pytest.approx(observed, abs=0.02)


def test_two_applicable_browser_strategies_keep_normal_polling(fake_time):
    class TimedBrowserSource(PhoneSource):
        REQUIRED_DRIVER_TYPE = "playwright"

        def check_elements(self, elements, visible=False):
            calls[self].append(fake_time.now - started)
            return [fake_time.now - started >= 0.06] * len(elements)

    started = fake_time.now
    phone = Phone([])
    first = TimedBrowserSource(phone, PhoneDriver(phone))
    second = TimedBrowserSource(phone, PhoneDriver(phone))
    calls = {first: [], second: []}

    screen = phone_screen(phone, sources=[first, second])
    assert screen.assert_presence(_CSS, "CSS", timeout=2)[0] is True
    assert calls[first] == pytest.approx([0, 0.5], abs=0.02)
    assert calls[second] == pytest.approx([0], abs=0.02)


def test_a_slow_round_check_leaves_no_early_retry(fake_time):
    class TimedBrowserSource(PhoneSource):
        REQUIRED_DRIVER_TYPE = "playwright"

        def check_elements(self, elements, visible=False):
            calls.append(fake_time.now)
            return [len(calls) == 2]

    calls = []
    phone = Phone([])
    screen = phone_screen(phone, sources=[TimedBrowserSource(phone, PhoneDriver(phone))])

    with poll_wait.checking_rounds(lambda: fake_time.sleep(0.15)):
        assert screen.assert_presence(_CSS, "CSS", timeout=2)[0] is True
    assert calls[1] - calls[0] == pytest.approx(0.50, abs=0.02)
