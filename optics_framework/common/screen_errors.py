"""On-screen error detection with a decision model for an error worded other than its definition.

The definitions' own matches come first. Only a screen that none of them matches is offered to the session's
``error_detection`` decision model, with the definitions as the closed set of options, so "Payment couldn't be
processed" can still be found as the "Payment failed" definition. Without that model, or when it fails, the result is
the definitions' own matches alone.
"""
from typing import Dict, List, Optional

from optics_framework.common.decision_model import ERROR_DETECTION, NONE, Decider, Option, Situation
from optics_framework.common.error_detection import detect_errors_in_text
from optics_framework.common.logging_config import mask_secrets

ERROR_QUESTION = (
    "Which of these defined errors does the screen show? Choose an error only when the screen states that problem, "
    "in any wording; a screen that only mentions the subject, such as a payment form, shows no error."
)


def detect_screen_errors(
    searchable: str,
    error_definitions: Dict[str, Dict[str, str] | List[Dict[str, str]]],
    decider: Optional[Decider] = None,
    context_label: Optional[str] = None,
    test_case: Optional[str] = None,
) -> List[Dict]:
    """The errors ``searchable`` shows: the matches of ``detect_errors_in_text``, else the definitions the
    ``error_detection`` decision model chooses, each with ``matched_on="model"``, ``decided_by`` and ``reason``."""
    matched = detect_errors_in_text(searchable, error_definitions, context_label=context_label, test_case=test_case)
    if matched or decider is None or not decider.configured(ERROR_DETECTION) or not searchable.strip():
        return matched
    # A code can have several definitions, so each is offered under a number of its own.
    offered = {str(number): each for number, each in enumerate(_definitions(error_definitions), 1)}
    if not offered:
        return []
    decision = decider.decide(
        Situation(ERROR_DETECTION, ERROR_QUESTION, searchable, pick="some"),
        [Option(number, _described(code, meta)) for number, (code, meta) in offered.items()],
    )
    if decision is None or decision.chosen == (NONE,):
        return []
    found = []
    for code, meta in (offered[number] for number in decision.chosen):
        entry: Dict = {"error_code": code, "matched_on": "model", **meta,
                       "decided_by": decision.model, "reason": mask_secrets(decision.reason)}
        if context_label:
            entry["detected_at"] = context_label
        if test_case:
            entry["test_case"] = test_case
        found.append(entry)
    return found


def _definitions(error_definitions: Dict[str, Dict[str, str] | List[Dict[str, str]]]) -> List[tuple[str, Dict[str, str]]]:
    return [
        (code, meta) for code, definitions in error_definitions.items()
        for meta in ([definitions] if isinstance(definitions, dict) else definitions)
    ]


def _described(code: str, meta: Dict[str, str]) -> str:
    return " - ".join(filter(None, (code, meta.get("match_string", ""), meta.get("description", ""))))
