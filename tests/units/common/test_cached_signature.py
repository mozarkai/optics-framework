"""cached_signature: the same answer as inspect.signature, without keeping instances alive."""
import functools
import gc
import inspect
import weakref
from types import SimpleNamespace

import pytest

from optics_framework.api.keywords import _Acting
from optics_framework.common.runner.step_params import renamed_params
from optics_framework.common.utils import cached_signature

pytestmark = pytest.mark.white_box


class Owner:
    def press(self, element, timeout=30):
        return element, timeout

    @renamed_params(old="element")
    def renamed(self, element, timeout=30):
        return element, timeout

    def variadic(*args, **kwargs):
        return args, kwargs

    def keyword_only(*, element):
        return element

    def __call__(self, element):
        return element


class Unhashable:
    __hash__ = None

    def __call__(self, element):
        return element


def _reads(callable_: object) -> inspect.Signature | None:
    try:
        return inspect.signature(callable_)
    except (TypeError, ValueError):
        return None


def _acting(owner: Owner) -> _Acting:
    return _Acting(owner.press, SimpleNamespace())


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda owner: owner.press, id="bound method"),
        pytest.param(lambda owner: Owner.press, id="function"),
        pytest.param(lambda owner: owner.renamed, id="renamed_params method"),
        pytest.param(_acting, id="audio session's acting wrapper"),
        pytest.param(lambda owner: owner.variadic, id="*args-only bound method"),
        pytest.param(lambda owner: owner.keyword_only, id="bound method with no receiver slot"),
        pytest.param(lambda owner: functools.partial(owner.press, "x"), id="partial"),
        pytest.param(lambda owner: owner, id="callable instance"),
        pytest.param(lambda owner: Unhashable(), id="unhashable callable"),
        pytest.param(lambda owner: len, id="builtin"),
        pytest.param(lambda owner: [].append, id="bound builtin"),
        pytest.param(lambda owner: max, id="unreadable builtin"),
    ],
)
def test_reads_what_inspect_reads(make):
    callable_ = make(Owner())

    assert cached_signature(callable_) == _reads(callable_)
    assert cached_signature(callable_) == _reads(callable_)


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda owner: owner.press, id="bound method"),
        pytest.param(_acting, id="audio session's acting wrapper"),
        pytest.param(lambda owner: functools.partial(owner.press), id="partial"),
    ],
)
def test_reading_does_not_keep_the_instance_alive(make):
    owner = Owner()
    alive = weakref.ref(owner)

    cached_signature(make(owner))
    del owner
    gc.collect()

    assert alive() is None
