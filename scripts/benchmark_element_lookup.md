# Benchmark element lookup

Run these commands from the repository root.

```shell
poetry install -E playwright -E rapidocr
poetry run playwright install chromium
poetry run python scripts/benchmark_element_lookup.py --timeout-ms 3000 --ocr-while-waiting
poetry run python scripts/benchmark_element_lookup.py --timeout-ms 3000 --no-ocr-while-waiting
```

The script runs `Press Element,Pay` through `optics execute` in one headless Chromium session with a 640 × 400 viewport. The tree case uses a DOM button. The canvas case draws the label as pixels. Every warm-up and measured iteration must pass the press, register one target click with zero off-target clicks, and show the expected strategy in the press's JUnit logs.

The default timeout is 3,000 ms, and OCR can run during Playwright text polling. Use the same timeout for both runs to compare overlap settings. The script warns when overlap is enabled with a timeout at or below the 1,000 ms head start because polling can finish before it launches OCR. RapidOCR is the default. Use `--ocr-engine easyocr` with the `easyocr` extra or `--ocr-engine apple_vision` with the `apple-vision` extra on macOS.

The script alternates the case order across five warm-up rounds and 30 measured rounds per case. Add `--warmups 1 --iterations 2` to either command for a smoke test. The summary reports the observed strategy, available sample counts, median and nearest-rank p95 in milliseconds. The generated suite, JUnit report and measured CSV are saved in the printed system temporary directory. The CSV includes the timeout, overlap setting, OCR engine and observed strategy for each sample.

Keyword wall time uses the JUnit `elapsed` field, which has 10 ms resolution. The Text and OCR columns use the runner's per-strategy `<lookup>` rows, which have 1 ms resolution. When Optics reuses a result from OCR that ran during polling, the press log records OCR success and the OCR timing row may be absent. Missing timings are blank in the CSV and excluded from the corresponding metric summary. Keyword wall time includes lookup and click, and Text and OCR can overlap. The JUnit fields cannot isolate click duration and provide no Python-process CPU time.
