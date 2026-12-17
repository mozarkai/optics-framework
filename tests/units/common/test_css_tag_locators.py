import pytest

from optics_framework.common.utils import determine_element_type

pytestmark = pytest.mark.white_box


@pytest.mark.parametrize(
    "element",
    ["nav.navbar", "table.table", "li.active", "ul.menu > li", "tr.row", "section#hero", "option[value=M]"],
)
def test_a_selector_on_any_html_tag_is_css(element):
    assert determine_element_type(element) == "CSS"


@pytest.mark.parametrize("element", ["Submit", "Sign in", "Courses", "tbody td"])
def test_plain_words_stay_text(element):
    assert determine_element_type(element) == "Text"
