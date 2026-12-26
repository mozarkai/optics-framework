"""What a step does about a popup on screen: match it to a rule, act, confirm it is gone, and say what happened.

The guard is built from plain callables, so it runs against fake screens with no device.
"""
import re
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

from pydantic import BaseModel

from optics_framework.common import keyword_outcome, test_context
from optics_framework.common.decision_model import NONE, POPUP_HANDLING, Decider, Decision
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import PopupAction, PopupDetect, PopupRule
from optics_framework.common.popup_decision import way_out
from optics_framework.common.popup_screen import PopupScreen, WayOut

GONE_TIMEOUT = 5.0
GONE_POLL = 0.5
# The same popup may come up in every test case, so what a model decides is held by the limit per step alone; this one stops a runaway.
DECIDED_PER_RUN = 1000
_NUMBER = re.compile(r"\d+")


class Verdict(str, Enum):
    HANDLED = "handled"
    STOP = "stopped"
    LIMIT = "limit"
    UNKNOWN_POPUP = "unknown"
    NONE = "none"


COUNTED = (Verdict.HANDLED, Verdict.LIMIT, Verdict.STOP)
STOPS = (Code.E0206, Code.E0407, Code.E0408)


@dataclass
class Outcome:
    verdict: Verdict
    code: Optional[Code] = None
    stop_run: bool = False
    message: str = ""
    cause: Optional[BaseException] = None

    def error(self) -> OpticsError:
        return OpticsError(self.code or Code.E0408, message=self.message, details={"stop_run": self.stop_run}, cause=self.cause)


NO_POPUP = Outcome(Verdict.NONE)
CLOSED_ITSELF = "nothing: the popup went away by itself"


def describe(action: PopupAction) -> str:
    return f"{action.type} {action.target or ''}".strip()


@dataclass(frozen=True)
class Choice:
    """What the decision model chose, and how that control is on the screen now; None once it is not there."""
    decision: Decision
    label: str
    way: Optional[WayOut]


class ModuleUnavailable(Exception):
    """A rule names a module the session cannot run: a setup error, not a popup that stayed."""


@dataclass
class PopupIO:
    """What the guard needs from the device and the output folder."""
    read_source: Callable[[], Optional[str]]
    screen_of: Callable[[Optional[str]], PopupScreen]
    tap: Callable[[str], bool]
    tap_at: Callable[[int, int], None]
    back: Callable[[], None]
    alert: Callable[[str], None]
    run_module: Callable[[str], None]
    read_alert: Callable[[], Optional[Tuple[str, List[str]]]]
    screenshot: Callable[[], Any]
    save_image: Callable[[Any, str], Optional[str]]
    save_text: Callable[[str, str], Optional[str]]
    key: Optional[Callable[[str], None]] = None


class PopupEvent(BaseModel):
    """One inspection for a popup: what the runner, the report and App Studio read."""
    type: str = "popup"
    keyword: Optional[str] = None
    element: Optional[str] = None
    platform: Optional[str] = None
    app_id: Optional[str] = None
    check: str
    rule: Optional[str] = None
    matched: List[str] = []
    popup_kind: Optional[str] = None
    popup_text: Optional[str] = None
    popup_title: Optional[str] = None
    verdict: str
    timestamp: str
    action: str = ""
    popup_gone: Optional[bool] = None
    dismissed_in_ms: Optional[int] = None
    step_count: int = 0
    run_count: int = 0
    screenshots: List[str] = []
    page_source: Optional[str] = None
    code: Optional[str] = None
    stop_run: bool = False
    decided_by: Optional[str] = None  # the decision model that chose what to do, when no rule matched
    reason: Optional[str] = None


@dataclass
class Evidence:
    """What a popup inspection saw and did, beyond which rule matched."""
    step_count: int = 0
    run_count: int = 0
    action: str = ""
    images: Sequence[Optional[str]] = ()
    source: bool = False
    gone_ms: Optional[int] = None
    gone: Optional[bool] = None
    text: Optional[str] = None
    decision: Optional[Decision] = None


