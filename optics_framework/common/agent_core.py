"""One agent pipeline for every front end: prepare a verb, run its keywords, settle, judge and record."""
import asyncio
import csv
import difflib
import functools
import inspect
import io
import math
import re
import shlex
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from optics_framework.common import trajectory, utils
from optics_framework.common.audio_recorder import SessionAudio
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.utils import substitute_vars, var_refs, whole_var_name
from optics_framework.common.error import ERROR_REGISTRY, Code, ElementNotFound, OpticsError, is_element_not_found
from optics_framework.common.http_secrets import LEARNED_SECRET_MIN_LENGTH
from optics_framework.common.logging_config import (
    SENSITIVE_PREFIX,
    is_secret_name,
    is_secret_value,
    register_config_secret,
    session_secrets,
)
from optics_framework.common.runner.step_params import new_names, public_params, split_params_by_signature
from optics_framework.common.screen_snapshot import (
    REDACTED,
    REF_RE,
    Check,
    Ladder,
    RefTable,
    Row,
    Snapshot,
    TargetError,
    Verdict,
    css_id_value,
    element_name,
    is_secret,
    ladder,
    recordable_present,
    verify,
)

VERBS = ("tap", "type", "select", "scroll", "key", "open", "check", "keyword")
DIRECTIONS = ("up", "down", "left", "right")
# Keywords that pass without proving the goal was reached; a run of them is flailing.
NON_VERIFYING_KEYWORDS = (
    "press_by_percentage", "press_by_coordinates", "swipe", "swipe_by_percentage", "swipe_from_element",
    "scroll", "scroll_from_element", "drag_element", "press_keycode", "sleep", "detect_and_press",
    "scroll_until_element_appears", "swipe_until_element_appears",
    "enter_text_direct", "enter_text_using_keyboard",
)
# FlowControl is left out: its keywords need the runner's module and data context.
KEYWORD_CLASSES = ("ActionKeyword", "AppManagement", "Verifier")
RESOURCE_KEYWORDS = frozenset({"capture_screenshot", "capture_pagesource", "get_screen_elements"})
HIDDEN_KEYWORDS = RESOURCE_KEYWORDS | {
    "start_appium_session", "initialise_setup", "get_driver_session_id", "get_interactive_elements",
    "execute_main_script",
}
# Reads for debugging: they change nothing on the screen, and a second call can return other lines because
# since_last_call moves a cursor, so they are not idempotent; a replayed suite needs one only when it stores its result.
DIAGNOSTIC_KEYWORDS = frozenset({"get_logs"})
COORDINATE_TAPS = frozenset({"press_by_coordinates", "press_by_percentage"})
COORDINATE_KEYWORDS = COORDINATE_TAPS | {"swipe"}
TYPED_VALUE_PARAMS = {
    "enter_text": "text", "enter_number": "number", "enter_text_direct": "text", "enter_text_using_keyboard": "text_input",
}
VALUE_PARAMS = {
    **TYPED_VALUE_PARAMS,
    "assert_text": "expected",
    "set_clipboard_text": "text",
    "handle_dialogs": "text",
    "speak": "speech",
    "send_tones": "digits",
    "dial": "number",
    "assert_sound": "sound",
    "assert_speech": "phrases",
    "assert_speech_means": "statement",
}
_FOCUSING = frozenset({"press_element", "clear_element_text", "select_dropdown_option", *TYPED_VALUE_PARAMS})
HIDDEN_PARAMS = ("event_name", "fail", "aoi_x", "aoi_y", "aoi_width", "aoi_height")
ADVICE = {
    "not_found": "Pick a ref from the current screen.",
    "unsupported": "This platform does not support it; use another keyword.",
    "session_lost": "The driver session ended; start a new session.",
    "invalid_params": "Fix the call as the hint says.",
    "silent_failure": "The action may not have happened; read the screen before you go on.",
    "stale_ref": "Pick a ref from the current screen.",
    "unknown_ref": "Observe the screen, then use a ref from it.",
    "ambiguous": "Use one of the listed refs.",
    "no_locator": "Pass a locator for it, or pick another row.",
    "timeout": "The device may still be busy; wait, then observe the screen.",
    "busy": "The previous action is still running; retry shortly.",
    "unknown_session": "Start a session.",
    "session_required": "Pass session_id with one of them.",
    "loop": "Call observe, then try a different target or approach.",
    "not_heard": "Listen longer with a larger timeout, or read what the device said with get_speech.",
    "no_sound": "Nothing was heard, so this is not silence. Make sure the device keeps its sound link, then try again.",
    "other": "Read the error, then try a different action.",
}
_CODE_KINDS = {
    "X0201": "not_found", "E0105": "unsupported", "E0101": "session_lost", "E0103": "session_lost",
    "E0106": "session_lost", "E0402": "invalid_params", "E0403": "invalid_params", "E0205": "invalid_params",
    "E0901": "invalid_params", "E0401": "silent_failure", "E0405": "silent_failure",
    "E0207": "not_heard", "E0109": "no_sound",
}
_FATAL_KINDS = frozenset({"session_lost", "unknown_session"})
_READ_ONLY_PREFIXES = ("get_", "assert_", "validate_")
# Their effect is not on the screen, so an unchanged screen is no sign that they ran in vain.
_UNGUARDED_KEYWORDS = frozenset({"press_keycode", "sleep", "speak", "send_tones", "dial", "answer_call", "end_call", "start_assistant"})
_TAPPABLE = frozenset({"tap", "long", "toggle", "input"})
ELEMENT_SLOTS = ("element", "elements")
# Keywords that act on a second element; elsewhere a param of that name is no element (Run Loop's target is a module).
SECOND_ELEMENTS = {"drag_element": "target"}
_TARGETED = frozenset({"tap", "type", "select"})
_POSITION_RE = re.compile(r"@\s*\d+\s*,\s*\d+(?:\s*,\s*\d+\s*,\s*\d+)?")
_TIMEOUT_PARAMS = ("timeout", "timeout_str")
_LOCATOR_TYPES = frozenset({"Image", "CSS", "XPath"})
_NO_CHECK = "check needs at least one text in present or absent"
KEYWORD_TIMEOUT_MAX = 60
ERROR_ROWS = 40
UNREADABLE = "The screen could not be read."
_POLL_S = 0.5
_SETTLE_PAUSE_S = 0.6
_SETTLE_READS = 2
_LOADING_WAIT_S = 6.0
# A desktop web app shows its window and web area before the page inside them loads.
_SHELL_CLASSES = frozenset({"window", "dialog", "web_area"})
EXPECT_WAIT_S = 5.0

Value = str | list[str]
Params = Mapping[str, Value] | Sequence[str]
Keywords = Mapping[str, Callable[..., Any]]
Read = Callable[[bytes | None], Awaitable[list[dict] | None]]
Run = Callable[[str, dict[str, Value]], Awaitable[tuple[Any, str | None]]]


class Fail(Exception):
    """A call that cannot go on; ``kind`` is an ``ADVICE`` key, ``message`` the error text as raised, ``docs`` a page about it."""

    def __init__(
        self, kind: str, fact: str, *, code: str | None = None, message: str = "", rows: Snapshot | None = None,
        hint: str | None = None, docs: str = "",
    ) -> None:
        super().__init__(fact)
        self.kind, self.code, self.rows, self.hint, self.docs = kind, code, rows, hint, docs
        self.message = message or fact


