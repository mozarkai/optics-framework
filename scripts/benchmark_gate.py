"""Compare pytest-benchmark JSON results between base and PR commits."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REGRESSION_THRESHOLD_PCT = 10.0
IMPROVEMENT_THRESHOLD_PCT = -5.0


def _resolve_safe_path(raw_path: str | Path) -> Path:
    """Resolve a file path and verify it stays within the workspace or temp directory."""
    candidate = Path(raw_path).resolve()
    allowed_roots = (Path.cwd().resolve(), Path(tempfile.gettempdir()).resolve())
    if not any(candidate == root or candidate.is_relative_to(root) for root in allowed_roots):
        raise ValueError(f"Refusing to access path outside allowed directories: {raw_path}")
    return candidate


def load_medians_ms(path: Path) -> dict[str, float]:
    """Return median duration in milliseconds keyed by benchmark name."""
    safe_path = _resolve_safe_path(path)
    payload = json.loads(safe_path.read_text(encoding="utf-8"))
    return {
        item["name"]: float(item["stats"]["median"]) * 1000.0
        for item in payload.get("benchmarks", [])
    }


def classify_delta(delta_pct: float) -> tuple[str, bool]:
    """Return status label and whether the delta exceeds the regression limit."""
    if delta_pct > REGRESSION_THRESHOLD_PCT:
        return "Regressed", True
    if delta_pct < IMPROVEMENT_THRESHOLD_PCT:
        return "Faster", False
    return "Stable", False


def format_row(name: str, base_ms: float | None, pr_ms: float) -> tuple[str, bool]:
    """Format one Markdown table row and report whether it regressed."""
    if base_ms is None or base_ms <= 0.0:
        return f"| `{name}` | — | {pr_ms:.3f} ms | NEW | NEW |", False
    delta_pct = ((pr_ms - base_ms) / base_ms) * 100.0
    status, regressed = classify_delta(delta_pct)
    row = f"| `{name}` | {base_ms:.3f} ms | {pr_ms:.3f} ms | {delta_pct:+.1f}% | {status} |"
    return row, regressed


def compare_benchmarks(base_map: dict[str, float], pr_map: dict[str, float]) -> tuple[str, bool]:
    """Build the full Markdown summary report and return (markdown, has_regression)."""
    lines = [
        "### Optics CI Speed & Latency Report",
        "",
        "| Benchmark | `main` (median) | PR (median) | Delta | Status |",
        "| :--- | ---: | ---: | ---: | :---: |",
    ]
    any_regressed = False
    for name, pr_ms in sorted(pr_map.items()):
        row, regressed = format_row(name, base_map.get(name), pr_ms)
        lines.append(row)
        any_regressed = any_regressed or regressed

    if any_regressed:
        lines.append(
            f"\n> **Regression Alert:** At least one benchmark slowed down by more than {REGRESSION_THRESHOLD_PCT:.0f}%."
        )
    return "\n".join(lines) + "\n", any_regressed


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        print("Usage: benchmark_gate.py <base.json> <pr.json> <output.md>", file=sys.stderr)
        return 2

    base_map = load_medians_ms(_resolve_safe_path(args[0]))
    pr_map = load_medians_ms(_resolve_safe_path(args[1]))
    report, regressed = compare_benchmarks(base_map, pr_map)
    output_path = _resolve_safe_path(args[2])
    output_path.write_text(report, encoding="utf-8")
    return 1 if regressed else 0


if __name__ == "__main__":
    sys.exit(main())
