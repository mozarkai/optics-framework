"""The one evaluator for expressions that arrive as data: Evaluate, Condition, JSONPath assertions and Read Data filters."""
from __future__ import annotations

import ast
import itertools
import operator
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from jsonpath_ng import parse as jsonpath_parse

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError, plain
from optics_framework.common.utils import LazyModule

# The CLI imports this module for every command, and only Read Data filters ask for pandas.
pd = LazyModule("pandas")

MAX_CHARS = 100_000
MAX_NODES = 2_000
MAX_INT_BITS = 10_000
MAX_SIZE = 1_000_000
MAX_BUILT = 4 * MAX_SIZE

_BINARY: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY: dict[type, Callable[[Any], Any]] = {ast.UAdd: operator.pos, ast.USub: operator.neg, ast.Not: operator.not_}
_COMPARE: dict[type, Callable[[Any, Any], Any]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda item, group: item in group,
    ast.NotIn: lambda item, group: item not in group,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}
_STRUCTURE = frozenset({
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp,
    ast.Constant, ast.Name, ast.Load, ast.List, ast.Tuple, ast.Call, ast.And, ast.Or,
    ast.Subscript, ast.Slice,
})
_SEQUENCES = (str, bytes, list, tuple)
_VALUE = "value"
# pandas ``query`` reads these as and/or/not before parsing, so they bind looser than comparisons.
_QUERY_BOOLEANS = {"&": " and ", "|": " or ", "~": "not "}
SELECT = "select="
_SELECT_CLAUSE = re.compile(rf"\s*{SELECT}")
_CONDITION_FUNCTIONS: dict[str, Callable[..., Any]] = {"len": len, "str": str, "int": int, "float": float, "bool": bool}
# A condition checks a JSON value, so it may name JSON's literals as the API file writes them.
_JSON_LITERALS = {"true": True, "false": False, "null": None}


def _refuse(expression: str, reason: str) -> OpticsError:
    return OpticsError(Code.E0406, message=f"Expression '{expression[:200]}' refused: {reason}.")


@dataclass
class _Budget:
    """What an expression has used of the limits; the filters of one Read Data query share one, as one expression did."""

    whole: str = "it"
    chars: int = 0
    nodes: int = 0
    built: int = 0


