"""Popup rules as models.py merges them."""
import pytest

from optics_framework.common.models import merge_popup_rules
from tests.units.popup_helpers import rule


class TestMergePopupRules:
    @pytest.mark.parametrize(("old", "new", "merged"), [
        pytest.param([], [], [], id="no rules"),
        pytest.param([rule("A")], [], [rule("A")], id="no new rules"),
        pytest.param([rule("A")], [rule("B")], [rule("A"), rule("B")], id="a rule of a new name"),
        pytest.param([rule("A"), rule("B")], [rule("A", max_per_step=1)], [rule("A", max_per_step=1), rule("B")],
                     id="a rule of a name already there, in its place"),
    ])
    def test_merge_popup_rules(self, old, new, merged):
        assert merge_popup_rules(old, new) == merged
