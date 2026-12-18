"""How a ``frame=`` value splits into the iframe locator and the rest."""
import pytest

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError


@pytest.mark.parametrize(("element", "step"), [
    ("frame=#checkout >> Pay now", ("#checkout", "Pay now")),
    ("frame=#checkout>>Pay now", ("#checkout", "Pay now")),
    ('frame=css=iframe[title="Pay >> card"] >> Pay', ('css=iframe[title="Pay >> card"]', "Pay")),
    ("frame=css=iframe[title='a \\' >> b'] >> Pay", ("css=iframe[title='a \\' >> b']", "Pay")),
    ("frame=#a\\ >> Pay", ("#a\\", "Pay")),
    ("frame=(//iframe)[1] >> Pay", ("xpath=(//iframe)[1]", "Pay")),
    ("frame=/html/body/iframe >> Pay", ("xpath=/html/body/iframe", "Pay")),
    ("frame=#a >> frame=#b >> Pay", ("#a", "frame=#b >> Pay")),
    ("frame=#checkout", None),
    ("Pay now", None),
], ids=[
    "spaced", "no_spaces", "separator_in_quotes", "escaped_quote_in_quotes",
    "backslash_outside_quotes", "parenthesized_xpath", "absolute_xpath", "nested_step", "no_separator", "no_prefix",
])
def test_a_frame_step_splits_at_the_first_separator_outside_quotes(element, step):
    assert utils.frame_step(element) == step


@pytest.mark.parametrize("element", ["frame=#checkout >> ", "frame= >> Pay now"], ids=["no_element", "no_iframe"])
def test_a_frame_step_with_an_empty_side_is_refused(element):
    with pytest.raises(OpticsError) as refused:
        utils.frame_step(element)
    assert refused.value.code == Code.E0205
