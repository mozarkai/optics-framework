"""An API's ``expected_result.json_schema``: the schema is checked when the API file loads, the response when it arrives.

``$schema`` picks the draft, 2020-12 without it, and only the root may name one. ``format`` stays an annotation, as the
drafts define it. Every ``$ref`` must resolve inside the schema or to a draft's own meta-schema when the file loads:
Optics never downloads a schema or reads one from a file, since ``optics serve`` takes API definitions from callers it
does not trust. jsonschema is imported on first use, so a run without a schema does not pay for it.
"""
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import masked_excerpt

# A reason quotes the value it refused, which can be a whole response.
_SHOWN_CHARS = 300
# An anyOf of anyOfs makes the work grow exponentially with the schema, so a check stops at a deadline.
CHECK_SECONDS = 10.0
# Python regexes cannot be stopped once they start, so a caller the server does not trust may not send one.
REGEX_KEYWORDS = ("pattern", "patternProperties")
_DRAFT_3 = "json-schema.org/draft-03/schema"
_REF_KEYWORDS = ("$ref", "$dynamicRef", "$recursiveRef")
_SCHEMA_KEY = "$schema"
_shared_deadline: ContextVar[float | None] = ContextVar("_shared_deadline", default=None)


@contextmanager
def one_deadline() -> Iterator[None]:
    """Every schema checked inside shares one ``CHECK_SECONDS``, so API definitions with many schemas cost no more
    than one; a nested call keeps the outer deadline."""
    token = _shared_deadline.set(time.monotonic() + CHECK_SECONDS) if _shared_deadline.get() is None else None
    try:
        yield
    finally:
        if token is not None:
            _shared_deadline.reset(token)


class _TooCostly(Exception):
    pass


def _shown(text: Any) -> str:
    return masked_excerpt(str(text), _SHOWN_CHARS)


def _drafts() -> dict[str, Any]:
    from jsonschema import validators

    return {
        "json-schema.org/draft-04/schema": validators.Draft4Validator,
        "json-schema.org/draft-06/schema": validators.Draft6Validator,
        "json-schema.org/draft-07/schema": validators.Draft7Validator,
        "json-schema.org/draft/2019-09/schema": validators.Draft201909Validator,
        "json-schema.org/draft/2020-12/schema": validators.Draft202012Validator,
        # The URI of "the latest draft".
        "json-schema.org/schema": validators.Draft202012Validator,
    }


def _draft(schema: dict[str, Any]) -> Any:
    declared = schema.get(_SCHEMA_KEY)
    if not isinstance(declared, str):
        # A ``$schema`` that is not text is reported by the meta-schema check.
        return _drafts()["json-schema.org/schema"]
    scheme, _, rest = declared.partition("://")
    key = rest.rstrip("#") if scheme in ("http", "https") else None
    if key == _DRAFT_3:
        # Draft 3 runs schemas inside type and disallow, which no other draft does.
        raise ValueError("$schema names draft 3, which Optics does not check; use draft 4 or later, or leave $schema out for draft 2020-12")
    draft = _drafts().get(key or "")
    if draft is None:
        raise ValueError(
            f"$schema {_shown(declared)!r} names no JSON Schema draft Optics knows;"
            " use a draft's meta-schema URI, or leave $schema out for draft 2020-12"
        )
    return draft


def _objects(value: Any) -> Iterator[dict[str, Any]]:
    """Every object anywhere in ``value``, keyword position or not, each once; a YAML !!omap or !!pairs holds tuples."""
    pending, seen = [value], set()
    while pending:
        node = pending.pop()
        if not isinstance(node, (dict, list, tuple)) or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, dict):
            yield node
            pending.extend(node.values())
        else:
            pending.extend(node)


def _canonical(value: Any) -> Any:
    """A hashable form that is equal exactly when JSON Schema calls two values equal: 1 is 1.0, and true is not 1.

    A number is keyed by its text: Python hashes every multiple of 2**61 - 1 alike, so a set of such ints takes
    quadratic time, and text hashes cannot be made to collide.
    """
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int):
        return ("number", format(value, "x"))
    if isinstance(value, float):
        return ("number", value.hex())
    # A YAML !!omap or !!pairs holds its pairs as tuples.
    if isinstance(value, (list, tuple)):
        return ("array", tuple(_canonical(item) for item in value))
    if isinstance(value, dict):
        return ("object", frozenset((key, _canonical(item)) for key, item in value.items()))
    # Text, null, and what only YAML holds (a !!set), which no JSON value equals.
    return (type(value).__name__, repr(value))


