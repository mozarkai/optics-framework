# Benchmark element lookup

Run these commands from the repository root.

```shell
poetry install -E playwright -E rapidocr
poetry run playwright install chromium
poetry run python scripts/benchmark_element_lookup.py
```

The script generates a small suite and runs it through `optics execute`. Both cases run `Press Element,Pay` in one headless Chromium session with a 640 × 400 viewport, a 1,000 ms element timeout and OCR enabled during Playwright polling. The tree case uses a DOM button. The other draws the label on a canvas. Every iteration verifies one click on the target and zero elsewhere.

The default alternates the case order across five warm-up rounds and 30 measured rounds per case. Use `--warmups 1 --iterations 2` for a smoke run. The script prints median and nearest-rank p95 in milliseconds. The generated suite, JUnit report and measured CSV are saved in the printed system temporary directory.

Keyword wall time comes from the JUnit elapsed field, which has 10 ms resolution. The Text and OCR columns reproduce the runner's per-strategy rows, which have 1 ms resolution. OCR can run while Playwright polls, and the runner may reuse its result without emitting a separate OCR timing row. Blank CSV fields indicate missing timing rows. These timings cannot be added to measure total lookup or subtracted from keyword wall time to isolate a click. The report exposes neither click duration nor Python CPU time.
