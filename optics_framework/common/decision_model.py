"""Decision models: models that choose among a closed set of options, next to the LLMs that write text.

A feature never calls a model. It asks the session's :class:`Decider`, which masks secret values before anything
leaves the device, cuts a long context, bounds each decision in time and the run in decisions, reuses the answer for
an identical situation, refuses a reply that names an option it did not offer, and logs one line per decision.
``None`` from the Decider means "decide as you do without a decision model".
"""
from __future__ import annotations

import contextvars
import dataclasses
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from optics_framework.common.config_handler import DecisionModelsConfig
from optics_framework.common.error import OpticsError
from optics_framework.common.llm_interface import LLMInterface
from optics_framework.common.logging_config import internal_logger, mask_secrets

NONE = "none"  # offered in every situation: "none of these"
RECORDING_CLEANUP = "recording_cleanup"
# The features that ask for decisions; a configured feature outside these is never asked.
FEATURES = frozenset({RECORDING_CLEANUP})
_PICKS = ("one", "some")


@dataclass(frozen=True)
class Option:
    id: str    # the caller's own key, returned as is: an error_code, a step number. Never a secret.
    text: str  # what the model reads about this option


@dataclass(frozen=True)
class Situation:
    feature: str   # "recording_cleanup", "error_detection": picks the configured model, keys the cache and the log
    question: str  # one sentence: what to decide
    context: str   # what the model looks at, e.g. the screen text or the recorded steps
    pick: Literal["one", "some"] = "one"  # one option (or NONE), or any subset (keep-or-drop)


@dataclass(frozen=True)
class Decision:
    chosen: tuple[str, ...]  # offered ids; (NONE,) for none. Exactly one id when pick="one".
    reason: str
    model: str               # e.g. "gemini:gemini-2.5-flash", "rules", "fake"
    confidence: float | None = None
    ranking: tuple[str, ...] = ()  # the other offered ids, best first, when the model gives them
    cached: bool = False

    @property
    def choice(self) -> str:  # for pick="one"
        return self.chosen[0]


class DecisionModel(ABC):
    name: str

    @abstractmethod
    def decide(self, situation: Situation, options: Sequence[Option]) -> Decision:
        """Choose among ``options`` (NONE is always offered too). May raise; the core handles it."""


class _NoDecision(Exception):
    """Why the Decider gives no decision, for its log line."""


