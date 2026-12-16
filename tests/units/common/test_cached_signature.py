"""cached_signature: same answer as inspect.signature, without keeping instances alive."""
import gc
import inspect
import weakref

import pytest

from optics_framework.common.runner.step_params import readable_signature
from optics_framework.common.utils import cached_signature

pytestmark = pytest.mark.white_box


class Owner:
    def press(self, element, timeout=30):
        return element, timeout


def test_a_bound_method_reads_like_inspect_without_its_first_parameter():
    owner = Owner()

    assert cached_signature(owner.press) == inspect.signature(owner.press)
    assert cached_signature(Owner.press) == inspect.signature(Owner.press)


def test_caching_a_bound_method_does_not_keep_its_instance_alive():
    owner = Owner()
    alive = weakref.ref(owner)

    cached_signature(owner.press)
    del owner
    gc.collect()

    assert alive() is None


def test_an_unreadable_callable_reads_as_none():
    assert readable_signature(max) is None
    assert cached_signature(max) is None


def test_an_unhashable_callable_is_read_uncached():
    class Unhashable:
        def __hash__(self):
            raise TypeError("unhashable")

        def __call__(self, x):
            return x

    assert cached_signature(Unhashable()) == inspect.signature(Unhashable())
