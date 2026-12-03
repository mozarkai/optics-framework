from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from typing import Any, NamedTuple

current_test_case: ContextVar[str] = ContextVar("current_test_case", default=None)
element_names: ContextVar[dict[str, str]] = ContextVar("element_names")
fallback_candidates: ContextVar[tuple[Sequence[Any], ...] | None] = ContextVar("fallback_candidates", default=None)
fallback_alternatives: ContextVar[dict[str, Any] | None] = ContextVar("fallback_alternatives", default=None)
# The runner's own record of the run's popups; without a runner (a library or live session) a keyword layer keeps its own.
popup_run: ContextVar[Any] = ContextVar("popup_run", default=None)


@contextmanager
def case_scope(test_case: str, popup: Any) -> Iterator[None]:
    """Run one test case with its name and the runner's popup record bound, then restore what was bound before."""
    case, record = current_test_case.set(test_case), popup_run.set(popup)
    try:
        yield
    finally:
        popup_run.reset(record)
        current_test_case.reset(case)


class DriverLease(NamedTuple):
    check: Callable[[], None]
    dispatch: Callable[[], AbstractContextManager[None]]
    record_backend: Callable[[], None]


# Copied by asyncio.to_thread into nested keywords and WebDriver calls.
driver_lease: ContextVar[DriverLease | None] = ContextVar("driver_lease", default=None)


def check_driver_lease() -> None:
    if lease := driver_lease.get():
        lease.check()


def record_opened_backend() -> None:
    if lease := driver_lease.get():
        lease.record_backend()
