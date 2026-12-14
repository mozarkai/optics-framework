"""Benchmark Press Element with the normal Optics CLI and JUnit report."""

import argparse
import csv
import math
import platform
import statistics
import subprocess  # nosec B404
import sys
import tempfile
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from xml.etree import ElementTree  # nosec B405

CASES = {
    "tree": '<button id="target" type="button">Pay</button>',
    "ocr": '<canvas id="target" width="240" height="100"></canvas>',
}
METRICS = ("keyword_wall_ms", "reported_text_ms", "reported_ocr_ms")
OCR_PACKAGES = {
    "rapidocr": ("rapidocr", "onnxruntime"),
    "easyocr": ("easyocr",),
    "apple_vision": ("pyobjc-framework-vision",),
}
SUCCESS_TRACES = {
    "Text": "Trying TextElementStrategy on 'Pay' ... SUCCESS",
    "OCR": "Trying TextDetectionStrategy on 'Pay' ... SUCCESS",
}
OCR_HEAD_START_MS = 1000
PLAYWRIGHT_CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        browser: chromium
        headless: true
        viewport: {{width: 640, height: 400}}
        element_timeout_ms: {timeout_ms}
elements_sources:
  - playwright_find_element: {{enabled: true}}
  - playwright_screenshot: {{enabled: true}}
"""
CONFIG = """\
text_detection:
  - {ocr_engine}: {{enabled: true}}
ocr_while_waiting: {ocr_while_waiting}
save_captures: false
ai_self_heal: false
log_level: INFO
"""
PAGE = """\
<!doctype html>
<meta charset="utf-8">
<title>Lookup benchmark</title>
<style>
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; }
  #target { width: 240px; height: 100px; border: 0; padding: 0;
            background: #e8e8e8; color: black; font: bold 52px Arial, sans-serif; }
</style>
TARGET_MARKUP
<script>
  const target = document.querySelector('#target');
  if (target instanceof HTMLCanvasElement) {
    const context = target.getContext('2d');
    context.font = 'bold 52px Arial, sans-serif';
    context.textAlign = 'center';
    context.textBaseline = 'middle';
    context.fillText('Pay', 120, 50);
  }
  const counts = {target: 0, outside: 0};
  const page = document.documentElement;
  page.dataset.clicks = '0:0';
  document.addEventListener('click', event => {
    counts[event.target === target ? 'target' : 'outside']++;
    page.dataset.clicks = counts.target + ':' + counts.outside;
  }, true);
