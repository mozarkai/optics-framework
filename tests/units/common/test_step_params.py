from optics_framework.common.models import ElementData
from optics_framework.common.runner.step_params import step_arguments


def _enter_text(element: str, text: str) -> None:
    pass


def test_step_arguments_unescapes_positional_and_named_literal_vars():
    elements = ElementData()

    pos_args, pos_kwargs = step_arguments(_enter_text, ["css=input", "$${price}"], elements)
    named_args, named_kwargs = step_arguments(_enter_text, ["css=input", "text=$${price}"], elements)

    assert pos_args == ["css=input", "${price}"]
    assert pos_kwargs == {}
    assert named_args == ["css=input"]
    assert named_kwargs == {"text": "${price}"}


def test_step_arguments_substitutes_inline_and_unescapes_named_param():
    elements = ElementData()
    elements.add_element("amount", "10")

    args, kwargs = step_arguments(
        _enter_text, ["css=input", "text=Total ${amount} ($${price})"], elements
    )

    assert args == ["css=input"]
    assert kwargs == {"text": "Total 10 (${price})"}


def test_step_arguments_unescapes_resolved_whole_var_in_named_param():
    elements = ElementData()
    elements.add_element("template", "$${price}")

    args, kwargs = step_arguments(_enter_text, ["css=input", "text=${template}"], elements)

    assert args == ["css=input"]
    assert kwargs == {"text": "${price}"}


def test_step_arguments_preserves_escaped_vars_when_substitutes_own_vars():
    def custom(element: str, text: str) -> None:
        pass

    custom._substitutes_own_vars = True  # type: ignore[attr-defined]
    elements = ElementData()

    args, kwargs = step_arguments(custom, ["css=input", "text=$${price}"], elements)

    assert args == ["css=input"]
    assert kwargs == {"text": "$${price}"}


def test_step_arguments_preserves_escaped_vars_for_raw_named_param():
    def custom(element: str, expr: str) -> None:
        pass

    custom._raw_param_indices = {1}  # type: ignore[attr-defined]
    elements = ElementData()

    args, kwargs = step_arguments(custom, ["css=input", "expr=$${price}"], elements)

    assert args == ["css=input"]
    assert kwargs == {"expr": "$${price}"}
