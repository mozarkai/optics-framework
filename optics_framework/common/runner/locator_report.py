"""Run-level counts for steps that passed after a named element locator missed."""
import json
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field

from optics_framework.common.keyword_outcome import LocatorFallback
from optics_framework.common.logging_config import mask_secret_values


@dataclass
class _ElementTotals:
    passed: Counter[str] = field(default_factory=Counter)
    missed: Counter[str] = field(default_factory=Counter)
    seconds: Counter[str] = field(default_factory=Counter)


class LocatorReport:
    def __init__(self) -> None:
        self.elements: dict[str, _ElementTotals] = defaultdict(_ElementTotals)

    def record(self, fallback: LocatorFallback) -> str:
        # Mask individual values before encoding: JSON escapes can change a locator's spelling.
        data = mask_secret_values(asdict(fallback))
        totals = self.elements[data["element"]]
        totals.passed[data["locator"]] += 1
        for miss in data["missed"]:
            locator = miss["locator"]
            totals.missed[locator] += 1
            totals.seconds[locator] += miss["time"]
        return json.dumps(data)

    def summary_lines(self) -> Iterator[str]:
        for name, totals in self.elements.items():
            passed = ", ".join(f"{locator!r} passed {n}x" for locator, n in totals.passed.items())
            missed = ", ".join(
                f"{locator!r} missed {n}x ({totals.seconds[locator]:.1f}s)" for locator, n in totals.missed.items()
            )
            yield f"Locator health: ${{{name}}} needed a later locator in {totals.passed.total()} step(s): {passed}; {missed}."
