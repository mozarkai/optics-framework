"""How a step's written params become a keyword's arguments: ``${name}`` values, ``key=value`` params and ``store_as``."""
import inspect
import re
from collections.abc import Iterable, Sequence
from typing import Any, Callable, Dict, List, Optional, Tuple

from optics_framework.common import test_context, utils
from optics_framework.common.error import Code, OpticsError, undefined_element
from optics_framework.common.models import ElementData


_LOCATOR_PREFIXES = {"text", "css", "xpath"}


def readable_signature(method: Callable) -> Optional[inspect.Signature]:
    """The keyword's signature, or None when Python cannot read it (``str``, ``max``); such a keyword takes any params."""
    try:
        return inspect.signature(method)
    except (TypeError, ValueError):
        return None


def bind_params(name: str, method: Callable, positional: List[Any], keywords: Dict[str, Any]) -> None:
    """Refuse params the keyword cannot take, before it runs, instead of a TypeError from inside it."""
    signature = readable_signature(method)
    if signature is None:
        return
    try:
        signature.bind(*positional, **keywords)
    except TypeError as e:
        raise OpticsError(
            Code.E0403, message=f"{name} cannot take these params: {e}", hint=f"Run 'optics list {name}' to see its params."
        ) from e


def is_keyword_param(param: str) -> bool:
    """
    Checks if a parameter string is in key=value format.

    :param param: The parameter string to check.
    :type param: str
    :return: True if the parameter is in key=value format, False otherwise.
    :rtype: bool
    """
    if param.startswith(("/", "//", "(")):
        return False
    # Must have a single = that is not part of ==, !=, <=, >=
    return bool(re.search(r'(?<![=!<>])=(?!=)', param))


def _trim_value(value: str, strip_spaces: bool) -> str:
    return value.strip(" ") if strip_spaces else value


def _keyword_entry(
    param: str,
    index: int,
    valid: Optional[set[str]],
    locator_first: bool,
) -> Optional[Tuple[str, str]]:
    if not is_keyword_param(param):
        return None
    key, value = param.split("=", 1)
    key = key.strip()
    element_slot = index == 0 and locator_first and key in _LOCATOR_PREFIXES
    if (valid is None or key in valid) and not element_slot:
        return key, value
    return None


def _split_params_with_slots(
    method: Callable, param_strings: List[str], strip_spaces: bool = True
) -> Tuple[List[str], Dict[str, str], List[int], Dict[str, int]]:
    signature = readable_signature(method)
    names = list(signature.parameters) if signature else []
    valid: Optional[set[str]] = set(names) if signature else None
    positional: List[str] = []
    pos_slots: List[int] = []
    keywords: Dict[str, str] = {}
    named_slots: Dict[str, int] = {}
    named = {p.split("=", 1)[0].strip() for p in param_strings if is_keyword_param(p)}
    locator_first = names[:1] == ["element"] and "element" not in named
    for i, param in enumerate(param_strings):
        entry = _keyword_entry(param, i, valid, locator_first)
        if entry is not None:
            key, value = entry
            keywords[key] = _trim_value(value, strip_spaces)
            named_slots[key] = i
        else:
            # Only spaces: a value's escaped line break or tab is input, such as the Return that ends a typed row.
            positional.append(_trim_value(param, strip_spaces))
            pos_slots.append(i)
    return positional, keywords, pos_slots, named_slots


def split_params_by_signature(
    method: Callable, param_strings: List[str]
) -> Tuple[List[str], Dict[str, str]]:
    """Split params into (positional, keyword) using the target method's signature.

    A ``key=value`` token is treated as a keyword argument only when ``key``
    names an actual parameter of ``method``; otherwise the whole token stays
    positional. This keeps locator strategies such as ``text=...``,
    ``css=...`` or ``id=...`` as the keyword's positional ``element`` argument
    (they merely happen to contain ``=``) while still honouring genuine
    keyword arguments like ``event_name=...`` or ``timeout=...``. The first
    ``text=``/``css=``/``xpath=`` token of a keyword whose first parameter is
    ``element`` is that element unless ``element=`` is named, so
    ``Enter Text,text=Name,Ava`` locates ``text=Name`` instead of typing "Name". When the signature cannot be read the historical behaviour
    is kept (every ``key=value`` is a keyword argument).
    """
    positional, keywords, _, _ = _split_params_with_slots(method, param_strings)
    return positional, keywords


