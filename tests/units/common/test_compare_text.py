
import pytest

from optics_framework.common.utils import compare_text


class TestNonStrictMatching:
    def test_substring_match(self):
        assert compare_text("Buy 101 devices", "devices") is True

    def test_fuzzy_match_above_threshold(self):
        assert compare_text("Buy 101 devices", "Buy 102 devices") is True

    def test_empty_strings_never_match(self):
        assert compare_text("", "Buy 101 devices") is False
        assert compare_text("Buy 101 devices", "") is False


@pytest.mark.parametrize(("screen", "locator"), [
    pytest.param("Don’t Allow", "Don't Allow", id="curly apostrophe on the screen"),
    pytest.param("Don't Allow", "Don’t Allow", id="curly apostrophe in the locator"),
    pytest.param("“OK”", '"OK"', id="curly double quotes on the screen"),
    pytest.param("Mon – Fri", "Mon - Fri", id="en dash on the screen"),
    pytest.param("Step 1 — Verify", "Step 1 - Verify", id="em dash on the screen"),
    pytest.param("Wi-Fi", "Wi‑Fi", id="non-breaking hyphen in the locator"),
    pytest.param("−5", "-5", id="minus sign on the screen"),
])
def test_strict_match_ignores_the_quote_and_dash_style(screen, locator):
    assert compare_text(screen, locator, strict=True) is True