class _Evaluator:
    allowed = _STRUCTURE | set(_BINARY) | set(_UNARY) | set(_COMPARE)

    def __init__(
        self, expression: str, names: Any, functions: Mapping[str, Callable[..., Any]], source: str | None = None,
        budget: _Budget | None = None,
    ) -> None:
        self.expression = expression
        self.source = expression if source is None else source
        self.names = names
        self.functions = functions
        self.sizes: dict[int, tuple[Any, int]] = {}
        self.budget = _Budget() if budget is None else budget
        self.handlers: dict[type, Callable[[Any], Any]] = {
            ast.Constant: lambda node: node.value,
            ast.Name: lambda node: self.name(node.id),
            ast.List: lambda node: self._bounded([self.eval(item) for item in node.elts]),
            ast.Tuple: lambda node: self._bounded(tuple(self.eval(item) for item in node.elts)),
            ast.UnaryOp: lambda node: self.unary(node.op, self.eval(node.operand)),
            ast.BinOp: lambda node: self.binary(node.op, self.eval(node.left), self.eval(node.right)),
            ast.BoolOp: lambda node: self.boolean(node.op, node.values),
            ast.Compare: lambda node: self.compare(node.left, node.ops, node.comparators),
            ast.IfExp: lambda node: self.eval(node.body) if self.eval(node.test) else self.eval(node.orelse),
            ast.Call: lambda node: self.functions[node.func.id](*(self.eval(arg) for arg in node.args)),
            ast.Subscript: lambda node: self._bounded(self.eval(node.value)[self.eval(node.slice)]),
            ast.Slice: lambda node: slice(*(part and self.eval(part) for part in (node.lower, node.upper, node.step))),
        }
        self.cost_checks: dict[type, Callable[[Any, Any], str | None]] = {
            ast.Pow: self._power_cost,
            ast.Mult: self._repeat_cost,
            ast.Add: self._join_cost,
            ast.Mod: self._format_cost,
        }

    def run(self) -> Any:
        tree = self._parse()
        try:
            return self.eval(tree.body)
        except OpticsError:
            raise
        except RecursionError as e:
            raise _refuse(self.expression, "it is nested too deeply") from e
        except Exception as e:
            raise OpticsError(Code.E0403, message=f"Error evaluating expression '{self.expression}': {plain(e)}", cause=e) from e

    def _parse(self) -> ast.Expression:
        self.budget.chars += len(self.source)
        if self.budget.chars > MAX_CHARS:
            raise _refuse(self.expression, f"{self.budget.whole} is longer than {MAX_CHARS} characters")
        try:
            tree = ast.parse(self.source, mode="eval")
        except (MemoryError, RecursionError) as e:
            raise _refuse(self.expression, "it is nested too deeply") from e
        except (SyntaxError, ValueError) as e:
            raise OpticsError(Code.E0403, message=f"Invalid expression '{self.expression}': {plain(e)}", cause=e) from e
        for node in ast.walk(tree):
            self.budget.nodes += 1
            if self.budget.nodes > MAX_NODES:
                raise _refuse(self.expression, f"{self.budget.whole} has more than {MAX_NODES} parts")
            self._check_node(node)
        return tree

    def _check_node(self, node: ast.AST) -> None:
        if type(node) not in self.allowed:
            raise _refuse(self.expression, f"{type(node).__name__} is not allowed; use literals, names, indexing, arithmetic, comparisons, and/or/not and if/else")
        if isinstance(node, ast.Call) and (
            not isinstance(node.func, ast.Name) or node.func.id not in self.functions or node.keywords
        ):
            raise _refuse(self.expression, f"only these calls are allowed: {', '.join(self.functions) or 'none'}")

    def eval(self, node: ast.AST) -> Any:
        return self.handlers[type(node)](node)

    def name(self, name: str) -> Any:
        if name not in self.names:
            raise OpticsError(Code.E0403, message=f"Error evaluating expression '{self.expression}': name '{name}' is not defined.")
        return self.names[name]

    def unary(self, op: ast.unaryop, value: Any) -> Any:
        number = None if isinstance(op, ast.Not) else _number(value)
        return _UNARY[type(op)](value if number is None else number)

    def binary(self, op: ast.operator, left: Any, right: Any) -> Any:
        left, right = _as_numbers(left, right)
        self._check_cost(op, left, right)
        result = _BINARY[type(op)](left, right)
        if isinstance(result, int) and result.bit_length() > MAX_INT_BITS:
            raise _refuse(self.expression, f"a number grows past {MAX_INT_BITS} bits")
        return self._bounded(result)

    def boolean(self, op: ast.boolop, nodes: list[ast.expr]) -> Any:
        value = None
        for node in nodes:
            value = self.eval(node)
            if bool(value) == isinstance(op, ast.Or):
                return value
        return value

    def compare(self, left: ast.expr, ops: list[ast.cmpop], comparators: list[ast.expr]) -> Any:
        current = self.eval(left)
        for op, node in zip(ops, comparators):
            following = self.eval(node)
            if not _COMPARE[type(op)](current, following):
                return False
            current = following
        return True

    def _check_cost(self, op: ast.operator, left: Any, right: Any) -> None:
        check = self.cost_checks.get(type(op))
        reason = check(left, right) if check else None
        if reason:
            raise _refuse(self.expression, reason)

    def _power_cost(self, base: Any, exponent: Any) -> str | None:
        if isinstance(base, int) and isinstance(exponent, int) and exponent > 0 and abs(base) > 1 and base.bit_length() * exponent > MAX_INT_BITS:
            return f"the power grows past {MAX_INT_BITS} bits"
        return None

    def _repeat_cost(self, left: Any, right: Any) -> str | None:
        sequence, count = (left, right) if isinstance(right, int) else (right, left)
        if isinstance(sequence, _SEQUENCES) and isinstance(count, int) and self._size(sequence) * count > MAX_SIZE:
            return f"the repeated value grows past {MAX_SIZE} items"
        return None

    def _join_cost(self, left: Any, right: Any) -> str | None:
        if isinstance(left, _SEQUENCES) and isinstance(right, _SEQUENCES) and self._size(left) + self._size(right) > MAX_SIZE:
            return f"the joined value grows past {MAX_SIZE} items"
        return None

    @staticmethod
    def _format_cost(left: Any, _right: Any) -> str | None:
        return "% formatting of text is not allowed" if isinstance(left, (str, bytes)) else None

    def _bounded(self, value: Any) -> Any:
        if not isinstance(value, _SEQUENCES):
            return value
        if self._size(value) > MAX_SIZE:
            raise _refuse(self.expression, f"a value grows past {MAX_SIZE} items")
        # The size memo holds every value it measured, so intermediates count against one budget.
        self.budget.built += len(value)
        if self.budget.built > MAX_BUILT:
            raise _refuse(self.expression, f"{self.budget.whole} builds more than {MAX_BUILT} items in total")
        return value

    def _size(self, value: Any) -> int:
        """Items a value holds, counting nested lists; memoised by identity so shared parts count once per lookup."""
        if isinstance(value, (str, bytes)):
            return len(value)
        if not isinstance(value, (list, tuple)):
            return 1
        known = self.sizes.get(id(value))
        if known is not None and known[0] is value:
            return known[1]
        size = len(value) + sum(self._size(item) for item in value)
        self.sizes[id(value)] = (value, size)
        return size


