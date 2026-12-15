"""Every locator that can name one element on the screen, and what each one finds as the screen changes.

A locator is judged by what it does, not by its shape: each candidate is counted by the element source that
would look it up, and resolved through ``StrategyManager.locate``, the path a replay takes. Its hit is the same
element when the hit's centre lies in the target's box, so DOM, OCR and image results are judged alike. After a
change to the screen the target is where most of the candidates that named it alone before now land (the
multi-locator vote of Leotta et al., ICST 2015), so the app's own page is never marked or written to.
"""
import re
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from optics_framework.common import utils
from optics_framework.common.driver_interface import ScreenChange
from optics_framework.common.error import Code, OpticsError, is_element_not_found
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.screen_snapshot import (
    REDACTED, _is_positional, _locator_key, _names_by_text, _names_secret, _text_rung, _unquoted, normalize,
)
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.strategies import ImageDetectionStrategy, StrategyManager, TextDetectionStrategy

Box = tuple[float, float, float, float]

REREAD = "reread"
NOW = "now"
# An attribute that holds what is typed, what runs, or native layout/state rather than a stable name.
_NOT_A_NAME = re.compile(
    r"^(value|style|on\w+|bounds|x|y|width|height|index|package|"
    r"enabled|clickable|checkable|checked|focusable|focused|scrollable|"
    r"long-clickable|selected|displayed|visible|drawing-order|password|accessible)$",
    re.IGNORECASE,
)
# The attribute a CSS ``[name=...]`` or XPath ``[@name=...]`` test reads, and CSS ``#id`` / ``.class`` steps.
_NAMED_BY = re.compile(r"\[@?([A-Za-z_][\w.:\-]*)\s*[~|^$*]?=")
_CSS_ID = re.compile(r"(?:^|[\s>+~(=])[\w-]*#[A-Za-z_\\]")
_CSS_CLASS = re.compile(r"(?:^|[\s>+~(=])[\w-]*\.[A-Za-z_-]")
# An attribute or tag name XPath can spell; others (Angular's [x], Vue's @click) cannot be looked up by name.
_XML_NAME = re.compile(r"^[A-Za-z_][\w.\-]*$")


class Found(StrEnum):
    SAME = "same"
    OTHER = "other"
    NONE = "none"
    NOT_CHECKED = "not_checked"


class Kind(StrEnum):
    """What a candidate names the element by; the order is the tie-break among candidates that measured the same."""

    DATA = "data-attr"
    ID = "id"
    ATTRIBUTE = "attribute"
    TEXT = "text"
    SOURCE = "source"
    CLASS = "class"
    OCR = "ocr"
    IMAGE = "image"
    POSITION = "position"


_TIE_BREAK = list(Kind)


@dataclass(frozen=True)
class Candidate:
    locator: str
    kind: Kind
    saved: bool = False


@dataclass
class Result:
    look: str
    count: int | None
    found: Found
    why: str = ""

    def as_dict(self) -> dict[str, Any]:
        reply: dict[str, Any] = {"look": self.look, "count": self.count, "found": self.found.value}
        if self.why:
            reply["why"] = self.why
        return reply


@dataclass
class Look:
    name: str
    change: ScreenChange | None = None
    size: tuple[int, int] | None = None
    ran: bool = False
    why: str = ""
    target: Box | None = None
    agree: tuple[int, int] = (0, 0)


@dataclass
class Target:
    row: dict[str, Any]
    box: Box
    label: str
    cls: str
    secret: bool


@dataclass
class Screen:
    """What the measurement reads and changes; ``read`` returns ``(count, hit_box)``."""

    read: Callable[[str], tuple[int | None, Box | None]]
    vary: Callable[[ScreenChange, tuple[int, int] | None], Callable[[], None]]


