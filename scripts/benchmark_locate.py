"""Reproducible benchmark comparing sequential vs. concurrent StrategyManager.locate()."""
from __future__ import annotations

import statistics
import time
from typing import Any, Optional

import numpy as np

from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager


class _BenchDriver:
    def locate_resource_tokens(self) -> frozenset[tuple[str, int]]:
        return frozenset({("driver", id(self))})


class _DelayedSource(ElementSourceInterface):
    THREAD_SAFE_LOCATE = True

    def __init__(self, delay_s: float, hit: bool):
        self.driver = _BenchDriver()
        self._delay_s = delay_s
        self._hit = hit

    def capture(self) -> np.ndarray:
        raise NotImplementedError

    def locate(self, element: Any, index: int | None = None) -> Any:
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        return f"found-{id(self)}" if self._hit else None

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        raise NotImplementedError

    def get_interactive_elements(self, filter_config: Optional[list[str]] = None, compact: bool = False) -> list:
        raise NotImplementedError


def _measure(sources: list[ElementSourceInterface], parallel: bool, runs: int, consume_all: bool = False) -> float:
    manager = StrategyManager(InstanceFallback(sources), None, None, parallel_locate=parallel)
    samples: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        gen = manager.locate("Submit")
        try:
            if consume_all:
                list(gen)
            else:
                next(gen)
        except OpticsError:
            pass
        finally:
            gen.close()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(samples)


def main() -> None:
    scenarios = [
        ("First succeeds (2 strategies, 20ms/100ms)", [(_DelayedSource(0.02, True)), _DelayedSource(0.10, False)], False, 7),
        ("Last succeeds (2 strategies, 100ms miss + 20ms hit)", [_DelayedSource(0.10, False), _DelayedSource(0.02, True)], False, 7),
        ("Last succeeds (4 strategies, 3x80ms miss + 20ms hit)", [_DelayedSource(0.08, False) for _ in range(3)] + [_DelayedSource(0.02, True)], False, 5),
        ("Last succeeds (6 strategies, 5x60ms miss + 20ms hit)", [_DelayedSource(0.06, False) for _ in range(5)] + [_DelayedSource(0.02, True)], False, 5),
        ("All fail (4 strategies, 4x60ms miss)", [_DelayedSource(0.06, False) for _ in range(4)], True, 5),
        ("Overhead (4 strategies, 0ms hit on first)", [_DelayedSource(0.0, True)] + [_DelayedSource(0.0, False) for _ in range(3)], False, 30),
    ]

    print(f"{'Scenario':<56} | {'Seq (ms)':>9} | {'Par (ms)':>9} | {'Speedup':>8}")
    print("-" * 92)
    for name, sources, consume_all, runs in scenarios:
        seq_ms = _measure(sources, parallel=False, runs=runs, consume_all=consume_all)
        par_ms = _measure(sources, parallel=True, runs=runs, consume_all=consume_all)
        speedup = seq_ms / par_ms if par_ms > 0 else 0.0
        print(f"{name:<56} | {seq_ms:9.2f} | {par_ms:9.2f} | {speedup:7.2f}x")


if __name__ == "__main__":
    main()