class _RowFilter(_Evaluator):
    """Names are columns; comparisons, and/or/not and ``in`` combine into a row mask, as in pandas ``query``."""

    allowed = _Evaluator.allowed - {ast.Call}

    def __init__(self, expression: str, frame: pd.DataFrame, budget: _Budget | None = None) -> None:
        source, self.columns = _rewrite(expression, _QUERY_BOOLEANS)
        super().__init__(expression, frame, {}, source, budget)

    def name(self, name: str) -> Any:
        column = self.columns.get(name, name)
        if column not in self.names.columns:
            raise OpticsError(Code.E0403, message=f"Invalid query expression: {self.expression}. Column '{column}' is not in the data.")
        return self.names[column]

    def unary(self, op: ast.unaryop, value: Any) -> Any:
        if isinstance(op, ast.Not) and isinstance(value, pd.Series):
            return ~value
        return super().unary(op, value)

    def binary(self, op: ast.operator, left: Any, right: Any) -> Any:
        if isinstance(left, pd.Series) or isinstance(right, pd.Series):
            if not (_numeric(left) and _numeric(right)):
                raise _refuse(self.expression, "a filter computes only with numbers")
            return _BINARY[type(op)](left, right)
        return super().binary(op, left, right)

    def boolean(self, op: ast.boolop, nodes: list[ast.expr]) -> Any:
        combine = operator.or_ if isinstance(op, ast.Or) else operator.and_
        values = [self.eval(node) for node in nodes]
        result = values[0]
        for value in values[1:]:
            result = combine(result, value)
        return result

    def compare(self, left: ast.expr, ops: list[ast.cmpop], comparators: list[ast.expr]) -> Any:
        current = self.eval(left)
        result: Any = True
        for op, node in zip(ops, comparators):
            following = self.eval(node)
            result = result & self._pair(op, current, following)
            current = following
        return result

    def _pair(self, op: ast.cmpop, left: Any, right: Any) -> Any:
        if isinstance(op, (ast.In, ast.NotIn)) and (isinstance(left, pd.Series) or isinstance(right, pd.Series)):
            found = self._member(left, right)
            return ~found if isinstance(op, ast.NotIn) else found
        return _COMPARE[type(op)](left, right)

    def _member(self, left: Any, right: Any) -> pd.Series:
        """Membership as pandas ``query`` reads it: whichever side is a column is matched against the other side's values."""
        if isinstance(left, pd.Series):
            column, values = left, right
        else:
            column, values = right, (left if isinstance(left, (list, tuple)) else [left])
        if not isinstance(values, (list, tuple, pd.Series)):
            raise OpticsError(Code.E0403, message=(
                f"Invalid query expression: {self.expression}. "
                "Use 'column in [values]', 'value in column' or 'column in other_column'."))
        return column.isin(values).astype(bool)


