"""How a step's written params become a keyword's arguments: ``${name}`` values, ``key=value`` params and ``store_as``."""
import functools
import inspect
import re
from collections import Counter
from collections.abc import Iterable
from typing import Any, Callable, Dict, List, Optional, Tuple

from optics_framework.common import test_context, utils
from optics_framework.common.error import Code, OpticsError, undefined_element
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import ElementData


_LOCATOR_PREFIXES = {"text", "css", "xpath", "field", "label", "pos", "region", "value", "key"}


def split_store_as_params(params: Any) -> Tuple[Any, Optional[str]]:
    """Split and validate ``store_as`` off list or dict keyword params."""
    if isinstance(params, dict):
        if utils.STORE_AS not in params:
            return params, None
        written = params[utils.STORE_AS]
        if not isinstance(written, str):
            raise OpticsError(Code.E0403, message="store_as needs a name, e.g. store_as=balance.")
        return {name: value for name, value in params.items() if name != utils.STORE_AS}, utils.store_name(written)
    clean, store_as = utils.split_store_as(params)
    if store_as is not None:
        utils.require_store_name(store_as)
    return clean, store_as


def readable_signature(method: Callable) -> Optional[inspect.Signature]:
    """The keyword's signature, or None when Python cannot read it (``str``, ``max``); such a keyword takes any params."""
    return utils.cached_signature(method)


def bind_params(name: str, method: Callable, positional: List[Any], keywords: Dict[str, Any]) -> None:
    """Refuse params the keyword cannot take, before it runs, instead of a TypeError from inside it."""
    signature = declared_signature(method)
    if signature is None:
        return
    try:
        signature.bind(*positional, **new_names(method, keywords))
    except TypeError as e:
        raise OpticsError(
            Code.E0403, message=f"{name} cannot take these params: {e}", hint=f"Run 'optics list {name}' to see its params."
        ) from e


def is_keyword_param(param: str) -> bool:
    """Checks if a parameter string is in key=value format."""
    if param.startswith(("/", "//", "(")):
        return False
    # Must have a single = that is not part of ==, !=, <=, >=
    return bool(re.search(r'(?<![=!<>])=(?!=)', param))


def _split_params_with_slots(
    method: Callable, param_strings: List[str]
) -> Tuple[List[str], Dict[str, str], List[int], Dict[str, int]]:
    signature = readable_signature(method)
    names = list(signature.parameters) if signature else []
    valid: Optional[set] = set(names) if signature else None
    positional: List[str] = []
    pos_slots: List[int] = []
    keywords: Dict[str, str] = {}
    named_slots: Dict[str, int] = {}
    named = {p.split("=", 1)[0].strip() for p in param_strings if is_keyword_param(p)}
    locator_first = names[:1] == ["element"] and "element" not in named
    for i, param in enumerate(param_strings):
        if is_keyword_param(param):
            key, value = param.split("=", 1)
            key = key.strip()
            element_slot = i == 0 and locator_first and key in _LOCATOR_PREFIXES
            if (valid is None or key in valid) and not element_slot:
                keywords[key] = value.strip(" ")
                named_slots[key] = i
                continue
        # Only spaces: a value's escaped line break or tab is input, such as the Return that ends a typed row.
        positional.append(param.strip(" "))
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


def name_locators(
    params: Iterable[str],
    locators: Callable[[str], list[str] | None],
    valid_named: Optional[Iterable[str]] = None,
) -> None:
    """Record, for the keyword about to run, the element name each locator of its ``${name}`` params comes from; the first name wins."""
    names: dict[str, str] = {}
    for param in params:
        named_var = _named_param_var(param, valid_named) if valid_named is not None else None
        name = utils.whole_var_name(param) or (named_var[1] if named_var else None)
        if not name:
            continue
        for value in locators(name) or []:
            names.setdefault(value, name)
    test_context.element_names.set(names)


