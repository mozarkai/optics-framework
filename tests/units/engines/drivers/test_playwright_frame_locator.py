"""How a ``frame=`` value splits into the iframe locator and the rest."""
import pytest

pytest.importorskip("playwright")

from optics_framework.engines.drivers import playwright_locator  # noqa: E402


@pytest.mark.parametrize(("element", "step"), [
    ("frame=#checkout >> Pay now", ("#checkout", "Pay now")),
    ("frame=#checkout>>Pay now", ("#checkout", "Pay now")),
    ("frame=#checkout   >>  Pay now", ("#checkout", "Pay now")),
    ('frame=css=iframe[title="Pay >> card"] >> Pay', ('css=iframe[title="Pay >> card"]', "Pay")),
    ("frame=css=iframe[title='a \\' >> b'] >> Pay", ("css=iframe[title='a \\' >> b']", "Pay")),
    ("frame=#a\\ >> Pay", ("#a\\", "Pay")),
    ("frame=(//iframe)[1] >> Pay", ("xpath=(//iframe)[1]", "Pay")),
    ("frame=/html/body/iframe >> Pay", ("xpath=/html/body/iframe", "Pay")),
    ("frame=#a >> frame=#b >> Pay", ("#a", "frame=#b >> Pay")),
    ("frame=#checkout", None),
    ("Pay now", None),
], ids=[
    "spaced", "no_spaces", "extra_spaces", "separator_in_quotes", "escaped_quote_in_quotes",
    "backslash_outside_quotes", "parenthesized_xpath", "absolute_xpath", "nested_step", "no_separator", "no_prefix",
])
def test_a_frame_step_splits_at_the_first_separator_outside_quotes(element, step):
    assert playwright_locator._frame_step(element) == step


def test_a_chain_keeps_a_separator_that_is_inside_quotes():
    assert playwright_locator._selector_steps('css=iframe[title="Pay >> card"] >> css=]') == (
        'css=iframe[title="Pay >> card"]', "css=]",
    )
    assert playwright_locator._selector_steps('text="a >> b"') == ('text="a >> b"',)


def test_a_refused_step_of_a_chain_names_the_written_selector():
    refused = 'Unexpected token "]" while parsing css selector "]". Did you mean to CSS.escape it?'
    assert playwright_locator._refused_part(("css=button >> css=]",), refused) == "css=button >> css=]"
    # The quote is the chain's step, not the frame step written beside it.
    assert playwright_locator._refused_part(("css=iframe[=bad]", "css=button >> css=]"), refused) == "css=button >> css=]"
    whole = 'Unexpected token "=" while parsing css selector "form[=sign-in]". Did you mean to CSS.escape it?'
    assert playwright_locator._refused_part(("css=form[=sign-in]",), whole) == "css=form[=sign-in]"
    # A value only guessed to be CSS is not in the written tuple, so the same error is a miss.
    assert playwright_locator._refused_part((), refused) is None
