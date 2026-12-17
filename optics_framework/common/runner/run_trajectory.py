"""the steps of an ``optics execute`` run as one ATIF trajectory, kept only when the project sets ``save_trajectory``."""
import inspect
import re
import time
from dataclasses import dataclass, field
from itertools import chain
from typing import Any, Callable, Collection, Optional

from optics_framework.common import trajectory, utils
from optics_framework.common.agent_core import TYPED_VALUE_PARAMS, Focus, bind, typed_secret
from optics_framework.common.error import OpticsError
from optics_framework.common.keyword_outcome import Call
from optics_framework.common.logging_config import MIN_SECRET_LENGTH, SENSITIVE_PREFIX, internal_logger
from optics_framework.common.models import KeywordNode
from optics_framework.common.screen_snapshot import RefTable, Snapshot, render_rows

# a ``@:`` value, alone or as ``name=@:value``; the log masking stops at its first space
_MARKED = re.compile(rf"(?:\w+=)?{SENSITIVE_PREFIX}(.+)", re.DOTALL)


@dataclass
class StepRun:
    """one suite step as it ran; ``calls`` are its keyword and those it ran in turn, none when it failed before that."""

    keyword: KeywordNode
    label: str
    status: str
    reason: str = ""
    device: Optional[str] = None
    calls: list[Call] = field(default_factory=list)
    logged_error: Optional[str] = None
    stored: dict[str, str] = field(default_factory=dict)
    heals: list[dict[str, Any]] = field(default_factory=list)


class RunTrajectory:
    """records each suite step with the screen it left, then writes them once, when the run ends."""

    def __init__(self) -> None:
        self._builder = trajectory.Builder()
        self._focus: dict[Optional[str], Focus] = {}
        self._left: dict[Optional[str], Optional[Snapshot]] = {}
        self._short: set[str] = set()

    def case_started(self, name: str) -> None:
        self._short = set()
        self._builder.user(f"Run the test case: {name}", time.time())

    def case_ended(self, name: str, status: str, reason: Optional[str]) -> None:
        outcome = f"{status}: {_hide(reason, self._short)}" if reason else status
        self._builder.agent(f"{name} ended", [], outcome, time.time(), deterministic=True)

    def step(self, run: StepRun, rows: Optional[list[dict]]) -> None:
        """add ``run``, ``rows`` being the screen it left, or None when that cannot be read."""
        before = self._left.get(run.device)
        after = None if rows is None else RefTable().snapshot(rows)
        self._left[run.device] = after
        where = f"{run.device}: " if run.device else ""
        lines = ["ok" if run.status == "PASS" else "FAIL"]
        if run.reason:
            lines.append(f"error: {run.reason}")
        if not run.calls:
            # its values never reached a field, so nothing can tell whether one of them is secret
            self._builder.agent(f"{where}{run.keyword.name}", [], "\n".join(lines), time.time(), deterministic=True)
            return
        if run.logged_error:
            lines.append(f"logged error: {run.logged_error}")
        lines += [f"stored {name}: {value}" for name, value in run.stored.items()]
        lines.append(render_rows(after) if after is not None else "screen: unreadable")
        name = "_".join(run.keyword.name.split()).lower()
        short = self._note_secrets(name, run, before, after)
        self._short |= short
        outer = run.calls[0].method
        ran = [(name, run.keyword.params), *((c.method.__name__, _as_params(c)) for c in run.calls if c.method is not outer)]
        self._builder.agent(
            f"{where}{_hide(run.label, short)}", [(called, {"params": [_hide(str(p), short) for p in params]}) for called, params in ran],
            _hide("\n".join(lines), short), time.time(), deterministic=True, heals=run.heals,
        )

    def _note_secrets(self, name: str, run: StepRun, before: Optional[Snapshot], after: Optional[Snapshot]) -> set[str]:
        """mask in the whole trajectory what ``run`` typed into a secret field, or into one it cannot tell; return the
        values of the second kind too short for that, such as a pin, or a count that any other line can hold."""
        params, _ = utils.split_store_as(run.keyword.params)
        method = run.calls[0].method
        values = chain(params, *([*call.args, *call.kwargs.values()] for call in run.calls))
        marked = (_MARKED.fullmatch(str(value)) for value in values)
        self._builder.typed_secrets.update(found.group(1) for found in marked if found)

        unknown: set[str] = set()
        focus = self._focus.setdefault(run.device, Focus())
        named = None
        written_as = utils.whole_var_name(str(_written(method, params).get("element") or "")) or ""
        for call in run.calls:
            bound = inspect.signature(call.method).bind_partial(*call.args, **call.kwargs).arguments
            typed = bound.get(TYPED_VALUE_PARAMS.get(call.method.__name__, ""))
            value = utils.without_prefix(str(typed or ""), SENSITIVE_PREFIX)
            if call.method is not method:
                # the screen a step of a loop or a module typed into was never read
                unknown.add(value)
                continue
            element = str(bound.get("element") or "")
            # an empty name would stand for every field on the screen
            named = (None, None, tuple(filter(None, (written_as, element)))) if element else None
            row, _, raws = focus.into(named, lambda: None)
            if run.heals:
                # self-heal picks the field itself, so it can be any on the screen
                raws = (*raws, "")
            if any(typed_secret((row, screen, raws), value) for screen in (before, after)):
                self._builder.typed_secrets.add(value)
            elif run.heals or before is None or after is None:
                unknown.add(value)
        focus.moved(name, named)
        short = {value for value in unknown if len(value) < MIN_SECRET_LENGTH}
        self._builder.typed_secrets |= unknown - short
        return short - {""}

    def write(self, folder: Optional[str], session_id: str, secrets: Collection[str]) -> None:
        """write ``trajectory.json`` in ``folder``; a run that cannot write it keeps its own result."""
        if not self._builder.steps or folder is None:
            return
        try:
            path = trajectory.write(self._builder.document(session_id, "execute", secrets=secrets), folder, folder)
        except (OSError, OpticsError) as error:
            internal_logger.warning("%s not written: %s", trajectory.FILE_NAME, error)
            return
        internal_logger.info("Trajectory written to %s", path)


def _hide(text: str, values: Collection[str]) -> str:
    """``text`` with each of ``values`` masked where it stands alone, so that a typed 1 leaves the row e12 as it is."""
    for value in values:
        text = re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", trajectory.MASK, text)
    return text


def _as_params(call: Call) -> list[str]:
    return [*map(str, call.args), *(f"{name}={value}" for name, value in call.kwargs.items())]


def _written(method: Callable[..., Any], params: list[Any]) -> dict[str, Any]:
    try:
        return bind(method, params, hidden=True)
    except ValueError:
        return {}