def step_candidates(method: Callable, params: List[Any], elements: ElementData, undefined: Callable[[str], OpticsError] = undefined_element) -> List[List[Any]]:
    """Each param's values for the fallback ladder: every value of a whole ``${name}`` or expandable ``key=${name}`` param, else the param itself."""
    raw = utils.raw_param_indices(method)
    valid_named = _expandable_named_params(method)
    candidates = []
    for i, param in enumerate(params):
        if i in raw:
            candidates.append([param])
            continue
        name = utils.whole_var_name(param)
        prefix = None
        if name is None:
            named_var = _named_param_var(param, valid_named)
            if named_var is not None:
                prefix, name = named_var
        if name is None:
            candidates.append([param])
            continue
        values = elements.get_element(name)
        if not values:
            raise undefined(str(name))
        candidates.append([f"{prefix}={v}" for v in values] if prefix else list(values))
    name_locators(params, elements.get_element, valid_named)
    return candidates


def _bind_combo(
    method: Callable, combo_list: List[Any], elements: ElementData, undefined: Callable[[str], OpticsError]
) -> Tuple[List[Any], Dict[str, Any], Optional[int], List[Any]]:
    def resolve(param: Any) -> Any:
        name = utils.whole_var_name(param)
        if name is None:
            return param
        value = elements.get_first(name)
        if value is None:
            raise undefined(name)
        return value

    params = utils.substitute_inline(method, combo_list, elements)
    positional, named, pos_slots, named_slots = _split_params_with_slots(method, params)
    raw = utils.raw_param_indices(method)
    signature = readable_signature(method)
    sig_params = list(signature.parameters.values()) if signature else []
    raw_names = {p.name for i, p in enumerate(sig_params) if i in raw}
    args = utils.unescape_vars(method, [p if i in raw else resolve(p) for i, p in enumerate(positional)])
    kwargs = {key: value if key in raw_names else resolve(value) for key, value in named.items()}
    if "element" in named_slots:
        element_slot: Optional[int] = named_slots["element"]
    elif pos_slots and sig_params and sig_params[0].name == "element":
        element_slot = pos_slots[0]
    else:
        element_slot = None
    # Each value as the step looks for it, in its own slot: a whole ``${name}`` resolved too, as an element whose value
    # is another element's ``${name}``.
    looked_for = list(params)
    for slot, value in zip(pos_slots, args):
        looked_for[slot] = value
    for key, slot in named_slots.items():
        looked_for[slot] = kwargs[key]
    return args, kwargs, element_slot, looked_for


def step_arguments(method: Callable, combo: Iterable[Any], elements: ElementData, undefined: Callable[[str], OpticsError] = undefined_element) -> Tuple[List[Any], Dict[str, Any]]:
    """One combination's positional and named args, split by the keyword's signature, with ``${name}`` resolved."""
    combo_list = list(combo)
    args, kwargs, element_slot, looked_for = _bind_combo(method, combo_list, elements, undefined)
    held = test_context.fallback_looked_for.get()
    if held is not None:
        held[:] = looked_for
    candidates = test_context.fallback_candidates.get()
    if candidates is not None and element_slot is not None and element_slot < len(candidates):
        pool = candidates[element_slot]
        if len(pool) > 1:
            def resolve_alternatives() -> List[Any]:
                resolved = []
                for alt in pool:
                    alt_combo = [*combo_list[:element_slot], alt, *combo_list[element_slot + 1:]]
                    alt_args, alt_kwargs, _, _ = _bind_combo(method, alt_combo, elements, undefined)
                    resolved.append(alt_kwargs["element"] if "element" in alt_kwargs else alt_args[0])
                return resolved

            bound = dict(test_context.fallback_alternatives.get() or ())
            bound["element"] = resolve_alternatives
            test_context.fallback_alternatives.set(bound)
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


