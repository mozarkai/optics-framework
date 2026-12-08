from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any

current_test_case: ContextVar[str] = ContextVar("current_test_case", default=None)
element_names: ContextVar[dict[str, str]] = ContextVar("element_names")
fallback_candidates: ContextVar[tuple[Sequence[Any], ...] | None] = ContextVar("fallback_candidates", default=None)
fallback_alternatives: ContextVar[dict[str, Any] | None] = ContextVar("fallback_alternatives", default=None)
# The runner's own record of the run's popups; without a runner (a library or live session) a keyword layer keeps its own.
popup_run: ContextVar[Any] = ContextVar("popup_run", default=None)
# Every name that the step in progress stores into, the keywords it runs inside it too; a live session puts them back when it drops the step.
step_stores: ContextVar[set[str] | None] = ContextVar("step_stores", default=None)
# A device of a pool run meets the others through this: (point, value, timeout_s) -> every device's value by its name.
devices_meeting: ContextVar[Any] = ContextVar("devices_meeting", default=None)
# A device of a pool run tells the pool each driver session it opens, so the pool can end one its process left open.
driver_session_opened: ContextVar[Any] = ContextVar("driver_session_opened", default=None)
repeat_recorder: ContextVar[Any] = ContextVar("repeat_recorder", default=None)


def observe_nested_step(module: str, index: int, keyword: str):
    recorder = repeat_recorder.get()
    return recorder.child(module, index, keyword) if recorder is not None else nullcontext()


@contextmanager
def case_scope(test_case: str, popup: Any) -> Iterator[None]:
    """Run one test case with its name and the runner's popup record bound, then restore what was bound before."""
    case, record = current_test_case.set(test_case), popup_run.set(popup)
    try:
        yield
    finally:
        popup_run.reset(record)
        current_test_case.reset(case)


def reads_pool(*params: str) -> Callable:
    """Declare which parameters a keyword reads as a complete fallback pool."""
    def declare(method: Callable) -> Callable:
        method._fallback_pool_params = params
        return method
    return declare


def pool_params(method: Callable) -> tuple[str, ...]:
    """The complete pools this keyword declares, independent of its entry point."""
    return getattr(method, "_fallback_pool_params", ())


def bind_pools(method: Callable, pools: Mapping[str, Sequence[Any] | Callable[[], Sequence[Any]]]) -> None:
    """Bind declared pools during an active step, retaining a caller's lazy value resolver."""
    if fallback_candidates.get() is None:
        return
    bound = dict(fallback_alternatives.get() or ())
    for name in pool_params(method):
        pool = pools.get(name)
        if pool is not None and (callable(pool) or len(pool) > 1):
            bound[name] = pool if callable(pool) else tuple(pool)
    fallback_alternatives.set(bound)
