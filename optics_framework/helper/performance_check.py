"""Enforce application-suite timing budgets against completed JUnit reports."""
import argparse
import json
import math
from pathlib import Path


def _nonnegative(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("Expected a finite nonnegative number.")
    return number


def read_durations(path: Path) -> dict[tuple[str, str], float]:
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    document = etree.parse(str(path), parser)
    if document.docinfo.doctype or document.getroot().tag not in {"testsuite", "testsuites"}:
        raise ValueError("Expected a JUnit report without a DTD.")
    durations = {}
    for case in document.iter("testcase"):
        identity = (case.get("classname", ""), case.get("name", ""))
        if not identity[1] or identity in durations:
            raise ValueError(f"Missing or ambiguous test case identity: {identity}")
        if case.get("status", "") in {"NOT_RUN", "RUNNING", "SKIPPED"} or case.find("skipped") is not None:
            raise ValueError(f"Cannot measure an incomplete test case: {identity}")
        durations[identity] = _nonnegative(case.get("time", "nan"))
    if not durations:
        raise ValueError("The report contains no completed test cases.")
    return durations


def budget_violations(
    durations: dict[tuple[str, str], float], max_case: float | None,
    max_suite: float | None, baseline: dict[tuple[str, str], float] | None,
    regression_percent: float | None,
) -> list[dict]:
    violations = []
    if max_suite is not None and sum(durations.values()) > max_suite:
        violations.append({"type": "suite_duration", "seconds": sum(durations.values()), "limit": max_suite})
    if max_case is not None:
        violations.extend(
            {"type": "case_duration", "classname": key[0], "name": key[1], "seconds": seconds, "limit": max_case}
            for key, seconds in sorted(durations.items()) if seconds > max_case
        )
    if baseline is not None and regression_percent is not None:
        violations.extend(_regressions(durations, baseline, regression_percent))
    return violations


def _regressions(durations, baseline, limit):
    missing = baseline.keys() - durations.keys()
    if missing:
        raise ValueError(f"Baseline contains {len(missing)} cases missing from the current report.")
    for key, previous in sorted(baseline.items()):
        if previous == 0:
            continue
        percent = (durations[key] - previous) / previous * 100
        if percent > limit:
            yield {"type": "regression", "classname": key[0], "name": key[1], "percent": percent, "limit": limit}


def _execute(args: argparse.Namespace) -> None:
    if (args.baseline is None) != (args.regression_percent is None):
        raise ValueError("--baseline and --regression-percent must be used together.")
    if all(limit is None for limit in (args.max_case_seconds, args.max_suite_seconds, args.regression_percent)):
        raise ValueError("Provide at least one timing budget.")
    durations = read_durations(args.report)
    baseline = read_durations(args.baseline) if args.baseline else None
    violations = budget_violations(
        durations, args.max_case_seconds, args.max_suite_seconds, baseline, args.regression_percent,
    )
    print(json.dumps({"cases": len(durations), "total_case_seconds": sum(durations.values()), "violations": violations}, indent=2))
    if violations:
        raise SystemExit(1)


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("perf-check", help="Check recorded test duration budgets")
    parser.add_argument("report", type=Path)
    parser.add_argument("--max-case-seconds", type=_nonnegative)
    parser.add_argument("--max-suite-seconds", type=_nonnegative)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--regression-percent", type=_nonnegative)
    parser.set_defaults(func=_execute)
