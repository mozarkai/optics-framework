"""Which value of a step's element the fallback ladder reports as missed when a later value passes."""
import pytest

from optics_framework.common import fallback, keyword_outcome
from optics_framework.common.error import ElementNotFound
from optics_framework.common.models import ElementData
from optics_framework.common.runner.step_params import step_arguments


def drag_element(element_source, element_target):
    """Looks for the source, then the target."""


def enter_text(element, text):
    """Looks for the element only; the text is typed."""


LOOKS_UP = {drag_element: 2, enter_text: 1}


def _keyword(method, screen, variables):
    """``method`` as the runner calls it on each try: its params bound by ``step_arguments``, then each element looked for."""
    elements = ElementData(elements={name: [value] for name, value in variables.items()})
    lookup = object()

    def call(combo):
        args, _ = step_arguments(method, combo, elements)
        for locator in args[:LOOKS_UP[method]]:
            if locator not in screen:
                raise ElementNotFound(locator)
            keyword_outcome.looked(lookup, True)
    return call


@pytest.mark.parametrize(("method", "screen", "candidates", "variables", "reported"), [
    pytest.param(
        drag_element, {"css=#good", "css=#other", "css=#AXB"},
        [["css=#AB", "css=#good"], ["css=#other", "css=#A${v}B"]], {"v": "X"},
        [("css=#good", ["css=#AB"]), ("css=#other", [])],
        id="a target whose ${var} could stand for the source's missing value is not charged with it",
    ),
    pytest.param(
        drag_element, {"css=#good", "css=#other", "css=#AYB"},
        [["css=#A${v}B", "css=#good"], ["css=#other", "css=#A${w}B"]], {"v": "X", "w": "Y"},
        [("css=#good", ["css=#A${v}B"]), ("css=#other", [])],
        id="of two values of one shape, only the one that looked for the missing locator is charged",
    ),
    pytest.param(
        drag_element, {"css=#s", "css=#t"},
        [["css=#s-old", "css=#s"], ["css=#${drop}", "css=#t"]], {"drop": "gone"},
        [("css=#s", ["css=#s-old"]), ("css=#t", ["css=#${drop}"])],
        id="a templated target that missed once is charged, and the source is not",
    ),
    pytest.param(
        drag_element, {"css=#s", "css=#t"},
        [["css=#s-old", "css=#s"], ["css=#x${v}", "css=#t"]], {"v": ""},
        [("css=#s", ["css=#s-old"]), ("css=#t", ["css=#x${v}"])],
        id="a ${var} whose value is empty still names its value",
    ),
    pytest.param(
        enter_text, {"css=#good"},
        [["css=#${id}", "css=#good"], ["css=#missing"]], {"id": "missing"},
        [("css=#good", ["css=#${id}"])],
        id="a text param written as the missing locator does not take the element's miss",
    ),
    pytest.param(
        enter_text, {"css=#good"},
        [["${alias}", "css=#good"], ["css=#${v}"]], {"alias": "css=#gone", "v": "gone"},
        [("css=#good", ["${alias}"])],
        id="an element whose value is another element's ${name} keeps its miss",
    ),
])
def test_a_step_reports_each_missed_value_against_its_own_element(method, screen, candidates, variables, reported):
    with keyword_outcome.capture() as outcome:
        fallback.run(candidates, _keyword(method, screen, variables), f"keyword '{method.__name__}'")

    assert [(use.locator, [miss.locator for miss in use.missed]) for use in outcome.locators] == reported
