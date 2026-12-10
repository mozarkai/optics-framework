"""The statistics behind ``--repeat``'s flaky-cause report, checked against independent oracles.

``common/runner/flaky_causes.py`` names a likely cause of a test case that passed sometimes
and failed sometimes: a device, a pending request, the screen it started from, or how long
the step took. Its p-values decide what the report claims, so they are checked here against
**brute force**: every way of splitting the observations into the two groups is enumerated
and the exact p-value is counted from that enumeration. The implementation answers from a
q-binomial table and a Fisher hypergeometric tail instead, so the two agree only when the
arithmetic is right. Every case is small and deterministic; the file runs in well under a
second.
"""
from __future__ import annotations

from collections import namedtuple
from itertools import combinations
from math import comb

import pytest

from optics_framework.common.runner.flaky_causes import (
    Comparison,
    _fisher_greater,
    _mann_whitney,
    _network,
    _pending,
    _rank_shift_counts,
    _state_partition,
    _timing,
    compare,
)


def _u(passed, failed):
    """Mann-Whitney U: a tied pair counts half, as the module documents."""
    return sum((one < other) + 0.5 * (one == other) for one in passed for other in failed)


def _splits(pooled, size):
    """Every way to split ``pooled`` into a group of ``size`` values and the rest."""
    return [
        ([pooled[index] for index in chosen],
         [pooled[index] for index in range(len(pooled)) if index not in chosen])
        for chosen in combinations(range(len(pooled)), size)
    ]


def _exact_mann_whitney(passed, failed):
    """Two-sided exact p-value from every split of the pooled values."""
    pooled = list(passed) + list(failed)
    observed = _u(passed, failed)
    lower = upper = 0
    for left, right in _splits(pooled, len(passed)):
        statistic = _u(left, right)
        lower += statistic <= observed
        upper += statistic >= observed
    return min(1.0, 2 * min(lower, upper) / comb(len(pooled), len(passed)))


def _exact_partition(passed, failed):
    """The chance that a random split of the same size keeps every fingerprint group whole."""
    pooled = list(passed) + list(failed)
    whole = sum(1 for picked, rest in _splits(pooled, len(failed)) if set(picked).isdisjoint(rest))
    return whole / comb(len(pooled), len(failed))


def _exact_fisher_greater(fails, passes, other_fails, other_passes):
    """One-sided p by laying the run's failures and passes over the two rows in every way.

    This is the permutation definition of the exact test: under the null the labels carry no
    row, so each arrangement of ``fails + other_fails`` failures and ``passes + other_passes``
    passes over the same two row sizes is equally likely, and the tail is the share of them
    whose first row holds at least the failures actually seen.
    """
    labels = [True] * (fails + other_fails) + [False] * (passes + other_passes)
    row = fails + passes
    extreme = total = 0
    for chosen in combinations(range(len(labels)), row):
        total += 1
        extreme += sum(labels[index] for index in chosen) >= fails
    return extreme / total


class TestRankShiftCounts:
    """The q-binomial table counts the ways each Mann-Whitney U can arise."""

    @pytest.mark.parametrize(("total", "group"), [(2, 1), (3, 1), (4, 2), (5, 2), (6, 3), (7, 3), (8, 4)])
    def test_the_counts_match_enumerating_every_split(self, total, group):
        expected = [0] * (group * (total - group) + 1)
        for chosen in combinations(range(total), group):
            expected[sum(position - index for index, position in enumerate(chosen))] += 1

        assert _rank_shift_counts(total, group) == expected

    def test_every_count_adds_up_to_the_number_of_splits(self):
        assert sum(_rank_shift_counts(8, 3)) == comb(8, 3)


