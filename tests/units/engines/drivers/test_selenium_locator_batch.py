"""The batched selenium probe: one script per poll instead of one query round trip per candidate."""
from types import SimpleNamespace

import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import JavascriptException  # noqa: E402

from optics_framework.engines.drivers.selenium_locator import _BATCH_PROBE_JS, count, find  # noqa: E402

pytestmark = pytest.mark.white_box


class FakeWebDriver:
    def __init__(self, batched=None, refusal=None, elements=(), flags=()):
        self.batched = batched if batched is not None else {"found": None, "counts": []}
        self.refusal = refusal
        self.elements = list(elements)
        self.flags = list(flags)
        self.scripts = []
        self.find_calls = 0

    def execute_script(self, script, *args):
        self.scripts.append(script)
        if script is _BATCH_PROBE_JS:
            if self.refusal is not None:
                raise self.refusal
            return self.batched
        return self.flags

    def find_elements(self, *query):
        self.find_calls += 1
        return list(self.elements)


def driver_with(webdriver):
    return SimpleNamespace(require_webdriver=lambda: webdriver)


def test_a_batched_hit_returns_without_per_query_round_trips():
    webdriver = FakeWebDriver(batched={"found": "pay-button", "counts": [0, 1]})

    assert find(driver_with(webdriver), "Pay") == "pay-button"
    assert webdriver.find_calls == 0
    assert webdriver.scripts.count(_BATCH_PROBE_JS) == 1


def test_a_batched_miss_stays_batched_to_the_timeout():
    webdriver = FakeWebDriver(batched={"found": None, "counts": [0, 0, 0, 0, 0, 0]})

    assert find(driver_with(webdriver), "Absent") is None
    # Early+late batches run; only the two delegated link-text queries probe per query.
    assert webdriver.scripts.count(_BATCH_PROBE_JS) == 2
    assert webdriver.find_calls == 2


def test_an_unevaluated_query_falls_back_instead_of_certifying_absence():
    # error=True: a query failed to evaluate in-page, which is not a miss — probe per query.
    webdriver = FakeWebDriver(batched={"found": None, "counts": [], "error": True}, elements=["first"], flags=[True])

    assert find(driver_with(webdriver), "Pay") == "first"
    assert webdriver.find_calls > 0


def test_a_script_refusal_falls_back_to_the_per_query_probe():
    webdriver = FakeWebDriver(refusal=JavascriptException("boom"), elements=["first", "second"], flags=[True, False])

    assert find(driver_with(webdriver), "Pay") == "first"
    assert webdriver.find_calls > 0


def test_count_uses_the_batched_counts():
    webdriver = FakeWebDriver(batched={"found": None, "counts": [0, 3, 1]})

    assert count(driver_with(webdriver), "Pay") == 3
    assert webdriver.find_calls == 0


def test_a_css_lookup_never_sends_the_batch_script():
    webdriver = FakeWebDriver(elements=["field"], flags=[True])

    assert find(driver_with(webdriver), "#pay") == "field"
    assert _BATCH_PROBE_JS not in webdriver.scripts
