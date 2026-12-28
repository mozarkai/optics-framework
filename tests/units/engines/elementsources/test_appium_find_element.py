"""A dead Appium session inside the bounds check is reported dead, not swallowed as not visible."""

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_liveness import is_dead_session_error
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement


class _Element:
    def is_displayed(self):
        return True


class _Source(AppiumFindElement):
    """Locate succeeds; reading the bounds is what fails, with the error the test names."""

    def __init__(self, error):
        super().__init__(object())
        self._error = error

    def locate(self, element):
        return _Element()

    def get_bbox_for_element(self, element):
        raise self._error


@pytest.mark.parametrize(("error", "expected"), [
    (OpticsError(Code.E0106, message="session gone"), OpticsError),
    (OpticsError(Code.E0201, message="not found"), TimeoutError),
], ids=["dead", "not_found"])
def test_assert_visible_propagates_a_dead_session_but_polls_past_a_miss(error, expected):
    source = _Source(error)
    with pytest.raises(expected) as raised:
        source.assert_elements_visible(["Sign in"], timeout=1)
    if expected is OpticsError:
        assert is_dead_session_error(raised.value)