def renamed_params(**old_to_new: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Take each old param name as its new one, so a suite or caller that still writes the old name keeps working.

    Callers that bind by signature see the old names as keyword-only params, and a renamed required param as optional,
    since its old name may fill it. ``declared_signature`` is the keyword's own signature, without them.
    """
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        declared = inspect.signature(func)
        warned: set[str] = set()

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            for old in old_to_new.keys() & kwargs.keys() - warned:
                warned.add(old)
                internal_logger.warning("%s: the param %s is now called %s.", func.__name__, old, old_to_new[old])
            kwargs = new_names(wrapper, kwargs)
            try:
                declared.bind(*args, **kwargs)
            except TypeError as e:
                raise OpticsError(Code.E0403, message=f"{func.__name__} cannot take these params: {e}") from e
            return func(*args, **kwargs)

        filled = set(old_to_new.values())
        params = [p.replace(default=None) if p.name in filled and p.default is p.empty else p for p in declared.parameters.values()]
        variadic = [p for p in params if p.kind is inspect.Parameter.VAR_KEYWORD]
        aliases = [inspect.Parameter(old, inspect.Parameter.KEYWORD_ONLY, default=None) for old in old_to_new]
        wrapper.__signature__ = declared.replace(  # type: ignore[attr-defined]
            parameters=[p for p in params if p not in variadic] + aliases + variadic
        )
        wrapper._renamed_params = dict(old_to_new)  # pylint: disable=protected-access  # type: ignore[attr-defined]
        wrapper._declared_signature = declared  # pylint: disable=protected-access  # type: ignore[attr-defined]
        return wrapper
    return decorator


def new_names(method: Callable[..., Any], kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """``kwargs`` with each old param name ``renamed_params`` takes written as its new name."""
    renamed = getattr(method, "_renamed_params", {})
    named = {}
    for key, value in kwargs.items():
        new = renamed.get(key, key)
        if new in named:
            old = next(old for old, name in renamed.items() if name == new and old in kwargs)
            raise OpticsError(Code.E0403, message=f"{getattr(method, '__name__', method)} takes {old} or {new}, not both.")
        named[new] = value
    return named


def declared_signature(method: Callable[..., Any]) -> Optional[inspect.Signature]:
    """The signature a keyword declares, without the old names ``renamed_params`` adds; None when Python cannot read it."""
    declared = getattr(method, "_declared_signature", None)
    if declared is None:
        return readable_signature(method)
    return declared.replace(parameters=list(declared.parameters.values())[1:]) if inspect.ismethod(method) else declared


def public_params(method: Callable[..., Any]) -> list[inspect.Parameter]:
    """The params a keyword lists: its declared ones, without the old names ``renamed_params`` still takes."""
    signature = declared_signature(method)
    return list(signature.parameters.values()) if signature else []


def defines_variables(names: Callable[[list[str]], list[str]]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """``names(params)`` lists the variables a step with these written params sets, so a dry run counts them as defined."""
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        func._defined_variables = names  # pylint: disable=protected-access  # type: ignore[attr-defined]
        return func
    return decorator


def runs_module(param: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """The step always runs the module ``param`` names, so a dry run checks that module's steps in its place."""
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        func._runs_module = param  # pylint: disable=protected-access  # type: ignore[attr-defined]
        return func
    return decorator


def checked_in_dry_run(
    param: str, defines: Callable[[Any, Any, frozenset[str]], list[str]], written: bool = False,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """A dry run calls ``defines(instance, value, deferred)`` with the value written for ``param``, or ``None`` when only the run knows it.

    For a ``*args`` param the value is the tuple of every value the step gives it, ``()`` for none.
    A ``written`` check reads only the shape of what the step passes, such as how many values it gives and the names
    at raw positions, so it always gets the params as the run passes them, bound to the signature, whatever they reference.
    ``deferred`` are the names another step may define before this one runs, which the check must not fail as undefined.
    What it raises fails the step; it returns the names the step defines.
    """
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        func._dry_run_defines = (param, defines)  # pylint: disable=protected-access  # type: ignore[attr-defined]
        func._dry_run_reads_written = written  # pylint: disable=protected-access  # type: ignore[attr-defined]
        return func
    return decorator


def checked_args_in_dry_run(check: Callable[..., None]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """A dry run calls ``check(instance, **arguments)`` with each param as a run reads it, or ``None`` where only the run knows it.

    A param the step leaves out has its default; a ``*args`` param holds a tuple of its values.
    What it raises fails the step, since every run of it fails; what fails only the runs that reach it goes to ``dry_run_warning``.
    Not ``checked_in_dry_run`` on ``args``: that check gets one value for the param, ``None`` when only the run knows any of
    it, and ``Condition`` must check each arg it knows while the run alone knows another.
    """
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        func._dry_run_args_check = check  # pylint: disable=protected-access  # type: ignore[attr-defined]
        return func
    return decorator


def dry_run_warning(text: str) -> None:
    """Note, on the step a dry run checks, what fails only a run that reaches it; the step's PASS event and report carry it."""
    warnings = test_context.dry_run_warnings.get()
    if warnings is not None:
        warnings.append(text)


def dry_run_placeholder(name: str) -> str:
    """What a dry run stores for a name only the run gives a value."""
    return f"<{name}>"


def holds_dry_run_placeholder(value: str, elements: ElementData) -> bool:
    """Whether ``value`` holds the placeholder a dry run stored for a name, so only the run knows it."""
    return any(
        dry_run_placeholder(name) in value and values[:1] == [dry_run_placeholder(name)] for name, values in elements.elements.items()
    )


def _in_signature_order(method: Callable[..., Any], written: list[str]) -> list[str]:
    """The written values laid out by parameter, so a name written as ``param1=${n}`` sits where ``${n}`` would."""
    signature = readable_signature(method)
    if signature is None:
        return written
    positional, keywords = split_params_by_signature(method, written)
    try:
        bound = signature.bind(*positional, **keywords).arguments
    except TypeError:
        # The step's own call refuses these params when it runs.
        return written
    ordered: list[str] = []
    for param in signature.parameters.values():
        if param.name not in bound:
            break
        value = bound[param.name]
        ordered.extend(value if param.kind is param.VAR_POSITIONAL else [value])
    return ordered


def defined_variables(method: Callable[..., Any] | None, params: list[str]) -> list[str]:
    """The names a step sets whatever its values: its ``store_as`` and the variables its keyword declares with ``defines_variables``."""
    written, store_as = utils.split_store_as(params)
    declared = getattr(method, "_defined_variables", None)
    names = [name for name in declared(_in_signature_order(method, written)) if name] if declared is not None else []
    return [*names, store_as] if store_as else names


def names_a_step_may_define(method: Callable[..., Any] | None, params: list[str]) -> list[str]:
    """Every name a step may define: ``defined_variables`` and what its ``checked_in_dry_run`` check returns when the value is unknown."""
    _, defines = getattr(method, "_dry_run_defines", (None, None))
    unknown = defines(method.__self__, None, frozenset()) if defines is not None else []  # type: ignore[union-attr]
    return [*defined_variables(method, params), *unknown]


def names_only_the_run_knows(
    method: Callable[..., Any] | None, params: list[str], elements: ElementData, project_names: Counter[str],
) -> list[str]:
    """Each whole-param ``${name}`` of a step that ``elements`` lacks while another step of the project may define it.

    A dry run skips the steps a ``Condition`` runs, so it holds no value for such a name where a run may.
    """
    others = project_names - Counter(names_a_step_may_define(method, params))
    written, _ = utils.split_store_as(params)
    raw = utils.raw_param_indices(method)
    names = (utils.whole_var_name(param) for i, param in enumerate(written) if i not in raw)
    return [name for name in names if name is not None and name in others and not elements.get_element(name)]


def _bound_param(signature: inspect.Signature, param: str, positional: List[Any], keywords: Dict[str, Any]) -> Any:
    try:
        arguments = signature.bind(*positional, **keywords).arguments
    except TypeError:
        # Params the keyword cannot take fail the step's own check, after it defines its names.
        return None
    if param in arguments:
        return arguments[param]
    parameter = signature.parameters.get(param)
    return () if parameter is not None and parameter.kind is inspect.Parameter.VAR_POSITIONAL else None


def _texts(value: Any) -> tuple[Any, ...]:
    """Each value a bound param holds: a ``*args`` param holds a tuple of them."""
    return value if isinstance(value, tuple) else (value,)


def _referenced_names(*values: Any) -> set[str]:
    return {
        ref.name.strip()
        for value in values
        for text in _texts(value)
        if isinstance(text, str)
        for ref in utils.var_refs(text)
        if not ref.escaped
    }


def dry_run_value(
    method: Callable[..., Any] | None, params: list[str], elements: ElementData, project_names: Counter[str],
) -> str | tuple[str, ...] | None:
    """The value of the param a keyword checks in a dry run, read before the step defines its own names.

    ``None`` when the keyword checks nothing, or only the run knows the value: it names a variable that
    another step of the project may define (``project_names`` counts what every step may define), or it
    holds a dry run's placeholder.
    """
    param, _ = getattr(method, "_dry_run_defines", (None, None))
    if param is not None and getattr(method, "_dry_run_reads_written", False):
        return _passed_value(method, param, params, elements)
    return _known_value(method, param, params, elements, project_names)


def _passed_value(method: Callable[..., Any] | None, param: str, params: list[str], elements: ElementData) -> Any:
    """``param`` as a run passes it: a raw param as written, any other with its ``${name}`` read as the run's first try reads it.

    ``None`` when the params do not bind.
    """
    signature = readable_signature(method)
    if signature is None:
        return None
    written, _ = utils.split_store_as(params)
    passed = [candidates[0] for candidates in step_candidates(method, written, elements)]  # type: ignore[arg-type]
    return _bound_param(signature, param, *split_params_by_signature(method, passed))


def dry_run_module(method: Callable[..., Any] | None, params: list[str], elements: ElementData, project_names: Counter[str]) -> str | None:
    """The module a ``runs_module`` step runs, read as ``dry_run_value`` reads its value; ``None`` when it runs none or only the run knows which."""
    return _known_value(method, getattr(method, "_runs_module", None), params, elements, project_names)


def _known_value(
    method: Callable[..., Any] | None, param: str | None, params: list[str], elements: ElementData, project_names: Counter[str],
) -> Any:
    signature = readable_signature(method) if param is not None else None
    if signature is None:
        return None
    written, _ = utils.split_store_as(params)
    raw = _bound_param(signature, param, *split_params_by_signature(method, written))
    if raw is None:
        return None
    expanded = [candidates[0] for candidates in step_candidates(method, written, elements)]
    candidate = _bound_param(signature, param, *split_params_by_signature(method, expanded))
    others = project_names - Counter(names_a_step_may_define(method, params))
    if _referenced_names(raw, candidate) & others.keys():
        return None
    value = _bound_param(signature, param, *step_arguments(method, expanded, elements))
    known = all(isinstance(text, str) and not holds_dry_run_placeholder(text, elements) for text in _texts(value))
    return value if known else None


def dry_run_candidates(method: Callable[..., Any], params: list[str], elements: ElementData, project_names: Counter[str]) -> List[List[Any]]:
    """The values a run's fallback ladder tries for each param, as ``step_candidates`` expands them, for a dry run to bind.

    A run substitutes each ``${name}`` inside an expanded value before it binds it. Inside such a value, a name that is not
    defined yet but that another step of the project may define (``project_names`` counts them) reads as that step's
    placeholder, since only the run knows whether that step runs first. When another step may define the param's own
    ``${name}``, that step may replace the whole value first, so every such name inside it reads as a placeholder.
    """
    written, _ = utils.split_store_as(params)
    candidates = step_candidates(method, written, elements)
    others = project_names - Counter(names_a_step_may_define(method, params))

    def deferred(value: Any, replaceable: bool) -> Any:
        if not isinstance(value, str):
            return value

        def name_or_placeholder(ref: utils.VarRef) -> str:
            name = ref.name.strip()
            if ref.escaped or elements.get_element(name) or not (replaceable or name in others):
                return value[ref.start:ref.end]
            return dry_run_placeholder(name)
        return utils.substitute_vars(value, name_or_placeholder)

    return [
        values if values == [param] else [deferred(v, bool(_referenced_names(param) & others.keys())) for v in values]
        for param, values in zip(written, candidates)
    ]


def dry_run_names(method: Callable[..., Any] | None, value: str | tuple[str, ...] | None, deferred: Iterable[str]) -> list[str]:
    """The names a checked step defines once its params pass, from its ``checked_in_dry_run`` check; what the check raises fails the step.

    ``deferred`` are the names that have no value yet but another step may define first.
    """
    _, defines = getattr(method, "_dry_run_defines", (None, None))
    return defines(method.__self__, value, frozenset(deferred)) if defines is not None else []  # type: ignore[union-attr]


def refuse_store_as_without_value(method: Callable[..., Any], store_as: str | None) -> None:
    """Raise the run's error for a ``store_as`` on a keyword declared ``-> None``, which never has a value to keep."""
    if store_as is None:
        return
    try:
        annotation = inspect.signature(method).return_annotation
    except (TypeError, ValueError):
        return
    if annotation is None or annotation is type(None) or annotation == "None":
        raise utils.nothing_to_store(store_as)


def resolves_names(
    texts: Callable[[Any, dict[str, Any]], list[Any]], undefined: Callable[[utils.VarRef, str], OpticsError],
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """The keyword resolves the ``${name}``s in ``texts(instance, written)`` itself on every run; a dry run fails one nothing defines.

    ``written`` maps each param to what the step wrote for it, before any ``${name}`` in it is replaced. ``undefined(ref, text)``
    is the error every run raises for such a name, so the dry run fails it with the run's own code and message.

    This is not a ``checked_in_dry_run`` check: that check gets one param's value as the dry run resolves it, while these texts
    are read as written, a keyword may need two params to know whether a run reads one (``Read Data``'s source and query), and
    a name in them that another step of the project may define is left to the run.
    """
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        func._resolves_names = (texts, undefined)  # pylint: disable=protected-access  # type: ignore[attr-defined]
        return func
    return decorator


def _written_arguments(method: Callable[..., Any], params: list[str]) -> dict[str, Any] | None:
    """Each param the step's written values bind to, under its new name; ``None`` when they do not bind."""
    signature = readable_signature(method)
    if signature is None:
        return None
    written, _ = utils.split_store_as(params)
    positional, keywords = split_params_by_signature(method, written)
    try:
        return new_names(method, dict(signature.bind(*positional, **keywords).arguments))
    except TypeError:
        # Params the keyword cannot take fail the step's own check.
        return None


def undefined_names(
    method: Callable[..., Any] | None, params: list[str], elements: ElementData, project_names: Counter[str],
) -> list[OpticsError]:
    """What every run raises for the first ``${name}`` a ``resolves_names`` keyword resolves that is not defined yet and that
    no other step of the project may define, or nothing; read before the step defines its own names. An escaped one is a literal.
    """
    texts, undefined = getattr(method, "_resolves_names", (None, None))
    arguments = _written_arguments(method, params) if texts is not None else None  # type: ignore[arg-type]
    if arguments is None:
        return []
    others = project_names - Counter(names_a_step_may_define(method, params))
    texts_run_resolves = (text for text in texts(method.__self__, arguments) if isinstance(text, str))  # type: ignore[union-attr]
    refs = ((ref, text) for text in texts_run_resolves for ref in utils.var_refs(text))
    first = next(
        ((ref, text) for ref, text in refs if not (ref.escaped or elements.get_element(ref.name.strip()) or ref.name.strip() in others)),
        None,
    )
    return [undefined(*first)] if first else []  # type: ignore[misc]


def _slot_of_each_param(method: Callable[..., Any], values: list[Any], elements: ElementData) -> dict[str, int]:
    _, _, positional_slots, named_slots = _split_params_with_slots(method, utils.substitute_inline(method, values, elements))
    signature = readable_signature(method)
    return {**dict(zip(signature.parameters if signature else (), positional_slots)), **named_slots}


def _params_a_later_value_moves(method: Callable[..., Any], combinations: Iterable[tuple[Any, ...]], elements: ElementData) -> set[str]:
    """The params that do not read the same written value in every one of ``combinations``: a ``key=value`` binds by name and moves the params after it."""
    first, *later = (_slot_of_each_param(method, list(combo), elements).items() for combo in combinations)
    return {name for slots in later for name, _ in first ^ slots}


def dry_run_args(
    method: Callable[..., Any] | None, params: list[str], elements: ElementData, project_names: Counter[str],
    combinations: Callable[[list[list[Any]]], Iterable[tuple[Any, ...]]],
) -> dict[str, Any] | None:
    """Each param of a ``checked_args_in_dry_run`` step as a run reads it, by name, read before the step defines its own names.

    A param is ``None`` when only the run knows its value: another step may define a name in it, a name in it holds a
    placeholder, or it has several values to try, or one of another param's values moves it. In a ``*args`` param that is so only for a whole ``${name}``; its other text is as written, since the keyword
    reads it itself. ``combinations`` gives those of the params' values that a run may try. ``None`` when the step has no such check, or when what its params are is known only to the run.
    """
    signature = readable_signature(method) if getattr(method, "_dry_run_args_check", None) is not None else None  # type: ignore[arg-type]
    if signature is None:
        return None
    written, _ = utils.split_store_as(params)
    others = project_names - Counter(names_a_step_may_define(method, params))
    candidates = step_candidates(method, written, elements)  # type: ignore[arg-type]
    first = [values[0] for values in candidates]
    # A name inside a value may be one that another step defines, so what is bound holds a placeholder for it.
    bindable_values = dry_run_candidates(method, params, elements, project_names)  # type: ignore[arg-type]
    bindable = [values[0] for values in bindable_values]
    passed, named = step_arguments(method, bindable, elements)  # type: ignore[arg-type]
    variadic = next((param.name for param in signature.parameters.values() if param.kind is param.VAR_POSITIONAL), None)
    if variadic is not None:
        return {variadic: tuple(
            None if utils.whole_var_name(raw) is not None
            and (_referenced_names(raw, candidate) & others.keys() or holds_dry_run_placeholder(value, elements)) else value
            for raw, candidate, value in zip(written, first, passed)
        )}

    def only_run_knows(slot: int) -> bool:
        names = _referenced_names(written[slot], first[slot])
        return any(name in others or elements.get_element(name) == [dry_run_placeholder(name)] for name in names)

    if any(utils.whole_var_name(written[slot]) is not None and only_run_knows(slot) for slot in range(len(written))):
        # Its value may be a key=value, which binds by name and moves the params after it.
        return None
    try:
        bound = signature.bind(*passed, **named)
    except TypeError:
        # Params the keyword cannot take fail the step's own check.
        return None
    bound.apply_defaults()
    slots = _slot_of_each_param(method, bindable, elements)  # type: ignore[arg-type]
    # Of several values, a run may pass with a later one.
    unknown = {name for name, slot in slots.items() if len(candidates[slot]) > 1 or only_run_knows(slot)}
    unknown |= _params_a_later_value_moves(method, combinations(bindable_values), elements)  # type: ignore[arg-type]
    # A name inside a name's value can lead to a placeholder too.
    unknown.update(name for name, value in bound.arguments.items() if isinstance(value, str) and holds_dry_run_placeholder(value, elements))
    return {**bound.arguments, **dict.fromkeys(unknown)}


def check_dry_run_args(method: Callable[..., Any] | None, arguments: dict[str, Any] | None) -> None:
    """Run a ``checked_args_in_dry_run`` step's check on what ``dry_run_args`` read; what it raises fails the step."""
    check = getattr(method, "_dry_run_args_check", None)
    if check is not None and arguments is not None:
        check(method.__self__, **arguments)  # type: ignore[union-attr]
