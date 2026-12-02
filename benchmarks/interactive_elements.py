"""Measure the scaling-only I/O in Verifier.get_interactive_elements.

Run ``python -m benchmarks.interactive_elements`` from the repository root,
once with each ``--scale-bounds`` value. The fake Appium source models screenshot
round-trip latency without requiring a device.
"""

import argparse
import json
import statistics
import tempfile
import time

from tests.units.fakes import Node, Phone, phone_keywords


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--delay-ms", type=float, default=100)
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--warmups", type=int, default=5)
    parser.add_argument(
        "--scale-bounds", action=argparse.BooleanOptionalAction, default=True
    )
    args = parser.parse_args()
    if args.iterations < 2:
        parser.error("--iterations must be at least 2")
    if args.warmups < 0:
        parser.error("--warmups must not be negative")
    if args.delay_ms < 0:
        parser.error("--delay-ms must not be negative")

    with tempfile.TemporaryDirectory() as output:
        phone = Phone([Node("First", (10, 20)), Node("Second", (30, 40))])
        verifier = phone_keywords(phone, output).verifier
        source = verifier.element_source.active_instance
        source.REQUIRED_DRIVER_TYPE = "appium"
        captures = {"count": 0}
        windows = {"count": 0}
        capture = source.capture
        window_size = source.driver.get_window_size

        def delayed_capture():
            captures["count"] += 1
            time.sleep(args.delay_ms / 1000)
            return capture()

        def counted_window_size():
            windows["count"] += 1
            return window_size()

        source.capture = delayed_capture
        source.driver.get_window_size = counted_window_size
        for _ in range(args.warmups):
            verifier.get_interactive_elements(scale_bounds=args.scale_bounds)
        captures["count"] = windows["count"] = 0

        samples = []
        parity = None
        for _ in range(args.iterations):
            start = time.perf_counter()
            results = verifier.get_interactive_elements(scale_bounds=args.scale_bounds)
            samples.append((time.perf_counter() - start) * 1000)
            current = [(element["text"], element["xpath"]) for element in results]
            if parity is None:
                parity = current
            elif current != parity:
                raise AssertionError("text/XPath changed between benchmark iterations")
        samples.sort()
        print(
            json.dumps(
                {
                    "delay_ms": args.delay_ms,
                    "iterations": args.iterations,
                    "warmups": args.warmups,
                    "scale_bounds": args.scale_bounds,
                    "screenshot_calls": captures["count"],
                    "window_size_queries": windows["count"],
                    "p50_ms": round(statistics.median(samples), 3),
                    "p95_ms": round(
                        statistics.quantiles(samples, n=100, method="inclusive")[94], 3
                    ),
                    "text_xpath": parity,
                }
            )
        )


if __name__ == "__main__":
    main()
