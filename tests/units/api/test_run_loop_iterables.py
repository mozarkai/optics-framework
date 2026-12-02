from types import SimpleNamespace

import pytest

from optics_framework.api.flow_control import FlowControl
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ApiData, ElementData


class _Modules:
    modules: dict = {}

    def get_module_definition(self, name):
        return None


class _Session:
    def __init__(self, output_dir):
        self.elements = ElementData()
        self.modules = _Modules()
        self.apis = ApiData()
        self.apis.collections = {}
        self.config_handler = SimpleNamespace(
            config=SimpleNamespace(execution_output_path=str(output_dir), project_path=None)
        )


@pytest.fixture
def loop(tmp_path):
    """Run Loop over a body module, returning the values the body saw for ${item}."""
    flow_control = FlowControl(_Session(tmp_path), {})
    seen = []

    def body(_name):
        seen.append(flow_control.session.elements.get_first("item"))
        return ["ran"]

    flow_control.execute_module = body

    def run(iterable):
        seen.clear()
        flow_control.run_loop("Body", "${item}", iterable)
        return list(seen)

    return run


@pytest.mark.parametrize("iterable, expected", [
    ("a|b|c", ["a", "b", "c"]),
    (" a | b ", ["a", "b"]),
    ('["a", "b"]', ["a", "b"]),
    ("[1, 2]", [1, 2]),
    ('["red|blue", "green"]', ["red|blue", "green"]),
    ('[{"k": "x|y"}]', [{"k": "x|y"}]),
], ids=["pipes", "pipes trimmed", "json strings", "json numbers", "json value with a pipe", "json object with a pipe"])
def test_run_loop_gives_the_body_each_value_of_the_list(loop, iterable, expected):
    assert loop(iterable) == expected


@pytest.mark.parametrize("iterable", ["alice", '"a"', "null", "[]"])
def test_run_loop_refuses_an_iterable_that_is_not_a_non_empty_list(loop, iterable):
    with pytest.raises(OpticsError) as excinfo:
        loop(iterable)
    assert excinfo.value.code == Code.E0403
