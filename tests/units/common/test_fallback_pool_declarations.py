"""A plugin keyword declares a complete pool without entry-point-specific names."""
import pytest

from optics_framework.common import fallback, test_context
from tests.units.fakes import Phone, phone_keywords, optics_over


class PoolReader:
    @test_context.reads_pool("target")
    def inspect_pool(self, prefix, target):
        return prefix, fallback.alternatives(target, "target")


def test_a_module_binds_a_declared_second_parameter_and_resolves_its_values(tmp_path):
    keywords = phone_keywords(Phone([]), tmp_path, modules={"M": [("Inspect Pool", ["prefix", "target=${choices}"])]})
    keywords.flow_control.keyword_map["inspect_pool"] = PoolReader().inspect_pool
    keywords.flow_control.session.elements.add_element("choices", "first")
    keywords.flow_control.session.elements.add_element("choices", "second")
    assert keywords.flow_control.execute_module("M") == [("prefix", ("first", "second"))]


@pytest.mark.parametrize("value", ["  padded text  ", "literal ${not_defined}", "target=literal"])
def test_sdk_text_keeps_whitespace_dollar_references_and_equals_signs(tmp_path, value):
    from tests.units.fakes import Node
    phone = Phone([Node("Field", (50, 50))])
    keywords = phone_keywords(phone, tmp_path)
    sdk = optics_over(action_keyword=keywords.action_keyword)
    sdk.enter_text("Field", value)
    assert phone.typed == [((50, 50), value)]