class Decider:
    """The session's decisions: ``models`` maps a feature to the model that decides for it.

    ``decide`` returns ``None`` when the feature has no model, the run's ``max_decisions`` are spent, the model raises
    or does not answer within ``timeout_s``, or its reply is not a choice among the offered options. The model sees
    the situation with every known secret masked and its context cut to ``max_context_chars``.
    """

    def __init__(
        self,
        models: Mapping[str, DecisionModel],
        *,
        timeout_s: float = 10.0,
        max_decisions: int = 50,
        max_context_chars: int = 20000,
    ) -> None:
        self._models = dict(models)
        self.timeout_s = timeout_s
        self.max_decisions = max_decisions
        self.max_context_chars = max_context_chars
        self._lock = threading.Lock()
        self._answers: dict[tuple[Situation, tuple[Option, ...]], Decision] = {}
        self._asked = 0

    def configured(self, feature: str) -> bool:
        """Whether ``feature`` has a decision model; without one, ``decide`` returns ``None`` for it."""
        return feature in self._models

    def decide(self, situation: Situation, options: Sequence[Option]) -> Decision | None:
        model = self._models.get(situation.feature)
        if model is None:
            return None
        offered = tuple(options)
        _check_offer(situation, offered)
        shown, cut = self._shown(situation, offered)
        with self._lock:
            earlier = self._answers.get(shown)
            spent = earlier is None and self._asked >= self.max_decisions
            if earlier is None and not spent:
                self._asked += 1
        if earlier is not None:
            decision = dataclasses.replace(earlier, cached=True)
            _log_decision(situation.feature, decision, 0.0, cut)
            return decision
        if spent:
            _log_none(situation.feature, model.name, f"the run's {self.max_decisions} decisions are spent", cut)
            return None
        started = time.monotonic()
        try:
            decision = _checked(self._ask(model, *shown), situation.pick, offered, model.name)
        except Exception as exc:  # noqa: BLE001 - a failed decision leaves the feature as it is without one
            _log_none(situation.feature, model.name, _why(exc), cut)
            return None
        with self._lock:
            self._answers[shown] = decision
        _log_decision(situation.feature, decision, time.monotonic() - started, cut)
        return decision

    def _shown(
        self, situation: Situation, options: tuple[Option, ...]
    ) -> tuple[tuple[Situation, tuple[Option, ...]], tuple[int, int] | None]:
        """What the model sees, masked first and then cut, and the context's length before and after a cut."""
        context = mask_secrets(situation.context)
        cut = None
        if len(context) > self.max_context_chars:
            cut = (len(context), self.max_context_chars)
            context = context[: self.max_context_chars]
        shown = dataclasses.replace(situation, question=mask_secrets(situation.question), context=context)
        return (shown, tuple(Option(option.id, mask_secrets(option.text)) for option in options)), cut

    def _ask(self, model: DecisionModel, situation: Situation, options: tuple[Option, ...]) -> Any:
        """``model``'s reply, from a worker thread in the caller's context, so what it logs is masked with the
        session's secrets; a reply later than ``timeout_s`` is dropped."""
        outcome: list[Any] = []
        answered = threading.Event()

        def ask() -> None:
            try:
                outcome.append(model.decide(situation, options))
            except Exception as exc:  # noqa: BLE001 - raised again in the caller's thread
                outcome.append(exc)
            finally:
                answered.set()

        context = contextvars.copy_context()
        threading.Thread(target=context.run, args=(ask,), name=f"decision-{situation.feature}", daemon=True).start()
        if not answered.wait(self.timeout_s):
            raise _NoDecision(f"no reply within {self.timeout_s:g} s")
        if not outcome:
            raise _NoDecision("the model stopped without a reply")
        if isinstance(outcome[0], Exception):
            raise outcome[0]
        return outcome[0]


def _check_offer(situation: Situation, options: tuple[Option, ...]) -> None:
    """Refuse a situation no model can answer: the caller's mistake, not the model's."""
    if situation.pick not in _PICKS:
        raise ValueError(f"pick must be one of {_PICKS}, got {situation.pick!r}")
    ids = [option.id for option in options]
    if NONE in ids:
        raise ValueError(f"'{NONE}' is offered in every situation, so no option may use it as its id")
    if len(set(ids)) != len(ids):
        raise ValueError("each option needs its own id")


def _checked(reply: Any, pick: str, options: tuple[Option, ...], model: str) -> Decision:
    """``reply`` as a Decision among ``options``; raises _NoDecision when it is not one."""
    if not isinstance(reply, Decision):
        raise _NoDecision(f"the model returned {type(reply).__name__}, not a Decision")
    offered = {option.id for option in options}
    chosen = _chosen(reply.chosen, pick, offered)
    ranking = tuple(each for each in dict.fromkeys(reply.ranking or ())
                    if isinstance(each, str) and each in offered and each not in chosen)
    return Decision(
        chosen,
        reply.reason if isinstance(reply.reason, str) else "",
        reply.model if isinstance(reply.model, str) and reply.model else model,
        _confidence(reply.confidence),
        ranking,
    )


def _chosen(ids: Any, pick: str, offered: set[str]) -> tuple[str, ...]:
    """``ids`` without repeats, when they are a choice among ``offered``; raises _NoDecision when they are not."""
    if isinstance(ids, str) or not all(isinstance(each, str) for each in ids):
        raise _NoDecision("its chosen ids are not a list of ids")
    chosen = tuple(dict.fromkeys(ids))
    problem = _choice_problem(chosen, pick, offered)
    if problem:
        raise _NoDecision(problem)
    return chosen


