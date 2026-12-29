from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any

current_test_case: ContextVar[str] = ContextVar("current_test_case", default=None)
# On the monotonic clock: a step that listens does not judge the sound of the test case before it.
case_started: ContextVar[float | None] = ContextVar("case_started", default=None)
element_names: ContextVar[dict[str, str]] = ContextVar("element_names")
fallback_candidates: ContextVar[tuple[Sequence[Any], ...] | None] = ContextVar("fallback_candidates", default=None)
fallback_alternatives: ContextVar[dict[str, Any] | None] = ContextVar("fallback_alternatives", default=None)
# The fallback try in progress: ``step_arguments`` fills it with each value as the step looks for it, inline ``${name}``
# filled in. A list the ladder hands out, so a keyword run on another thread still fills the ladder's own.
fallback_looked_for: ContextVar[list[Any] | None] = ContextVar("fallback_looked_for", default=None)
# Every name that the step in progress stores into, the keywords it runs inside it too; a live session puts them back when it drops the step.
step_stores: ContextVar[set[str] | None] = ContextVar("step_stores", default=None)
# A device of a pool run tells the pool each driver session it opens, so the pool can end one its process left open.
driver_session_opened: ContextVar[Any] = ContextVar("driver_session_opened", default=None)
# True while the popup guard runs a rule's module, whose steps are not steps of the test.
popup_working: ContextVar[bool] = ContextVar("popup_working", default=False)
case_start_guard: ContextVar[Callable[[], AbstractContextManager[None]]] = ContextVar(
    "case_start_guard", default=nullcontext,
)
repeat_recorder: ContextVar[Any] = ContextVar("repeat_recorder", default=None)
# What a dry run's checks found on the step in progress that fails only a run that reaches it; None outside a dry-run step.
dry_run_warnings: ContextVar[list[str] | None] = ContextVar("dry_run_warnings", default=None)
# What the dry-run steps that passed so far warned of, which their report carries; None outside a dry-run step.
dry_run_reported: ContextVar[set[str] | None] = ContextVar("dry_run_reported", default=None)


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
