"""Which value of a step's element the fallback ladder reports as missed when a later value passes."""
import pytest

from optics_framework.common import fallback, keyword_outcome
from optics_framework.common.error import ElementNotFound


def _drag(screen, variables):
    """A drag over ``(source, target)``: each is looked for with its inline ``${var}`` filled in, the source first."""
    lookup = object()

    def call(combo):
        for value in combo:
            locator = value
            for name, text in variables.items():
                locator = locator.replace(f"${{{name}}}", text)
            if locator not in screen:
                raise ElementNotFound(locator)
            keyword_outcome.looked(lookup, True)
    return call


@pytest.mark.parametrize(("screen", "sources", "targets", "variables", "reported"), [
    pytest.param(
        {"css=#good", "css=#other", "css=#AXB"}, ["css=#AB", "css=#good"], ["css=#other", "css=#A${v}B"], {"v": "X"},
        [("css=#good", ["css=#AB"]), ("css=#other", [])],
        id="a target whose ${var} could stand for the source's missing value is not charged with it",
    ),
    pytest.param(
        {"css=#s", "css=#t"}, ["css=#s-old", "css=#s"], ["css=#${drop}", "css=#t"], {"drop": "gone"},
        [("css=#s", ["css=#s-old"]), ("css=#t", ["css=#${drop}"])],
        id="a templated target that missed once is charged, and the source is not",
    ),
    pytest.param(
        {"css=#s", "css=#t"}, ["css=#s-old", "css=#s"], ["css=#x${v}", "css=#t"], {"v": ""},
        [("css=#s", ["css=#s-old"]), ("css=#t", ["css=#x${v}"])],
        id="a ${var} whose value is empty still names its value",
    ),
])
def test_a_drag_reports_each_missed_value_against_its_own_element(screen, sources, targets, variables, reported):
    with keyword_outcome.capture() as outcome:
        fallback.run([sources, targets], _drag(screen, variables), "keyword 'Drag Element'")

    assert [(use.locator, [miss.locator for miss in use.missed]) for use in outcome.locators] == reported
