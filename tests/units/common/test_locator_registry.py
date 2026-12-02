"""A driver registers a locator into the chain. The built-in list stays as it is."""
from contextlib import contextmanager

import pytest

from optics_framework.api.verifier import Verifier
from optics_framework.common import utils
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.locator_registry import register_locator_strategy, unregister_locator_strategy
from optics_framework.common.strategies import (
    ImageDetectionStrategy,
    NativeLocatorStrategy,
    StrategyFactory,
    StrategyManager,
    TextDetectionStrategy,
    TextElementStrategy,
    XPathStrategy,
)


def _probe_matches(element: str) -> bool:
    return isinstance(element, str) and element.strip().lower().startswith("probe:")


def _probe_accepts(source: object) -> bool:
    return getattr(source, "RUNS_PROBE", False) is True


def _spec(name: str, priority: int, element_type: str = "Probe", matches=_probe_matches) -> dict:
    return {
        "name": name,
        "element_type": element_type,
        "priority": priority,
        "matches": matches,
        "accepts": _probe_accepts,
    }


@contextmanager
def registered(*specs: dict):
    for spec in specs:
        register_locator_strategy(**spec)
    try:
        yield
    finally:
        for spec in specs:
            unregister_locator_strategy(spec["name"])


def manager(source):
    return StrategyManager(source, None, None, annotate_assertions=False)


class ProbeSource(ElementSourceInterface):
    """A source whose locate is a dict, so a test can see which locator the chain asked for."""

    RUNS_PROBE = True

    def __init__(self, found=None):
        self.found = dict(found or {})
        self.calls = []

    def capture(self):
        raise NotImplementedError

    def locate(self, element, index=None):
        self.calls.append((element, index))
        if element not in self.found:
            raise ElementNotFound(element)
        return self.found[element]

    def can_locate(self, element):
        return True

    def assert_elements(self, elements, timeout=30, rule="any"):
        raise NotImplementedError

    def check_elements(self, elements, visible=False):
        return [element in self.found for element in elements]

    def get_interactive_elements(self, filter_config=None, compact=False):
        raise NotImplementedError


class FallsThrough(ProbeSource):
    """The first lookup misses and the next one finds the element."""

    def locate(self, element, index=None):
        self.calls.append((element, index))
        if len(self.calls) == 1:
            raise ElementNotFound(element)
        return "found-on-the-next-strategy"

    def check_elements(self, elements, visible=False):
        self.calls.append("check")
        return [len(self.calls) > 1 for _ in elements]


def test_the_builtin_strategy_list_is_not_where_a_driver_registers():
    factory = StrategyFactory(None, None, None)
    snapshot = list(factory._registry)
    with registered(_spec("probe-only", 0)):
        factory.create_strategies(ProbeSource())
    assert factory._registry == snapshot
    assert [(cls, priority) for cls, _etype, _args, priority in factory._registry] == [
        (XPathStrategy, 1),
        (TextElementStrategy, 2),
        (TextDetectionStrategy, 3),
        (ImageDetectionStrategy, 4),
    ]


def test_a_registered_locator_is_found_by_its_own_strategy():
    source = ProbeSource({"probe:Login": "login-button", "Login": "text-button", "//a": "node"})
    with registered(_spec("probe-only", 0)):
        screen = manager(source)
        assert [type(s).__name__ for s in screen.locator_strategies] == [
            "NativeLocatorStrategy", "XPathStrategy", "TextElementStrategy",
        ]
        found = list(screen.locate("probe:Login"))
    assert [(type(result.strategy).__name__, result.value) for result in found] == [
        ("NativeLocatorStrategy", "login-button"),
    ]
    assert source.calls == [("probe:Login", 0)]


def test_text_and_xpath_keep_their_strategies_while_a_platform_locator_is_registered():
    source = ProbeSource({"Login": "text-button", "//a": "node"})
    with registered(_spec("probe-only", 0)):
        screen = manager(source)
        text = list(screen.locate("Login"))
        xpath = list(screen.locate("//a"))
    assert type(text[0].strategy).__name__ == "TextElementStrategy"
    assert text[0].value == "text-button"
    assert type(xpath[0].strategy).__name__ == "XPathStrategy"
    assert xpath[0].value == "node"
    assert source.calls == [("Login", 0), ("//a", 0)]


def test_a_failed_registered_lookup_falls_through_to_the_next_registered_strategy():
    source = FallsThrough()
    with registered(_spec("probe-first", 0), _spec("probe-next", 1)):
        found = list(manager(source).locate("probe:Login"))
    assert [(result.strategy.registration.name, result.value) for result in found] == [
        ("probe-next", "found-on-the-next-strategy"),
    ]
    assert source.calls == [("probe:Login", 0), ("probe:Login", 0)]


