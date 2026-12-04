"""Benchmark Press Element with the normal Optics CLI and JUnit report."""

import argparse
import csv
import math
import platform
import statistics
import subprocess  # nosec B404
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path
from xml.etree import ElementTree  # nosec B405

CASES = {
    "tree": '<button id="target" type="button">Pay</button>',
    "ocr": '<canvas id="target" width="240" height="100"></canvas>',
}
METRICS = ("keyword_wall_ms", "reported_text_ms", "reported_ocr_ms")
CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        browser: chromium
        headless: true
        viewport: {width: 640, height: 400}
        element_timeout_ms: 1000
elements_sources:
  - playwright_find_element: {enabled: true}
  - playwright_screenshot: {enabled: true}
text_detection:
  - rapidocr: {enabled: true}
ocr_while_waiting: true
save_captures: false
ai_self_heal: false
log_level: WARNING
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


def make_project(project, warmups, iterations):
    (project / "config.yaml").write_text(CONFIG, encoding="utf-8")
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
    for index in range(warmups + iterations):
        order = tuple(CASES) if index % 2 == 0 else tuple(reversed(CASES))
        tests.extend((f"{case}-{index + 1}", case) for case in order)
    write_csv(project / "modules/modules.csv", modules)
    write_csv(project / "test_cases/test_cases.csv", tests)


def read_samples(report, warmups, iterations):
    # The runner generated this report in the benchmark's fresh temporary directory.
    root = ElementTree.parse(report)  # nosec B314
    cases = {case.attrib["name"]: case for case in root.iter("testcase")}
    samples = []
    for index in range(1, warmups + iterations + 1):
        for case in CASES:
            name = f"{case}-{index}"
            test = cases[name]
            press = test.find(".//kw[@name='Press Element'][@status='PASS']")
            checked = test.find(".//kw[@name='Assert Presence'][@status='PASS']")
            if press is None or checked is None:
                raise RuntimeError(
                    f"{name} did not pass Press Element and its click check"
                )
            lookups = {
                row.attrib["strategy"]: float(row.attrib["time"]) * 1000
                for row in press.findall("lookup")
            }
            if index > warmups:
                samples.append(
                    {
                        "case": case,
                        "iteration": index - warmups,
                        "keyword_wall_ms": float(press.attrib["elapsed"]) * 1000,
                        "reported_text_ms": lookups.get("Text"),
                        "reported_ocr_ms": lookups.get("OCR"),
                    }
                )
    return samples


def report_samples(project, samples):
    fields = ("case", "iteration", *METRICS)
    write_csv(
        project / "samples.csv",
        [fields, *(tuple(sample[field] for field in fields) for sample in samples)],
    )
    print(
        f"{platform.platform()} | Python {platform.python_version()} | Optics {version('optics-framework')}"
    )
    print(
        f"Playwright {version('playwright')} | RapidOCR {version('rapidocr')} | ONNX Runtime {version('onnxruntime')}"
    )
    for case in CASES:
        group = [sample for sample in samples if sample["case"] == case]
        print(f"{case} (n={len(group)})")
        for metric in METRICS:
            values = sorted(row[metric] for row in group if row[metric] is not None)
            if not values:
                print(f"  {metric:18} n=0   no timing rows")
                continue
            p95 = values[math.ceil(0.95 * len(values)) - 1]
            print(
                f"  {metric:18} n={len(values):2}  median {statistics.median(values):7.1f}  p95 {p95:7.1f}"
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warmups", type=int, default=5)
    parser.add_argument("--iterations", type=int, default=30)
    args = parser.parse_args()
    if args.warmups < 0 or args.iterations < 1:
        parser.error("--warmups must be non-negative and --iterations must be positive")

    project = Path(tempfile.mkdtemp(prefix="optics-element-lookup-")).resolve()
    make_project(project, args.warmups, args.iterations)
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
    samples = read_samples(
        project / "execution_output/junit_output.xml", args.warmups, args.iterations
    )
    report_samples(project, samples)


if __name__ == "__main__":
    main()
