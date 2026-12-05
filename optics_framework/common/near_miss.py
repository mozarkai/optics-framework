"""The on-screen text closest to a text locator that found nothing, so a failed step says what the screen shows instead.

A text locator misses most often because the app's copy changed (``Login`` became ``Log in``), or the elements file
has a typo or another case. The runner already reads the screen's element list after a failed step; this compares
each missed text locator with the labels in it and names the closest, so the fix is one look at the report away.
"""

import difflib
import unicodedata
from collections.abc import Iterable, Sequence
from typing import Optional

from optics_framework.common import utils
from optics_framework.common.error import ElementNotFound
from optics_framework.common.logging_config import mask_secrets

MIN_SIMILARITY = 0.7
MAX_SUGGESTIONS = 3
# The quotes and dashes keyboards and apps swap for each other.
_TYPOGRAPHIC = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"})
_TEXT_PREFIXES = (utils.TEXT_ONLY_PREFIX, "text=")


def missed_texts(error: BaseException) -> list[str]:
    """The text locators that ``error`` and its causes looked for and did not find, in order, without prefixes."""
    texts: list[str] = []
    for missed in _misses(error):
        for locator in missed.locators:
            if isinstance(locator, str) and utils.determine_element_type(locator) == "Text":
                texts.append(_without_prefix(locator.strip()))
    return list(dict.fromkeys(text for text in texts if text))


def screen_texts(elements: Optional[Iterable]) -> list[str]:
    """The text each element of a screen's element list shows (``label`` in the compact list, ``text`` in the full one).

    A row marked ``offscreen`` is left out, since the screen does not show it. The element list CSV-escapes its text
    (``Sign\\nin``), so each text is unescaped, then masked while it is still as the app wrote it, so a secret with a
    newline or a run of spaces is masked before the whitespace is evened out.
    """
    texts: list[str] = []
    for element in elements or ():
        if isinstance(element, dict) and element.get("offscreen") is not True:
            text = element.get("label") or element.get("text")
            if isinstance(text, str) and text.strip():
                texts.append(" ".join(mask_secrets(utils.unescape_csv_value(text)).split()))
    return list(dict.fromkeys(text for text in texts if text))


def closest(wanted: str, texts: Sequence[str], limit: int = MAX_SUGGESTIONS) -> list[str]:
    """The texts most like ``wanted``, best first, at least ``MIN_SIMILARITY`` alike after case and quotes are evened out.

    A long label is compared word span by word span as well, so ``Sing in`` finds ``Sign in to continue``. Only a text
    written exactly as ``wanted`` is left out; one that differs by a curly quote or by case is named, since a strict or
    exact lookup misses it and the difference is hard to see.
    """
    target = _normal(wanted)
    if not target:
        return []
    scored = []
    for text in texts:
        normal = _normal(text)
        if not normal or text == wanted:
            continue
        score = _similarity(target, normal)
        if score[0] >= MIN_SIMILARITY:
            scored.append((score, text))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [text for _, text in scored[:limit]]


def suggestion(error: BaseException, elements: Optional[Iterable]) -> Optional[str]:
    """One sentence per missed text locator naming the closest text on the screen, or None when none is close."""
    texts = screen_texts(elements)
    if not texts:
        return None
    sentences = []
    for wanted in missed_texts(error):
        near = closest(wanted, texts)
        if len(near) == 1:
            sentences.append(f"The screen shows '{near[0]}', the text closest to '{wanted}'.")
        elif near:
            sentences.append(f"The texts on the screen closest to '{wanted}' are {_and(near)}.")
    return " ".join(sentences) or None


def _misses(error: BaseException) -> list[ElementNotFound]:
    """Every ``ElementNotFound`` in ``error``'s cause chain, and in each try a ``FallbackExhausted`` made."""
    found: list[ElementNotFound] = []
    seen: list[BaseException] = []
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop(0)
        if any(current is done for done in seen):
            continue
        seen.append(current)
        if isinstance(current, ElementNotFound):
            found.append(current)
        pending.extend(getattr(current, "errors", ()))
        if current.__cause__ is not None:
            pending.append(current.__cause__)
    return found


def _without_prefix(locator: str) -> str:
    lowered = locator.lower()
    for prefix in _TEXT_PREFIXES:
        if lowered.startswith(prefix):
            return locator[len(prefix):].strip()
    return locator


def _normal(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).translate(_TYPOGRAPHIC).casefold().split())


def _similarity(target: str, text: str) -> tuple[float, float]:
    """How alike ``target`` is to the most alike run of about as many words in ``text``, then to all of ``text``, so of
    two labels that hold the same close words the shorter ranks first."""
    whole = difflib.SequenceMatcher(None, target, text).ratio()
    best = whole
    words = text.split()
    size = len(target.split())
    for span in {max(size - 1, 1), size, size + 1}:
        if span >= len(words):
            continue
        for start in range(len(words) - span + 1):
            best = max(best, difflib.SequenceMatcher(None, target, " ".join(words[start:start + span])).ratio())
    return best, whole


def _and(texts: Sequence[str]) -> str:
    quoted = [f"'{text}'" for text in texts]
    return quoted[0] if len(quoted) == 1 else f"{', '.join(quoted[:-1])} and {quoted[-1]}"