@dataclass
class PopupRun:
    """The popups of one run. The runner owns it, publishes its events and prints its summary at the end."""
    id: str = field(default_factory=lambda: uuid4().hex[:8])
    counts: Dict[str, Counter] = field(default_factory=dict)
    attempts: Counter = field(default_factory=Counter)
    unknown: List[dict] = field(default_factory=list)
    events: List[dict] = field(default_factory=list)
    stop: Optional[str] = None
    inspections: int = 0

    def count(self, rule: str, verdict: Verdict = Verdict.HANDLED) -> int:
        return self.counts.get(rule, Counter())[verdict.value]

    def drain(self) -> List[dict]:
        events, self.events = self.events, []
        return events

    def summary_lines(self) -> List[str]:
        lines = [
            f"Popup '{name}': " + ", ".join(f"{v.value} {c[v.value]}" for v in COUNTED)
            for name, c in self.counts.items()
        ]
        lines += [f"Unknown popup: {u['popup_text']!r} at {u['keyword']} {u['element']}" for u in self.unknown]
        return lines


class PopupGuard:
    def __init__(
        self,
        rules: Callable[[], Sequence[PopupRule]],
        io: PopupIO,
        run: Callable[[], PopupRun],
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        decider: Optional[Decider] = None,
    ):
        self._rules, self._io, self._run = rules, io, run
        self._decider = decider if decider is not None and decider.configured(POPUP_HANDLING) else None
        self._sleep, self._clock, self._now = sleep, clock, now
        self._step: dict = {}
        self._step_counts: Counter = Counter()
        self._no_popup: List[PopupScreen] = []  # the screens of this step on which the model saw no popup
        self._screen: Optional[PopupScreen] = None
        self._running: set[str] = set()

    @property
    def active(self) -> bool:
        return self._decider is not None or bool(list(self._rules()))

    def begin_step(self, keyword: str, element: Any) -> None:
        self._step = {"keyword": keyword, "element": str(element)}
        self._step_counts = Counter()
        self._no_popup = []
        self._screen = None

    def before_step(self) -> Outcome:
        """Try the rules that opt in to the check before each step. One page-source read, none without such a rule."""
        rules = [r for r in self._rules() if r.check == "before_every_step"]
        return self._inspect(rules, "before_every_step") if rules else NO_POPUP

    def on_failure(self, waiting: bool = False) -> Outcome:
        """Try every rule after the lookup failed, or while it still ``waiting``. The page source is read again, because
        a popup may have come up during the lookup. While it waits, a screen no rule matches is left to the check after
        the wait, with no event: a dialog with no rule may be what the look waits for. After the wait, the session's
        decision model, when it has one, decides about that screen."""
        rules = list(self._rules())
        if waiting and not rules:
            return NO_POPUP
        self._screen = None
        return self._inspect(rules, "on_failure", may_be_unknown=not waiting, quiet=waiting)

    def _read(self) -> PopupScreen:
        if self._screen is None:
            try:
                source = self._io.read_source()
            except Exception as e:  # noqa: BLE001 - a failed read must not replace the step's own error
                internal_logger.debug("Popup guard: page source unavailable: %s", e)
                source = None
            screen = self._io.screen_of(source)
            try:
                alert = self._io.read_alert() if screen.alerts_outside_source else None
                if alert:
                    screen.add_alert(*alert)
            except Exception as e:  # noqa: BLE001 - a driver may not offer the read
                internal_logger.debug("Popup guard: no system alert read: %s", e)
            self._screen = screen
        return self._screen

    def _inspect(self, rules: List[PopupRule], check: str, may_be_unknown: bool = False, quiet: bool = False) -> Outcome:
        screen = self._read()
        rule, matched, being_dismissed = self._matching(rules, screen)
        if rule is not None:
            return self._handle(rule, screen, check, matched)
        if may_be_unknown and not being_dismissed:
            return self._without_rule(rules, screen, check)
        if not quiet:
            self._event(check, Verdict.NONE.value, screen=screen)
        return NO_POPUP

    def _matching(self, rules: List[PopupRule], screen: PopupScreen) -> Tuple[Optional[PopupRule], List[str], bool]:
        """The first rule that matches and is not at work, what matched, and whether one that is at work matches."""
        being_dismissed = False
        for rule in rules:
            matched = screen.matches(rule.detect)
            if matched is None:
                internal_logger.debug("Popup guard: rule '%s' did not match the screen (%s)", rule.name, screen.missed)
            elif rule.name in self._running:
                being_dismissed = True
            else:
                return rule, matched, being_dismissed
        return None, [], being_dismissed

    def _without_rule(self, rules: List[PopupRule], screen: PopupScreen, check: str) -> Outcome:
        """The decision model's choice about a screen no rule matches; without one, a declared dialog stops the step."""
        # The model is not asked again in this step, except about a dialog that it has not seen.
        if self._no_popup and (not screen.has_dialog() or any(self._same_dialog(screen, seen) for seen in self._no_popup)):
            return NO_POPUP
        decision, chosen, now = None, None, screen
        if self._decider is not None:
            decision, chosen = way_out(self._decider, screen, self._step)
            # The model took its time: whatever it said, a rule may match by now, and the control's place may hold something else.
            self._screen = None
            now = self._read()
            rule, matched, _ = self._matching(rules, now)
            if rule is not None:
                return self._handle(rule, now, check, matched)
            if decision is not None and chosen is not None:
                return self._chosen(decision, chosen, screen, now, check)
        if decision is None:
            if now.has_dialog():
                return self._unknown(now, check)
            self._event(check, Verdict.NONE.value, screen=now)
            return NO_POPUP
        if decision.choice != NONE:
            return self._unknown(screen, check, decision)
        self._event(check, Verdict.NONE.value, screen=screen, decision=decision)
        self._no_popup.append(screen)
        return self._without_rule(rules, now, check)

    def _chosen(self, decision: Decision, chosen: WayOut, screen: PopupScreen, now: PopupScreen, check: str) -> Outcome:
        """Use what the model chose on ``screen``, as it is on the screen ``now``."""
        # On another dialog, or on the page behind one that closed, the same label is another control.
        ways = now.ways_out() if self._same_dialog(now, screen) else []
        choice = Choice(decision, chosen.label, next((way for way in ways if way.label == chosen.label), None))
        return self._handle(self._decided_rule(choice, chosen, screen), now if choice.way else screen, check, [], choice)

    @staticmethod
    def _same_dialog(now: PopupScreen, before: PopupScreen) -> bool:
        """Whether the dialog is the one the model saw, or there is still none. A countdown in its title does not make it another."""
        if not (now.has_dialog() and before.has_dialog()):
            return now.has_dialog() == before.has_dialog()
        return _NUMBER.sub("", now.popup_title()) == _NUMBER.sub("", before.popup_title())

    @staticmethod
    def _decided_rule(choice: Choice, chosen: WayOut, screen: PopupScreen) -> PopupRule:
        """The model's choice as a rule for this one screen."""
        return PopupRule(
            name=f"{choice.label} ({choice.decision.model})", action=(choice.way or chosen).action,
            detect=PopupDetect(text_contains=screen.texts()[:1]), max_per_run=DECIDED_PER_RUN,
        )

    def _handle(
        self, rule: PopupRule, screen: PopupScreen, check: str, matched: List[str], choice: Optional[Choice] = None
    ) -> Outcome:
        run = self._run()
        # A model that is wrong picks another control on each screen, so all it does in a step counts together.
        counted, decision = (rule.name, None) if choice is None else (None, choice.decision)
        step_n, run_n = self._step_counts[counted] + 1, run.attempts[rule.name] + 1
        end = partial(self._end, screen=screen, check=check, rule=rule, matched=matched)
        before = self._save(self._io.screenshot(), "before")
        seen = Evidence(step_count=step_n, run_count=run_n, images=[before], decision=decision)
        if rule.sensitive or rule.action.type == "none":
            ends = rule.sensitive or rule.then == "stop_run"
            return end(
                Verdict.STOP, Code.E0408, f"Popup '{rule.name}' ended the {'run' if ends else 'step'}; nothing was pressed",
                stop_run=ends, evidence=replace(seen, source=True),
            )
        if step_n > rule.max_per_step or run_n > rule.max_per_run:
            return end(
                Verdict.STOP, Code.E0407,
                f"Popup '{rule.name}' came back too often (step {step_n - 1}/{rule.max_per_step}, "
                f"run {run_n - 1}/{rule.max_per_run})",
                evidence=replace(seen, step_count=step_n - 1, run_count=run_n - 1),
            )
        self._step_counts[counted] = step_n
        run.attempts[rule.name] += 1
        started = self._clock()
        try:
            acted, described, dismissed = self._acted(rule, screen, choice)
        except ModuleUnavailable as e:
            return end(
                Verdict.STOP, Code.E0601, f"Popup '{rule.name}' runs a module this session does not have",
                evidence=replace(seen, action=describe(rule.action), source=True), cause=e.__cause__,
            )
        self._screen = None
        stop = rule.then == "stop_run"
        seen = replace(seen, action=described)
        if not acted or not self._gone(dismissed):
            return end(
                Verdict.STOP, Code.E0408, f"Popup '{rule.name}' is still on screen after '{described}'", stop_run=stop,
                evidence=replace(seen, images=[before, self._save(self._io.screenshot(), "after")], source=True, gone=False),
            )
        seen = replace(
            seen, images=[before, self._save(self._io.screenshot(), "after")],
            gone_ms=int((self._clock() - started) * 1000), gone=True,
        )
        if rule.then == "retry_step":
            return end(Verdict.HANDLED, None, "", evidence=seen)
        return end(
            Verdict.STOP, Code.E0408, f"Popup '{rule.name}' was dismissed and then ended the {'run' if stop else 'step'}",
            stop_run=stop, evidence=seen,
        )

    def _acted(
        self, rule: PopupRule, screen: PopupScreen, choice: Optional[Choice]
    ) -> Tuple[bool, str, Callable[[PopupScreen], bool]]:
        """Whether the action was done, how it reads, and what tells that the popup is gone."""
        if choice is None:
            dismissed = partial(self._dismissed, rule=rule, before_page=screen.chained_page_id())
            did = self._act(rule, screen)
            return did is not None, did or describe(rule.action), dismissed
        moved_on = partial(self._moved_on, before=screen, label=choice.label)
        if choice.way is None:
            return True, CLOSED_ITSELF, moved_on
        return self._act(rule, screen) is not None, choice.label, moved_on

    def _act(self, rule: PopupRule, screen: PopupScreen) -> Optional[str]:
        """What the rule did, or None when it did nothing that can dismiss the popup."""
        action = rule.action
        if action.type == "module":
            return self._run_module(rule)
        if action.type == "tap":
            return next((f"tap {t}" for t in (action.target, action.fallback) if t and self._tapped(screen, t, rule)), None)
        try:
            if action.type == "back":
                self._io.back()
            elif action.type == "alert":
                self._io.alert(action.target or "")
            elif action.type == "key":
                if self._io.key is None:
                    return None
                self._io.key(action.target or "")
            else:
                return None
        except Exception as e:  # noqa: BLE001 - an action that fails leaves the popup up and the caller reports that
            internal_logger.info("Popup guard: '%s' action failed: %s", rule.name, e)
            return None
        return describe(rule.action)

    def _run_module(self, rule: PopupRule) -> Optional[str]:
        """Run the rule's module with popup handling still on, so a popup inside it is handled too. Its steps start their
        own step counts, so the popup's own are put back afterwards. While it runs, the rule leaves its own popup alone,
        so a step of the module is not stopped by the popup the module is there to dismiss, and the rule cannot start itself."""
        step, counts, no_popup = self._step, self._step_counts, self._no_popup
        self._running.add(rule.name)
        working = test_context.popup_working.set(True)
        try:
            with keyword_outcome.apart():
                self._io.run_module(rule.action.target or "")
        except Exception as e:  # noqa: BLE001 - a module that fails leaves the popup up and the caller reports that
            if getattr(e, "code", None) == Code.E0601:
                raise ModuleUnavailable from e
            internal_logger.info("Popup guard: '%s' module failed: %s", rule.name, e)
            return None
        finally:
            test_context.popup_working.reset(working)
            self._running.discard(rule.name)
            self._step, self._step_counts, self._no_popup, self._screen = step, counts, no_popup, None
        return describe(rule.action)

    def _tapped(self, screen: PopupScreen, target: str, rule: PopupRule) -> bool:
        try:
            return self._tap(screen, target)
        except Exception as e:  # noqa: BLE001 - a tap that fails leaves the popup up and the fallback may still dismiss it
            internal_logger.info("Popup guard: '%s' tap on '%s' failed: %s", rule.name, target, e)
            return False

    def _tap(self, screen: PopupScreen, target: str) -> bool:
        """Tap where the page source already says ``target`` is; only if it does not, ask the locate ladder (OCR, image)."""
        point = screen.point_of(target)
        if point is None:
            return self._io.tap(target)
        self._io.tap_at(*point)
        return True

    def _gone(self, dismissed: Callable[[PopupScreen], bool]) -> bool:
        """True once a readable screen is ``dismissed``."""
        deadline = self._clock() + GONE_TIMEOUT
        while True:
            self._screen = None
            screen = self._read()
            if screen.readable and dismissed(screen):
                self._screen = None
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(GONE_POLL)

    @staticmethod
    def _dismissed(screen: PopupScreen, rule: PopupRule, before_page: Optional[str]) -> bool:
        """Whether the screen no longer matches the rule, or a chained-page driver moved to another screen."""
        if screen.matches(rule.detect) is None:
            return True
        if before_page is None:
            return False
        after_page = screen.chained_page_id()
        return bool(after_page and after_page != before_page)

    @staticmethod
    def _moved_on(screen: PopupScreen, before: PopupScreen, label: str) -> bool:
        """Whether the popup a model acted on is gone. A declared dialog is, once it, its title or the chosen control is;
        nothing marks another popup, so any changed text is the sign, and the step's next look shows if it helped."""
        if not before.has_dialog():
            return screen.texts() != before.texts()
        return (
            not screen.has_dialog() or screen.popup_title() != before.popup_title()
            or screen.chained_page_id() != before.chained_page_id()
            or all(way.label != label for way in screen.ways_out())
        )

    def _unknown(self, screen: PopupScreen, check: str, decision: Optional[Decision] = None) -> Outcome:
        image = self._save(self._io.screenshot(), "before")
        text = screen.popup_text()
        outcome = self._end(
            Verdict.UNKNOWN_POPUP, Code.E0206,
            f"A popup with no rule is on screen: {text!r}" + (f". {decision.model} did not close it: {decision.reason}" if decision else ""),
            screen=screen, check=check, evidence=Evidence(images=[image], source=True, text=text, decision=decision),
        )
        self._run().unknown.append({**self._step, "popup_text": text})
        return outcome

    def _save(self, image: Any, name: str) -> Optional[str]:
        run = self._run()
        return self._io.save_image(image, f"popup_{run.id}_{run.inspections + 1}_{name}") if image is not None else None

    def _end(
        self, verdict: Verdict, code: Optional[Code], message: str, *, screen: PopupScreen, check: str,
        rule: Optional[PopupRule] = None, matched: Optional[List[str]] = None, stop_run: bool = False,
        evidence: Evidence = Evidence(), cause: Optional[BaseException] = None,
    ) -> Outcome:
        run = self._run()
        name = Verdict.LIMIT if code == Code.E0407 else verdict
        if rule is not None and name in COUNTED:
            run.counts.setdefault(rule.name, Counter())[name.value] += 1
        saved_source = self._io.save_text(screen.raw, f"popup_{run.id}_{run.inspections + 1}_source") if evidence.source else None
        if stop_run:
            run.stop = message
        self._event(
            check, name.value, screen=screen, rule=rule, matched=matched, decision=evidence.decision, action=evidence.action,
            popup_gone=evidence.gone, dismissed_in_ms=evidence.gone_ms, step_count=evidence.step_count,
            run_count=evidence.run_count, screenshots=[i for i in evidence.images if i], page_source=saved_source,
            code=code.value if code else None, popup_text=evidence.text, stop_run=stop_run,
        )
        internal_logger.info(
            "Popup %s: rule=%s action=%s%s", name.value, rule.name if rule else "-", evidence.action or "-",
            f" in {evidence.gone_ms}ms" if evidence.gone_ms is not None else "",
        )
        return Outcome(verdict, code, stop_run, message, cause)

    def _event(
        self, check: str, verdict: str, *, screen: PopupScreen, rule: Optional[PopupRule] = None,
        decision: Optional[Decision] = None, **fields: Any,
    ) -> None:
        run = self._run()
        run.inspections += 1
        run.events.append(PopupEvent(
            **self._step, platform=screen.platform, app_id=screen.app_id, check=check,
            rule=rule.name if rule and decision is None else None,
            decided_by=decision.model if decision else None,
            reason=decision.reason if decision else None,
            matched=fields.pop("matched", None) or [],
            popup_kind=screen.kind() if verdict != Verdict.NONE else None,
            popup_text=fields.pop("popup_text", None) or (screen.popup_text() if verdict != Verdict.NONE else None),
            popup_title=screen.popup_title() if verdict != Verdict.NONE else None,
            verdict=verdict, timestamp=self._now().isoformat(timespec="milliseconds"), **fields,
        ).model_dump())
