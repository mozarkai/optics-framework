"""How a Playwright selector splits into its ``>>`` steps."""
import pytest

pytest.importorskip("playwright")

from optics_framework.engines.drivers import playwright_locator  # noqa: E402


def test_a_chain_keeps_a_separator_that_is_inside_quotes():
    assert playwright_locator._selector_steps('css=iframe[title="Pay >> card"] >> css=]') == (
        'css=iframe[title="Pay >> card"]', "css=]",
    )
    assert playwright_locator._selector_steps('text="a >> b"') == ('text="a >> b"',)