def _as_numbers(left: Any, right: Any) -> tuple[Any, Any]:
    """Both operands as numbers when each is one or reads as one, else as they are."""
    numbers = (_number(left), _number(right))
    return (left, right) if None in numbers else numbers


def _number(value: Any) -> int | float | None:
    """A number, or the ``number`` text carries when it reads as one (a Condition's stored ``"2"``)."""
    if isinstance(value, str):
        return getattr(value, "number", None)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _numeric(value: Any) -> bool:
    if isinstance(value, pd.Series):
        return pd.api.types.is_numeric_dtype(value)
    return isinstance(value, (int, float))


def evaluate(expression: str, names: Mapping[str, Any], functions: Mapping[str, Callable[..., Any]] | None = None) -> Any:
    """Evaluate ``expression`` over ``names``; anything beyond literals, arithmetic, comparisons and the given calls raises E0406."""
    return _Evaluator(expression, names, functions or {}).run()


def check_syntax(expression: str) -> None:
    """Raise what ``evaluate`` raises before it reads a name: E0403 when ``expression`` does not parse, E0406 for a part it refuses."""
    _Evaluator(expression, {}, {})._parse()


def jsonpath_matches(data: Any, path: str) -> list[Any]:
    """Every value JSONPath ``path`` matches in ``data``, in document order."""
    return [match.value for match in jsonpath_parse(path).find(data)]


def jsonpath_first(data: Any, path: str) -> tuple[bool, Any]:
    """Whether JSONPath ``path`` matches in ``data``, with the first value it matches: the one a ``check_condition`` reads."""
    matches = jsonpath_matches(data, path)
    return (True, matches[0]) if matches else (False, None)


