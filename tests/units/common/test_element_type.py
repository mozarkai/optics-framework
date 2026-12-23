"""How a locator that starts with "(" is read, beyond the shapes the Playwright journey presses: a
context step, a mistyped or unfilled XPath (which must stay XPath so a miss says what is wrong with
it) and labels that only look like XPath."""

import pytest

from optics_framework.common.utils import determine_element_type

pytestmark = pytest.mark.white_box


@pytest.mark.parametrize("locator, kind", [
    ("(.)", "XPath"),
    ("(..)", "XPath"),
    ("(//a)[1", "XPath"),
    ("(//row)[${i}]", "XPath"),
    ("(html/body/button) >> nth=0", "XPath"),
    ("(button) [2]", "XPath"),
    ("(input | //textarea)", "XPath"),
    ("(Yes | No)", "Text"),
    ("(2 items)", "Text"),
    ("(beta) Settings", "Text"),
    ("(1)", "Text"),
    ("(Optional) / Required", "Text"),
    ("(. Note)", "Text"),
    ("(std::vector)", "Text"),
    ("(.NET 8)", "Text"),
    ("(...)", "Text"),
])
def test_a_locator_in_parentheses_is_read_by_its_first_step(locator, kind):
    assert determine_element_type(locator) == kind