def _unique_items(validator, unique, instance, schema):
    # jsonschema sorts the items, and compares every pair when they do not sort (objects, or text among numbers).
    from jsonschema.exceptions import ValidationError

    if not (unique and validator.is_type(instance, "array")):
        return
    seen = set()
    for item in instance:
        key = _canonical(item)
        if key in seen:
            yield ValidationError(f"{instance!r} has non-unique elements")
            return
        seen.add(key)


def _same_class_evolve(self, **changes):
    """jsonschema's ``evolve`` without ``validator_for``, which hands a subschema naming ``$schema`` the stock class."""
    from attrs import fields

    for field in fields(type(self)):
        if field.init and field.alias not in changes:
            changes[field.alias] = getattr(self, field.name)
    return type(self)(**changes)


def _bounded(draft: Any) -> Any:
    """``draft`` raising ``_TooCostly`` once the check passes ``CHECK_SECONDS``, with a uniqueItems that takes linear time."""
    from jsonschema import validators

    deadline = _shared_deadline.get() or time.monotonic() + CHECK_SECONDS

    def bounded(check):
        def run(validator, value, instance, schema):
            if time.monotonic() >= deadline:
                raise _TooCostly
            return check(validator, value, instance, schema)
        return run

    checks = {**draft.VALIDATORS, "uniqueItems": _unique_items}
    validator = validators.extend(draft, {keyword: bounded(check) for keyword, check in checks.items()})
    validator.evolve = _same_class_evolve
    return validator


def _ref_targets(subschema: dict[str, Any], resolver: Any) -> Iterator[tuple[str, Any]]:
    """Each ref in ``subschema`` and what it resolves to; ``ValueError`` for one that reaches no schema."""
    from referencing.exceptions import Unresolvable

    for keyword in _REF_KEYWORDS:
        ref = subschema.get(keyword)
        if not isinstance(ref, str):
            continue
        try:
            target = resolver.lookup(ref)
        except Unresolvable:
            raise ValueError(
                f"{keyword} {_shown(ref)!r} does not resolve inside the schema; Optics never downloads one,"
                " so put the definition under $defs and $ref it as #/$defs/<name>"
            ) from None
        # A pointer through a number or a list ("#/const/x"), or a draft 4 to 7 dependencies that holds a property
        # list after a schema, which referencing reads as all schemas when it looks up an anchor or an $id.
        except (TypeError, AttributeError) as e:
            raise ValueError(f"{keyword} {_shown(ref)!r} cannot be resolved: {_shown(e)}") from None
        if not isinstance(target.contents, (dict, bool)):
            raise ValueError(f"{keyword} {_shown(ref)!r} points at {type(target.contents).__name__}, not at a schema")
        yield f"{keyword} {_shown(ref)!r}", target


def _meta_check(meta: Any, subschema: Any, where: str) -> None:
    from jsonschema.exceptions import best_match

    error = best_match(meta.iter_errors(subschema))
    if error is not None:
        raise ValueError(f"{where}not a valid JSON Schema at {_shown(error.json_path)}: {_shown(error.message)}")


def _subschemas(resource: Any, draft: Any, specification: Any) -> Iterator[Any]:
    """``resource.subresources()``, with each schema in a draft 4 to 7 ``dependencies``: referencing reads that map as
    all schemas or none by its first value, though a property list may sit beside a schema in either order."""
    for sub in resource.subresources():
        if isinstance(sub.contents, (dict, bool)):
            yield sub
    dependencies = resource.contents.get("dependencies")
    if "dependencies" in draft.VALIDATORS and isinstance(dependencies, dict):
        yield from (specification.create_resource(value) for value in dependencies.values() if isinstance(value, dict))


