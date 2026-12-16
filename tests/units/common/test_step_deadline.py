"""One step, one budget: polls, fallback combinations and the strategy ladder stop together."""
import time

import pytest

from optics_framework.common import fallback, poll_wait
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.runner.step_params import timeout_budget
from tests.units.fakes import Phone, phone_screen

pytestmark = pytest.mark.white_box


class Clock:
    """A monotonic clock a test advances by hand, recording sleeps."""

    def __init__(self, now=100.0):
        self.now = now
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.sleeps.append(duration)
        self.now += duration


def test_polls_stop_at_the_context_deadline(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(poll_wait, "time", clock)
    ctx_deadline = clock.monotonic() + 0.05

    with poll_wait.within_deadline(ctx_deadline):
        assert poll_wait.current_deadline() == ctx_deadline
        with poll_wait.within_deadline(None):  # nested work (a popup module step) starts uncapped
            assert poll_wait.current_deadline() is None
        assert poll_wait.current_deadline() == ctx_deadline
        looks = poll_wait.Looks(0.3, clock.monotonic() + 10)
        attempts = 0
        while not looks.over():
            attempts += 1
            assert attempts <= 3

    assert poll_wait.current_deadline() is None
    assert clock.sleeps  # the poll slept, then gave up at the context deadline, not its own


def test_the_fallback_ladder_stops_starting_combinations_once_the_budget_is_spent(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(fallback.time, "monotonic", clock.monotonic)
    tried = []

    def attempt(combo):
        tried.append(combo)
        clock.now += 1.0
        raise OpticsError(Code.E0201, message="gone")

    with pytest.raises(fallback.FallbackExhausted):
        fallback.run([[1, 2, 3, 4]], attempt, "keyword 'Press'", budget_s=2.5)

    assert tried == [(1,), (2,), (3,)]


def test_the_first_combination_runs_even_when_the_budget_is_already_spent(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(fallback.time, "monotonic", clock.monotonic)
    tried = []

    def attempt(combo):
        tried.append(combo)
        clock.now += 10.0
        raise OpticsError(Code.E0201, message="gone")

    with pytest.raises(fallback.FallbackExhausted):
        fallback.run([[1, 2, 3]], attempt, "keyword 'Press'", budget_s=0.5)

    assert tried == [(1,)]


def test_timeout_budget_reads_the_timeout_column_of_the_candidates():
    def assert_kw(element, timeout=30):
        return element, timeout

    # Candidates hold one value list per parameter: the timeout's own first candidate is the budget,
    # written values may be numeric text, and an unwritten timeout falls back to its default.
    assert timeout_budget(assert_kw, [["gone", "also-gone"], [5]]) == 5.0
    assert timeout_budget(assert_kw, [["gone"], ["2"]]) == 2.0
    assert timeout_budget(assert_kw, [["gone"], ["timeout=2"]]) == 2.0
    assert timeout_budget(assert_kw, [["gone"]]) == 30.0
    assert timeout_budget(assert_kw, [["gone"], ["soon"]]) is None


def test_a_deadline_cancelled_retry_still_reports_the_deferred_failure(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(fallback.time, "monotonic", clock.monotonic)

    def attempt(combo):
        clock.now += 10.0  # spend the whole budget inside the first try
        monkeypatch.setattr(poll_wait._try.get(), "cut", True)  # the wait ended on a later value
        raise OpticsError(Code.E0201, message="gone")

    candidates = [[1, 2]]
    with pytest.raises(fallback.FallbackExhausted) as caught:
        fallback.run(candidates, attempt, "keyword 'Press'", budget_s=5)

    assert caught.value.code == Code.E0201


def test_a_spent_deadline_stops_the_strategy_ladder_before_any_source_looks(monkeypatch):
    screen = phone_screen(Phone([]))
    source = screen.element_source.instances[0]
    calls = []
    real_locate = source.locate

    def counting_locate(*args, **kwargs):
        calls.append(args)
        return real_locate(*args, **kwargs)

    monkeypatch.setattr(source, "locate", counting_locate)

    control_results = screen.locate("Submit")
    with pytest.raises(OpticsError):
        list(control_results)
    assert calls  # control: without a deadline the source is asked
    calls.clear()

    results = screen.locate("Submit")
    with poll_wait.within_deadline(time.monotonic() - 1), pytest.raises(OpticsError) as caught:
        list(results)

    assert caught.value.code == Code.E0201
    assert calls == []
