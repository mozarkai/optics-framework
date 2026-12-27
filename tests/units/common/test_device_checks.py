"""Behaviour of ``common/device_checks.py``: the rule the values of several devices must keep.

``judge(rule, values)`` answers whether the devices' values keep a written rule and says
what each device had, so a pool run fails with the line a person can read. The module is
used by ``Wait For Devices`` / ``Check Across Devices``; these tests pin its contract
without a device, a server or a pool.
"""
from __future__ import annotations

import pytest

from optics_framework.common.device_checks import judge
from optics_framework.common.error import Code, OpticsError

VALUES = {"PHONE": "Booked", "MAC1": "Booked", "MAC2": "Taken"}


class TestSame:
    @pytest.mark.parametrize(
        ("rule", "values", "kept"),
        [
            pytest.param("same", {"A": "1", "B": "1"}, True, id="one-value"),
            pytest.param("  SAME  ", {"A": "1", "B": "2"}, False, id="two-values-any-case"),
            pytest.param("Same", {"A": "anything"}, True, id="one-device"),
            pytest.param("same", VALUES, False, id="two-values-of-three-devices"),
        ],
    )
    def test_same_compares_every_value_ignoring_case_and_spaces(self, rule, values, kept):
        assert judge(rule, values)[0] is kept

    def test_no_device_keeps_same_vacuously(self):
        kept, said = judge("same", {})

        assert kept is True
        assert said == ""


class TestCounted:
    @pytest.mark.parametrize(
        ("rule", "expected"),
        [
            ("Booked: exactly 2", True),
            ("Booked: exactly 1", False),
            ("Booked: exactly 3", False),
            ("Booked: at most 2", True),
            ("Booked: at most 1", False),
            ("Booked: at least 2", True),
            ("Booked: at least 3", False),
        ],
    )
    def test_the_count_is_compared_with_the_written_number(self, rule, expected):
        assert judge(rule, VALUES)[0] is expected

    def test_the_comparison_word_is_read_without_regard_to_case(self):
        assert judge("Booked: EXACTLY 2", VALUES)[0] is True
        assert judge("Booked: At Most 2", VALUES)[0] is True
        assert judge("Booked: At Least 2", VALUES)[0] is True

    def test_the_text_is_trimmed_and_may_hold_a_colon(self):
        assert judge("  Seat: B12 :  exactly 1  ", {"A": "Seat: B12", "B": "other"})[0] is True

    def test_the_value_is_compared_as_written(self):
        values = {"A": "booked", "B": "Booked"}

        assert judge("booked: exactly 1", values)[0] is True
        # Only the lower-case value counts for the lower-case rule, so demanding both fails.
        assert judge("booked: exactly 2", values)[0] is False

    def test_zero_counts_every_device_with_another_value(self):
        assert judge("Cancelled: exactly 0", VALUES)[0] is True
        assert judge("Taken: exactly 0", VALUES)[0] is False

    def test_no_device_against_a_count(self):
        assert judge("Booked: exactly 0", {})[0] is True
        assert judge("Booked: at most 0", {})[0] is True
        assert judge("Booked: exactly 1", {})[0] is False
        assert judge("Booked: exactly 0", {})[1] == ""


class TestReportedLine:
    """The line a pool run fails with, whichever rule it was judged against."""

    @pytest.mark.parametrize(
        ("rule", "values", "said"),
        [
            pytest.param("same", {"A": "1", "B": "1"}, "1 on A, B", id="one-value"),
            pytest.param("same", VALUES, "Booked on PHONE, MAC1; Taken on MAC2", id="same"),
            pytest.param("Booked: exactly 1", VALUES, "Booked on PHONE, MAC1; Taken on MAC2", id="counted"),
            pytest.param("same", {"A": "", "B": ""}, "(nothing) on A, B", id="no-value"),
        ],
    )
    def test_each_value_is_named_with_the_devices_that_had_it(self, rule, values, said):
        assert judge(rule, values)[1] == said


class TestRefusedRules:
    @pytest.mark.parametrize(
        "rule",
        ["", "   ", "Booked", "Booked exactly 1", "Booked: roughly 1", "Booked: exactly", "same please", ": exactly 1"],
    )
    def test_a_rule_the_module_does_not_know_is_refused(self, rule):
        with pytest.raises(OpticsError) as refused:
            judge(rule, VALUES)

        assert refused.value.code == Code.E0403
        assert "exactly" in refused.value.message
        assert "same" in refused.value.message

    def test_the_refusal_names_the_rule_as_written(self):
        with pytest.raises(OpticsError) as refused:
            judge("Booked: roughly 1", VALUES)

        assert "Booked: roughly 1" in refused.value.message
