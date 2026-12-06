"""Run a suite repeatedly with isolated report directories and summarize mixed outcomes."""
import json
import logging
import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from optics_framework.common.logging_config import execution_logger, internal_logger
from optics_framework.helper.execute import _output_for_process, run_project


def _keyword_statuses(case) -> dict[tuple[int, str, int, str], str]:
    return {
        (module_index, module.get("name", ""), step_index, step.get("name", "")): step.get("status", "UNKNOWN")
        for module_index, module in enumerate(case.findall("kw"), 1)
        for step_index, step in enumerate(module.findall("kw"), 1)
    }


def _read_run(report: Path) -> dict:
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    document = etree.parse(str(report), parser)
    if document.docinfo.doctype or document.getroot().tag not in {"testsuite", "testsuites"}:
        raise ValueError("Expected a JUnit report without a DTD.")
    cases = {}
    for case in document.iter("testcase"):
        name = case.get("name", "")
        if case.get("kind") != "test" or case.find("failure[@type='OnScreenError']") is not None:
            continue
        if not name or name in cases:
            raise ValueError(f"Missing or ambiguous test case identity: {name!r}")
        cases[name] = (case.get("status", "UNKNOWN"), _keyword_statuses(case))
    return cases


def _first_divergence(passes: list[dict], failures: list[dict]) -> dict | None:
    keys = set().union(*(steps.keys() for steps in [*passes, *failures]))
    for key in sorted(keys):
        passed = {steps.get(key, "MISSING") for steps in passes}
        failed = {steps.get(key, "MISSING") for steps in failures}
        if passed != failed:
            return {
                "module_index": key[0], "module": key[1], "step_index": key[2], "keyword": key[3],
                "passing_run_statuses": sorted(passed), "failing_run_statuses": sorted(failed),
            }
    return None


def analyze_reports(reports: list[Path]) -> list[dict]:
    runs = [_read_run(report) for report in reports]
    names = sorted(set().union(*(run.keys() for run in runs)))
    rows = []
    for name in names:
        observed = [run.get(name, ("MISSING", {})) for run in runs]
        passes = [steps for status, steps in observed if status == "PASS"]
        failures = [steps for status, steps in observed if status in {"FAIL", "ERROR"}]
        flaky = bool(passes and failures)
        rows.append({
            "name": name, "passed": len(passes), "failed": len(failures),
            "incomplete": len(runs) - len(passes) - len(failures), "flaky": flaky,
            "first_divergence": _first_divergence(passes, failures) if flaky else None,
        })
    return rows


@contextmanager
def _attempt_file_handlers():
    """Close only file handlers attached by this sequential attempt."""
    previous = {logger: set(logger.handlers) for logger in (internal_logger, execution_logger)}
    try:
        yield
    finally:
        for logger, handlers in previous.items():
            for handler in set(logger.handlers) - handlers:
                if isinstance(handler, logging.FileHandler):
                    logger.removeHandler(handler)
                    handler.close()


def repeat_main(args, count: int) -> None:
    if not 2 <= count <= 100:
        raise ValueError("--repeat must be between 2 and 100.")
    if args.runner != "test_runner":
        raise ValueError("--repeat currently supports the default test_runner only.")
    project = Path(args.folder_path).resolve()
    if not project.is_dir():
        raise ValueError(f"Invalid project folder: {project}")
    directory = project.parent / f"{project.name}.optics-repeat-{uuid4().hex}"
    directory.mkdir()
    print(f"Repeated run reports: {directory}", file=sys.stderr)
    output = _output_for_process(args.output, True)
    reports = []
    outcomes = []
    for index in range(1, count + 1):
        run_dir = directory / f"run-{index:03d}"
        run_dir.mkdir()
        with _attempt_file_handlers():
            passed = run_project(
                str(project), runner=args.runner, include=args.include, exclude=args.exclude,
                output=output, execution_output_path=str(run_dir),
            )
        report = run_dir / "junit_output.xml"
        if not report.is_file():
            raise ValueError(f"Run {index} did not produce a JUnit report.")
        reports.append(report)
        outcomes.append({"run": index, "passed": passed, "report": str(report.relative_to(directory))})
    cases = analyze_reports(reports)
    summary = {"runs": outcomes, "cases": cases}
    (directory / "flaky.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if not all(run["passed"] for run in outcomes) or any(row["failed"] or row["incomplete"] for row in cases):
        raise SystemExit(1)