@dataclass(frozen=True)
class Action:
    """One verb an agent asks for; ``params`` is a name map or a list of CSV-style tokens."""
    verb: str
    target: str = ""
    text: str = ""
    direction: str = ""
    until: str = ""
    timeout_s: int = 10
    repeat: int = 1
    clear_first: bool = False
    keyword: str = ""
    params: Params = ()
    present: Sequence[str] = ()
    absent: Sequence[str] = ()


@dataclass(frozen=True)
class Call:
    keyword: str
    params: dict[str, Value]


@dataclass(frozen=True)
class Prepared:
    """A validated action: its keyword calls and the rows its element params name."""
    action: Action
    calls: tuple[Call, ...]
    targets: dict[str, tuple[Row, Ladder]] = field(default_factory=dict)
    tried: tuple[str, ...] = ()

    @property
    def row(self) -> Row | None:
        return next((row for row, _ in self.targets.values()), None)

    @property
    def exact(self) -> bool:
        # A camera row is found by its own reading and its place among the matches: as exact as a camera can name it.
        return any(not found.by_label or row.ocr for row, found in self.targets.values())


@dataclass(frozen=True)
class Step:
    """One acting call or check as it ran; ``key`` is its attempt key."""
    action: Action
    ok: bool
    verdict: Verdict
    before: Snapshot | None = None
    after: Snapshot | None = None
    prepared: Prepared | None = None
    result: Any = None
    strategy: str | None = None
    error: Fail | None = None
    key: tuple[str, str, str] | None = None
    typed: str = ""
    secret: bool = False
    at: float = field(default_factory=time.time)
    heals: tuple[dict[str, Any], ...] = ()
    calls_run: int | None = None

    @property
    def unchanged(self) -> bool:
        return self.verdict.diff is not None and not self.verdict.diff.changed

    @property
    def progress(self) -> bool:
        return self.ok and (self.verdict.verified == "pass" or not self.unchanged)


def error_kind(code: str | None) -> str:
    code = code or ""
    return _CODE_KINDS.get(code) or ("not_found" if code and code != Code.E0206 and is_element_not_found(code) else "other")


def error_parts(exc: BaseException) -> tuple[str | None, str]:
    """The code and message of an OpticsError, or of the HTTP error that wraps one."""
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        code, message = detail.get("code"), str(detail.get("message") or detail.get("detail") or detail)
    elif detail is not None:
        code, message = None, str(detail)
    else:
        code, message = getattr(exc, "code", None), getattr(exc, "summary", None) or getattr(exc, "message", None) or str(exc)
    return (str(code) if code else None), message


def error_hint(exc: BaseException) -> str | None:
    """The next step that an OpticsError, or the HTTP error that wraps one, names itself; never its code's general hint."""
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        code, hint = detail.get("code"), detail.get("hint")
    elif isinstance(exc, OpticsError):
        code, hint = exc.code, exc.hint
    else:
        return None
    spec = ERROR_REGISTRY.get(str(code))
    return None if spec is not None and hint == spec.hint else hint


def _says_why(exc: BaseException) -> bool:
    """A miss whose chain names why it missed, such as an invalid XPath or a missing image engine."""
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and all(current is not e for e in seen):
        if isinstance(current, ElementNotFound) and current.specific is not None:
            return True
        seen.append(current)
        current = current.__cause__
    return False


def as_fail(exc: BaseException, keyword: str = "", tried: Sequence[str] = ()) -> Fail:
    """``exc`` as a Fail whose text names what ``keyword`` tried."""
    if isinstance(exc, Fail):
        return exc
    code, message = error_parts(exc)
    kind = error_kind(code)
    where = " | ".join(tried) or keyword
    if code == "X0201":
        # The element was found and every act on it failed, so the driver's reason is the fact.
        not_found = f"found {where}, but the action failed: {message.split(': ', 1)[-1]}"
    elif _says_why(exc):
        not_found = f"{message.rstrip('.')}."
    else:
        not_found = f"not found: tried {where}."
    facts = {
        "not_found": not_found,
        "unsupported": f"{keyword} is not supported on this platform.",
        "session_lost": "the driver session ended.",
        "silent_failure": f"{keyword or 'the keyword'} reported an error: {message}.",
    }
    return Fail(kind, facts.get(kind, message), code=code, message=message, hint=error_hint(exc))


def _invalid(hint: str) -> Fail:
    return Fail("invalid_params", hint)


def is_read_only(keyword: str) -> bool:
    return keyword.startswith(_READ_ONLY_PREFIXES) or keyword == "is_element"


def is_idempotent(keyword: str) -> bool:
    return is_read_only(keyword) and keyword not in DIAGNOSTIC_KEYWORDS


def _waits_for_change(p: "Prepared") -> bool:
    """Whether settling waits for the screen to change: not for reads and scripts, which usually leave it."""
    return not all(is_read_only(c.keyword) or c.keyword == "execute_script" for c in p.calls)


def _awaits_expectation(action: Action, after: Snapshot | None, verdict: Verdict) -> bool:
    """Whether a check is unmet, or expectations went unjudged because the screen could not be read."""
    if after is None:
        return bool(action.present or action.absent)
    return not all(c.met for c in verdict.checks)


def _stable(last: Snapshot, snap: Snapshot | None, digest: str) -> bool:
    """A screen with rows that differs from ``digest`` and read the same twice."""
    return snap is not None and bool(snap.all_rows) and last.digest != digest and snap.digest == last.digest


def keyword_catalog(keywords: Keywords, coordinates: bool = False, sounds: bool = False) -> dict[str, Callable[..., Any]]:
    """The keywords an agent may call: API keywords that are not hidden or deprecated; coordinate and sound ones on request."""
    classes = (*KEYWORD_CLASSES, "AudioKeyword") if sounds else KEYWORD_CLASSES
    return {
        name: fn for name, fn in keywords.items()
        if fn.__qualname__.partition(".")[0] in classes and name not in HIDDEN_KEYWORDS
        and ".. deprecated::" not in (fn.__doc__ or "") and (coordinates or name not in COORDINATE_KEYWORDS)
    }


@functools.cache
def _driver_methods(fn: Callable[..., Any]) -> frozenset[str]:
    return frozenset(
        name for name in re.findall(r"\bdriver\.(\w+)\(", inspect.getsource(fn))
        if callable(getattr(DriverInterface, name, None))
    )


def runs_on(fn: Callable[..., Any], supports: Callable[[str], bool]) -> bool:
    """Whether a keyword can run on a driver: it calls no driver method, or the driver supports one it calls."""
    names = _driver_methods(fn)
    return not names or any(supports(name) for name in names)


def has_sound_for(fn: Callable[..., Any], audio: SessionAudio | None) -> bool:
    """Whether a sound keyword can run with a session's audio: Speak needs a source, a keyword that listens a source that records."""
    if fn.__qualname__.partition(".")[0] != "AudioKeyword" or _driver_methods(fn):
        return True
    return audio is not None and (audio.recording is not None or not is_read_only(fn.__name__))