def _expandable_named_params(method: Callable) -> set[str]:
    """Non-raw named parameters of ``method`` whose ``key=${name}`` form can expand."""
    if getattr(method, "_substitutes_own_vars", False):
        return set()
    signature = readable_signature(method)
    if signature is None:
        return set()
    raw = utils.raw_param_indices(method)
    return {
        p.name
        for i, p in enumerate(signature.parameters.values())
        if i not in raw
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }


def _named_param_var(param: Any, valid_named: Optional[Iterable[str]] = None) -> Optional[Tuple[str, str]]:
    """For ``key=${name}`` when ``key`` is an expandable parameter, return ``(key, name)``, else ``None``."""
    if not isinstance(param, str) or not is_keyword_param(param):
        return None
    key, rhs = param.split("=", 1)
    key = key.strip()
    if valid_named is not None and key not in valid_named:
        return None
    name = utils.whole_var_name(rhs)
    return (key, name) if name is not None else None


def _expand_scalar_candidate(
    param: Any,
    elements: ElementData,
    valid_named: set[str],
    undefined: Callable[[str], OpticsError],
) -> List[Any]:
    name = utils.whole_var_name(param)
    prefix = None
    if name is None:
        named_var = _named_param_var(param, valid_named)
        if named_var is not None:
            prefix, name = named_var
    if name is None:
        return [param]
    values = elements.get_element(name)
    if not values:
        raise undefined(str(name))
    return [f"{prefix}={v}" for v in values] if prefix else list(values)


def name_locators(
    params: Iterable[Any],
    locators: Callable[[str], list[str] | None],
    valid_named: Optional[Iterable[str]] = None,
) -> None:
    """Record, for the keyword about to run, the element name each locator of its ``${name}`` params comes from; the first name wins."""
    names: dict[str, str] = {}
    items = [item for p in params for item in (p if isinstance(p, list) else [p])]
    for param in items:
        named_var = _named_param_var(param, valid_named) if valid_named is not None else None
        name = utils.whole_var_name(param) or (named_var[1] if named_var else None)
        if not name:
            continue
        for value in locators(name) or []:
            names.setdefault(value, name)
    test_context.element_names.set(names)


def step_candidates(method: Callable, params: List[Any], elements: ElementData, undefined: Callable[[str], OpticsError] = undefined_element) -> List[List[Any]]:
    """Each param's values for the fallback ladder: every value of a whole ``${name}``, expandable ``key=${name}``, or list param, else the param itself."""
    raw = utils.raw_param_indices(method)
    valid_named = _expandable_named_params(method)
    candidates = []
    for i, param in enumerate(params):
        if i in raw:
            candidates.append(list(param) if isinstance(param, list) else [param])
            continue
        if isinstance(param, list):
            expanded: List[Any] = []
            for item in param:
                expanded.extend(_expand_scalar_candidate(item, elements, valid_named, undefined))
            candidates.append(expanded)
            continue
        candidates.append(_expand_scalar_candidate(param, elements, valid_named, undefined))
    name_locators(params, elements.get_element, valid_named)
    return candidates


