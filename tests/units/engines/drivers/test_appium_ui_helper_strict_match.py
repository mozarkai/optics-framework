import pytest
from lxml import etree

from optics_framework.common.error import ElementNotFound
from optics_framework.engines.drivers.appium_UI_helper import UIHelper


ANDROID_TREE = (
    '<hierarchy rotation="0">'
    '<android.widget.RadioButton text="Buy 101 devices" '
    'resource-id="com.app:id/buy_101" bounds="[0,0][200,50]"/>'
    "</hierarchy>"
)


def _helper(page_source: str) -> UIHelper:
    helper = UIHelper.__new__(UIHelper)
    helper.driver = None
    helper.tree = etree.ElementTree(etree.fromstring(page_source.encode("utf-8")))
    helper.root = helper.tree.getroot()
    helper.get_page_source = lambda: (page_source, "ts")
    return helper


@pytest.mark.parametrize("text, strict", [("Buy 102 devices", False), ("Buy 101 devices", True)], ids=["fuzzy when not strict", "exact when strict"])
def test_a_label_is_found_by_its_text(text, strict):
    result = _helper(ANDROID_TREE).get_locator_and_strategy(text, strict=strict)

    assert result is not None
    assert result["locator"] == "Buy 101 devices"


class TestGetLocatorAndStrategyUsingIndex:
    def test_fuzzy_candidate_rejected_when_strict(self):
        helper = _helper(ANDROID_TREE)

        with pytest.raises(ElementNotFound):
            helper.get_locator_and_strategy_using_index("Buy 102 devices", 0, strict=True)


SAME_TEXT_TREE = (
    '<hierarchy rotation="0">'
    '<android.widget.Button text="Add" content-desc="Add" bounds="[0,0][100,50]"/>'
    '<android.widget.Button text="Add" bounds="[0,60][100,110]"/>'
    "</hierarchy>"
)


class TestSeveralMatches:
    def test_a_node_matched_through_two_attributes_counts_once(self):
        result = _helper(SAME_TEXT_TREE).get_locator_and_strategy_using_index("Add", 0)

        assert result["count"] == 2
        assert result["occurrence"] == 1


CURLY_TREE = (
    '<hierarchy rotation="0">'
    '<android.widget.Button text="Don’t Allow" bounds="[0,0][200,50]"/>'
    "</hierarchy>"
)
STRAIGHT_TREE = CURLY_TREE.replace("’", "'")


@pytest.mark.parametrize(("tree", "locator"), [
    pytest.param(CURLY_TREE, "Don't Allow", id="curly on the screen"),
    pytest.param(STRAIGHT_TREE, "Don’t Allow", id="curly in the locator"),
])
class TestQuoteStyle:
    def test_strict_lookup_finds_the_screen_text(self, tree, locator):
        result = _helper(tree).get_locator_and_strategy(locator, strict=True)

        assert result["locator"] == _helper(tree).root[0].get("text")

    def test_strict_lookup_by_index_finds_the_screen_text(self, tree, locator):
        result = _helper(tree).get_locator_and_strategy_using_index(locator, 0, strict=True)

        assert result["count"] == 1


def _button_tree(text):
    return f'<hierarchy rotation="0"><android.widget.Button text="{text}" bounds="[0,0][200,50]"/></hierarchy>'


@pytest.mark.parametrize(("screen", "locator"), [
    pytest.param("Mon – Fri", "Mon - Fri", id="en dash on the screen"),
    pytest.param("Step 1 — Verify", "Step 1 - Verify", id="em dash on the screen"),
    pytest.param("Wi-Fi", "Wi‑Fi", id="non-breaking hyphen in the locator"),
    pytest.param("−5", "-5", id="minus sign on the screen"),
])
class TestDashStyle:
    def test_strict_lookup_finds_the_screen_text(self, screen, locator):
        result = _helper(_button_tree(screen)).get_locator_and_strategy(locator, strict=True)

        assert result["locator"] == screen

    def test_strict_lookup_by_index_finds_the_screen_text(self, screen, locator):
        result = _helper(_button_tree(screen)).get_locator_and_strategy_using_index(locator, 0, strict=True)

        assert result["count"] == 1