</script>
"""


def write_csv(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerows(rows)


def make_project(project, args):
    config = PLAYWRIGHT_CONFIG.format(timeout_ms=args.timeout_ms) + CONFIG.format(
        ocr_engine=args.ocr_engine,
        ocr_while_waiting=str(args.ocr_while_waiting).lower(),
    )
    (project / "config.yaml").write_text(config, encoding="utf-8")
    modules = [("module_name", "module_step", "param_1", "param_2")]
    for case, markup in CASES.items():
        page = project / f"{case}.html"
        page.write_text(PAGE.replace("TARGET_MARKUP", markup), encoding="utf-8")
        modules.extend(
            [
                (case, "Launch App", page.as_uri()),
                (case, "Press Element", "Pay"),
                (case, "Assert Presence", "css=html[data-clicks='1:0']", 1),
            ]
        )
    tests = [("test_case", "test_step")]
    for index in range(args.warmups + args.iterations):
        order = tuple(CASES) if index % 2 == 0 else tuple(reversed(CASES))
        tests.extend((f"{case}-{index + 1}", case) for case in order)
    write_csv(project / "modules/modules.csv", modules)
    write_csv(project / "test_cases/test_cases.csv", tests)


def milliseconds(seconds):
    return float(seconds) * 1000 if seconds is not None else None


def validated_press(test, name, expected):
    if test is None:
        raise RuntimeError(f"{name} is missing from the JUnit report")
    press = test.find(".//kw[@name='Press Element'][@status='PASS']")
    checked = test.find(".//kw[@name='Assert Presence'][@status='PASS']")
    if press is None or checked is None:
        raise RuntimeError(f"{name} did not pass Press Element and its click check")

    logs = {log.text for log in press.findall("log")}
    successes = {
        strategy for strategy, trace in SUCCESS_TRACES.items() if trace in logs
    }
    lookups = {
        row.attrib["strategy"]: milliseconds(row.get("time"))
        for row in press.findall("lookup")
    }
    if successes != {expected} or (expected == "Text" and "Text" not in lookups):
        observed = ", ".join(sorted(successes)) or "none"
        timing_rows = ", ".join(sorted(lookups)) or "none"
        raise RuntimeError(
            f"{name} expected {expected} lookup success; observed {observed} "
            f"(timing rows: {timing_rows})"
        )
    return press, lookups


def read_samples(report, args):
    # The runner generated this report in the benchmark's fresh temporary directory.
    root = ElementTree.parse(report)  # nosec B314
    cases = {case.attrib["name"]: case for case in root.iter("testcase")}
    samples = []
    for index in range(1, args.warmups + args.iterations + 1):
        for case in CASES:
            name = f"{case}-{index}"
            expected = "Text" if case == "tree" else "OCR"
            press, lookups = validated_press(cases.get(name), name, expected)
            if index > args.warmups:
                samples.append(
                    {
                        "case": case,
                        "iteration": index - args.warmups,
                        "strategy": expected,
                        "timeout_ms": args.timeout_ms,
                        "ocr_while_waiting": args.ocr_while_waiting,
                        "ocr_engine": args.ocr_engine,
                        "keyword_wall_ms": milliseconds(press.get("elapsed")),
                        "reported_text_ms": lookups.get("Text"),
                        "reported_ocr_ms": lookups.get("OCR"),
                    }
                )
    return samples


def package_version(package):
    try:
        return version(package)
    except PackageNotFoundError:
        return "metadata unavailable"


def report_samples(project, samples, args):
    fields = (
        "case",
        "iteration",
        "strategy",
        "timeout_ms",
        "ocr_while_waiting",
        "ocr_engine",
        *METRICS,
    )
    write_csv(
        project / "samples.csv",
        [fields, *(tuple(sample[field] for field in fields) for sample in samples)],
    )
    print(
        f"{platform.platform()} | Python {platform.python_version()} | "
        f"Optics {package_version('optics-framework')}"
    )
    print(
        " | ".join(
            f"{package} {package_version(package)}"
            for package in ("playwright", *OCR_PACKAGES[args.ocr_engine])
        )
    )
    overlap = "on" if args.ocr_while_waiting else "off"
    print(
        f"Timeout: {args.timeout_ms} ms | OCR while waiting: {overlap} | "
        f"OCR engine: {args.ocr_engine}"
    )
    for case in CASES:
        group = [sample for sample in samples if sample["case"] == case]
        print(f"{case} ({group[0]['strategy']}, n={len(group)})")
        for metric in METRICS:
            values = sorted(row[metric] for row in group if row[metric] is not None)
            if not values:
                print(f"  {metric:18} n=0   no timing samples")
                continue
            p95 = values[math.ceil(0.95 * len(values)) - 1]
            print(
                f"  {metric:18} n={len(values):2}  median {statistics.median(values):7.1f}  p95 {p95:7.1f}"
            )


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("--warmups", type=int, default=5)
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument(
        "--timeout-ms", type=int, default=3000, help="Playwright element timeout in ms"
    )
    parser.add_argument(
        "--ocr-while-waiting",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="allow OCR during Playwright text polling",
    )
    parser.add_argument(
        "--ocr-engine",
        choices=OCR_PACKAGES,
        default="rapidocr",
        help="local OCR engine",
    )
    args = parser.parse_args()
    if args.warmups < 0 or args.iterations < 1:
        parser.error("--warmups must be non-negative and --iterations must be positive")
    if args.timeout_ms <= 0:
        parser.error("--timeout-ms must be positive")
    if args.ocr_while_waiting and args.timeout_ms <= OCR_HEAD_START_MS:
        print(
            f"Warning: the timeout is at or below the {OCR_HEAD_START_MS} ms "
            "OCR head start. OCR may never start during polling.",
            file=sys.stderr,
        )

    project = Path(tempfile.mkdtemp(prefix="optics-element-lookup-")).resolve()
    make_project(project, args)
    print(f"Suite and JUnit output: {project}", flush=True)
    # Invoke the current interpreter with fixed arguments and the generated suite path.
    run = subprocess.run(  # nosec B603
        [
            sys.executable,
            "-m",
            "optics_framework.helper.cli",
            "execute",
            str(project),
            "--output",
            "none",
        ],
        check=False,
    )
    if run.returncode:
        raise SystemExit(run.returncode)
    try:
        samples = read_samples(project / "execution_output/junit_output.xml", args)
    except RuntimeError as error:
        raise SystemExit(str(error)) from error
    report_samples(project, samples, args)


if __name__ == "__main__":
    main()