@dataclass
class Report:
    target: Target
    looks: list[Look]
    candidates: list[Candidate]
    results: list[list[Result]] = field(default_factory=list)

    def order(self) -> list[int]:
        """Candidate indexes, best first: looks survived, then one match on every checked look, then fewest matches, then the kind."""
        def key(i: int) -> tuple[int, bool, float, int]:
            checked = [r for r in self.results[i] if r.found is not Found.NOT_CHECKED]
            survived = sum(r.found is Found.SAME for r in checked)
            unique = bool(checked) and all(r.count == 1 for r in checked)
            # An unknown count is never fewer matches than a known one.
            most = max((float("inf") if r.count is None else r.count for r in checked), default=float("inf"))
            return -survived, not unique, most, _TIE_BREAK.index(self.candidates[i].kind)
        return sorted(range(len(self.candidates)), key=key)

    def as_dict(self) -> dict[str, Any]:
        candidates = []
        for candidate, results in zip(self.candidates, self.results):
            checked = [r for r in results if r.found is not Found.NOT_CHECKED]
            candidates.append({
                "locator": candidate.locator, "kind": candidate.kind.value, "saved": candidate.saved,
                "results": [r.as_dict() for r in results],
                "survived": sum(r.found is Found.SAME for r in results), "checked": len(checked),
                "broke_on": [r.look for r in checked if r.found in (Found.OTHER, Found.NONE)],
            })
        return {
            "target": {"label": self.target.label, "cls": self.target.cls, "bounds": list(self.target.box),
                       "secret": self.target.secret},
            "looks": [_look_dict(look) for look in self.looks],
            "candidates": candidates,
            "order": self.order(),
            "tie_break": "kind: " + ", ".join(kind.value for kind in _TIE_BREAK),
        }


def _look_dict(look: Look) -> dict[str, Any]:
    reply: dict[str, Any] = {"name": look.name, "ran": look.ran}
    if look.why:
        reply["why"] = look.why
    if look.ran and look.name != NOW:
        reply["target"] = "followed" if look.target else "lost"
        reply["agree"] = f"{look.agree[0]} of {look.agree[1]}"
    return reply


def looks_from(requested: Sequence[str | dict[str, Any]]) -> list[Look]:
    """``now`` and then each requested look: ``reread``, a ``ScreenChange`` name, or ``{"name": "viewport", "size": [w, h]}``."""
    looks = [Look(NOW)]
    for item in requested:
        name, size = (item, None) if isinstance(item, str) else (str(item.get("name", "")), item.get("size"))
        if name == REREAD:
            looks.append(Look(f"{REREAD} {sum(look.name.startswith(REREAD) for look in looks) + 1}"))
            continue
        try:
            change = ScreenChange(name)
        except ValueError as e:
            raise ValueError(f"'{name}' is not a look; use {REREAD} or one of {', '.join(ScreenChange)}.") from e
        looks.append(Look(name, change, tuple(int(v) for v in size) if size else None))
    return looks


def _box(bounds: Any) -> Box | None:
    if isinstance(bounds, dict) and {"x1", "y1", "x2", "y2"} <= bounds.keys():
        return bounds["x1"], bounds["y1"], bounds["x2"], bounds["y2"]
    if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
        return tuple(bounds)
    return None


def _area(box: Box) -> float:
    return (box[2] - box[0]) * (box[3] - box[1])


def _holds(box: Box, point: tuple[float, float]) -> bool:
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def _centre(box: Box) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def target_at(rows: Sequence[dict[str, Any]], point: tuple[float, float]) -> Target | None:
    """The smallest row whose box holds ``point``: the element a click there lands on."""
    holding = [(box, row) for row in rows if (box := _box(row.get("bounds"))) and _holds(box, point)]
    if not holding:
        return None
    box, row = min(holding, key=lambda pair: _area(pair[0]))
    fields = normalize(row) or {}
    secret = bool(fields.get("secret")) or _types_secret(row)
    label = str(fields.get("name") or fields.get("label") or "")
    return Target(row, box, REDACTED if secret else label, _tag(row), secret)


