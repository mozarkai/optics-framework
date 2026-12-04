"""Property-based invariants for the safe expression evaluator.

``common/expression.py`` is the single evaluator for expressions that arrive as
data (Evaluate, Condition, JSONPath assertions and Read Data filters). It must
never run arbitrary code and must never leak a bare exception. These properties
pin that behaviour so a regression fails here rather than crashing a flow.
"""
from hypothesis import given, strategies as st

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.expression import check_condition, evaluate

_INT = st.integers(min_value=-1000, max_value=1000)
_OPS = st.sampled_from(["+", "-", "*"])


@given(a=_INT, b=_INT, op=_OPS)
def test_evaluate_matches_python_for_safe_arithmetic(a, b, op):
    expression = f"{a} {op} {b}"
    assert evaluate(expression, {}) == eval(expression)  # noqa: S307


def _error_code(expression):
    try:
        evaluate(expression, {})
    except OpticsError as error:
        return error.code
    return None


@given(text=st.text(max_size=200))
def test_evaluate_never_leaks_a_bare_exception(text):
    # A raw Python exception propagates and fails here; a refusal must carry an expression code.
    assert _error_code(text) in (None, Code.E0403, Code.E0406)


@given(value=_INT, threshold=_INT)
def test_check_condition_binds_the_value(value, threshold):
    assert check_condition(f"$ > {threshold}", value) == (value > threshold)