def _reachable(schema: dict[str, Any], draft: Any, meta: Any) -> Iterator[dict[str, Any]]:
    """Each subschema a check can reach through keywords and ``$ref``s; ``ValueError`` for a ref that reaches none.

    A ref can point at a value the meta-schema never checked as a schema (inside ``enum`` or ``const``), so each ref
    target is checked against it here.
    """
    from jsonschema_specifications import REGISTRY
    from referencing.jsonschema import specification_with

    specification = specification_with(draft.META_SCHEMA[_SCHEMA_KEY])
    inside = {id(node) for node in _objects(schema)}
    root = specification.create_resource(schema)
    pending: list[tuple[Any, Any, str | None]] = [(REGISTRY.resolver_with_root(root), root, None)]
    seen: set[int] = set()
    while pending:
        resolver, resource, ref = pending.pop()
        contents = resource.contents
        if not isinstance(contents, dict) or id(contents) in seen:
            continue
        seen.add(id(contents))
        if ref is not None:
            _meta_check(meta, contents, f"{ref} points at a value that is ")
        yield contents
        pending.extend((resolver.in_subresource(sub), sub, None) for sub in _subschemas(resource, draft, specification))
        # A draft's meta-schema is bundled and not walked; the check keeps its own class inside it.
        pending.extend(
            (target.resolver, specification.create_resource(target.contents), label)
            for label, target in _ref_targets(contents, resolver) if id(target.contents) in inside
        )


def _meta(draft: Any) -> Any:
    from jsonschema_specifications import REGISTRY

    return _bounded(draft)(draft.META_SCHEMA, format_checker=draft.FORMAT_CHECKER, registry=REGISTRY)


def _check(schema: dict[str, Any], draft: Any) -> None:
    meta = _meta(draft)
    _meta_check(meta, schema, "")
    for subschema in _reachable(schema, draft, meta):
        if subschema is not schema and _SCHEMA_KEY in subschema:
            raise ValueError(f"only the root of json_schema may name $schema, and a subschema names {_shown(subschema[_SCHEMA_KEY])!r}")


def checked_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema``, or ``ValueError`` naming where it breaks its draft's meta-schema, which ``$ref`` does not resolve, or
    which subschema names its own ``$schema``."""
    draft = _draft(schema)
    try:
        _check(schema, draft)
    except RecursionError:
        raise ValueError("nests too deep to check") from None
    except _TooCostly:
        raise ValueError(f"took more than {CHECK_SECONDS:g} s to check") from None
    # A pattern can be too large to compile.
    except OverflowError as e:
        raise ValueError(f"cannot be checked: {_shown(e)}") from None
    return schema


def uses_regex(schema: dict[str, Any]) -> bool:
    """Whether a subschema a check can reach, through keywords or a ``$ref``, holds a regex keyword; a property named
    ``pattern`` is not one. ``schema`` has passed ``checked_schema``."""
    draft = _draft(schema)
    return any(keyword in node for node in _reachable(schema, draft, _meta(draft)) for keyword in REGEX_KEYWORDS)


def check_body(api_name: str, schema: dict[str, Any], body: Any) -> None:
    """Raise ``E0410`` naming where ``body`` breaks ``schema`` and why, or ``E0406`` when checking costs too much."""
    from jsonschema import exceptions
    from jsonschema_specifications import REGISTRY

    checker = _bounded(_draft(schema))(schema, registry=REGISTRY)
    try:
        error = exceptions.best_match(checker.iter_errors(body))
    except _TooCostly:
        raise OpticsError(
            Code.E0406,
            message=f"API '{api_name}' response check against json_schema stopped after {CHECK_SECONDS:g} s",
            hint="Simplify json_schema: fewer nested anyOf or oneOf, each read fewer times.",
        ) from None
    except RecursionError:
        raise OpticsError(
            Code.E0410,
            message=f"API '{api_name}' response could not be checked against json_schema: a $ref loop that reads no data, or a response nested too deep",
        ) from None
    if error is not None:
        raise OpticsError(
            Code.E0410,
            message=f"API '{api_name}' response does not match json_schema at {_shown(error.json_path)}: {_shown(error.message)}",
        )