def _row_cls(row: dict[str, Any], extra: dict[str, Any]) -> str:
    for mapping, key in ((row, "cls"), (row, "class"), (extra, "class"), (extra, "type")):
        if value := mapping.get(key):
            return str(value).lower()
    return ""


def _types_secret(row: dict[str, Any]) -> bool:
    extra = row.get("extra")
    extra_map = extra if isinstance(extra, dict) else {}
    if utils.to_bool(extra_map.get("password")) or "securetextfield" in _row_cls(row, extra_map):
        return True
    if utils.is_password_field(extra_map):
        return True
    values = [extra_map.get(k) for k in ("id", "name", "resource-id", "placeholder", "aria-label")]
    values.extend(row.get(k) for k in ("rid", "loc", "xpath"))
    return any(_names_secret(v) for v in values if isinstance(v, str) and v)


def _tag(row: dict[str, Any]) -> str:
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    tag = str(extra.get("tag") or row.get("class") or "")
    return tag if _XML_NAME.match(tag) else "*"


def _attribute_xpath(tag: str, name: str, value: str) -> str:
    return f"xpath=//{tag}[@{name}={utils.xpath_literal(value)}]"


def _class_xpath(tag: str, token: str) -> str:
    return f"xpath=//{tag}[contains(concat(' ', normalize-space(@class), ' '), {utils.xpath_literal(f' {token} ')})]"


def _kind_of(locator: str, label: str) -> Kind:
    """The kind of a locator Optics did not build here: a saved one or the source's own."""
    bare = _unquoted(locator)
    if _is_positional(bare):
        return Kind.POSITION
    if utils.determine_element_type(locator) == "Image":
        return Kind.IMAGE
    if utils.parse_text_only_prefix(locator)[1]:
        return Kind.OCR
    if locator.lower().startswith(("id:", "id=")):
        return Kind.ID
    return _selector_kind(locator, bare, label)


def _selector_kind(locator: str, bare: str, label: str) -> Kind:
    if utils.determine_element_type(locator) == "Text":
        return Kind.TEXT
    if named := _NAMED_BY.search(bare):
        attr = named.group(1)
        return Kind.TEXT if attr.lower() == "text" else _attribute_kind(attr)
    if label and _names_by_text(locator, label):
        return Kind.TEXT
    if _CSS_ID.search(bare):
        return Kind.ID
    return Kind.CLASS if _CSS_CLASS.search(bare) else Kind.SOURCE


def _attribute_kind(name: str) -> Kind:
    if name.startswith("data-"):
        return Kind.DATA
    return Kind.ID if name in ("id", "resource-id") else Kind.ATTRIBUTE