def validate_condition(condition: str) -> None:
    """Check the assertion grammar before a response is claimed."""
    source, _ = _rewrite(condition, {"$": _VALUE})
    evaluator = _Evaluator(condition, {**_JSON_LITERALS, _VALUE: None}, _CONDITION_FUNCTIONS, source)
    tree = evaluator._parse()
    # The evaluator permits positional calls to these builtins only.
    arities = {"len": (1, 1), "str": (0, 3), "int": (0, 2), "float": (0, 1), "bool": (0, 1)}
    calls = set()
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        calls.add(call.func)
        minimum, maximum = arities[call.func.id]
        if not minimum <= len(call.args) <= maximum:
            raise OpticsError(Code.E0403, message=f"Invalid argument count for {call.func.id}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node not in calls:
            evaluator.name(node.id)


def check_condition(condition: str, value: Any) -> Any:
    """Evaluate a JSONPath assertion such as ``len($) > 0`` with ``$`` bound to ``value``, never pasted into the source."""
    source, _ = _rewrite(condition, {"$": _VALUE})
    return _Evaluator(condition, {**_JSON_LITERALS, _VALUE: value}, _CONDITION_FUNCTIONS, source).run()


def _rewrite(text: str, swaps: Mapping[str, str]) -> tuple[str, dict[str, str]]:
    """Outside string literals: each backtick-quoted name becomes an alias (pandas ``query`` style) and each ``swaps`` character its text."""
    if len(text) > MAX_CHARS:
        raise _refuse(text, f"it is longer than {MAX_CHARS} characters")
    out: list[str] = []
    aliases: dict[str, str] = {}
    # Python reads names in NFKC form, so an alias must not equal any word of the normalized text.
    taken = set(re.findall(r"\w+", unicodedata.normalize("NFKC", text)))
    names = (name for name in (f"_column_{n}" for n in itertools.count()) if name not in taken)
    at = 0
    while at < len(text):
        char = text[at]
        if char not in "'\"`":
            out.append(swaps.get(char, char))
            at += 1
            continue
        end = _closing(text, at)
        if char == "`":
            if end is None:
                raise OpticsError(Code.E0403, message=f"Invalid expression '{text}': a backtick-quoted name is not closed.")
            alias = next(names)
            aliases[alias] = text[at + 1:end - 1]
            out.append(alias)
        else:
            end = end or len(text)
            out.append(text[at:end])
        at = end
    return "".join(out), aliases


def _closing(text: str, start: int) -> int | None:
    """The end of the literal or backtick-quoted name opened at ``start``, or ``None`` when nothing closes it."""
    quote, at = text[start], start + 1
    while at < len(text):
        if text[at] == quote:
            return at + 1
        at += 2 if text[at] == "\\" and quote != "`" else 1
    return None


def filter_rows(frame: pd.DataFrame, filters: list[str]) -> pd.DataFrame:
    """The rows of ``frame`` that every pandas-style ``query`` filter keeps, without pandas' Python evaluation.

    Each filter is read on its own, so an ``or`` in one never reaches into the next, and all of them share one
    expression's limits. A filter that names no column (a toggle such as ``'on' == 'on'``) keeps every row or
    none, as long as another filter compares a column.
    """
    keep = pd.Series(True, index=frame.index)
    budget = _Budget("the query")
    compared = False
    for text in filters:
        mask = _RowFilter(text, frame, budget).run()
        if pd.api.types.is_bool(mask):
            keep &= bool(mask)
            continue
        if not isinstance(mask, pd.Series) or mask.dtype != bool:
            raise _not_a_filter(text)
        compared = True
        keep &= mask
    if filters and not compared:
        raise _not_a_filter("; ".join(filters))
    return frame[keep]


def _not_a_filter(text: str) -> OpticsError:
    return OpticsError(Code.E0403, message=f"Invalid query expression: {text}. A filter must compare a column, e.g. status == 'active'.")


def query_clauses(query: str) -> list[str]:
    """The ``;``-separated clauses of a Read Data query.

    A ``;`` inside a quoted value, a backtick-quoted name or a ``${name}`` belongs to it; a ``${`` inside a quoted
    value opens nothing. A ``select=`` clause names columns as written, so a quote in it opens nothing.
    """
    if len(query) > MAX_CHARS:
        raise _refuse(query, f"it is longer than {MAX_CHARS} characters")
    last_brace = query.rfind("}")
    clauses, start = [], 0
    while start <= len(query):
        end = _clause_end(query, start, last_brace)
        if clause := query[start:end].strip():
            clauses.append(clause)
        start = end + 1
    return clauses


def _clause_end(text: str, start: int, last_brace: int) -> int:
    """The ``;`` that ends the clause starting at ``start``, or the end of ``text``."""
    quotes = "" if _SELECT_CLAUSE.match(text, start) else "'\"`"
    at = start
    while at < len(text) and text[at] != ";":
        if text[at] in quotes:
            at = _closing(text, at) or len(text)
        else:
            at = _reference_end(text, at, last_brace) or at + 1
    return at


def _reference_end(text: str, at: int, last_brace: int) -> int | None:
    """The end of the ``${name}`` that starts at ``at``, or ``None`` when none does; ``last_brace`` keeps the scan linear."""
    if not text.startswith("${", at) or last_brace <= at + 2:
        return None
    close = text.find("}", at + 2)
    ref = next(utils.var_refs(text[at:close + 1]), None)
    return at + ref.end if ref is not None and ref.start == 0 else None
