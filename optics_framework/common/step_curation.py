"""Shared LLM-driven step curation for the NL agent and AI self-heal.

Both :class:`~optics_framework.common.nl_agent.NaturalLanguageAgent` and
:class:`~optics_framework.common.ai_self_heal.AISelfHealHandler` drive the UI one
keyword at a time and finish with an ordered list of *successful* steps that may
still contain dead-ends, backtracks, overshoot-then-correct gestures, or no-ops.
This module asks the LLM for the minimal ordered subset that reproduces the goal, or, when the
session configures a ``recording_cleanup`` decision model, asks that model to keep or drop each step.

The schema, the system prompt, the user prompt's frame and the index coercion are here, so
both loops curate the same way. Each caller gives only its goal line and its step texts.
"""

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from optics_framework.common.decision_model import NONE, RECORDING_CLEANUP, Decider, Decision, Option, Situation
from optics_framework.common.error import OpticsError
from optics_framework.common.llm_interface import LLMInterface
from optics_framework.common.logging_config import internal_logger


CURATION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "keep": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "1-based indices of the CANDIDATE steps to keep, in any order.",
        },
        "reason": {
            "type": "string",
            "description": "Brief justification for which steps were dropped.",
        },
    },
    "required": ["keep", "reason"],
}


CURATION_SYSTEM_PROMPT = """\
You are cleaning up a UI-automation recording. An instruction was just fulfilled by running a \
sequence of keywords, one at a time. Some of those keywords were dead-ends, backtracks (e.g. \
navigating somewhere then pressing back), overshoot-then-correct gestures, or no-op actions that \
did not contribute to the final result.

Your job: return the MINIMAL ordered subset of the CANDIDATE steps that a fresh run must execute, \
top to bottom, to reproduce the goal deterministically. Drop steps that do not contribute.

RULES:
- `keep` is a list of the 1-based CANDIDATE step numbers to keep. Only CANDIDATE numbers are valid.
- Never reference the FAILED context steps — they already failed and are excluded.
- Order in `keep` does not matter; it will be re-sorted into execution order.
- When in doubt, KEEP the step. Never drop a step that might be needed — a broken script is far \
worse than a slightly long one. If every step contributed, keep them all.
"""


_CANDIDATES = "CANDIDATE STEPS (selectable — put these numbers in `keep`):"
_KEEP = (
    "Return `keep` = the 1-based CANDIDATE numbers to run, in any order, that reproduce the goal. Drop "
    "dead-ends, backtracks, overshoot-then-correct, and no-op steps. When unsure, KEEP."
)


def _recording(steps: Iterable[Tuple[bool, str]]) -> List[str]:
    lines, number = [], 0
    for passed, text in steps:
        number += passed
        lines.append(f"  {number}. {text}" if passed else f"  - [FAILED, not selectable] {text}")
    return lines


def curation_prompt(goal: str, steps: Iterable[Tuple[bool, str]]) -> str:
    """The user prompt for ``curate_steps``: ``goal`` is the line that says what was achieved, and each step is
    ``(passed, text)``. A passed step gets the next number the model may keep; a failed one is context only."""
    return "\n".join([goal, "", _CANDIDATES, *_recording(steps), "", _KEEP])


CLEANUP_QUESTION = (
    "Which candidate steps must a fresh run execute, top to bottom, to reproduce the goal? Drop dead-ends, "
    "backtracks, overshoot-then-correct gestures and no-op steps; when unsure, keep the step."
)


def curate(
    llm: LLMInterface, goal: str, steps: Iterable[Tuple[bool, str]], decider: Optional[Decider] = None,
) -> Optional[List[int]]:
    """The 0-based candidate steps to keep, sorted, or ``None`` to keep every step.

    ``goal`` and ``steps`` are as for :func:`curation_prompt`. When ``decider`` has a ``recording_cleanup`` model,
    that model keeps or drops each candidate step, and a failed decision keeps every step; otherwise ``llm``
    curates, as :func:`curate_steps` does.
    """
    steps = list(steps)
    count = sum(1 for passed, _ in steps if passed)
    if decider is None or not decider.configured(RECORDING_CLEANUP):
        return curate_steps(llm, curation_prompt(goal, steps), count)
    if count <= 1:
        return None
    return _kept(decider.decide(_cleanup(goal, steps), _candidates(steps)), count)


def _cleanup(goal: str, steps: Sequence[Tuple[bool, str]]) -> Situation:
    context = "\n".join([goal, "", "THE RECORDING, in order (a FAILED step is context only, not an option):",
                         *_recording(steps)])
    return Situation(RECORDING_CLEANUP, CLEANUP_QUESTION, context, pick="some")


def _candidates(steps: Sequence[Tuple[bool, str]]) -> List[Option]:
    return [Option(str(number), text) for number, text in enumerate((text for passed, text in steps if passed), 1)]


def _kept(decision: Optional[Decision], count: int) -> Optional[List[int]]:
    """The steps ``decision`` keeps; keeping none or every one keeps every step, as a degenerate curation does."""
    if decision is None or decision.chosen == (NONE,):
        return None
    indices = sorted(int(number) - 1 for number in decision.chosen)
    if len(indices) == count:
        return None
    internal_logger.debug("Step curation: %s kept %d of %d steps", decision.model, len(indices), count)
    return indices


def curate_steps(llm: LLMInterface, prompt: str, step_count: int) -> Optional[List[int]]:
    """Ask the LLM which of ``step_count`` candidate steps to keep.

    ``prompt`` comes from :func:`curation_prompt`, which numbers the selectable candidate
    steps 1..``step_count``. Returns the kept indices
    as **0-based, deduplicated, sorted** integers, or ``None`` to mean "keep all".

    Every abnormal outcome returns ``None`` so a working recording is never lost:
    too few steps to prune, an LLM error, a malformed reply, no valid indices, or the
    model keeping (or dropping) everything.
    """
    if step_count <= 1:
        return None
    try:
        raw = llm.generate_json(
            prompt, CURATION_SCHEMA, images=None,
            system=CURATION_SYSTEM_PROMPT,
        )
    except OpticsError as exc:
        internal_logger.debug("Step curation: LLM error, keeping all steps: %s", exc.message)
        return None
    except Exception as exc:  # noqa: BLE001 - curation must never break a working recording
        internal_logger.debug("Step curation: unexpected error, keeping all steps: %s", exc)
        return None
    return _select_indices(raw, step_count)


def _select_indices(raw: Any, step_count: int) -> Optional[List[int]]:
    """Coerce the model's ``keep`` list to valid 0-based indices, or ``None`` for keep-all.

    Rejects bools/non-ints, converts the prompt's 1-based numbering to 0-based,
    range-checks, dedups and sorts. Returns ``None`` when the model dropped everything
    or kept everything, both of which mean "keep all".
    """
    if not isinstance(raw, dict):
        return None
    keep_raw = raw.get("keep")
    if not isinstance(keep_raw, list):
        return None

    seen: set[int] = set()
    indices: List[int] = []
    for value in keep_raw:
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        zero = value - 1
        if 0 <= zero < step_count and zero not in seen:
            seen.add(zero)
            indices.append(zero)
    if not indices or len(indices) == step_count:
        return None
    indices.sort()
    internal_logger.debug(
        "Step curation: kept %d of %d steps (%s)", len(indices), step_count, raw.get("reason", "")
    )
    return indices
