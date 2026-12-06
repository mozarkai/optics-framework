"""Summarize locator observations recorded by Optics in its JUnit report."""
import argparse
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class StrategyHealth:
    timed_steps: int = 0
    total_seconds: float = 0.0
    winning_steps: int = 0
    timed_failed_steps: int = 0

    def summary(self) -> dict:
        return {**asdict(self), "mean_seconds": self.total_seconds / self.timed_steps if self.timed_steps else None}


def _record_step(step, strategies: dict[str, StrategyHealth]) -> None:
    durations = {}
    for lookup in step.findall("lookup"):
        name = lookup.get("strategy")
        seconds = float(lookup.get("time", "nan"))
        if not name or not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Invalid locator timing observation.")
        durations[name] = durations.get(name, 0.0) + seconds
    for name, seconds in durations.items():
        health = strategies.setdefault(name, StrategyHealth())
        health.timed_steps += 1
        health.total_seconds += seconds
        if step.get("status") in {"FAIL", "ERROR"}:
            health.timed_failed_steps += 1
    winner = step.get("lookup_winner")
    if winner and step.get("status") == "PASS":
        strategies.setdefault(winner, StrategyHealth()).winning_steps += 1


def locator_health(report: Path) -> dict[str, dict]:
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    document = etree.parse(str(report), parser)
    if document.docinfo.doctype or document.getroot().tag not in {"testsuite", "testsuites"}:
        raise ValueError("Expected a JUnit report without a DTD.")
    strategies: dict[str, StrategyHealth] = {}
    for step in document.iter("kw"):
        _record_step(step, strategies)
    return {name: health.summary() for name, health in sorted(strategies.items())}


def _execute(args: argparse.Namespace) -> None:
    print(json.dumps(locator_health(args.report), indent=2))


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("locator-health", help="Summarize recorded locator strategy observations")
    parser.add_argument("report", type=Path)
    parser.set_defaults(func=_execute)
