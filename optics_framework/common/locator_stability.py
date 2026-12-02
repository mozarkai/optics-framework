"""Candidate locator generation and stability scoring for live screen elements."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from bs4 import BeautifulSoup
from lxml import etree  # type: ignore

from optics_framework.common import screen_snapshot, utils

_PREFIX_TEXT_ONLY = "TEXT_ONLY:"
_PREFIX_CSS_ID = "css=#"
_PREFIX_XPATH = "xpath="
_TEST_ATTRS = ("data-testid", "data-test", "data-test-id", "data-qa", "data-cy", "data-automation")
_SEMANTIC_ATTRS = ("aria-label", "name", "placeholder", "title", "alt", "content-desc")
_TEST_ATTR_SYNTAX_RE = re.compile(
    r"\[\s*@?\b(?:data-testid|data-test|data-test-id|data-qa|data-cy|data-automation)\b\s*=",
    re.IGNORECASE,
)
_SEMANTIC_ATTR_BRACKET_RE = re.compile(
    r"\[\s*@?\b(?:aria-label|name|placeholder|title|alt|content-desc)\b\s*=",
    re.IGNORECASE,
)
_GENERATED_HEX_RE = re.compile(r"[0-9a-f]{6,}", re.IGNORECASE)
_MANY_DIGITS_RE = re.compile(r"\d{3,}")
_ANY_DIGIT_RE = re.compile(r"\d")
_STATE_CLASS_RE = re.compile(
    r"(?:^|[.\s_-])(is-|has-)?(active|selected|current|open|closed|disabled|hidden|focus(?:ed)?|hover|checked|expanded|collapsed)(?:$|[.\s_-])",
    re.IGNORECASE,
)
_POSITIONAL_RE = re.compile(r"\[\s*\d+\s*\]|position\(\)|last\(\)|:nth-(?:of-type|child)\(")
_ROLE_LOCATOR_RE = re.compile(r"^role=[A-Za-z_-]+")
_CSS_ID_RE = re.compile(r"^[A-Za-z_-][\w-]*$")

_SCORE_TEST_ATTR = 95
_SCORE_ID = 90
_SCORE_SEMANTIC = 82
_SCORE_RELATIVE_ATTR = 74
_SCORE_TEXT = 68
_SCORE_OCR = 48
_SCORE_STRUCTURAL = 42

_PENALTY_GENERATED = 30
_PENALTY_POSITIONAL = 28
_PENALTY_DEEP_PATH = 15
_PENALTY_VOLATILE_TEXT = 18
_PENALTY_AMBIGUOUS = 35
_PENALTY_MISSING = 50
_BONUS_UNIQUE = 5

_DEEP_PATH_THRESHOLD = 4
_GRADE_THRESHOLDS = ((85, "A"), (70, "B"), (50, "C"))

_REASON_UNIQUE = "Matches 1 element uniquely on current screen"
_WARN_GENERATED = "Identifier appears auto-generated or contains numeric tokens"
_WARN_POSITIONAL = "Relies on element position/index which breaks if layout shifts"
_WARN_DEEP_PATH = "Deep tree path breaks when container wrappers change"
_WARN_VOLATILE_TEXT = "Depends on text containing numbers or input value"
_WARN_OCR = "Uses OCR pixel matching; slower and sensitive to rendering"


@dataclass(frozen=True)
class LocatorCandidate:
    """One candidate locator for an element with its stability score and diagnostics."""

    locator: str
    kind: str
    score: int
    grade: str
    unique: bool
    match_count: Optional[int] = None
    reasons: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "locator": self.locator,
            "kind": self.kind,
            "score": self.score,
            "grade": self.grade,
            "unique": self.unique,
            "match_count": self.match_count,
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class ElementStabilityReport:
    """Ranked candidate locators and suggested element name for one live screen element."""

    ref: str
    label: str
    cls: str
    suggested_name: str
    recommended: Optional[str]
    best_score: int
    best_grade: str
    candidates: tuple[LocatorCandidate, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "label": self.label,
            "cls": self.cls,
            "suggested_name": self.suggested_name,
            "recommended": self.recommended,
            "best_score": self.best_score,
            "best_grade": self.best_grade,
            "candidates": [c.to_dict() for c in self.candidates],
        }


def _grade_for(score: int) -> str:
    for threshold, grade in _GRADE_THRESHOLDS:
        if score >= threshold:
            return grade
    return "D"


def _looks_generated(value: str) -> bool:
    if not value:
        return False
    if _MANY_DIGITS_RE.search(value):
        return True
    for run in _GENERATED_HEX_RE.findall(value):
        if any(c.isdigit() for c in run) and any(c.isalpha() for c in run):
            return True
    return False


def _has_test_attr(locator: str) -> bool:
    return bool(_TEST_ATTR_SYNTAX_RE.search(locator))


def _has_semantic_attr(locator: str) -> bool:
    return bool(_ROLE_LOCATOR_RE.match(locator.lower()) or _SEMANTIC_ATTR_BRACKET_RE.search(locator))


def _classify_locator(locator: str) -> tuple[str, int, list[str]]:
    trimmed = locator.strip()
    if trimmed.startswith(_PREFIX_TEXT_ONLY):
        return "ocr", _SCORE_OCR, []
    if utils.determine_element_type(trimmed) == "Text" and not _ROLE_LOCATOR_RE.match(trimmed.lower()):
        return "text", _SCORE_TEXT, ["Matches visible element text"]
    if _has_test_attr(trimmed):
        return "test_attr", _SCORE_TEST_ATTR, ["Uses dedicated test attribute"]
    if trimmed.startswith(("id:", _PREFIX_CSS_ID)) or "[id=" in trimmed or "@resource-id=" in trimmed or "@id=" in trimmed:
        return "id", _SCORE_ID, ["Targets element identifier"]
    if _has_semantic_attr(trimmed):
        return "semantic", _SCORE_SEMANTIC, ["Uses semantic or accessibility attribute"]
    if trimmed.startswith("css=") and not trimmed.startswith("css=html"):
        if ">" in trimmed and trimmed.count(">") >= _DEEP_PATH_THRESHOLD:
            return "css", _SCORE_STRUCTURAL, []
        return "css", _SCORE_RELATIVE_ATTR, ["Uses CSS selector"]
    path = trimmed.removeprefix(_PREFIX_XPATH)
    if path.startswith("/") and not path.startswith("//"):
        return "xpath", _SCORE_STRUCTURAL, []
    if path.startswith("("):
        return "xpath", _SCORE_STRUCTURAL, []
    return "xpath", _SCORE_RELATIVE_ATTR, ["Uses relative XPath"]


def _path_depth(locator: str, unquoted: str) -> int:
    body = unquoted.removeprefix(_PREFIX_XPATH).removeprefix("css=")
    if locator.startswith("css="):
        return body.count(">") + body.count(" ")
    return body.lstrip("/").count("/")


def _extract_quoted_tokens(locator: str) -> list[str]:
    return [a or b for a, b in re.findall(r'"([^"]*)"|\'([^\']*)\'', locator)]


def _apply_uniqueness(
    score: int, match_count: Optional[int], reasons: list[str], warnings: list[str]
) -> tuple[int, bool]:
    if match_count is None:
        return score, True
    if match_count == 1:
        reasons.append(_REASON_UNIQUE)
        return score + _BONUS_UNIQUE, True
    if match_count > 1:
        warnings.append(f"Ambiguous: matches {match_count} elements on current screen")
        return score - _PENALTY_AMBIGUOUS, False
    warnings.append("Currently matches 0 elements on current screen")
    return score - _PENALTY_MISSING, False


def score_locator(
    locator: str,
    *,
    match_count: Optional[int] = None,
    holds_value: bool = False,
) -> LocatorCandidate:
    """Compute a deterministic 0-100 stability score and diagnostics for ``locator``."""
    kind, score, reasons = _classify_locator(locator)
    warnings: list[str] = []

    if kind == "ocr":
        warnings.append(_WARN_OCR)

    unquoted = re.sub(r'"[^"]*"|\'[^\']*\'', '""', locator)
    if _POSITIONAL_RE.search(unquoted) or locator.removeprefix(_PREFIX_XPATH).startswith("("):
        score -= _PENALTY_POSITIONAL
        warnings.append(_WARN_POSITIONAL)

    if kind not in ("text", "ocr") and _path_depth(locator, unquoted) >= _DEEP_PATH_THRESHOLD:
        score -= _PENALTY_DEEP_PATH
        warnings.append(_WARN_DEEP_PATH)

    tokens = _extract_quoted_tokens(locator)
    id_part = locator.removeprefix("id:").removeprefix(_PREFIX_CSS_ID) if locator.startswith(("id:", _PREFIX_CSS_ID)) else ""
    has_state_class = kind not in ("text", "ocr") and bool(_STATE_CLASS_RE.search(unquoted))
    if _looks_generated(id_part) or any(_looks_generated(t) for t in tokens) or has_state_class:
        score -= _PENALTY_GENERATED
        warnings.append(_WARN_GENERATED)

    if kind in ("text", "ocr"):
        text_body = locator.removeprefix(_PREFIX_TEXT_ONLY).removeprefix("text=")
        if holds_value or _ANY_DIGIT_RE.search(text_body):
            score -= _PENALTY_VOLATILE_TEXT
            warnings.append(_WARN_VOLATILE_TEXT)

    score, unique = _apply_uniqueness(score, match_count, reasons, warnings)
    bounded = max(0, min(100, score))
    return LocatorCandidate(
        locator=locator,
        kind=kind,
        score=bounded,
        grade=_grade_for(bounded),
        unique=unique,
        match_count=match_count,
        reasons=tuple(reasons),
        warnings=tuple(warnings),
    )


class PageMatcher:
    """Evaluates how many elements on the live screen match a candidate locator."""

    def __init__(self, snap: screen_snapshot.Snapshot, page_source: Optional[str] = None) -> None:
        self.snap = snap
        self._xml_tree = self._parse_xml(page_source)
        self._soup = self._parse_html(page_source)

    @staticmethod
    def _parse_xml(page_source: Optional[str]) -> Any:
        if not page_source or not page_source.strip():
            return None
        try:
            return etree.fromstring(page_source.encode("utf-8"))
        except etree.XMLSyntaxError:
            try:
                return etree.HTML(page_source)
            except Exception:
                return None

    @staticmethod
    def _parse_html(page_source: Optional[str]) -> Any:
        if not page_source or "<html" not in page_source.lower():
            return None
        try:
            return BeautifulSoup(page_source, "lxml")
        except Exception:
            return None

    def count_matches(self, locator: str) -> Optional[int]:
        """Return live element match count on the current screen, or None if unavailable."""
        trimmed = locator.strip()
        if not trimmed:
            return 0
        if trimmed.startswith(_PREFIX_TEXT_ONLY):
            return self._count_snapshot_text(trimmed.removeprefix(_PREFIX_TEXT_ONLY))
        if trimmed.startswith("id:"):
            return self._count_id(trimmed.removeprefix("id:"))
        if trimmed.startswith("css="):
            return self._count_css(trimmed.removeprefix("css="))
        if trimmed.startswith((_PREFIX_XPATH, "/", "(")):
            return self._count_xpath(trimmed.removeprefix(_PREFIX_XPATH))
        if utils.determine_element_type(trimmed) == "Text":
            return self._count_snapshot_text(trimmed.removeprefix("text="))
        return None

    def _count_snapshot_text(self, text: str) -> int:
        folded = screen_snapshot.fold(text)
        if not folded:
            return 0
        exact = sum(1 for row in self.snap.all_rows if screen_snapshot.fold(row.label) == folded)
        if exact:
            return exact
        if self._xml_tree is not None:
            return len(self._xml_tree.xpath(f"//*[normalize-space()={utils.xpath_literal(text)}]"))
        return 0

    def _count_id(self, identifier: str) -> Optional[int]:
        if self._xml_tree is not None:
            lit = utils.xpath_literal(identifier)
            xp = f"//*[@id={lit} or @resource-id={lit} or @name={lit}]"
            return len(self._xml_tree.xpath(xp))
        return sum(1 for row in self.snap.all_rows if row.rid == identifier)

    def _count_css(self, selector: str) -> Optional[int]:
        if self._soup is None:
            return None
        try:
            return len(self._soup.select(selector))
        except Exception:
            return None

    def _count_xpath(self, expr: str) -> Optional[int]:
        if self._xml_tree is None:
            return None
        try:
            result = self._xml_tree.xpath(expr)
            return len(result) if isinstance(result, list) else None
        except Exception:
            return None


def _css_attr_locator(tag: str, attr: str, value: str, *, bare: bool = False) -> str:
    quoted = value.replace("\\", "\\\\").replace('"', '\\"')
    prefix = "" if bare else (tag or "*")
    return f'css={prefix}[{attr}="{quoted}"]'


def _add_candidate(seen: set[str], candidates: list[str], locator: Optional[str]) -> None:
    if locator and locator.strip() and locator.strip() not in seen:
        seen.add(locator.strip())
        candidates.append(locator.strip())


def _candidates_from_attrs(
    attrs: dict[str, Any], tag: str, seen: set[str], candidates: list[str]
) -> None:
    for attr in _TEST_ATTRS:
        val = attrs.get(attr)
        if val:
            _add_candidate(seen, candidates, _css_attr_locator(tag, attr, str(val), bare=True))
    elem_id = attrs.get("id") or attrs.get("resource-id")
    if elem_id:
        val = str(elem_id)
        if _CSS_ID_RE.match(val) and tag and tag == tag.lower():
            _add_candidate(seen, candidates, f"{_PREFIX_CSS_ID}{val}")
        _add_candidate(seen, candidates, f"id:{val}")
    for attr in _SEMANTIC_ATTRS:
        val = attrs.get(attr)
        if val:
            _add_candidate(seen, candidates, _css_attr_locator(tag, attr, str(val)))


def _attrs_from_css(soup: Any, selector: str) -> dict[str, Any]:
    if soup is None:
        return {}
    try:
        matches = soup.select(selector)
        if len(matches) == 1:
            return dict(matches[0].attrs)
    except Exception:
        return {}
    return {}


def _attrs_from_xpath(xml_tree: Any, expr: str) -> dict[str, Any]:
    if xml_tree is None or not expr:
        return {}
    try:
        found = xml_tree.xpath(expr)
        if isinstance(found, list) and len(found) == 1 and hasattr(found[0], "attrib"):
            return dict(found[0].attrib)
    except Exception:
        return {}
    return {}


def _node_attrs_for_row(row: screen_snapshot.Row, raw_el: dict[str, Any], matcher: PageMatcher) -> dict[str, Any]:
    extra = raw_el.get("extra")
    attrs: dict[str, Any] = dict(extra) if isinstance(extra, dict) else {}
    if matcher._xml_tree is None:
        return attrs
    if row.loc.startswith("css=") and not raw_el.get("xpath"):
        attrs.update(_attrs_from_css(matcher._soup, row.loc.removeprefix("css=")))
        return attrs
    probe_xp = raw_el.get("xpath") or (row.loc.removeprefix(_PREFIX_XPATH) if row.loc.startswith((_PREFIX_XPATH, "/", "(")) else "")
    if isinstance(probe_xp, str) and probe_xp:
        attrs.update(_attrs_from_xpath(matcher._xml_tree, probe_xp))
    return attrs


def collect_candidates(
    row: screen_snapshot.Row,
    raw_el: dict[str, Any],
    matcher: PageMatcher,
) -> list[str]:
    """Collect candidate locators for one screen element from strongest to fallback."""
    seen: set[str] = set()
    candidates: list[str] = []

    tag = (row.tag or row.cls or "").lower()
    attrs = _node_attrs_for_row(row, raw_el, matcher)
    _candidates_from_attrs(attrs, tag, seen, candidates)

    if row.rid:
        if row.web and _CSS_ID_RE.match(row.rid):
            _add_candidate(seen, candidates, f"{_PREFIX_CSS_ID}{row.rid}")
        _add_candidate(seen, candidates, f"id:{row.rid}")
        _add_candidate(seen, candidates, f"//*[@{row.rid_attr}={utils.xpath_literal(row.rid)}]")

    if row.loc:
        _add_candidate(seen, candidates, row.loc)

    raw_xpath = raw_el.get("xpath")
    if isinstance(raw_xpath, str) and raw_xpath.strip():
        _add_candidate(seen, candidates, f"{_PREFIX_XPATH}{raw_xpath.strip()}" if not raw_xpath.startswith(_PREFIX_XPATH) else raw_xpath.strip())

    if row.label and not (row.holds_value and row.name != row.label):
        _add_candidate(seen, candidates, f"text={row.label}")
        _add_candidate(seen, candidates, f"{_PREFIX_TEXT_ONLY}{row.label}")

    return candidates


def analyze_element(
    row: screen_snapshot.Row,
    raw_el: dict[str, Any],
    matcher: PageMatcher,
    taken_names: Optional[set[str]] = None,
) -> ElementStabilityReport:
    """Analyze and rank all candidate locators for one screen element."""
    taken = taken_names if taken_names is not None else set()
    name = screen_snapshot.element_name(row, taken)
    taken.add(name)

    raw_candidates = collect_candidates(row, raw_el, matcher)
    scored = [
        score_locator(
            loc,
            match_count=matcher.count_matches(loc),
            holds_value=row.holds_value and row.name != row.label,
        )
        for loc in raw_candidates
    ]
    scored.sort(key=lambda c: (c.unique, c.score), reverse=True)
    recommended = next((c.locator for c in scored if c.unique), scored[0].locator if scored else None)
    best_score = scored[0].score if scored else 0
    best_grade = scored[0].grade if scored else "D"
    return ElementStabilityReport(
        ref=row.ref,
        label=row.label,
        cls=row.cls,
        suggested_name=name,
        recommended=recommended,
        best_score=best_score,
        best_grade=best_grade,
        candidates=tuple(scored),
    )


def analyze_screen(
    elements: list[dict[str, Any]],
    page_source: Optional[str] = None,
) -> tuple[screen_snapshot.Snapshot, list[ElementStabilityReport]]:
    """Build a screen snapshot and compute stability reports for every element."""
    table = screen_snapshot.RefTable()
    snap = table.snapshot(elements)
    matcher = PageMatcher(snap, page_source=page_source)
    taken: set[str] = set()
    raw_by_label_bounds = {
        (str(el.get("text") or el.get("label") or "").strip(), screen_snapshot._bounds(el.get("bounds"))): el
        for el in elements
        if isinstance(el, dict)
    }
    reports: list[ElementStabilityReport] = []
    for row in snap.all_rows:
        raw_el = raw_by_label_bounds.get((row.label, row.bounds), {})
        reports.append(analyze_element(row, raw_el, matcher, taken_names=taken))
    return snap, reports
