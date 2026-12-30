"""Which written selector a Playwright syntax error names."""
import pytest

pytest.importorskip("playwright")

from optics_framework.engines.drivers import playwright_locator  # noqa: E402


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
