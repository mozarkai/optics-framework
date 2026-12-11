from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, NamedTuple

current_test_case: ContextVar[str] = ContextVar("current_test_case", default=None)
element_names: ContextVar[dict[str, str]] = ContextVar("element_names")
fallback_candidates: ContextVar[tuple[Sequence[Any], ...] | None] = ContextVar("fallback_candidates", default=None)
fallback_alternatives: ContextVar[dict[str, Any] | None] = ContextVar("fallback_alternatives", default=None)
# Every name that the step in progress stores into, the keywords it runs inside it too; a live session puts them back when it drops the step.
step_stores: ContextVar[set[str] | None] = ContextVar("step_stores", default=None)
# A device of a pool run tells the pool each driver session it opens, so the pool can end one its process left open.
driver_session_opened: ContextVar[Any] = ContextVar("driver_session_opened", default=None)
repeat_recorder: ContextVar[Any] = ContextVar("repeat_recorder", default=None)


def observe_nested_step(module: str, index: int, keyword: str):
    recorder = repeat_recorder.get()
    return recorder.child(module, index, keyword) if recorder is not None else nullcontext()


@contextmanager
def case_scope(test_case: str) -> Iterator[None]:
    """Run one test case with its name bound, then restore what was bound before."""
    case = current_test_case.set(test_case)
    try:
        yield
    finally:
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
