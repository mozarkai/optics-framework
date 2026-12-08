"""A quoted ``text=`` value means exact text, in either quote style, with the quote unescaped."""
import pytest

pytest.importorskip("playwright")

from optics_framework.engines.drivers import playwright_locator  # noqa: E402


class FakePage:
    """Records what a text locator asked the page for."""

    def __init__(self) -> None:
        self.text_calls: list[tuple[str, bool]] = []

    def get_by_text(self, value: str, exact: bool = False):
        self.text_calls.append((value, exact))
        return object()

    def get_by_label(self, value: str, exact: bool = False):
        return None

    def get_by_placeholder(self, value: str, exact: bool = False):
        return None

    def get_by_alt_text(self, value: str, exact: bool = False):
        return None

    def get_by_title(self, value: str, exact: bool = False):
        return None

    def get_by_role(self, role: str, name: str | None = None, exact: bool = False):
        return None

    def locator(self, selector: str):
        return None


def text_calls(element: str) -> list[tuple[str, bool]]:
    page = FakePage()
    playwright_locator.candidates(page, element)
    return page.text_calls


@pytest.mark.parametrize(("element", "expected"), [
    ('text="Log in"', "Log in"),
    ("text='Log in'", "Log in"),
    ('text="He said \\"hi\\""', 'He said "hi"'),
    ("text='Don\\'t'", "Don't"),
    ('text="Don\'t"', "Don't"),
], ids=["double", "single", "escaped_double", "escaped_single", "apostrophe_inside_double"])
def test_a_quoted_text_locator_asks_for_the_text_without_its_quotes(element, expected):
    calls = text_calls(element)

    assert calls
    assert calls[0] == (expected, True)


def test_an_unquoted_text_locator_is_unchanged_and_tried_exactly_first():
    calls = text_calls("text=Log in")

    assert calls == [("Log in", True), ("Log in", False)]


def test_a_text_that_only_starts_with_a_quote_keeps_it():
    calls = text_calls('text="Log in')

    assert calls[0] == ('"Log in', True)
