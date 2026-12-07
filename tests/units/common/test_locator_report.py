import json

import pytest

from optics_framework.common import fallback, keyword_outcome, test_context
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.logging_config import use_secrets
from optics_framework.common.runner.locator_report import LocatorReport


@pytest.mark.parametrize(("code", "found", "reported"), [
    (Code.E0201, True, True),
    (Code.E0205, True, False),  # the source refused the first locator
    (Code.E0201, False, False),  # an optional action returned normally after a second miss
])
async def test_only_a_confirmed_later_match_records_a_rescue(code, found, reported):
    async def attempt(combo):
        locator, = combo
        test_context.locator_observer.get()(0, locator)
        if locator == "#old":
            raise OpticsError(code)
        keyword_outcome.looked(object(), found)
        return found

    token = test_context.element_names.set({"#old": "login", "#new": "login"})
    try:
        with keyword_outcome.capture() as outcome:
            assert await fallback.run_async([["#old", "#new"]], attempt, "login") is found
        assert (outcome.fallback is not None) is reported
    finally:
        test_context.element_names.reset(token)


def test_report_counts_and_masks_misses_across_steps():
    secret = 'old"token'
    old = f"css=#{secret}"
    def attempt(combo):
        locator, value = combo
        test_context.locator_observer.get()(0, locator)
        if locator == old:
            raise ElementNotFound(old)
        keyword_outcome.acted(object())
        return value

    run = LocatorReport()
    token = test_context.element_names.set({old: "sign_in", "#new": "sign_in"})
    use_secrets({secret})
    try:
        for _ in range(2):
            with keyword_outcome.capture() as outcome:
                assert fallback.run([[old, "#new"], ["a", "b"]], attempt, "sign in") == "a"
            data = json.loads(run.record(outcome.fallback))
            assert data["position"] == data["of"] == 2
            assert [miss["locator"] for miss in data["missed"]] == ["css=#****"] * 2
        summary, = run.summary_lines()
        assert "#new' passed 2x" in summary
        assert "css=#****' missed 4x" in summary
        assert secret not in summary
    finally:
        use_secrets(set())
        test_context.element_names.reset(token)