def test_a_registered_miss_is_not_searched_as_plain_text():
    source = ProbeSource()
    with registered(_spec("probe-only", 0)):
        located = manager(source).locate("probe:Missing")
        with pytest.raises(OpticsError) as caught:
            next(located)
    assert caught.value.code == Code.E0201
    assert source.calls == [("probe:Missing", 0)]


def test_an_assertion_uses_the_registered_strategy_and_then_the_next_one():
    source = FallsThrough()
    with registered(_spec("probe-first", 0), _spec("probe-next", 1)):
        passed, _timestamp, _frame = manager(source).assert_presence(["probe:Login"], "Probe", timeout=0, rule="any")
    assert passed is True
    assert source.calls == ["check", "check"]


def test_a_source_that_does_not_run_the_locator_is_left_out_of_the_chain():
    source = ProbeSource({"probe:Login": "login-button"})
    source.RUNS_PROBE = False
    with registered(_spec("probe-only", 0)):
        screen = manager(source)
        assert not any(isinstance(strategy, NativeLocatorStrategy) for strategy in screen.locator_strategies)
        located = screen.locate("probe:Login")
        with pytest.raises(OpticsError) as caught:
            next(located)
    assert caught.value.code == Code.E0201
    assert source.calls == []


def test_registering_after_a_manager_exists_joins_the_next_one():
    source = ProbeSource()
    before = manager(source)
    with registered(_spec("probe-only", 0)):
        after = manager(source)
        assert any(isinstance(strategy, NativeLocatorStrategy) for strategy in after.locator_strategies)
    again = manager(source)
    assert not any(isinstance(strategy, NativeLocatorStrategy) for strategy in before.locator_strategies)
    assert not any(isinstance(strategy, NativeLocatorStrategy) for strategy in again.locator_strategies)


def test_a_registered_prefix_has_its_own_type_and_wins_over_the_css_heuristic():
    def brackets(element: str) -> bool:
        return isinstance(element, str) and element.strip().lower().startswith("widget[")

    with registered(_spec("probe-only", 0), _spec("widget-brackets", 0, "Widget", brackets)):
        assert utils.determine_element_type("probe:Login") == "Probe"
        assert utils.determine_element_type("WIDGET[name='Login']") == "Widget"
        assert utils.determine_element_type("button[name='Login']") == "CSS"
        assert utils.determine_element_type("Login") == "Text"
        assert utils.determine_element_type("text=probe:Login") == "Text"
        assert utils.determine_element_type("TEXT_ONLY:probe:Login") == "Text"
        assert utils.determine_element_type("//a") == "XPath"
        assert utils.determine_element_type("icon.png") == "Image"
    assert utils.determine_element_type("probe:Login") == "Text"


def test_the_earlier_registration_names_the_element_type():
    with registered(_spec("probe-earlier", 0, "Earlier"), _spec("probe-later", 1, "Later")):
        assert utils.determine_element_type("probe:Login") == "Earlier"


def test_registering_a_name_again_replaces_the_matcher():
    def matches_nothing(_element: str) -> bool:
        return False

    register_locator_strategy(
        name="probe-replace", element_type="Probe", priority=0, matches=matches_nothing, accepts=_probe_accepts,
    )
    try:
        assert utils.determine_element_type("probe:Login") == "Text"
        register_locator_strategy(
            name="probe-replace", element_type="Probe", priority=0, matches=_probe_matches, accepts=_probe_accepts,
        )
        assert utils.determine_element_type("probe:Login") == "Probe"
    finally:
        unregister_locator_strategy("probe-replace")
    assert utils.determine_element_type("probe:Login") == "Text"


def test_a_strategy_needs_a_name():
    with pytest.raises(ValueError, match="name"):
        register_locator_strategy(
            name=" ", element_type="Probe", priority=0, matches=_probe_matches, accepts=_probe_accepts,
        )


def test_an_assertion_keeps_text_css_xpath_and_image_together_and_adds_the_registered_type():
    elements = ["Submit", "probe:Login", "css=#a", "//node", "icon.png", "android.widget.Button"]
    with registered(_spec("probe-only", 0)):
        grouped = Verifier._group_elements_by_type(None, elements)
    assert list(grouped)[:3] == ["Text", "XPath", "Image"]
    assert grouped["Text"] == ["Submit", "css=#a"]
    assert grouped["XPath"] == ["//node"]
    assert grouped["Image"] == ["icon.png"]
    assert grouped["Probe"] == ["probe:Login"]
    assert "android.widget.Button" not in [element for group in grouped.values() for element in group]
