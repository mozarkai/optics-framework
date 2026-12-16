"""The batched probe must pick the same winner and counts as per-candidate probing."""
import asyncio

import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.engines.drivers.playwright_locator import _BATCH_PROBE_JS, _first_match_batched  # noqa: E402

pytestmark = pytest.mark.white_box


class FakeLocator:
    """One candidate: records nth() picks; evaluate_all answers visibility flags for the fallback path."""

    def __init__(self, name, flags=()):
        self.name = name
        self.flags = list(flags)
        self.picked = []

    def nth(self, index):
        self.picked.append(index)
        return (self.name, index)

    async def evaluate_all(self, script, arg=None):
        return self.flags


class FakeScope:
    """The ``*`` locator whose evaluate_all is the batched probe (or raises ``refusal``)."""

    def __init__(self, hits=(), refusal=None):
        self.hits = hits
        self.refusal = refusal
        self.batch_calls = 0

    def locator(self, selector):
        assert selector == "*"
        scope = self

        class All:
            async def evaluate_all(self, script, arg=None):
                scope.batch_calls += 1
                assert script is _BATCH_PROBE_JS
                if scope.refusal is not None:
                    raise scope.refusal
                return scope.hits

        return All()


def run(coro):
    return asyncio.run(coro)


def batched(scope, locators, index=0):
    specs = [{"kind": "text", "value": "Pay", "exact": True}] * len(locators)
    return _first_match_batched(scope, locators, specs, index, False, run)


def test_the_first_candidate_with_a_visible_match_wins():
    # Hits are positions in each candidate's full match list, as locator.nth() counts them
    # (the label candidate's second visible match sits at position 2, after a hidden one).
    locators = [FakeLocator("text"), FakeLocator("label"), FakeLocator("button")]

    scope = FakeScope(hits=[[], [0, 2], [0]])
    match, count = batched(scope, locators)

    assert scope.batch_calls == 1  # one evaluate_all for every candidate, not one per candidate
    assert match == ("label", 0)
    assert count == 2
    assert locators[0].picked == []
    assert locators[2].picked == []


def test_an_index_past_one_candidate_falls_through_with_the_same_index():
    locators = [FakeLocator("text"), FakeLocator("label")]

    match, count = batched(FakeScope(hits=[[1], [0, 2]]), locators, index=1)

    assert match == ("label", 2)
    assert count == 2


def test_no_match_counts_only_the_first_candidate_that_matches_anything():
    locators = [FakeLocator("text"), FakeLocator("label")]

    match, count = batched(FakeScope(hits=[[], [0, 2]]), locators, index=5)

    assert match is None
    assert count == 2


def test_a_batch_refusal_falls_back_to_per_candidate_probing():
    first = FakeLocator("text", flags=[False, True])
    second = FakeLocator("label", flags=[True])

    match, count = batched(FakeScope(refusal=PlaywrightError("boom")), [first, second])

    assert match == ("text", 1)
    assert count == 1


def test_a_dead_session_from_the_batch_still_raises():
    scope = FakeScope(refusal=PlaywrightError("Target page, context or browser has been closed"))
    locators = [FakeLocator("text")]

    with pytest.raises(PlaywrightError):
        batched(scope, locators)
