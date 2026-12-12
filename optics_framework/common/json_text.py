"""JSON text that writes a number as the text it was read from."""
import json
from datetime import date
from typing import Any


class JsonNumber(float):
    """A float that keeps the text it was read from, so ``dumps`` writes ``1.10``, ``1e400`` and ``1e-400`` as written
    where the float holds 1.1, inf and 0. It prints as that text too, so a log shows, and a secret masker learns, the
    text a request sends."""

    text: str

    def __new__(cls, text: str) -> "JsonNumber":
        number = super().__new__(cls, text)
        number.text = text
        return number

    def __repr__(self) -> str:
        return self.text

    __str__ = __repr__


def dumps(value: Any) -> str:
    """``value`` as ``json.dumps`` writes it, but a ``JsonNumber`` as its text and a date, which JSON has no type for,
    as ISO 8601 text. A value JSON cannot hold (NaN, bytes) raises ``ValueError`` or ``TypeError``."""
    if isinstance(value, JsonNumber):
        return value.text
    if isinstance(value, date):
        return json.dumps(value.isoformat())
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_member_name(key)}: {dumps(item)}" for key, item in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(dumps(item) for item in value) + "]"
    return json.dumps(value, allow_nan=False)


def loads(text: str) -> Any:
    """What JSON ``text`` holds, each number with a fraction or an exponent as a ``JsonNumber``, so it prints as sent."""
    return json.loads(text, parse_float=JsonNumber)


def _member_name(key: Any) -> str:
    """A key as ``json.dumps`` writes one: quoted text, a number, a boolean or None first spelled as JSON spells it."""
    if key is None or isinstance(key, (bool, int, float)):
        key = json.dumps(key, allow_nan=False)
    elif not isinstance(key, str):
        raise TypeError(f"a JSON key must be text, a number, a boolean or null, not {type(key).__name__}")
    return json.dumps(key)
