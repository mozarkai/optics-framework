"""A ``text=`` locator that names no text is refused, not read as "any element".

A web text lookup for the empty string matches every element, so ``Assert Presence,text=`` passed on any page
and ``Press Element,text=`` pressed whichever element came first.
"""

import pytest

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError

pytestmark = pytest.mark.white_box


@pytest.mark.parametrize("locator", ["text=", "text= ", " TEXT=  ", "Text=\t"])
def test_a_text_locator_with_no_text_is_refused(locator):
    with pytest.raises(OpticsError) as caught:
        utils.resolve_locator(locator)
    assert caught.value.code == Code.E0205
    assert "text=<text>" in caught.value.message


@pytest.mark.parametrize("locator", ["text=Sign in", "TEXT=Sign in", "text= Sign in", "Sign in", "text=text="])
def test_a_text_locator_with_text_is_kept(locator):
    assert utils.resolve_locator(locator) == locator
