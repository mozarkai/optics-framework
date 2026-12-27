"""Compare Optics CLI dry-run wall time for two checkouts using one Python environment.

Run with the project's installed dependencies, for example:
    poetry run python scripts/benchmark_dry_run.py /path/to/base /path/to/head

The JSON result includes process startup and JSONL output time. Each checkout
gets a warm-up, and measured rounds alternate which revision runs first.
"""

import argparse
import hashlib
import json
import os
import platform
import statistics
import subprocess  # nosec B404
import sys
import tempfile
import time
from pathlib import Path


CASE_NAMES = tuple(f"Case {index:03}" for index in range(1, 101))
MODULE = "Check data"
STEPS = (("Evaluate", "${total}", "1 + 1"), ("Read Data", "${rows}", "rows.csv"))
EXPECTED_COMPLETIONS = [
    (kind, name, "PASS")
    for case in CASE_NAMES
    for kind, name in (
        *(("keyword", step[0]) for step in STEPS),
        ("module", MODULE),
        ("test_case", case),
    )
]
CLI_ENTRY = """\
import sys
sys.path.insert(0, sys.argv.pop(1))
from optics_framework.helper.cli import main
main()
"""


def _git(checkout: Path, env: dict[str, str], *args: str) -> str:
    result = subprocess.run(  # nosec B603, B607
        ["git", *args], cwd=checkout, env=env, capture_output=True, text=True, check=True, timeout=30,
    )
    return result.stdout.strip()


def _write_project(folder: Path) -> None:
    files = {
        "config.yaml": "driver_sources: []\nelements_sources: []\n",
        "test_cases.csv": "test_case,test_step\n" + "".join(f"{case},{MODULE}\n" for case in CASE_NAMES),
        "modules.csv": (
            "module_name,module_step,param_1,param_2\n"
            + "".join(",".join((MODULE, *step)) + "\n" for step in STEPS)
        ),
        "rows.csv": "account,region\none,west\n",
    }
    for name, content in files.items():
        (folder / name).write_text(content, encoding="utf-8")


def _verify_workload(output: str) -> None:
    events = (json.loads(line) for line in output.splitlines())
    completions = [
        (event["entity_type"], event["name"], event["status"])
        for event in events
        if event["status"] != "RUNNING"
    ]
    if completions != EXPECTED_COMPLETIONS:
        raise ValueError(
            f"dry_run did not report the expected workload of {len(CASE_NAMES)} cases "
            f"and {len(CASE_NAMES) * len(STEPS)} keywords ({len(completions)} completion events received)"
        )


def _time_dry_run(checkout: Path, cache: Path, scratch: Path) -> float:
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        project = Path(directory)
        _write_project(project)
        env = {key: value for key, value in os.environ.items() if not key.startswith("OPTICS_")}
        env.update(OPTICS_HOME=str(project / "home"), OPTICS_NO_UPDATE_CHECK="1")
        start = time.perf_counter()
        result = subprocess.run(  # nosec B603
            [sys.executable, "-I", "-X", "utf8", "-X", f"pycache_prefix={cache}", "-c", CLI_ENTRY,
             str(checkout), "dry_run", str(project), "--output", "jsonl"],
            cwd=checkout, env=env, capture_output=True, encoding="utf-8", timeout=120,
        )
        elapsed = time.perf_counter() - start
        if result.returncode != 0:
            raise ValueError(f"dry_run exited {result.returncode}: {result.stderr.strip()}")
        _verify_workload(result.stdout)
        return elapsed


def _shared_lock_hash(base: Path, head: Path) -> str:
    lock = (base / "poetry.lock").read_bytes()
    if lock != (head / "poetry.lock").read_bytes():
        raise ValueError("The checkouts have different poetry.lock files. This benchmark uses a shared environment.")
    if (base / "pyproject.toml").read_bytes() != (head / "pyproject.toml").read_bytes():
        raise ValueError("The checkouts have different pyproject.toml files. This benchmark uses a shared environment.")
    return hashlib.sha256(lock).hexdigest()


def _compare(base: Path, head: Path, rounds: int) -> dict:
    checkouts = {"base": base, "head": head}
    lock_hash = _shared_lock_hash(base, head)
    git_env = os.environ.copy()
    # A caller's Git environment can otherwise redirect both checkouts to the same repository.
    for name in _git(base, git_env, "rev-parse", "--local-env-vars").splitlines():
        git_env.pop(name, None)
    revisions = {
        label: {
            "commit": _git(path, git_env, "rev-parse", "HEAD"),
            "source_dirty": bool(_git(path, git_env, "status", "--porcelain", "--", "optics_framework", "pyproject.toml", "poetry.lock")),
        }
        for label, path in checkouts.items()
    }
    samples: dict[str, list[float]] = {"base": [], "head": []}
    with tempfile.TemporaryDirectory(prefix="optics-dry-run-") as directory:
        scratch = Path(directory)
        orders = (("base", "head"), ("head", "base"))
        for trial in range(rounds + 1):
            for label in orders[trial % 2]:
                try:
                    seconds = _time_dry_run(checkouts[label], scratch / f"{label}-cache", scratch)
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                    raise ValueError(f"{label}, {'warm-up' if trial == 0 else f'round {trial}'}: {error}") from error
                if trial:
                    samples[label].append(seconds)

    medians = {label: statistics.median(times) for label, times in samples.items()}
    for label, times in samples.items():
        revisions[label].update(
            samples_seconds=times, median_seconds=medians[label], min_seconds=min(times), max_seconds=max(times),
        )
    return {
        "workload": {"command": "dry_run", "cases": len(CASE_NAMES), "keywords": len(CASE_NAMES) * len(STEPS)},
        "environment": {"python": platform.python_version(), "platform": platform.platform(), "lock_sha256": lock_hash},
        "rounds": rounds,
        **revisions,
        "median_change_percent": 100 * (medians["head"] / medians["base"] - 1),
    }


def _markdown_summary(report: dict) -> str:
    workload = report["workload"]
    lines = [
        "## Optics dry-run benchmark",
        "",
        f"{workload['cases']} test cases, {workload['keywords']} keywords, "
        f"{report['rounds']} measured runs per revision after warm-up.",
        f"Python {report['environment']['python']} on {report['environment']['platform']}.",
        "",
        "| Revision | Commit | Median | Range | Samples (s) |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    for label in ("base", "head"):
        revision = report[label]
        suffix = " (working tree changes)" if revision["source_dirty"] else ""
        samples = ", ".join(f"{sample:.3f}" for sample in revision["samples_seconds"])
        lines.append(
            f"| {label} | `{revision['commit'][:12]}`{suffix} | {revision['median_seconds']:.3f} s "
            f"| {revision['min_seconds']:.3f} to {revision['max_seconds']:.3f} s | {samples} |"
        )
    lines.extend([
        "",
        f"Median wall-time change (head vs. base): **{report['median_change_percent']:+.1f}%**.",
        "",
        "Times include CLI startup and JSONL output. Compare the ranges when interpreting a small change.",
        "",
    ])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare two trusted Optics checkouts on the same machine.")
    parser.add_argument("base", type=Path, help="Path to the baseline Git checkout")
    parser.add_argument("head", type=Path, help="Path to the candidate Git checkout")
    parser.add_argument("--rounds", type=int, default=5, help="Measured rounds per checkout (default: 5)")
    parser.add_argument("--format", choices=("json", "markdown"), default="json", help="Output format (default: json)")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be at least 1")
    try:
        report = _compare(args.base.resolve(), args.head.resolve(), args.rounds)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Benchmark aborted: {error}")
    print(_markdown_summary(report) if args.format == "markdown" else json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
