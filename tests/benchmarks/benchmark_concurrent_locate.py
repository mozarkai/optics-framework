"""Compare sequential and concurrent lookup with controlled delays on the fake phone.

Run with: poetry run python -m tests.benchmarks.benchmark_concurrent_locate
Measured on fakes, not real devices.
"""
from statistics import median
import time

from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import (
    ImageDetectionStrategy,
    StrategyManager,
    TextDetectionStrategy,
    TextElementStrategy,
)
from tests.units.fakes import Node, Phone, PhoneDriver, PhoneImages, PhoneOCR, PhoneSource

TREE_MISS_S = 0.7
OCR_MISS_S = 1.0
IMAGE_MATCH_S = 1.4
REPETITIONS = 5
TARGET = "Target"


class DelayedTreeStrategy(TextElementStrategy):
    def locate(self, element: str, index: int = 0):
        time.sleep(TREE_MISS_S)
        return None


class DelayedOCRStrategy(TextDetectionStrategy):
    def locate(self, element: str, index: int = 0, screenshot=None):
        time.sleep(OCR_MISS_S)
        return super().locate(element, index=index, screenshot=screenshot)


class DelayedImageStrategy(ImageDetectionStrategy):
    @staticmethod
    def supports(element_type: str, element_source) -> bool:
        return element_type == "Text"

    def locate(self, element: str, index: int = 0, screenshot=None):
        time.sleep(IMAGE_MATCH_S)
        return super().locate(element, index=index, screenshot=screenshot)


def build_manager(concurrent: bool) -> StrategyManager:
    phone = Phone([Node("Visible label", (50, 50), image=TARGET)])
    driver = PhoneDriver(phone)
    source = PhoneSource(phone, driver)
    text_detection = InstanceFallback([PhoneOCR(phone)])
    image_detection = InstanceFallback([PhoneImages(phone)])
    manager = StrategyManager(
        InstanceFallback([source]),
        text_detection,
        image_detection,
        concurrent_locate=concurrent,
    )
    manager.locator_strategies = [
        DelayedTreeStrategy(source, strategy_manager=manager),
        DelayedOCRStrategy(source, text_detection, manager),
        DelayedImageStrategy(source, image_detection, manager),
    ]
    return manager


def time_first_result(manager: StrategyManager) -> float:
    started = time.perf_counter()
    results = manager.locate(TARGET)
    try:
        result = next(results)
        if result is None:
            raise RuntimeError("The benchmark locator returned no result")
    finally:
        results.close()
    return time.perf_counter() - started


def main() -> None:
    sequential = build_manager(concurrent=False)
    concurrent = build_manager(concurrent=True)
    sequential_times = [time_first_result(sequential) for _ in range(REPETITIONS)]
    concurrent_times = [time_first_result(concurrent) for _ in range(REPETITIONS)]

    print("Measured on fakes, not real devices")
    print("| Mode | Runs | Median seconds |")
    print("|---|---:|---:|")
    print(f"| Sequential | {REPETITIONS} | {median(sequential_times):.3f} |")
    print(f"| Concurrent | {REPETITIONS} | {median(concurrent_times):.3f} |")


if __name__ == "__main__":
    main()