def _choice_problem(chosen: tuple[str, ...], pick: str, offered: set[str]) -> str:
    """Why ``chosen`` is not a choice among ``offered``, or "" when it is one."""
    unknown = [each for each in chosen if each not in offered and each != NONE]
    if unknown:
        return f"it chose {unknown[0]!r}, which was not offered"
    if not chosen:
        return f"it chose nothing; none of the options is ({NONE!r},)"
    if NONE in chosen and len(chosen) > 1:
        return f"it chose {NONE!r} together with other options"
    if pick == "one" and len(chosen) > 1:
        return f"it chose {len(chosen)} options where one was asked for"
    return ""


def _confidence(value: Any) -> float | None:
    """A confidence from 0 to 1, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        return None
    return float(value)


def _why(exc: Exception) -> str:
    return exc.message if isinstance(exc, OpticsError) else str(exc) or type(exc).__name__


def _cut_note(cut: tuple[int, int] | None) -> str:
    return f" (context truncated from {cut[0]} to {cut[1]} chars)" if cut else ""


# internal_logger masks every known secret in each record (SecretMaskingFilter), so a reason or an error is logged as is.
def _log_decision(feature: str, decision: Decision, seconds: float, cut: tuple[int, int] | None) -> None:
    internal_logger.info(
        "Decision %s by %s: chose %s in %.2f s%s%s: %s",
        feature, decision.model, ", ".join(decision.chosen), seconds,
        " (cached)" if decision.cached else "", _cut_note(cut), decision.reason,
    )


def _log_none(feature: str, model: str, why: str, cut: tuple[int, int] | None) -> None:
    internal_logger.warning(
        "Decision %s by %s: none, %s%s; the feature goes on as without a decision model",
        feature, model, why, _cut_note(cut),
    )


class RulesDecisionModel(DecisionModel):
    """A deterministic chooser: ``rule`` returns the Decision itself."""

    def __init__(self, rule: Callable[[Situation, Sequence[Option]], Decision], name: str = "rules") -> None:
        self.rule = rule
        self.name = name

    def decide(self, situation: Situation, options: Sequence[Option]) -> Decision:
        return self.rule(situation, options)


_SYSTEM = (
    "You make one decision for a test-automation tool. You get a question, the context to decide on, and a closed "
    "set of options, each with an id. Answer only with ids from the options; \"none\" means that no option fits. "
    "Never invent an id, and give a short reason."
)
_HOW = {
    "one": 'Put exactly one id in "choice": the option that fits best, or "none".',
    "some": 'Put every id that applies in "chosen", or only "none" when none does.',
}
_EXTRAS = 'You may also put the other ids in "ranking", best first, and how sure you are in "confidence", from 0 to 1.'


def _decision_prompt(situation: Situation, options: Sequence[Option]) -> str:
    listed = [f"- {option.id}: {' '.join(option.text.split())}" for option in options]
    return "\n".join([
        f"QUESTION: {situation.question}", "", "CONTEXT:", situation.context, "", "OPTIONS:",
        *listed, f"- {NONE}: none of these", "", _HOW[situation.pick], _EXTRAS,
    ])


def decision_schema(ids: Sequence[str], pick: str) -> dict[str, Any]:
    """The reply schema: the offered ``ids`` (and NONE) as an enum, so a provider's structured output cannot name another."""
    choices = {"type": "string", "enum": [*ids, NONE]}
    answer: dict[str, Any] = (
        {"choice": {**choices, "description": "The id of the option that fits best, or \"none\"."}}
        if pick == "one"
        else {"chosen": {"type": "array", "items": choices, "description": "Every id that applies, or only \"none\"."}}
    )
    properties: dict[str, Any] = {
        **answer,
        "reason": {"type": "string", "description": "Why, in one sentence."},
        "confidence": {"type": "number", "description": "How sure, from 0 to 1."},
    }
    if ids:
        properties["ranking"] = {
            "type": "array", "items": {"type": "string", "enum": list(ids)}, "description": "The other ids, best first.",
        }
    return {"type": "object", "properties": properties, "required": [*answer, "reason"]}