def _names(extra: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """The attributes that name the element: set, spelled as XPath can, and not a typed value, a style or a script."""
    for name, value in extra.items():
        if name in ("tag", "class") or not isinstance(value, str) or not value.strip():
            continue
        if _XML_NAME.match(name) and not _NOT_A_NAME.match(name):
            yield name, value


_SECRET_FORBIDDEN_KINDS = frozenset({Kind.TEXT, Kind.OCR, Kind.IMAGE})
_TEXT_PREDICATE = re.compile(r"(?:normalize-space\s*\(|text\s*\(\)|@text\b|:has-text\(|^text=)", re.IGNORECASE)
_VALUE_PREDICATE = re.compile(r"(?:@value(?![\w.:-])|\[\s*value\s*[~|^$*]?=)", re.IGNORECASE)


def _classification_label(target: Target) -> str:
    """Original label text for classifying text-bearing locators even when ``target.label`` is redacted."""
    if target.label and target.label != REDACTED:
        return target.label
    fields = normalize(target.row) or {}
    return str(fields.get("name") or fields.get("label") or target.row.get("text") or target.row.get("label") or "")


def _own_candidates(target: Target, cls_label: str) -> Iterator[Candidate]:
    row, tag = target.row, _tag(target.row)
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    for name, value in _names(extra):
        yield Candidate(_attribute_xpath(tag, name, value), _attribute_kind(name))
    for token in str(extra.get("class") or "").split():
        yield Candidate(_class_xpath(tag, token), Kind.CLASS)
    yield from _text_candidates(target, tag)
    for locator in (row.get("loc"), row.get("xpath"), *(row.get("locators") or ())):
        if isinstance(locator, str) and locator:
            yield Candidate(locator, _kind_of(locator, cls_label))


def _text_candidates(target: Target, tag: str) -> Iterator[Candidate]:
    if not target.label or target.secret:
        return
    # Never offer a typed input value (e.g. a PIN in <input type=text value="1234">) as a text locator.
    if target.row.get("value") and target.label == str(target.row.get("value")):
        return
    yield Candidate(_text_rung(target.label), Kind.TEXT)
    extra = target.row.get("extra") if isinstance(target.row.get("extra"), dict) else {}
    if tag != "*" and extra.get("tag"):
        yield Candidate(f"xpath=//{tag}[normalize-space()={utils.xpath_literal(' '.join(target.label.split()))}]", Kind.TEXT)


def candidates_for(target: Target, saved: Sequence[str] = (), ocr: bool = False, image: str | None = None) -> list[Candidate]:
    """``saved`` in its own order, then what the element's row names it by, then OCR text and an image name.

    A secret field gets no text, OCR or image candidate: any of those would carry what the field shows.
    """
    cls_label = _classification_label(target)
    found: list[Candidate] = [
        Candidate(locator, _kind_of(locator, cls_label), saved=True) for locator in saved
    ]
    found.extend(_own_candidates(target, cls_label))
    if target.secret:
        found = [
            candidate
            for candidate in found
            if candidate.kind not in _SECRET_FORBIDDEN_KINDS
            and not _VALUE_PREDICATE.search(candidate.locator)
            and not (
                cls_label
                and _TEXT_PREDICATE.search(candidate.locator)
                and _names_by_text(candidate.locator, cls_label)
            )
        ]
    else:
        if ocr and target.label:
            found.append(Candidate(f"TEXT_ONLY:{target.label}", Kind.OCR))
        if image:
            found.append(Candidate(image, Kind.IMAGE))
    seen: set[str] = set()
    unique = []
    for candidate in found:
        # The same locator spelled with other quotes or an engine prefix is checked once.
        key = _locator_key(candidate.locator)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


@dataclass
class _Read:
    """One candidate on one look: its count and hit, or why it was not read."""

    count: int | None = None
    hit: Box | None = None
    skipped: str = ""


def _read(screen: Screen, locator: str) -> _Read:
    try:
        count, hit = screen.read(locator)
        return _Read(count, hit)
    except OpticsError as e:
        raise_if_session_dead(e)
        if is_element_not_found(e.code):
            return _Read(0, None)
        return _Read(skipped=e.message)


def _judge(look: Look, read: _Read) -> Result:
    if read.skipped:
        return Result(look.name, None, Found.NOT_CHECKED, read.skipped)
    why = "" if read.count is not None else "the element sources cannot count this locator"
    if read.hit is None:
        return Result(look.name, read.count, Found.NONE, why)
    if look.target is None:
        return Result(look.name, read.count, Found.NOT_CHECKED, "the target was lost on this look")
    return Result(look.name, read.count, Found.SAME if _holds(look.target, _centre(read.hit)) else Found.OTHER, why)


def _follow(voters: list[int], reads: list[_Read]) -> tuple[Box | None, tuple[int, int]]:
    """The box most voters' hits land in, when more than half of them do; None when no box has a majority."""
    landed = [hit for i in voters if (hit := reads[i].hit) is not None]
    best, votes = None, 0
    for box in landed:
        inside = sum(_holds(box, _centre(other)) for other in landed)
        if inside > votes:
            best, votes = box, inside
    return (best if votes * 2 > len(voters) else None), (votes, len(voters))


def _keep_screen() -> None:
    """The undo of a look that changed nothing."""


def _vary(screen: Screen, look: Look) -> Callable[[], None] | None:
    """Make the look's change; None, with the reason on the look, when the driver cannot make it."""
    if look.change is None:
        return _keep_screen
    try:
        return screen.vary(look.change, look.size)
    except OpticsError as e:
        raise_if_session_dead(e)
        look.why = e.message
        return None


_OUT_OF_TIME = "out of time"


def _read_all(
    screen: Screen, candidates: list[Candidate], deadline: float, clock: Callable[[], float],
) -> list[_Read]:
    return [_read(screen, c.locator) if clock() < deadline else _Read(skipped=_OUT_OF_TIME) for c in candidates]


def _not_checked_results(report: Report, look_name: str, why: str) -> None:
    for results in report.results:
        results.append(Result(look_name, None, Found.NOT_CHECKED, why))


def _run_look(
    screen: Screen, look: Look, candidates: list[Candidate], deadline: float, clock: Callable[[], float],
) -> list[_Read] | None:
    undo = _vary(screen, look)
    if undo is None:
        return None
    raised: BaseException | None = None
    try:
        return _read_all(screen, candidates, deadline, clock)
    except BaseException as exc:
        raised = exc
        raise
    finally:
        try:
            undo()
        except Exception as undo_err:
            if raised is None:
                raise_if_session_dead(undo_err)
                raise
            internal_logger.debug("Ignoring %s undo failure while unwinding %s: %s", look.name, raised, undo_err)


def measure(
    screen: Screen,
    target: Target,
    candidates: list[Candidate],
    looks: list[Look],
    timeout_s: float,
    *,
    clock: Callable[[], float] = time.perf_counter,
    deadline: float | None = None,
) -> Report:
    """Check every candidate on every look; what the deadline leaves is ``not_checked``, never a pass."""
    limit = clock() + timeout_s if deadline is None else deadline
    report = Report(target, looks, candidates, [[] for _ in candidates])
    voters: list[int] = []
    for look in looks:
        if clock() >= limit:
            look.why = _OUT_OF_TIME
            _not_checked_results(report, look.name, _OUT_OF_TIME)
            continue
        reads = _run_look(screen, look, candidates, limit, clock)
        if reads is None:
            _not_checked_results(report, look.name, "the look did not run")
            continue
        look.ran = True
        look.target, look.agree = (target.box, (0, 0)) if look.name == NOW else _follow(voters, reads)
        for results, read in zip(report.results, reads):
            results.append(_judge(look, read))
        if look.name == NOW:
            voters = _voters(report)
    return report


def _voters(report: Report) -> list[int]:
    """The candidates that named the target alone (or, for OCR and image, at all): they follow it on later looks.

    A positional locator does not vote: it names a place, and a reorder moves the element out of that place.
    """
    return [
        i for i, results in enumerate(report.results)
        if results[0].found is Found.SAME and results[0].count in (1, None) and report.candidates[i].kind is not Kind.POSITION
    ]


def _applicable_sources(manager: StrategyManager, element_type: str, resolved: str) -> list[Any]:
    seen: set[int] = set()
    sources: list[Any] = []
    for strategy in manager.locator_strategies:
        if isinstance(strategy, (TextDetectionStrategy, ImageDetectionStrategy)):
            continue
        src = getattr(strategy, "element_source", None)
        if src is not None and id(src) not in seen and strategy.supports(element_type, src) and strategy.can_assert(resolved):
            seen.add(id(src))
            sources.append(src)
    return sources


def _count_one(source: Any, resolved: str) -> int | None:
    try:
        return source.count(resolved)
    except Exception as e:
        raise_if_session_dead(e)
        if isinstance(e, OpticsError) and is_element_not_found(e.code):
            return 0
        return None


def _source_counts(manager: StrategyManager, locator: str) -> tuple[dict[int, int | None], bool]:
    bare, text_only = utils.parse_text_only_prefix(locator)
    element_type = utils.determine_element_type(locator)
    if text_only or element_type == "Image":
        return {}, False
    resolved = utils.resolve_locator(bare)
    counts = {id(src): _count_one(src, resolved) for src in _applicable_sources(manager, element_type, resolved)}
    ocr_can_find = element_type == "Text" and reads_text(manager)
    all_zero = bool(counts) and not ocr_can_find and all(c == 0 for c in counts.values())
    return counts, all_zero


def _hit_with_owner(manager: StrategyManager, locator: str) -> tuple[Box | None, Any]:
    """The box and owning source of what a replay of ``locator`` acts on: the first result of ``StrategyManager.locate``."""
    for result in manager.locate(locator):
        if isinstance(result.value, tuple):
            x, y = result.value[:2]
            return (x, y, x, y), None
        # A page-source reader can find a node it cannot measure; another source of the session may measure it.
        owner = result.strategy.element_source
        sources = [owner, *(s for s in manager.element_source.instances if s is not owner)]
        bbox = next((box for s in sources if (box := s.get_bbox_for_element(result.value)) is not None), None)
        if bbox is None:
            raise OpticsError(Code.W0203, message="The source found it but cannot say where it is on the screen.")
        (x1, y1), (x2, y2) = bbox
        return (x1, y1, x2, y2), owner
    return None, None


def read_locator(manager: StrategyManager, locator: str) -> tuple[int | None, Box | None]:
    """Count on the source that finds ``locator``, and its hit box; skips lookup only when every source counts 0."""
    counts, all_zero = _source_counts(manager, locator)
    if all_zero:
        return 0, None
    hit, owner = _hit_with_owner(manager, locator)
    if hit is None:
        return 0, None
    return (counts.get(id(owner)) if owner is not None else None), hit


def _vary_driver(driver: Any, change: ScreenChange, size: tuple[int, int] | None) -> Callable[[], None]:
    active = driver.active_instance if isinstance(driver, InstanceFallback) else driver
    if active is None:
        raise OpticsError(Code.E0101, message="No driver is configured for this session.")
    return active.vary_screen(change, size)


def screen_of(manager: StrategyManager, driver: Any) -> Screen:
    """The reads and changes of one session's screen, through the paths its keywords take."""
    return Screen(
        read=lambda locator: read_locator(manager, locator),
        vary=lambda change, size: _vary_driver(driver, change, size),
    )


def reads_text(manager: StrategyManager) -> bool:
    return any(isinstance(s, TextDetectionStrategy) and s.text_detection is not None for s in manager.locator_strategies)


def matches_images(manager: StrategyManager) -> bool:
    return any(isinstance(s, ImageDetectionStrategy) and s.image_detection is not None for s in manager.locator_strategies)


def crop_png(manager: StrategyManager, box: Box) -> bytes | None:
    """The target as the screen shows it now, in the screenshot's pixels; None when there is no screenshot."""
    try:
        frame = manager.capture_screenshot()
    except OpticsError as e:
        raise_if_session_dead(e)
        return None
    source = next(iter(manager.element_source.instances), None)
    box_in_shot = (int(box[0]), int(box[1])), (int(box[2]), int(box[3]))
    scaled = utils.scale_bboxes_for_screenshot([box_in_shot], source, frame)[0] or box_in_shot
    (x1, y1), (x2, y2) = scaled
    height, width = frame.shape[:2]
    x1, y1, x2, y2 = max(0, x1), max(0, y1), min(width, x2), min(height, y2)
    if x2 <= x1 or y2 <= y1:
        return None
    return utils.encode_numpy_to_png_bytes(frame[y1:y2, x1:x2])
