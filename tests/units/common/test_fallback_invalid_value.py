"""The fallback list moves on when an element is not found, but stops at a value that is not valid (E0205).

A blank locator or a bad rule is a mistake in the suite, so a later value must not hide it by passing.
"""

import pytest

from optics_framework.common import fallback
from optics_framework.common.error import Code, OpticsError

pytestmark = pytest.mark.white_box


def _not_found(code):
    return OpticsError(code, message="not found")


@pytest.mark.parametrize("code", [Code.E0201, Code.X0201])
def test_a_missing_element_advances(code):
    assert fallback.advances(_not_found(code)) is True


def test_a_value_that_is_not_valid_does_not_advance():
    assert fallback.advances(_not_found(Code.E0205)) is False


def test_a_miss_then_a_hit_runs_the_second_value():
    tried = []

    def call(combo):
        tried.append(combo[0])
        if combo[0] == "missing":
            raise _not_found(Code.E0201)
        return "found"

    assert fallback.run([["missing", "Sign in"]], call, "Assert Presence") == "found"
    assert tried == ["missing", "Sign in"]


def test_an_invalid_value_stops_before_the_next_value_is_tried():
    tried = []

    def call(combo):
        tried.append(combo[0])
        if combo[0] == "text=":
            raise _not_found(Code.E0205)
        return "found"

    with pytest.raises(OpticsError) as caught:
        fallback.run([["text=", "Sign in"]], call, "Assert Presence")
    assert caught.value.code == Code.E0205
    assert tried == ["text="]