def keyword_params(fn: Callable[..., Any]) -> list[inspect.Parameter]:
    variadic = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    return [p for p in public_params(fn) if p.name != "self" and p.kind not in variadic]


def visible_params(fn: Callable[..., Any]) -> list[inspect.Parameter]:
    return [p for p in keyword_params(fn) if p.name not in HIDDEN_PARAMS]


def signature_line(name: str, fn: Callable[..., Any]) -> str:
    """A keyword as a prompt lists it, ``press_element <element> [repeat]``: a required param in <>, an optional one in []."""
    return " ".join([name, *(f"<{p.name}>" if p.default is p.empty else f"[{p.name}]" for p in visible_params(fn))])


def keyword_line(keyword: str, params: Sequence[str]) -> str:
    """A keyword call as one shell-quoted line: what a prompt shows and what a line executor parses."""
    return " ".join([keyword, *map(shlex.quote, params)])


def element_params(keyword: str) -> tuple[str, ...]:
    """The params of ``keyword`` that name an element: a ref there becomes its locators and is recorded as ``${name}``."""
    second = SECOND_ELEMENTS.get(keyword)
    return (*ELEMENT_SLOTS, second) if second else ELEMENT_SLOTS


def element_slot(spec: Sequence[inspect.Parameter]) -> str | None:
    return next((p.name for p in spec if p.name in ELEMENT_SLOTS), None)


def _free_params(spec: Sequence[inspect.Parameter], element: Value | None) -> list[inspect.Parameter]:
    slot = element_slot(spec) if element is not None else None
    return [p for p in spec if p.name != slot]


def _renamed(params: Mapping[str, Any], free: Sequence[inspect.Parameter]) -> Mapping[str, Any]:
    """``params`` with one misnamed param taken as the one required param still missing."""
    unknown = [key for key in params if key not in {p.name for p in free}]
    needed = [p.name for p in free if p.default is inspect.Parameter.empty and p.name not in params]
    if len(unknown) != 1 or len(needed) != 1:
        return params
    # Models guess "script" for script_or_json; one wrong name can only mean the one required param left.
    return {needed[0] if key == unknown[0] else key: value for key, value in params.items()}


def _new_names(fn: Callable[..., Any], params: Mapping[str, Any]) -> dict[str, Any]:
    """``params`` under the keyword's current names; a param given by both names is a ValueError, as any bad param."""
    try:
        return new_names(fn, dict(params))
    except OpticsError as exc:
        raise ValueError(exc.message) from exc


def _given_by_name(
    fn: Callable[..., Any], params: Mapping[str, Any], free: list[inspect.Parameter],
) -> dict[str, Value]:
    params = _renamed(_new_names(fn, params), free)
    unknown = next((key for key in params if key not in {p.name for p in free}), None)
    if unknown is not None:
        raise ValueError(f'{fn.__name__} has no param "{unknown}"')
    return {k: v if isinstance(v, list) else str(v) for k, v in params.items()}


def _given_by_position(fn: Callable[..., Any], tokens: list[str], free: list[inspect.Parameter]) -> dict[str, Value]:
    positional, keywords = split_params_by_signature(fn, tokens)
    if len(positional) > len(free):
        raise ValueError(f"Too many params for {fn.__name__}")
    try:
        return dict(inspect.Signature(free).bind_partial(*positional, **_new_names(fn, keywords)).arguments)
    except TypeError as exc:
        raise ValueError(f"{fn.__name__}: {exc}") from exc


def bind(
    fn: Callable[..., Any], params: Params, element: Value | None = None, drop_first: Collection[str] = (),
    hidden: bool = False,
) -> dict[str, Value]:
    """``params`` bound as the CSV runner binds them to the visible params of ``fn``, or to all with ``hidden``."""
    spec = keyword_params(fn) if hidden else visible_params(fn)
    slot = element_slot(spec) if element is not None else None
    free = _free_params(spec, element)
    if isinstance(params, Mapping):
        given = _given_by_name(fn, params, free)
    else:
        tokens = [str(t) for t in params]
        if slot and tokens and tokens[0] in drop_first:
            tokens = tokens[1:]
        given = _given_by_position(fn, tokens, free)
    if slot:
        given[slot] = element
    missing = [p.name for p in spec if p.default is inspect.Parameter.empty and p.name not in given]
    if missing:
        raise ValueError(f"{fn.__name__} needs {', '.join(missing)}")
    return {p.name: given[p.name] for p in spec if p.name in given}


def runner_params(fn: Callable[..., Any] | None, values: Mapping[str, Any]) -> list[str]:
    """``values`` as a CSV step: positional while the runner reads each back as the same param, then ``name=value``."""
    if fn is None:
        return [str(v) for v in values.values()]
    names = [p.name for p in keyword_params(fn)]
    out: list[str] = []
    named = False
    for name in names:
        if name not in values:
            named = True
            continue
        token = str(values[name])
        if not named:
            positional, _ = split_params_by_signature(fn, [*out, token])
            named = len(positional) != len(out) + 1
        out.append(f"{name}={token}" if named else token)
    return out + [f"{name}={value}" for name, value in values.items() if name not in names]


def secret_element(
    elements: dict[str, list[str]], secrets: set[str], hint: str, value: str, taken: Collection[str] = (),
) -> str:
    """The secret element that holds ``value``: one made before, else a new ``<hint>_value`` or ``secret_value``."""
    name = next((s for s in secrets if elements.get(s) == [value]), "")
    if not name:
        taken = {*taken, *elements}
        name = element_name(Row("", f"{hint} value", "", ()), taken)
        if not is_secret_name(name):
            name = element_name(Row("", "secret value", "", ()), taken)
        elements[name] = [value]
        secrets.add(name)
    return name


def cut(snap: Snapshot, rows: int = ERROR_ROWS) -> Snapshot:
    return snap.showing(snap.rows[:rows], snap.hidden + max(len(snap.rows) - rows, 0))


def _value(calls: Sequence[Call], table: Mapping[str, str]) -> str:
    values = (c.params.get(table.get(c.keyword, "")) for c in calls)
    return next((v for v in values if isinstance(v, str) and v), "")


def _is_locator(item: str) -> bool:
    return utils.is_terminal_locator(item) or utils.determine_element_type(item.strip()) in _LOCATOR_TYPES


def _target(refs: RefTable, target: str, act_only: bool = False) -> tuple[Row, Ladder] | None:
    """The row ``target`` names with its ladder, or None for a raw target; a bad ref raises Fail."""
    try:
        row = refs.resolve(target)
        return None if row is None else (row, ladder(row, refs.latest, act_only))
    except TargetError as exc:
        rows = cut(refs.latest) if exc.kind == "stale_ref" and refs.latest else None
        raise Fail(exc.kind, str(exc), rows=rows) from exc


def _clamp(timeout: str) -> str:
    try:
        return str(min(float(timeout), KEYWORD_TIMEOUT_MAX)).removesuffix(".0")
    except ValueError:
        return timeout