def _reply_decision(reply: Any, pick: str, name: str) -> Decision:
    if not isinstance(reply, dict):
        raise _NoDecision("the reply is not a JSON object")
    ranking = reply.get("ranking")
    return Decision(
        _reply_chosen(reply, pick),
        reply.get("reason") if isinstance(reply.get("reason"), str) else "",
        name,
        _confidence(reply.get("confidence")),
        tuple(each for each in ranking if isinstance(each, str)) if isinstance(ranking, list) else (),
    )


def _reply_chosen(reply: dict[str, Any], pick: str) -> tuple[str, ...]:
    if pick == "one":
        choice = reply.get("choice")
        if not isinstance(choice, str):
            raise _NoDecision('the reply has no "choice"')
        return (choice,)
    listed = reply.get("chosen")
    if not isinstance(listed, list) or not all(isinstance(each, str) for each in listed):
        raise _NoDecision('the reply has no "chosen" list')
    return tuple(listed) or (NONE,)


def _llm_name(llm: LLMInterface) -> str:
    engine = type(llm).__module__.rpartition(".")[2]
    model = getattr(llm, "model_name", "")
    return f"{engine}:{model}" if model else engine


class LLMDecisionModel(DecisionModel):
    """Any ``llm_models`` engine as a decision model, through ``generate_json`` with the offered ids as an enum."""

    def __init__(self, llm: LLMInterface, name: str = "") -> None:
        self.llm = llm
        self.name = name or _llm_name(llm)

    def decide(self, situation: Situation, options: Sequence[Option]) -> Decision:
        reply = self.llm.generate_json(
            _decision_prompt(situation, options),
            decision_schema([option.id for option in options], situation.pick),
            system=_SYSTEM,
        )
        return _reply_decision(reply, situation.pick, self.name)


EngineLLM = Callable[[str, str], LLMInterface]


class _EngineModel(DecisionModel):
    """The LLMDecisionModel of a configured engine, built at its first decision, so an engine that cannot start
    (its extra is missing) fails that feature's decisions and nothing else.

    A decision that times out leaves its thread building, so the next one waits for that build instead of starting
    a second engine.
    """

    def __init__(self, engine: str, model: str, build: EngineLLM) -> None:
        self.name = f"{engine}:{model}" if model else engine
        self._engine, self._model, self._build = engine, model, build
        self._built: LLMDecisionModel | None = None
        self._building = threading.Lock()

    def decide(self, situation: Situation, options: Sequence[Option]) -> Decision:
        with self._building:
            if self._built is None:
                llm = self._build(self._engine, self._model)
                model = getattr(llm, "model_name", "") or self._model
                self._built = LLMDecisionModel(llm, f"{self._engine}:{model}" if model else self._engine)
                self.name = self._built.name
        return self._built.decide(situation, options)


def decider_from_config(settings: DecisionModelsConfig, build: EngineLLM) -> Decider:
    """The Decider of a config's ``decision_models``; ``build(engine, model)`` starts the LLM of an enabled engine."""
    for feature in sorted(settings.features.keys() - FEATURES):
        internal_logger.warning(
            "decision_models.features.%s: no feature asks for decisions under this name; known: %s",
            feature, ", ".join(sorted(FEATURES)),
        )
    return Decider(
        {feature: _EngineModel(entry.engine, entry.model, build) for feature, entry in settings.features.items()},
        timeout_s=settings.timeout_s,
        max_decisions=settings.max_decisions,
        max_context_chars=settings.max_context_chars,
    )
