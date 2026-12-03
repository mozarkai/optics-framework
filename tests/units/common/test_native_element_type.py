"""The native selector prefixes are their own element types, and the native strategy sits before XPath."""
import pytest

from optics_framework.common import utils
from optics_framework.common.strategies import NativeStrategy, StrategyFactory


@pytest.mark.parametrize(("element", "expected"), [
    pytest.param("uiautomator=new UiSelector().text('Submit')", "UIAutomator", id="android uiautomator"),
    pytest.param("UIAUTOMATOR=new UiSelector().text('Submit')", "UIAutomator", id="uiautomator prefix case-insensitive"),
    pytest.param("predicate=name == 'Submit'", "Predicate", id="ios predicate"),
    pytest.param("PREDICATE=name == 'Submit'", "Predicate", id="predicate prefix case-insensitive"),
    pytest.param("classchain=**/XCUIElementTypeButton", "ClassChain", id="ios class chain"),
    pytest.param("CLASSCHAIN=**/XCUIElementTypeButton", "ClassChain", id="classchain prefix case-insensitive"),
    pytest.param("xpath=//Button", "XPath", id="xpath unchanged"),
    pytest.param("//Button", "XPath", id="bare xpath unchanged"),
    pytest.param("text=Submit", "Text", id="text unchanged"),
    pytest.param("css=.btn", "CSS", id="css unchanged"),
    pytest.param("submit.png", "Image", id="image unchanged"),
])
def test_the_prefixes_are_their_own_element_types(element, expected):
    assert utils.determine_element_type(element) == expected


class _Driver:
    def native_ui_platform(self):
        return "android"


class _Source:
    def __init__(self):
        self.driver = _Driver()

    def locate(self, element, index=0):
        return None

    def locate_native(self, native_type, element, index=0):
        return "element"


def test_the_native_strategy_sits_before_xpath_in_the_registry():
    factory = StrategyFactory(None, None, strategy_manager=None)
    kinds = [cls.__name__ for cls, *_ in factory._registry]
    assert kinds.index("NativeStrategy") < kinds.index("XPathStrategy")


def test_the_native_strategy_supports_native_types_only():
    source = _Source()
    assert NativeStrategy.supports("UIAutomator", source) is True
    assert NativeStrategy.supports("Predicate", source) is True
    assert NativeStrategy.supports("ClassChain", source) is True
    assert NativeStrategy.supports("XPath", source) is False


def test_the_native_strategy_delegates_to_the_source(monkeypatch):
    strategy = NativeStrategy(_Source())
    assert strategy.locate("uiautomator=new UiSelector().text('Submit')") == "element"


def test_the_native_strategy_skips_a_source_without_native_support():
    class PlainSource:
        def locate(self, element, index=0):
            return None

    assert NativeStrategy.supports("UIAutomator", PlainSource()) is False