def _expand(
    keyword: str, params: Mapping[str, Value], refs: RefTable,
) -> tuple[dict[str, Value], dict[str, tuple[Row, Ladder]]]:
    out: dict[str, Value] = {}
    targets: dict[str, tuple[Row, Ladder]] = {}
    for name, value in params.items():
        if name in element_params(keyword) and isinstance(value, str) and REF_RE.match(value.strip()):
            targets[name] = _target(refs, value, act_only=True)
            out[name] = list(targets[name][1].act)
        else:
            out[name] = _clamp(value) if name in _TIMEOUT_PARAMS and isinstance(value, str) else value
    return out, targets


def _center(bounds: tuple[int, int, int, int]) -> tuple[float, float]:
    return (bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2


def _input_rows(row: Row, snap: Snapshot | None) -> str:
    """Up to 3 text fields on the screen, nearest to ``row`` first."""
    if snap is None:
        return ""
    inputs = [r for r in snap.rows if "input" in r.act]
    if not inputs:
        return "; no text field is on this screen"
    if row.bounds and all(r.bounds for r in inputs):
        here = _center(row.bounds)
        inputs.sort(key=lambda r: sum(abs(a - b) for a, b in zip(_center(r.bounds), here)))
    return "; text fields: " + ", ".join(f'{r.ref} "{r.label}"' if r.label else r.ref for r in inputs[:3])


def _check_vars(action: Action, elements: Mapping[str, Any] | None) -> None:
    if elements is None:
        return
    params = action.params.values() if isinstance(action.params, Mapping) else action.params
    for value in (action.target, action.text, action.until, *params):
        for name in (ref.name for ref in var_refs(str(value))):
            if name.strip() not in elements:
                raise _invalid(f"${{{name}}} is not a named element; named elements: {', '.join(elements) or 'none'}")


def _check_var_slots(calls: Sequence[Call], held: Collection[str] | None = None) -> None:
    """Refuse a ``${name}`` (with ``held``, only a name it holds) anywhere but a locator or a VALUE_PARAMS write slot."""
    for call in calls:
        allowed = {*element_params(call.keyword), VALUE_PARAMS.get(call.keyword, "")}
        for name, value in call.params.items():
            items = value if isinstance(value, list) else [value]
            names = (ref.name.strip() for item in items for ref in var_refs(str(item)) if not ref.escaped)
            if name not in allowed and any(held is None or found in held for found in names):
                raise _invalid(
                    f'{call.keyword} cannot take a ${{name}} in "{name}"; '
                    "use one only in a locator, or in a value to type, speak, dial, copy, answer a prompt with or assert"
                )


def _without_store_as(params: Mapping[str, Value]) -> tuple[Mapping[str, Value], dict[str, str]]:
    """``params`` without ``store_as``, which names a value instead of carrying one, and that param as a bare name."""
    rest = {name: value for name, value in params.items() if name != utils.STORE_AS}
    if utils.STORE_AS not in params:
        return rest, {}
    written = params[utils.STORE_AS]
    return rest, {utils.STORE_AS: utils.store_name(written if isinstance(written, str) else "")}


def _check_store_as(kept: Mapping[str, str], protected: Collection[str]) -> None:
    target = kept.get(utils.STORE_AS)
    if target and target in protected:
        raise _invalid(f'store_as cannot overwrite the caller element "{target}"; choose another name')


def _keyword_call(
    action: Action, refs: RefTable, keywords: Keywords, found: tuple[Row, Ladder] | None,
) -> tuple[Call, dict[str, tuple[Row, Ladder]]]:
    fn = keywords.get(action.keyword)
    if fn is None:
        closest = difflib.get_close_matches(action.keyword, sorted(keywords), n=3, cutoff=0.5)
        hint = f'unknown keyword "{action.keyword}"' + (f"; closest: {', '.join(closest)}" if closest else "")
        raise _invalid(hint if action.keyword else "keyword needs a keyword name")
    element: Value | None = list(found[1].act) if found else action.target.strip() or None
    names = {action.target.strip(), *((found[0].ref, found[0].label) if found else ())} - {""}
    spec = visible_params(fn)
    params, kept = action.params, {}
    if isinstance(params, Mapping):
        params, kept = _without_store_as(params)
    try:
        bound = bind(fn, params, element, drop_first=names)
    except ValueError as exc:
        listed = ", ".join(p.name if p.default is inspect.Parameter.empty else f"{p.name}?" for p in spec)
        raise _invalid(f"{exc}\nParams: {listed or 'none'}") from exc
    # Bound first, so a ref or a timeout given by position, or under a guessed name, is expanded or capped by its param.
    bound, targets = _expand(action.keyword, bound, refs)
    bound |= kept
    slot = element_slot(spec)
    if found and slot in bound:
        targets[slot] = found
    return Call(action.keyword, bound), targets


def _tap_calls(action: Action, row: Row | None, element: Value, refs: RefTable, index: int = 0) -> list[Call]:
    if row is not None and row.act and not _TAPPABLE & set(row.act):
        raise _invalid(f"{row.ref} cannot be tapped; it accepts {', '.join(row.act)}")
    repeat = {"repeat": str(action.repeat)} if action.repeat != 1 else {}
    position = {"index": str(index)} if index else {}
    return [Call("press_element", {"element": element} | repeat | position)]


def _type_calls(action: Action, row: Row | None, element: Value, refs: RefTable) -> list[Call]:
    if not action.text:
        raise _invalid("type needs the text to enter")
    # A camera reads text, not fields, so an OCR label may be the field's caption or placeholder.
    if row is not None and not row.ocr and "input" not in row.act:
        raise _invalid(f"{row.ref} is not a text field{_input_rows(row, refs.latest)}")
    calls = [Call("clear_element_text", {"element": element})] if action.clear_first else []
    return [*calls, Call("enter_text", {"element": element, "text": action.text})]


def _select_calls(action: Action, row: Row | None, element: Value, refs: RefTable) -> list[Call]:
    if not action.text.strip():
        raise _invalid("select needs the option to choose")
    return [Call("select_dropdown_option", {"element": element, "option": action.text})]


def _scroll_calls(action: Action, row: Row | None, element: Value, refs: RefTable) -> list[Call]:
    direction, until = action.direction, action.until.strip()
    if direction not in DIRECTIONS:
        raise _invalid(f"scroll needs a direction: {', '.join(DIRECTIONS)}")
    if not until:
        return [Call("scroll", {"direction": direction})]
    if direction in ("left", "right"):
        raise _invalid("until works with up/down only")
    scroll = {"element": until, "direction": direction, "timeout": str(action.timeout_s)}
    return [Call("scroll_until_element_appears", scroll)]


def _key_calls(action: Action, row: Row | None, element: Value, refs: RefTable) -> list[Call]:
    text = action.text.strip()
    if not text:
        raise _invalid("key needs a key: back, or a driver key such as 66")
    if REF_RE.match(text):
        raise _invalid(f'"{text}" is a ref, not a key; tap it with tap(target="{text}")')
    return [Call("go_back", {}) if text.lower() == "back" else Call("press_keycode", {"keycode": text})]


def _open_calls(action: Action, row: Row | None, element: Value, refs: RefTable) -> list[Call]:
    text = action.text.strip()
    return [Call("launch_app", {"app_identifier": text} if text else {})]


def _check_calls(action: Action, row: Row | None, element: Value, refs: RefTable) -> list[Call]:
    if not any(t.strip() for t in [*action.present, *action.absent]):
        raise _invalid(_NO_CHECK)
    return []


_CALLS: dict[str, Callable[[Action, Row | None, Value, RefTable], list[Call]]] = {
    "tap": _tap_calls, "type": _type_calls, "select": _select_calls, "scroll": _scroll_calls,
    "key": _key_calls, "open": _open_calls, "check": _check_calls,
}


def _shared_text_index(found: tuple[Row, Ladder] | None, verb: str) -> int:
    index = found[1].index if found else 0
    if index and verb != "tap":
        raise Fail("no_locator", f"{found[0].ref} shares its text with another row; only tap can pick it.")
    return index


def _check_target(verb: str, target: str) -> None:
    if not target:
        raise _invalid(f"{verb} needs a target")


def _refuse_position(verb: str, target: str, found: tuple[Row, Ladder] | None) -> None:
    if verb in _TARGETED and found is None and _POSITION_RE.fullmatch(target):
        raise _invalid(f'"{target}" is a position, not a target; pass a ref, the text on the screen, or an image file from project_path')


def prepare(action: Action, refs: RefTable, keywords: Keywords, elements: Mapping[str, Any] | None = None) -> Prepared:
    """Resolve the action's target and build its keyword calls; with ``elements``, each ``${name}`` must name one."""
    verb = action.verb
    if verb not in VERBS:
        raise _invalid(f'unknown action "{verb}"; use one of {", ".join(VERBS)}')
    if verb in _TARGETED:
        _check_target(verb, action.target.strip())
    _check_vars(action, elements)
    found = _target(refs, action.target) if verb in (*_TARGETED, "keyword") else None
    _refuse_position(verb, action.target.strip(), found)
    row = found[0] if found else None
    element: Value = list(found[1].act) if found else action.target.strip()
    targets = {"element": found} if found and verb in _TARGETED else {}
    index = _shared_text_index(found, verb)
    if verb == "keyword":
        call, targets = _keyword_call(action, refs, keywords, found)
        calls = [call]
    elif verb == "tap":
        calls = _tap_calls(action, row, element, refs, index)
    else:
        calls = _CALLS[verb](action, row, element, refs)
    _check_var_slots(calls)
    named = next((v for c in calls for n, v in c.params.items() if n in element_params(c.keyword)), None)
    tried: tuple[str, ...] = ()
    if verb != "scroll" and named:
        tried = tuple(named) if isinstance(named, list) else (named,)
    return Prepared(action, tuple(calls), targets, tried)


def attempt_key(p: Prepared) -> tuple[str, str, str] | None:
    """What makes two acting calls the same attempt; None when the rows cannot show its progress."""
    a, anchor = p.action, p.tried[0] if p.tried else ""
    if a.verb in ("key", "check"):
        return None
    if a.verb == "keyword":
        if is_read_only(a.keyword) or a.keyword in _UNGUARDED_KEYWORDS:
            return None
        return f"keyword:{a.keyword}", anchor, repr(sorted(p.calls[0].params.items()))
    return a.verb, anchor, f"{a.direction} {a.until}" if a.verb == "scroll" else a.text


def _write_csv(header: list[str], rows: list[list[str]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows([utils.escape_csv_value(str(v)) for v in row] for row in rows)
    return buffer.getvalue()


def _var(name: str) -> str:
    return "${" + name + "}"


def _title(keyword: str) -> str:
    return " ".join(word.capitalize() for word in keyword.split("_") if word)


def saved_as_secret(text: str, secrets: Collection[str], *, literal: bool = False) -> bool:
    """Keep whole references for replay. Only this session's values count, and only long ones inside other text."""
    if not literal and whole_var_name(text):
        return False
    if text.startswith(SENSITIVE_PREFIX) or text in secrets:
        return True
    return any(len(secret) >= LEARNED_SECRET_MIN_LENGTH and secret in text for secret in secrets)


def secret_params(
    keyword: str, values: Mapping[str, Value], secrets: Collection[str], reference: Callable[[str], str],
    escaped: Collection[str] = (),
) -> dict[str, str]:
    """Substitutions for a recorded call. A locator can coincide with an ordinary cookie value and must still work."""
    return {
        name: reference(str(value)) for name, value in values.items()
        if name != utils.STORE_AS and name not in element_params(keyword)
        and saved_as_secret(str(value), secrets, literal=name in escaped)
    }


@dataclass
class _RecordedCall:
    number: int
    keyword: str
    values: dict[str, str] = field(default_factory=dict)
    escaped: dict[str, str] = field(default_factory=dict)

    def literal(self, name: str, value: str, replay: str) -> None:
        # Match secrets against the original even when replay needs an extra dollar.
        self.values[name] = value
        if replay != value:
            self.escaped[name] = replay

    @property
    def replay(self) -> dict[str, str]:
        return {**self.values, **self.escaped}


def _sensitive_reference(name: str, secrets: Collection[str]) -> bool:
    """The rendered reference can match a token even when its bare name is safe."""
    return saved_as_secret(name, secrets) or saved_as_secret(_var(name), secrets, literal=True)


def _safe_aliases(taken: set[str], count: int, secrets: Collection[str]) -> Iterator[str]:
    """Bound the search even when every generated reference is sensitive."""
    limit = min(len(taken) + count, 16 ** (LEARNED_SECRET_MIN_LENGTH - 2) - 1)
    for i in range(1, limit + 1):
        name = f"v{i:x}"
        if name not in taken and not _sensitive_reference(name, secrets):
            yield name


def _replacement_note(name: str) -> str:
    return (
        f"replace {REDACTED} for {name} before running: "
        f"write it as @:value or set it with Read Data,{_var(name)},ENV:NAME"
    )


def _locator_secrets(secrets: Collection[str]) -> set[str]:
    """Match a secret as written and as the locator builders quote it for replay."""
    forms = set(secrets)
    for value in secrets:
        if len(value) >= LEARNED_SECRET_MIN_LENGTH:
            forms.add(css_id_value(value))
            forms.add(utils.xpath_concat_value(value))
    return forms


def _export_value(value: str, aliases: Mapping[str, str]) -> str:
    """Rename only real element references, leaving escaped literals alone."""
    def rename(ref: utils.VarRef) -> str:
        name = ref.name.strip()
        return _var(aliases[name] if not ref.escaped and name in aliases else ref.name)

    return substitute_vars(value, rename) if aliases else value


class Recorder:
    """Successful steps as CSV-runner rows by step number; ``elements`` keep real values and the CSV redacts secrets."""

    def __init__(self, keywords: Keywords, existing: Mapping[str, Sequence[str]] | None = None) -> None:
        self.keywords = keywords
        self.existing = {} if existing is None else existing
        self.elements: dict[str, list[str]] = {}
        self.secrets: set[str] = set()
        self._rows: list[_RecordedCall] = []
        self._notes: list[tuple[int, str]] = []

    @property
    def steps(self) -> list[tuple[str, list[str]]]:
        return [(r.keyword, runner_params(self.keywords.get(r.keyword), r.replay)) for r in self._rows]

    @property
    def notes(self) -> list[str]:
        return list(dict.fromkeys(note for _, note in self._notes)) + [_replacement_note(n) for n in sorted(self.secrets)]

    def _literal(self, value: str) -> str:
        """``value`` with each ``${name}`` that names no element escaped, so a replay types it as written."""
        known = {*self.existing, *self.elements}
        return substitute_vars(value, lambda ref: ("" if ref.name.strip() in known else "$") + "${" + ref.name + "}")

    def _element(self, n: int, row: Row, found: Ladder) -> str:
        for name, values in [*self.existing.items(), *self.elements.items()]:
            if values and values[0] == found.save[0] and name not in self.secrets:
                return name
        name = element_name(row, {*self.existing, *self.elements})
        self.elements[name] = list(found.save)
        numbers = re.findall(r"\d+", found.save[-1]) if utils.determine_element_type(found.save[-1]) == "Text" else []
        if numbers:
            self._notes.append((n, (
                f"{name} holds the number {' '.join(numbers)}: if it can change between runs, "
                "keep only the words around it, or assert it as data")))
        return name

    def add(self, n: int, p: Prepared, secret: bool = False, hint: str = "") -> None:
        """Record the calls of step ``n``, except diagnostic reads that store nothing; with ``secret``, the value they write goes into a secret element."""
        for call in p.calls:
            if call.keyword in DIAGNOSTIC_KEYWORDS and "store_as" not in call.params:
                continue
            row = _RecordedCall(n, call.keyword)
            for name, value in call.params.items():
                if name in p.targets:
                    row.values[name] = _var(self._element(n, *p.targets[name]))
                elif secret and name == VALUE_PARAMS.get(call.keyword):
                    held = secret_element(self.elements, self.secrets, hint, value, self.existing)
                    row.values[name] = _var(held)
                else:
                    row.literal(name, value, self._literal(value))
            self._rows.append(row)

    def add_check(self, n: int, present: Sequence[str], absent: Sequence[str], snap: Snapshot) -> None:
        """Record a passed check as ``assert_presence``; what has no keyword form becomes a note."""
        items, notes = recordable_present(present, snap)
        if absent:
            notes.append("absent checks are not recordable as keywords")
        self._notes += [(n, note) for note in notes]
        if items:
            values = {"elements": self._literal("|".join(items)), "rule": "all"}
            self._rows.append(_RecordedCall(n, "assert_presence", values))

    def keep(self, numbers: Collection[int]) -> None:
        """Keep only the rows of steps ``numbers`` and the elements they still use."""
        self._rows = [r for r in self._rows if r.number in numbers]
        self._notes = [note for note in self._notes if note[0] in numbers]
        used = {ref.name.strip() for r in self._rows for token in r.replay.values() for ref in var_refs(token)}
        self.elements = {name: values for name, values in self.elements.items() if name in used}
        self.secrets &= used

    def csv(self, secrets: Collection[str] = ()) -> tuple[str, str]:
        return self.export(secrets)[:2]

    def export(self, secrets: Collection[str]) -> tuple[str, str, list[str]]:
        """Apply secrets learned even after a step ran, without changing the elements a running session can use."""
        exported = self.elements.copy()
        held = self.secrets.copy()

        def reference(value: str) -> str:
            return _var(secret_element(exported, held, "", value, self.existing))

        rows = []
        for row in self._rows:
            moved = secret_params(row.keyword, row.values, secrets, reference, row.escaped)
            rows.append((row.keyword, {**row.replay, **moved}))

        elements, aliases, notes = self._export_elements(exported, held, secrets)
        if exported and not elements:
            return "", "", notes
        modules = []
        for keyword, params in rows:
            values = {key: _export_value(v, aliases) for key, v in params.items()}
            modules.append(["recorded", _title(keyword), *runner_params(self.keywords.get(keyword), values)])
        id_width = max([1, *(len(r) - 1 for r in elements)])
        param_width = max([2, *(len(r) - 2 for r in modules)])
        return (
            _write_csv(["module_name", "module_step", *(f"param_{i}" for i in range(1, param_width + 1))], modules),
            _write_csv(["Element_Name", "Element_ID", *(f"Element_ID_{i}" for i in range(2, id_width + 1))], elements),
            notes,
        )

    def _export_elements(
        self, exported: dict[str, list[str]], held: set[str], secrets: Collection[str],
    ) -> tuple[list[list[str]], dict[str, str], list[str]]:
        # A generated name can contain the label of the very locator we are hiding.
        taken = {*self.existing, *exported, *secrets}
        names = _safe_aliases(taken, len(exported), secrets)
        locator_secrets = _locator_secrets(secrets)
        notes = trajectory.masked(list(dict.fromkeys(note for _, note in self._notes)), secrets)
        elements = []
        aliases = {}
        for name, values in exported.items():
            safe = [] if name in held else [v for v in values if not saved_as_secret(v, locator_secrets, literal=True)]
            if _sensitive_reference(name, secrets) or (name not in held and not safe):
                alias = next(names, None)
                if alias is None:
                    return [], {}, ["Recording withheld because no safe element name was available."]
                aliases[name] = alias
            shown = aliases.get(name, name)
            elements.append([shown, *(safe or [REDACTED])])
            if name in held:
                notes.append(_replacement_note(shown))
            elif not safe:
                notes.append(f"Replace the redacted locator for {shown} before running.")
            elif len(safe) < len(values):
                notes.append(f"Check the remaining locators for {shown} before running. A sensitive locator was removed.")
        return elements, aliases, notes


Field = tuple[Row | None, Snapshot | None, tuple[str, ...]]


class Focus:
    """Where a value typed without an element goes: the field the last step tapped or typed into, else unknown."""

    def __init__(self) -> None:
        self.field: Field | None = None

    def into(self, named: Field | None, screen: Callable[[], Snapshot | None]) -> Field:
        """The field a step's value goes into, the focused one judged on ``screen``; unknown stands for every field."""
        if named:
            return named
        row, _, raws = self.field or (None, None, ("",))
        return row, screen(), raws

    def moved(self, keyword: str, named: Field | None) -> None:
        """After a step ran: the field it tapped or typed into, kept by typing without one, else unknown."""
        if named and keyword in _FOCUSING:
            self.field = named
        elif keyword not in TYPED_VALUE_PARAMS:
            self.field = None


def typed_secret(field: Field, value: str, elements: Collection[str] = ()) -> bool:
    """True when ``value`` goes into a secret field and is not a ``${name}`` the caller fills from ``elements``."""
    if not value or whole_var_name(value) in elements:
        return False
    return any(is_secret(field[0], field[1], raw) for raw in field[2])


def mask_typed_secret(value: str) -> None:
    """Mask ``value`` before the keyword that types it can log it."""
    # A token already masked by its session should not become a secret of every other session.
    if value not in session_secrets():
        register_config_secret("secret", value)


def secret_hint(field: Field) -> str:
    """The word of ``field`` that names it as secret, used to name the element that holds its value."""
    row = field[0]
    words = (row.name, row.label, row.rid.rsplit("/", 1)[-1], row.hint) if row is not None else ()
    names = (raw for raw in field[2] if not _is_locator(raw))
    return next((word for word in (*words, *names) if is_secret_name(word)), "")


def _loading(snap: Snapshot) -> bool:
    return all(r.cls in _SHELL_CLASSES for r in snap.all_rows)


class AgentSession:
    """One agent's screen, steps and recording; ``read`` and ``run`` reach the driver and every raise is a Fail."""

    def __init__(
        self, read: Read, run: Run, keywords: Keywords, elements: Mapping[str, Sequence[str]] | None = None,
        loop_limit: int | None = None, protected_elements: Collection[str] | None = None,
    ) -> None:
        self.read, self.run, self.keywords, self.elements = read, run, keywords, elements
        initial = elements if protected_elements is None else protected_elements
        self._initial_elements: frozenset[str] = frozenset(initial or ())
        self.loop_limit = loop_limit
        self.refs = RefTable()
        self.steps: list[Step] = []
        self.recorder = Recorder(keywords, elements)
        self._fresh = 0
        self._focus = Focus()

    async def _read(self, max_rows: int = 80, query: str = "", png: bytes | None = None) -> Snapshot | None:
        if self.refs.latest is None:
            self._focus = Focus()  # a keyword run outside this session cleared the screen and may have moved focus
        elements = await self._elements(png)
        return None if elements is None else self.refs.snapshot(elements, max_rows=max_rows, query=query)

    async def _elements(self, png: bytes | None = None) -> list[dict] | None:
        try:
            return await self.read(png)
        except OpticsError as exc:
            raise as_fail(exc) from exc

    async def _moved(self, targets: Iterable[tuple[Row, Ladder]]) -> bool:
        """True, with a new read as the last screen, when a row that no locator names is no longer where its locators look."""
        placed = [row.ref for row, _ in targets if self.refs.found_by_place(row.ref)]
        if not placed:
            return False
        elements = await self._elements()
        if elements is None:
            raise Fail("other", UNREADABLE)
        # A page that only shifted keeps its rows at their locators, so the refs of the caller stay as they are.
        now = RefTable()
        now.snapshot(elements)
        if all(self.refs.same_place(ref, now) for ref in placed):
            return False
        self.refs.snapshot(elements)
        return True

    async def _after(self, p: Prepared, typed: str, error: Fail | None, before: Snapshot | None) -> Snapshot | None:
        """The screen an action left: one read after an error, a typing or a read that changed nothing, else settled."""
        if error is not None:
            return await self._read(ERROR_ROWS)
        if typed:
            return await self._read()
        digest = before.digest if before else ""
        if not _waits_for_change(p):
            snap = await self._read()
            if snap is None or snap.digest == digest:
                return snap
        return await self._settle(digest)

    async def _settle(self, digest: str) -> Snapshot | None:
        """Read until the screen differs from ``digest`` and two reads in a row agree, then past any loading."""
        snap = await self._read()
        for _ in range(_SETTLE_READS):
            if snap is None:
                return None
            await asyncio.sleep(_SETTLE_PAUSE_S)
            last, snap = snap, await self._read()
            if _stable(last, snap, digest):
                break
        return await self._past_loading(snap)

    async def _past_loading(self, snap: Snapshot | None) -> Snapshot | None:
        """Read an empty screen, a page still loading after a redirect or sign-in hop, until it has rows."""
        deadline = time.monotonic() + _LOADING_WAIT_S
        while snap is not None and _loading(snap) and time.monotonic() < deadline:
            await asyncio.sleep(_SETTLE_PAUSE_S)
            snap = await self._read()
        return snap

    async def _run(
        self, keyword: str, params: dict[str, Value], tried: Sequence[str],
    ) -> tuple[Any, str | None, Fail | None]:
        """Run one keyword: its result, winning strategy and failure; a lost session raises at once."""
        try:
            result, strategy = await self.run(keyword, params)
        except Exception as exc:
            error = as_fail(exc, keyword, tried)
            if error.kind in _FATAL_KINDS:
                raise error from exc
            return None, None, error
        return result, strategy, None

    async def observe(
        self, query: str = "", max_rows: int = 80, png: bytes | None = None, wait_loading: bool = False,
    ) -> Snapshot:
        snap = await self._read(max_rows, query, png)
        if wait_loading:
            snap = await self._past_loading(snap)
        if snap is None:
            raise Fail("other", UNREADABLE)
        self._fresh = len(self.steps)
        return snap

    async def _prepared(self, action: Action, known: Collection[str] | None) -> tuple[Snapshot | None, Prepared]:
        """The screen that the caller saw, and ``action`` prepared on the screen that its rows are on now."""
        read_now = self.refs.latest is None
        before = await self._read() if read_now else self.refs.latest
        p = prepare(action, self.refs, self.keywords, known)
        if not read_now and await self._moved(p.targets.values()):
            # A moved ref is stale on the new screen, or has its new locators there.
            p = prepare(action, self.refs, self.keywords, known)
        return before, p

    async def expand_refs(self, keyword: str, params: Mapping[str, Value]) -> dict[str, Value]:
        """``params`` of a keyword called by its own name, each ref as its locator; a held ``${name}`` keeps to its slots."""
        expanded, targets = _expand(keyword, params, self.refs)
        if await self._moved(targets.values()):
            expanded = _expand(keyword, params, self.refs)[0]
        rest, kept = _without_store_as(expanded)
        _check_store_as(kept, self._initial_elements)
        _check_var_slots([Call(keyword, rest)], self.recorder.existing)
        return expanded

    def repeats(self, key: tuple[str, str, str] | None) -> int:
        """How many earlier steps made the same attempt and left the screen unchanged."""
        return sum(1 for s in self.steps if key is not None and s.key == key and s.ok and s.unchanged)

    def trailing(self, pred: Callable[[Step], bool], since: int = 0) -> int:
        steps = self.steps[since:]
        return next((i for i, step in enumerate(reversed(steps)) if not pred(step)), len(steps))

    def _guard_loop(self, p: Prepared) -> tuple[str, str, str] | None:
        """The step's attempt key; raises ``loop`` when the same attempt ran too often without progress."""
        key = attempt_key(p)
        if key is not None and self.loop_limit:
            runs = self.trailing(lambda s: s.key == key and not s.progress, self._fresh)
            if runs >= self.loop_limit:
                raise Fail("loop", f"ran {runs} times in a row without progress; not run again.")
        return key

    def _element_values(self, name: str) -> Sequence[str] | None:
        """Values for ``name`` from the session's named elements, then this run's recorded ones."""
        for store in (self.elements, self.recorder.elements, self.recorder.existing):
            if store and (values := store.get(name)):
                return values
        return None

    def _resolved_params(self, call: Call) -> dict[str, Value]:
        """Resolve a whole-parameter ``${name}`` in a VALUE_PARAMS write slot before the keyword runs."""
        slot = VALUE_PARAMS.get(call.keyword, "")
        params = dict(call.params)
        raw = params.get(slot)
        if not slot or not isinstance(raw, str):
            return params
        name = whole_var_name(raw)
        if name is None:
            return params
        values = self._element_values(name)
        if values is None:
            known = sorted({**(self.elements or {}), **self.recorder.elements, **self.recorder.existing})
            raise _invalid(f"${{{name}}} is not a named element; named elements: {', '.join(known) or 'none'}")
        params[slot] = values[0]
        return params

    async def _run_calls(self, p: Prepared) -> tuple[Any, str | None, Fail | None, list[Call]]:
        """Run each call with VALUE_PARAMS ``${name}`` resolved; return the calls that ran, the failing one included.

        A lost session is returned like any other error, so ``act`` can record its step before it raises.
        """
        result, strategy, error = None, None, None
        resolved: list[Call] = []
        for call in p.calls:
            try:
                params = self._resolved_params(call)
            except Fail as unresolved:
                return None, None, unresolved, resolved
            resolved.append(Call(call.keyword, params))
            try:
                result, won, error = await self._run(call.keyword, params, p.tried)
            except Fail as lost:
                return result, strategy, lost, resolved
            if error is not None:
                break
            strategy = won or strategy
        return result, strategy, error, resolved

    async def _poll(
        self, judge: Callable[[Snapshot], Sequence[Check]], deadline: float, snap: Snapshot | None = None,
    ) -> tuple[Snapshot | None, list[Check]]:
        """Read until every check ``judge`` gives is met or ``deadline`` passes, starting from ``snap`` when given."""
        if snap is None:
            snap = await self._read()
        checks = list(judge(snap)) if snap is not None else []
        while not (snap is not None and all(c.met for c in checks)) and (left := deadline - time.monotonic()) > 0:
            await asyncio.sleep(min(_POLL_S, left))
            snap = await self._read()
            checks = list(judge(snap)) if snap is not None else []
        return snap, checks

    async def act(self, action: Action) -> Step:
        """Prepare, guard, run, settle, judge and record one action; a failed keyword is a step, not a raise.

        A lost session still raises, after its step is recorded, so a trajectory keeps the action that lost it.
        """
        # A name this run recorded, such as a marked clipboard value, is as valid as a session one.
        known = None if self.elements is None else self._known_element_names()
        before, p = await self._prepared(action, known)
        screen = self.refs.latest
        for call in p.calls:
            _check_store_as(_without_store_as(call.params)[1], self._initial_elements)
        key = self._guard_loop(p)
        named = None
        if p.tried:
            named = (p.row, screen, ("",) if p.row else p.tried)
        into = self._focus.into(named, lambda: screen)
        secret = self._mask_if_secret(p, into)
        with trajectory.collecting_heals() as heals:
            result, strategy, error, resolved = await self._run_calls(p)
        typed = _value(resolved, TYPED_VALUE_PARAMS) if resolved else _value(p.calls, TYPED_VALUE_PARAMS)
        ok = error is None

        def judge(snap: Snapshot | None) -> Verdict:
            return verify(ok, before, snap, action.present, action.absent, typed=typed, strategy=strategy, exact=p.exact)

        def recorded(after: Snapshot | None, verdict: Verdict, error: Fail | None) -> Step:
            step = Step(action, ok, verdict, before, after, p, result, strategy, error, key, typed, secret,
                        heals=tuple(heals), calls_run=len(resolved))
            self.steps.append(step)
            return step

        if error is not None and error.kind in _FATAL_KINDS:
            recorded(None, judge(None), error)
            raise error
        try:
            after, verdict, error = await self._judged(action, p, typed, error, before, judge)
        except Fail as lost:
            recorded(None, judge(None), lost)
            raise
        step = recorded(after, verdict, error)
        if ok:
            self._focus.moved(p.calls[-1].keyword if p.calls else "", named)
            self.recorder.add(len(self.steps), p, secret, secret_hint(into))
        return step

    async def _judged(
        self, action: Action, p: Prepared, typed: str, error: Fail | None, before: Snapshot | None,
        judge: Callable[[Snapshot | None], Verdict],
    ) -> tuple[Snapshot | None, Verdict, Fail | None]:
        """The screen the action left and its verdict; an unreadable screen keeps the step, unverified, with the reason."""
        try:
            after = await self._after(p, typed, error, before)
            verdict = judge(after)
            if error is None and _awaits_expectation(action, after, verdict):
                after, _ = await self._poll(lambda snap: judge(snap).checks, time.monotonic() + EXPECT_WAIT_S, after)
                verdict = judge(after)
        except Fail as unread:
            if unread.kind in _FATAL_KINDS:
                raise
            return None, judge(None), error or unread
        return after, verdict, error

    def _known_element_names(self) -> set[str]:
        return {*(self.elements or ()), *self.recorder.elements, *self.recorder.existing}

    def _mask_if_secret(self, p: Prepared, into: Field) -> bool:
        """Whether the value ``p`` writes is a new secret to record; if so, mask it.

        A whole ``${name}`` that already names an element keeps that reference in the
        recording. Its resolved payload is still masked in logs when secret.
        A value that goes into no field (the clipboard, Speak, tones) is secret only when marked ``@:`` or already registered.
        Typed text and assert_text still use the focused/target field for secrecy.
        """
        typed = _value(p.calls, TYPED_VALUE_PARAMS)
        written = typed or _value(p.calls, VALUE_PARAMS)
        if not written:
            return False
        known = self._known_element_names()
        fieldless = not typed and not p.tried
        name = whole_var_name(written)
        if name and name in known:
            payload = (self._element_values(name) or [written])[0]
            if name in self.recorder.secrets or is_secret_value(payload) or (
                not fieldless and typed_secret(into, payload, known)
            ):
                mask_typed_secret(utils.strip_sensitive_prefix(payload))
            return False
        if fieldless:
            secret = is_secret_value(written)
        else:
            secret = typed_secret(into, written, known) or is_secret_value(written)
        if secret:
            mask_typed_secret(utils.strip_sensitive_prefix(written))
        return secret

    async def _look(self, locators: list[str], deadline: float) -> list[Check]:
        """One presence look per locator, each within what is left of ``deadline``."""
        checks = []
        for item in locators:
            remaining = str(max(1, math.ceil(deadline - time.monotonic())))
            look = {"elements": item, "timeout": remaining, "rule": "any", "fail": "False"}
            found, _, _ = await self._run("assert_presence", look, (item,))
            checks.append(Check(item, "present", bool(found)))
        return checks

    async def check(
        self, present: Sequence[str], absent: Sequence[str] = (), timeout_s: float = 5, record: bool = True,
    ) -> Step:
        """Poll texts and refs until all are met or ``timeout_s`` passes, then give each locator one look."""
        present = [p.strip() for p in present if p.strip()]
        absent = [a.strip() for a in absent if a.strip()]
        if not present and not absent:
            raise _invalid(_NO_CHECK)
        bad = next((a for a in absent if _is_locator(a)), None)
        if bad:
            raise _invalid(f'absent "{bad}" is a locator; use visible text or a ref')
        texts = [p.removeprefix("text=") for p in present if not _is_locator(p)]
        deadline = time.monotonic() + timeout_s
        last = self.refs.latest
        snap, checks = await self._poll(lambda s: verify(True, last, s, texts, absent).checks, deadline)
        if snap is None:
            raise Fail("other", UNREADABLE)
        checks += await self._look(list(filter(_is_locator, present)), deadline)
        passed = all(c.met for c in checks)
        verdict = Verdict("pass" if passed else "fail", tuple(checks), (), None, False)
        step = Step(Action("check", present=tuple(present), absent=tuple(absent)), passed, verdict, after=snap)
        if record:
            if passed:
                self.recorder.add_check(len(self.steps) + 1, present, absent, snap)
            self.steps.append(step)
        self._fresh = len(self.steps)
        return step