class TestMannWhitney:
    @pytest.mark.parametrize(
        ("passed", "failed"),
        [
            ([1.0], [2.0]),
            ([1.0, 2.0], [3.0, 4.0]),
            ([1.0, 3.0], [2.0, 4.0]),
            ([1.0, 2.0, 3.0], [4.0, 5.0]),
            ([0.1, 0.2, 0.3, 0.4], [0.5, 0.6, 0.7]),
            ([1.0, 2.0, 3.0, 4.0], [2.5, 3.5]),
            ([1.0, 1.0], [1.0, 1.0]),
            ([1.0, 1.0, 1.0], [2.0, 2.0]),
            ([1.0, 2.0], [2.0, 3.0]),
        ],
    )
    def test_the_p_value_matches_an_exact_enumeration(self, passed, failed):
        assert _mann_whitney(list(passed), list(failed)) == pytest.approx(
            _exact_mann_whitney(passed, failed), abs=1e-12
        )

    def test_two_identical_groups_are_not_a_cause(self):
        assert _mann_whitney([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == 1.0

    def test_every_value_the_same_is_not_a_cause(self):
        assert _mann_whitney([5.0, 5.0], [5.0, 5.0]) == 1.0

    def test_a_clean_separation_is_unlikely(self):
        # Four passes all faster than three failures: only the two extreme splits reach that gap.
        assert _mann_whitney([1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0]) == pytest.approx(2 / comb(7, 3))

    def test_the_p_value_stays_within_its_bounds(self):
        for passed, failed in [([1.0], [1000.0]), ([1.0, 2.0], [1.5]), ([3.0, 1.0, 2.0], [4.0])]:
            assert 0.0 < _mann_whitney(passed, failed) <= 1.0


class TestFisher:
    def test_no_failure_in_the_first_row_cannot_be_an_excess(self):
        assert _fisher_greater(0, 3, 3, 0) == 1.0

    def test_every_failure_of_the_first_row_is_the_smallest_tail(self):
        assert _fisher_greater(3, 0, 0, 3) == pytest.approx(1 / comb(6, 3))

    @pytest.mark.parametrize(("fails", "passes", "other_fails", "other_passes"),
                             [(2, 1, 1, 2), (1, 2, 2, 1), (3, 1, 1, 3), (4, 0, 0, 4)])
    def test_the_tail_matches_laying_the_labels_over_the_rows(
        self, fails, passes, other_fails, other_passes
    ):
        assert _fisher_greater(fails, passes, other_fails, other_passes) == pytest.approx(
            _exact_fisher_greater(fails, passes, other_fails, other_passes)
        )

    def test_more_failures_never_give_a_larger_tail(self):
        tails = [_fisher_greater(fails, 4 - fails, 2, 2) for fails in range(5)]

        assert tails == sorted(tails, reverse=True)


class TestNetwork:
    def test_pending_requests_are_summed_over_the_three_kinds(self):
        observations = [
            {"pending_requests": {"document": 1, "fetch": 1, "xhr": 0}},
            {"pending_requests": {"document": 0, "fetch": 0, "xhr": 2}},
        ]

        assert _pending(observations) == [2, 2]

    def test_an_unobserved_step_is_no_measurement(self):
        assert _pending([{"pending_requests": {"document": 0}}, None]) is None

    def test_an_empty_observation_counts_as_nothing_open(self):
        assert _pending([{"pending_requests": {"xhr": 1}}, {}]) == [1, 0]

    def test_the_comparison_counts_the_runs_with_a_request_open(self):
        comparison = _network([1, 0, 2, 0], pass_count=2, at_split=True)

        assert isinstance(comparison, Comparison)
        assert comparison.kind == "network"
        assert comparison.values == {
            "passed_with_open_requests": 1, "passed": 2,
            "failed_with_open_requests": 1, "failed": 2,
        }
        assert comparison.summary == "1/2 failures and 1/2 passes had a request open"
        assert comparison.p_value == pytest.approx(_fisher_greater(1, 1, 1, 1))

    def test_every_failure_with_a_request_open_is_unlikely(self):
        comparison = _network([0, 0, 1, 1], pass_count=2, at_split=True)

        assert comparison.values["passed_with_open_requests"] == 0
        assert comparison.p_value == pytest.approx(1 / comb(4, 2))


class TestStatePartition:
    def test_a_group_on_both_sides_proves_nothing_close_to_a_cause(self):
        assert _state_partition(["a", "a"], ["a", "b"]) == 1.0
        assert _state_partition(["a", "b"], ["a", "b"]) == 1.0

    def test_a_group_seen_once_cannot_be_tested(self):
        assert _state_partition(["a"], ["b", "b"]) == 1.0

    @pytest.mark.parametrize(
        ("passed", "failed"),
        [
            (["a", "a"], ["b", "b"]),
            (["a", "a", "a"], ["b", "b", "b"]),
            (["a", "a", "b", "b"], ["c", "c", "d", "d"]),
            (["a", "a", "a", "b", "b"], ["c", "c", "d", "d", "d"]),
        ],
    )
    def test_the_p_value_matches_enumerating_every_split(self, passed, failed):
        assert _state_partition(passed, failed) == pytest.approx(_exact_partition(passed, failed))


class TestTiming:
    @staticmethod
    def _rows(durations, status="PASS", code=None):
        return [{"status": status, "code": code, "elapsed": duration} for duration in durations]

    def test_the_summary_reports_the_two_medians(self):
        comparison = _timing(self._rows([0.5, 1.5, 2.5, 3.5]), pass_count=2, at_split=True)

        assert comparison.kind == "timing"
        assert comparison.values["passing_median_s"] == 1.0
        assert comparison.values["failing_median_s"] == 3.0
        assert comparison.values["passing_range_s"] == [0.5, 1.5]
        assert comparison.values["failing_range_s"] == [2.5, 3.5]
        assert comparison.p_value == pytest.approx(_exact_mann_whitney([0.5, 1.5], [2.5, 3.5]))

    def test_different_statuses_are_not_a_timing_cause(self):
        rows = [
            {"status": "PASS", "code": None, "elapsed": 1.0},
            {"status": "PASS", "code": None, "elapsed": 2.0},
            {"status": "FAIL", "code": "E0201", "elapsed": 3.0},
            {"status": "PASS", "code": None, "elapsed": 4.0},
        ]

        assert _timing(rows, pass_count=2, at_split=True) is None

    def test_a_missing_duration_is_no_measurement(self):
        rows = [{"status": "PASS", "code": None, "elapsed": 1.0}, {"status": "PASS", "code": None}]

        assert _timing(rows, pass_count=1, at_split=True) is None


_Part = namedtuple("_Part", "module keyword")


def _rows(attempts=4, open_requests=0):
    """One observation per attempt of a single step, every attempt alike.

    ``_matched_steps`` only keeps a step seen in every attempt, so a step's rows and the
    attempt list always have the same length.
    """
    return [
        {
            "before": {
                "pending_requests": {"xhr": open_requests},
                "fingerprint": "home",
                "source_kind": "web",
            },
            "status": "PASS",
            "code": None,
            "elapsed": 1.0,
        }
        for _ in range(attempts)
    ]


class TestCompare:
    """A cause is named only for a comparison at the split, and only when it survives Holm."""

    def test_a_device_that_failed_everything_is_the_cause(self):
        causes, comparisons, family = compare(["A"] * 4 + ["B"] * 4, 4, {}, None, None)

        assert family == 2
        assert [item["device"] for item in causes] == ["B"]
        assert comparisons[0]["kind"] == "device"
        # Holm: the smallest p-value is multiplied by the family size, never below it.
        assert comparisons[0]["adjusted_p_value"] == pytest.approx(2 * comparisons[0]["p_value"])
        assert comparisons[0]["adjusted_p_value"] <= 0.05 < comparisons[1]["adjusted_p_value"]

    def test_evenly_split_devices_are_not_a_cause(self):
        causes, comparisons, family = compare(["A"] * 4 + ["B"] * 4, 2, {}, None, None)

        assert family == 2
        assert [item["kind"] for item in comparisons] == ["device", "device"]
        assert causes == []

    def test_a_run_without_a_split_still_measures_the_devices(self):
        causes, comparisons, family = compare(["A", "A", "B", "B"], 2, {}, None, None)

        assert family == 2
        assert {item["device"] for item in comparisons} == {"A", "B"}
        assert comparisons[0]["device"] == "B"  # one failure of two, against two passes of two
        assert causes == []

    def test_only_the_steps_at_the_split_are_compared(self):
        split, elsewhere = (_Part("Check", "Press Element"),), (_Part("Other", "Launch App"),)
        matched = {split: _rows(), elsewhere: _rows()}

        _, comparisons, family = compare(["A", "A", "B", "B"], 2, matched, split, None)

        assert family == 2 + 3 * len(matched)
        assert all(item["kind"] == "device" for item in comparisons if "path" not in item)
        assert [item["path"] for item in comparisons if "path" in item] == [
            [{"module": "Check", "keyword": "Press Element"}]
        ] * 3

    def test_the_step_before_the_split_is_read_with_the_split(self):
        before, split = (_Part("Check", "Press Element"),), (_Part("Check", "Assert Element"),)
        matched = {before: _rows(8, open_requests=1), split: _rows(8, open_requests=0)}

        causes, comparisons, family = compare(["A"] * 4 + ["B"] * 4, 4, matched, split, before)

        assert family == 2 + 3 * len(matched)
        assert len([item for item in comparisons if "path" in item]) == 2 * 3
        assert {item["path"][0]["keyword"] for item in comparisons if "path" in item} == {
            "Press Element", "Assert Element",
        }
        # One request was open throughout and no device differs, so nothing here is a cause.
        assert causes == []

    def test_the_adjustment_never_decreases_down_the_sorted_tests(self):
        # B and C each failed every one of their four runs against A's eight passes, so each
        # has the raw p-value 1/26. Their rank products fall from 3/26 to 2/26, so only the
        # running maximum holds the second one at 3/26.
        _, comparisons, family = compare(["A"] * 8 + ["B"] * 4 + ["C"] * 4, 8, {}, None, None)

        adjusted = [item["adjusted_p_value"] for item in comparisons]

        assert family == 3
        assert [item["p_value"] for item in comparisons] == pytest.approx([1 / 26, 1 / 26, 1.0])
        assert adjusted == pytest.approx([3 / 26, 3 / 26, 1.0])
        assert adjusted == sorted(adjusted)
        assert all(item["adjusted_p_value"] >= item["p_value"] for item in comparisons)
