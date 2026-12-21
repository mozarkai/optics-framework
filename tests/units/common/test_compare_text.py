
from optics_framework.common.utils import compare_text


class TestNonStrictMatching:
    def test_substring_match(self):
        assert compare_text("Buy 101 devices", "devices") is True

    def test_a_label_with_a_typo_matches_but_another_number_does_not(self):
        assert compare_text("Buy 101 devices", "Buy 101 devcies") is True
        assert compare_text("Buy 101 devices", "Buy 102 devices") is False

    def test_empty_strings_never_match(self):
        assert compare_text("", "Buy 101 devices") is False
        assert compare_text("Buy 101 devices", "") is False
