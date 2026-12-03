"""Check module references without executing a keyword or resolving runtime values."""

from collections import deque
from collections.abc import Callable, Iterator, Mapping

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ModuleData
from optics_framework.common.runner.step_params import split_params_by_signature


def _keyword_key(name: str) -> str:
    return "_".join(name.split()).lower()


def _condition_targets(args: list[str], modules: ModuleData) -> Iterator[str]:
    for condition, target in zip(args[::2], args[1::2]):
        condition = condition.strip()
        if condition:
            candidate = condition.removeprefix("!").strip()
            if candidate in modules.modules:
                yield candidate
            yield target
    if len(args) % 2:
        yield args[-1]


def _has_runtime_reference(target: str) -> bool:
    return any(not ref.escaped for ref in utils.var_refs(target))


def _targets(
    keyword: str, params: list[str], modules: ModuleData, keywords: Mapping[str, Callable],
) -> Iterator[str]:
    key = _keyword_key(keyword)
    method = keywords.get(key)
    if method is None:
        # FlowControl allows a defined module name in place of a nested keyword.
        if keyword in modules.modules:
            yield keyword
        return

    target_param = {"execute_module": "module_name", "run_loop": "target"}.get(key)
    if target_param is None and key != "condition":
        return
    written, _ = utils.split_store_as(params)
    positional, named = split_params_by_signature(method, written)
    if key == "condition":
        targets = _condition_targets(positional, modules)
        yield from (target for target in targets if not _has_runtime_reference(target))
    elif target_param in named:
        target = named[target_param]
        if not _has_runtime_reference(target):
            yield target
    elif positional:
        target = positional[0]
        if not _has_runtime_reference(target):
            yield from utils.unescape_vars(method, [target])


def validate_module_targets(
    keyword: str, params: list[str], modules: ModuleData, keywords: Mapping[str, Callable],
) -> None:
    """Follow reachable static module targets; leave expressions and runtime targets unevaluated."""
    parents: dict[str, str | None] = {}
    pending: deque[str] = deque()

    def enqueue(targets: Iterator[str], parent: str | None) -> None:
        for target in targets:
            if target not in parents:
                parents[target] = parent
                pending.append(target)

    enqueue(_targets(keyword, params, modules, keywords), None)
    while pending:
        name = pending.popleft()
        definition = modules.get_module_definition(name)
        if not definition:
            path = [name]
            while (parent := parents[path[-1]]) is not None:
                path.append(parent)
            raise OpticsError(
                Code.E0601,
                message=f"Module '{name}' is missing or empty (reference: {' -> '.join(reversed(path))}).",
            )
        for nested_keyword, nested_params in definition:
            enqueue(_targets(nested_keyword, nested_params, modules, keywords), name)
