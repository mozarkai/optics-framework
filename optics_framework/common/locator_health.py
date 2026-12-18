"""Which values of an element missed before a later value passed: per step for the report, and per element for the run."""
import json
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from optics_framework.common.keyword_outcome import LocatorUse
from optics_framework.common.logging_config import escape_control, mask_secret_values, mask_secrets

EXTRA_KEY = "fallback"


def rescued(uses: Iterable[LocatorUse]) -> list[dict[str, Any]]:
    """Rows safe to hand to a caller, even after the session and its masking scope end."""
    rows = [{**asdict(use), "missed": [asdict(miss) for miss in use.missed]} for use in uses if use.missed]
    return mask_secret_values(rows)


def step_extra(uses: Iterable[LocatorUse]) -> dict[str, str]:
    """The keyword event's ``fallback`` field: each element that passed on a later value, as JSON."""
    rows = rescued(uses)
    # Masked before json.dumps, whose escapes would hide a secret from the masking at publish. ``missed`` is a list
    # because mask_secret_values does not walk tuples.
    return {EXTRA_KEY: json.dumps(rows)} if rows else {}


def rescues(extra: Mapping[str, str]) -> list[dict[str, Any]]:
    return json.loads(extra.get(EXTRA_KEY) or "[]")


def _label(element: str | None, locator: str) -> str:
    return f"${{{element}}}" if element else f"'{locator}'"


def describe(rescue: Mapping[str, Any]) -> str:
    """``${sign_in} passed on 'css=#new' (locator 2 of 2) after 'css=#old' missed (10.1s)``."""
    missed = " and ".join(f"'{miss['locator']}' missed ({miss['seconds']:.1f}s)" for miss in rescue["missed"])
    where = f"locator {rescue['position']} of {rescue['of']}"
    passed = f"'{rescue['locator']}' ({where})" if rescue["element"] else where
    return f"{_label(rescue['element'], rescue['locator'])} passed on {passed} after {missed}"


def _count(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


@dataclass
class _Value:
    shown: str
    position: int = 0
    passed: int = 0
    missed: int = 0
    seconds: float = 0.0

    @property
    def tried(self) -> int:
        return self.passed + self.missed


@dataclass
class _Element:
    steps: int = 0
    values: dict[str, _Value] = field(default_factory=dict)

    def value(self, locator: str, position: int = 0) -> _Value:
        # Shown masked from the start: the run's secrets may be gone by the time the summary is written.
        return self.values.setdefault(locator, _Value(mask_secret_values(locator), position))


def _how_often(value: _Value) -> str:
    return f"in {value.missed} of {_count(value.tried, 'try', 'tries')}" if value.passed else "every time"


class LocatorHealth:
    """The passing steps of a run that used an element with more than one value, and which of its values missed, on each
    device: a value can be right on one device of the run and stale on another."""

    def __init__(self) -> None:
        self._elements: dict[str, _Element] = {}

    def add(self, uses: Iterable[LocatorUse], device: str | None = None) -> None:
        on = f" on {device}" if device else ""
        for use in uses:
            element = self._elements.setdefault(_label(use.element, mask_secret_values(use.locator)) + on, _Element())
            element.steps += 1
            element.value(use.locator, use.position).passed += 1
            for miss in use.missed:
                value = element.value(miss.locator, miss.position)
                value.missed += 1
                value.seconds += miss.seconds

    def summary_lines(self, secrets: Collection[str] = ()) -> list[str]:
        """One line for each element with a value that missed, or nothing when every element passed on its first value."""
        return [
            escape_control(mask_secrets(self._line(label, element), secrets))
            for label, element in self._elements.items() if any(v.missed for v in element.values.values())
        ]

    @staticmethod
    def _line(label: str, element: _Element) -> str:
        values = element.values.values()
        passed = sorted((value for value in values if value.passed), key=lambda value: (-value.passed, value.position))
        passed_text = ", ".join(f"'{value.shown}' in {value.passed} of {_count(element.steps, 'step', 'steps')}" for value in passed)
        missed_text = ", ".join(f"'{value.shown}' missed {_how_often(value)}, {value.seconds:.1f}s in all" for value in values if value.missed)
        dead = " and ".join(f"'{value.shown}'" for value in values if value.missed and not value.passed)
        if not dead:
            advice = ""
        elif passed[0].position == 1:
            advice = f" Fix or remove {dead}."
        else:
            advice = f" Put '{passed[0].shown}' first, or fix {dead}."
        return f"Locator health: {label} passed on {passed_text}; {missed_text}.{advice}"


def rescue_lines(case: dict) -> Iterator[str]:
    for row in case.get("fallback", ()):
        step = row["path"][-1]
        yield escape_control(
            f"{step['module']} › {step['keyword']}: '{row['missed']}' missed before '{row['passed']}' passed "
            f"on passing runs {row['passing_runs']} and failing runs {row['failing_runs']}"
        )