def _bind_combo(
    method: Callable,
    combo_list: List[Any],
    elements: ElementData,
    undefined: Callable[[str], OpticsError],
    strip_spaces: bool = True,
) -> Tuple[List[Any], Dict[str, Any], Dict[str, int]]:
    def resolve(param: Any) -> Any:
        name = utils.whole_var_name(param)
        if name is None:
            return param
        value = elements.get_first(name)
        if value is None:
            raise undefined(name)
        return value

    params = utils.substitute_inline(method, combo_list, elements)
    positional, named, pos_slots, named_slots = _split_params_with_slots(method, params, strip_spaces=strip_spaces)
    raw = utils.raw_param_indices(method)
    signature = readable_signature(method)
    sig_params = list(signature.parameters.values()) if signature else []
    raw_names = {p.name for i, p in enumerate(sig_params) if i in raw}
    args = utils.unescape_vars(method, [p if i in raw else resolve(p) for i, p in enumerate(positional)])
    kwargs = {key: value if key in raw_names else resolve(value) for key, value in named.items()}
    param_slots = dict(named_slots)
    for pos_index, combo_slot in enumerate(pos_slots):
        if pos_index < len(sig_params):
            param_slots.setdefault(sig_params[pos_index].name, combo_slot)
    return args, kwargs, param_slots


def resolve_pool(
    method: Callable[..., Any],
    candidates: Sequence[Sequence[Any]],
    combo: Sequence[Any],
    param_name: str,
    elements: Optional[ElementData] = None,
    undefined: Callable[[str], OpticsError] = undefined_element,
    strip_spaces: bool = True,
) -> Optional[List[Any]]:
    """All resolved candidate values for ``param_name`` in this step, or ``None`` when unbound or singleton."""
    store = elements if elements is not None else ElementData()
    combo_list = list(combo)
    _, _, param_slots = _bind_combo(method, combo_list, store, undefined, strip_spaces=strip_spaces)
    slot = param_slots.get(param_name)
    if slot is None or slot >= len(candidates):
        return None
    pool = candidates[slot]
    if len(pool) <= 1:
        return None
    signature = readable_signature(method)
    sig_names = [p.name for p in signature.parameters.values()] if signature else []
    pos_index = sig_names.index(param_name) if param_name in sig_names else None
    resolved = []
    for alt in pool:
        alt_combo = [*combo_list[:slot], alt, *combo_list[slot + 1:]]
        alt_args, alt_kwargs, _ = _bind_combo(method, alt_combo, store, undefined, strip_spaces=strip_spaces)
        if param_name in alt_kwargs:
            resolved.append(alt_kwargs[param_name])
        elif pos_index is not None and pos_index < len(alt_args):
            resolved.append(alt_args[pos_index])
    return resolved or None


def step_arguments(
    method: Callable,
    combo: Iterable[Any],
    elements: ElementData,
    undefined: Callable[[str], OpticsError] = undefined_element,
    *,
    strip_spaces: bool = True,
) -> Tuple[List[Any], Dict[str, Any]]:
    """One combination's positional and named args, split by the keyword's signature, with ``${name}`` resolved."""
    args, kwargs, _ = _bind_combo(method, list(combo), elements, undefined, strip_spaces=strip_spaces)
    return args, kwargs


def resolve_scalar_param(session: Any, param: str) -> str:
    """
    Resolve a `${name}` reference from `session.elements`, returning its first value as a string.

    Only resolves when the *entire* param is exactly one `${name}` reference (anchored match) —
    a param that embeds `${var}` inside a larger expression (e.g. `${a} + ${b}`) is left
    untouched, since that's for the keyword itself to substitute (see `Evaluate`/`Condition`).
    Non-matching input is returned unchanged (stripped).
    """
    if not isinstance(param, str):
        param = str(param)
    param = param.strip()
    var_name = utils.whole_var_name(param)
    if var_name is None:
        return param
    elements = getattr(session, "elements", None)
    if not isinstance(elements, ElementData):
        raise OpticsError(Code.E0702, message=f"Cannot resolve '{param}': no element data in session.")
    value = elements.get_element(var_name)
    if value is None:
        raise undefined_element(var_name)
    if not value:
        raise OpticsError(Code.E0201, message=f"{param} has no value in the project's elements")
    return str(value[0])
