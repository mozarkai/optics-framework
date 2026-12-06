"""Named keyword arguments must bind unambiguously."""
import pytest

from optics_framework.common.agent_core import bind

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.runner.step_params import step_arguments


def _enter_text(element, text, timeout="10"):
    pass


@pytest.mark.parametrize("params", [
    ["//input", "text=first", "text=second"],
    ["//input", "hello", "timeout=1", "timeout=2"],
    ["//input", "hello", "timeout=1", " timeout =2"],
])
def test_duplicate_named_parameters_are_refused(params):
    elements = ElementData()
    with pytest.raises(OpticsError, match="supplied more than once") as error:
        step_arguments(_enter_text, params, elements)
    assert error.value.code == Code.E0403


def test_text_locator_does_not_count_as_a_named_text_parameter():
    args, kwargs = step_arguments(_enter_text, ["text=Name", "text=Ava"], ElementData())
    assert args == ["text=Name"]
    assert kwargs == {"text": "Ava"}


def test_duplicate_parameters_are_binding_errors_for_agent_callers():
    with pytest.raises(ValueError, match="supplied more than once"):
        bind(_enter_text, ["//input", "text=first", "text=second"], hidden=True)
