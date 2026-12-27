"""Compare completed JUnit reports without starting a device."""
import argparse
import json
import math
from pathlib import Path


def read_cases(path: Path) -> dict[tuple[str, str], tuple[str, float]]:
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    document = etree.parse(str(path), parser)
    if document.docinfo.doctype:
        raise ValueError("JUnit reports must not contain a DTD.")
    if document.getroot().tag not in {"testsuites", "testsuite"}:
        raise ValueError("Expected a JUnit report.")
    cases = {}
    for case in document.iter("testcase"):
        key = (case.get("classname", ""), case.get("name", ""))
        if not key[1] or key in cases:
            raise ValueError(f"Missing or ambiguous test case identity: {key}")
        status = _status(case)
        duration = float(case.get("time", "0"))
        if not math.isfinite(duration) or duration < 0:
            raise ValueError(f"Invalid test duration for {key}.")
        cases[key] = (status, duration)
    return cases


def _status(case) -> str:
    for tag, status in (("error", "ERROR"), ("failure", "FAIL"), ("skipped", "SKIPPED")):
        if case.find(tag) is not None:
            return status
    return case.get("status", "PASS").upper()


def compare_reports(before: Path, after: Path) -> list[dict]:
    baseline = read_cases(before)
    latest = read_cases(after)
    changes = []
    for identity in sorted(baseline.keys() | latest.keys()):
        old = baseline.get(identity)
        new = latest.get(identity)
        changes.append({
            "classname": identity[0], "name": identity[1],
            "before": old[0] if old else None, "after": new[0] if new else None,
            "before_seconds": old[1] if old else None, "after_seconds": new[1] if new else None,
        })
    return changes


def _execute(args: argparse.Namespace) -> None:
    changes = compare_reports(args.baseline, args.latest)
    print(json.dumps(changes, indent=2))
    if args.fail_on_regression and any(
        row["before"] == "PASS" and row["after"] != "PASS" for row in changes
    ):
        raise SystemExit(1)


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("compare", help="Compare two JUnit reports as JSON")
    parser.add_argument("baseline", type=Path)
    parser.add_argument("latest", type=Path)
    parser.add_argument("--fail-on-regression", action="store_true",
                        help="Fail when a previously passing case no longer passes or is missing")
    parser.set_defaults(func=_execute)
