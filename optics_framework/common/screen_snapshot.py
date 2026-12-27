"""Screen rows with stable refs, diffs, expectation checks and locator ladders."""
import bisect
import hashlib
import re
import string
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.image_decode import decode_image
from optics_framework.common.logging_config import internal_logger, is_secret_name
from optics_framework.common.session_liveness import raise_if_session_dead

REF_RE = re.compile(r"^e\d+$")
REDACTED = "<redacted>"
_ACTIONS = ("tap", "long", "toggle", "input", "scroll")
_CSS_ID_RE = re.compile(r"^[A-Za-z_-][\w-]*$")
_BARE_TAG_RE = re.compile(r"(?:xpath=|css=)?/{0,2}[\w.:*-]+")
_PACKAGE_CHARS = string.ascii_letters + string.digits + "_."
_QUOTED_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'')
_ANCESTOR_HOP_RE = re.compile(r"ancestor::\*\[\s*\d+\s*\]")
_POSITIONAL_RE = re.compile(r"\[\s*\d+\s*\]|position\(|last\(|:nth-")
_VALUE_ATTR_RE = re.compile(r"@(?:text|label|value)\b|text\(\)|normalize-space\(")
DIFF_ROWS = 40
_TITLED_CONTAINERS = frozenset({"window", "dialog", "application", "frame", "web_area"})
REMOVED_ROWS = 10
_WINDOW_BOUNDS = "window_bounds"
_XPATH = "xpath="
_CONTEXT_ROWS = 2
_CAPTION_MAX_WORDS = 3
_NAME_MAX_WORDS = 4
# What an icon read as one character does, so a recorded element is not named after its class alone.
_GLYPH_WORDS = {
    "<": "back", "‹": "back", "←": "back", ">": "next", "›": "next", "→": "next", "×": "close", "✕": "close",
    "=": "menu", "≡": "menu", "☰": "menu", "+": "add", "♡": "like", "♥": "like",
}

Verified = Literal["pass", "fail", "unknown"]


@dataclass(frozen=True)
class Row:
    ref: str
    label: str
    cls: str
    act: tuple[str, ...]
    rid: str = ""
    rid_attr: str = "resource-id"
    loc: str = ""
    locators: tuple[str, ...] = ()
    bounds: tuple[int, int, int, int] | None = None
    window_bounds: tuple[int, int, int, int] | None = field(default=None, compare=False)
    secret: bool = False
    hint: str = ""
    holds_value: bool = False
    web: bool = False
    name: str | None = None
    offscreen: bool = False
    tag: str = ""
    state: str = ""
    ocr: bool = False
    area: str = field(default="", compare=False)
    # An OCR row's text in the latest read and its place among the engine's matches, which a tap looks it up by.
    found_as: tuple[str, int] = field(default=("", 0), compare=False)

    def __post_init__(self) -> None:
        if self.name is None:
            object.__setattr__(self, "name", self.label)


@dataclass(frozen=True)
class Snapshot:
    """The rows shown to the agent; ``all_rows`` holds every row on the screen."""

    rows: tuple[Row, ...]
    digest: str
    all_rows: tuple[Row, ...] = field(repr=False, compare=False)
    hidden: int = 0

    def row(self, ref: str) -> Row | None:
        return next((r for r in self.all_rows if r.ref == ref), None)

    def showing(self, rows: tuple[Row, ...], hidden: int) -> "Snapshot":
        """This screen with ``rows`` shown and ``hidden`` more left out."""
        return Snapshot(rows=rows, digest=self.digest, all_rows=self.all_rows, hidden=hidden)


@dataclass(frozen=True)
class Diff:
    changed: bool
    new_screen: bool
    added: tuple[Row, ...]
    removed: tuple[Row, ...]
    relabelled: tuple[tuple[Row, str], ...]


@dataclass(frozen=True)
class Check:
    text: str
    expect: Literal["present", "absent"]
    met: bool
    met_before: bool = False


@dataclass(frozen=True)
class Verdict:
    verified: Verified
    checks: tuple[Check, ...]
    untested: tuple[Check, ...]
    diff: Diff | None
    vision: bool


@dataclass(frozen=True)
class Ladder:
    """Locators for one row: ``act`` acts on it now, ``save`` goes into a recording, ``replay`` is what a replay uses."""

    act: list[str]
    save: list[str]
    by_label: bool
    replay: str
    # Which of several OCR rows with one text this is; only a tap can pass it on, as press_element's index.
    index: int = 0


class TargetError(ValueError):
    """A target the agent cannot act on; the message tells it what to do next."""

    def __init__(self, message: str, *, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


def fold(text: str) -> str:
    return " ".join(text.split()).casefold()


Box = tuple[int, int, int, int]


def _bounds(raw: Any) -> Box | None:
    if isinstance(raw, dict):
        raw = [raw.get(k) for k in ("x1", "y1", "x2", "y2")]
    try:
        x1, y1, x2, y2 = (int(float(v)) for v in raw) if isinstance(raw, (list, tuple)) else ()
    except (TypeError, ValueError):
        return None
    return x1, y1, x2, y2


def _names_secret(text: str) -> bool:
    """A secret word in ``text``, ignoring the app package of any Android resource id in it."""
    *heads, tail = text.split(":id/")
    return is_secret_name("".join(h.rstrip(_PACKAGE_CHARS) for h in heads) + tail)


def _masked(act: tuple[str, ...], label: str) -> bool:
    """A field showing a masked value such as ``••••••``."""
    return "input" in act and bool(label.strip()) and not any(c.isalnum() for c in label)


def _source_fields(el: dict, extra: dict) -> tuple[str, str, str]:
    """Label, class and id from a compact row or a full element."""
    if "label" in el and "cls" in el:
        label, raw_cls, rid = el.get("label"), el.get("cls"), el.get("rid")
    else:
        label, raw_cls, rid = el.get("text"), extra.get("class"), extra.get("resource-id")
    return str(label or "").strip(), str(raw_cls or ""), str(rid or "")


def _secret_caption(act: tuple[str, ...], before: dict | None) -> bool:
    """An input right under a short read-only caption such as "PIN"."""
    return (
        before is not None and "input" in act and not before["act"]
        and len(before["label"].split()) <= _CAPTION_MAX_WORDS and is_secret_name(before["label"])
    )


def _row_hint(hint: str, label: str, holds_value: bool, before: dict | None) -> str:
    """A value field right under a caption with the same text takes that text as its hint."""
    if hint or not (before and label and holds_value) or before["holds_value"]:
        return hint
    return label if fold(before["label"]) == fold(label) else hint


def _acts(act: Any) -> tuple[str, ...]:
    return tuple(a for a in act if a in _ACTIONS) if isinstance(act, (list, tuple)) else ()


def _is_web(loc: str, cls: str) -> bool:
    """A web row: a CSS or XPath locator, or a lower-case tag that no native path names."""
    return loc.startswith(("css=", _XPATH)) or (not loc.startswith(("/", "(")) and cls == cls.lower())


def _holds_value(act: tuple[str, ...], cls: str, label: str) -> bool:
    """An input, or a toggle whose label is its state."""
    return "input" in act or ("toggle" in act and (cls == "ToggleButton" or fold(label) in ("on", "off")))


def _state(el: dict, secret: bool) -> str:
    """What a control holds, as a row shows it: a tick, a value, or only ``(filled)`` for a secret."""
    if isinstance(el.get("checked"), bool):
        return "(checked)" if el["checked"] else "(unchecked)"
    value = str(el.get("value") or "")
    if el.get("filled") or (secret and value):
        return "(filled)"
    return f'= "{clean_label(value, keep_lines=True)}"' if value else ""


def _native_id(rid: str, el: dict, extra: dict, web: bool) -> tuple[str, str]:
    """The id and its page-source attribute; a desktop tree names its stable id ``id``."""
    if not rid and not web and extra.get("id"):
        return str(extra["id"]), "id"
    return rid, str(el.get("rid_attr") or "resource-id")


def normalize(el: dict, before: dict | None = None) -> dict | None:
    """One element from any element-list shape as Row fields, or None to drop it; ``before`` is the row above it."""
    if not isinstance(el, dict):
        return None
    extra = el.get("extra") if isinstance(el.get("extra"), dict) else {}
    label, raw_cls, rid = _source_fields(el, extra)
    short = raw_cls.rsplit(".", 1)[-1]
    cls = short.removeprefix("XCUIElementType") or short
    loc = str(el.get("loc") or ("" if "act" in el else el.get("xpath")) or "")
    web = _is_web(loc, cls)
    rid, rid_attr = _native_id(rid, el, extra, web)
    own_id = rid.rsplit("/", 1)[-1]
    if not web and label in {rid, own_id, raw_cls, cls} - {""}:
        label = ""
    act = _acts(el.get("act"))
    if not label and not act:
        return None
    holds_value = _holds_value(act, cls, label)
    hint = _row_hint(str(el.get("hint") or extra.get("hint") or "").strip(), label, holds_value, before)
    secret = _secret_row(extra, cls, act, before, (label, rid, loc, hint))
    # A native label that differs from its hint is the typed value, so the hint (even empty) names the row.
    name = hint if label and not web and holds_value and fold(label) != fold(hint) else label
    locators = tuple(x for x in (el.get("locators") or ()) if isinstance(x, str) and x)
    return {
        "label": label, "cls": cls, "act": act, "rid": rid, "rid_attr": rid_attr, "loc": loc, "locators": locators,
        "bounds": _bounds(el.get("bounds")),
        "secret": secret, "hint": hint, "holds_value": holds_value, "web": web, "name": name,
        "offscreen": el.get("offscreen") is True, "tag": raw_cls, "state": _state(el, secret), "ocr": el.get("ocr") is True,
        "area": str(extra.get("area") or ""),
        "found_as": _found_as(el),
    }


def _secret_row(extra: dict, cls: str, act: tuple[str, ...], before: dict | None, texts: tuple[str, ...]) -> bool:
    return (
        extra.get("password") is True or "SecureTextField" in cls or _masked(act, texts[0])
        or _secret_caption(act, before) or any(_names_secret(text) for text in texts)
    )


def _found_as(el: dict) -> tuple[str, int]:
    """The text and index an OCR row was read as, which a tap on it looks up."""
    if el.get("ocr") is not True:
        return "", 0
    return str(el.get("text") or ""), int(el.get("ocr_index") or 0)


def loc_stable(loc: str) -> bool:
    """False for an indexed ``(...)[n]`` or absolute ``/a/b`` path, which break when the tree changes."""
    path = loc.removeprefix(_XPATH)
    return bool(path) and not path.startswith("(") and (path.startswith("//") or not path.startswith("/"))


def _names_one_element(loc: str) -> bool:
    """False when ``loc`` is unique only by chance on this screen: indexed, absolute or a bare tag."""
    return loc_stable(loc) and not _BARE_TAG_RE.fullmatch(loc)


def _unquoted(loc: str) -> str:
    return _QUOTED_RE.sub('""', loc)


def _is_positional(bare: str) -> bool:
    """True when unquoted ``bare`` uses a sibling/element position (ignoring fixed ``ancestor::*[n]`` hops)."""
    return bool(_POSITIONAL_RE.search(_ANCESTOR_HOP_RE.sub("ancestor::*", bare)))


def _strong_loc(loc: str) -> bool:
    return _names_one_element(loc) and not _is_positional(_unquoted(loc))


def _names_by_text(loc: str, label: str) -> bool:
    """True when ``loc`` quotes the row's own text, so a new text gives a new loc."""
    return bool(label) and any(fold(a or b) == fold(label) for a, b in _QUOTED_RE.findall(loc))


def _ocr_key(label: str) -> str:
    folded = fold(label)
    return "".join(c for c in folded if c.isalnum()) or folded


def _gap(a: Box | None, b: Box | None) -> float:
    if a is None or b is None:
        return float("inf")
    return abs(a[0] + a[2] - b[0] - b[2]) / 2 + abs(a[1] + a[3] - b[1] - b[3]) / 2


def _height(box: Box | None) -> int:
    return max(box[3] - box[1], 1) if box else 0


def _nearest(placed: list[tuple[str, Box | None]], box: Box | None) -> tuple[str, Box | None] | None:
    """The placed ref nearest ``box``, when it is within a row height of it."""
    near = min(placed, key=lambda ref_box: _gap(ref_box[1], box), default=None)
    return near if near is not None and _gap(near[1], box) <= _height(box) else None


def _normalized(elements: list[dict] | None) -> list[tuple[dict, dict]]:
    """Each element that makes a row, with its Row fields."""
    read: list[tuple[dict, dict]] = []
    for el in elements or []:
        fields = normalize(el, read[-1][1] if read else None)
        if fields is not None:
            read.append((el, fields))
    return read


def _same_reading(earlier: str, now: str) -> bool:
    """Two OCR reads of one text: the same but for case or a punctuation mark read as another."""
    a, b = fold(earlier), fold(now)
    return len(a) == len(b) and all(x == y or not (x.isalnum() or y.isalnum()) for x, y in zip(a, b))


def digest(rows: Iterable[Row]) -> str:
    lines = sorted(f"{r.cls}|{r.label}|{','.join(r.act)}|{r.offscreen}|{r.state}" for r in rows)
    return hashlib.sha1("\n".join(lines).encode("utf-8"), usedforsecurity=False).hexdigest()[:6]


def _identity(
    fields: dict, window_bounds: tuple | None, context: tuple, following: tuple[str, ...], own_id: bool = False,
    unique_loc: bool = False,
) -> tuple:
    """A row's key: its id or strong loc (a native or repeated loc with the rows before it), else its place and neighbours; never a value."""
    loc, label, holds_value = fields["loc"], fields["label"], fields["holds_value"]
    if own_id and not fields["web"]:
        # A native id that no other row on the screen has names the control, whatever the text around it does.
        # A field is told apart by its hint, since its label is the text it holds: two forms can reuse one id.
        return ("id", "", fields["cls"], fields["rid"], (), fold(fields["hint"] if holds_value else label))
    if _strong_loc(loc) and not (holds_value and _VALUE_ATTR_RE.search(_unquoted(loc))):
        return _loc_identity(fields, context, unique_loc)
    if holds_value:
        # A field has the same key empty and filled, and what it filters below it does not move it.
        context = (*context, "")
    elif not label:
        context = (*context, "", *following)
    return ("pos", window_bounds, fields["cls"], fields["rid"], context, "" if holds_value else fold(label))


def _loc_identity(fields: dict, context: tuple, unique_loc: bool) -> tuple:
    """A strong loc's key: the loc alone when it is a web loc no other row has, or names the row by its own text."""
    loc, label, holds_value = fields["loc"], fields["label"], fields["holds_value"]
    # A web loc was checked in the DOM to match only this node, so text shown above it does not move it.
    # A loc that repeats in one read keeps the rows before it, so a removed copy hands its ref to no other row.
    named = (fields["web"] and unique_loc) or _names_by_text(loc, label) or (
        holds_value and _names_by_text(loc, fields["hint"]))
    return ("loc", loc, fields["cls"], fields["rid"], () if named else context, "")


def _context_label(fields: dict) -> str:
    """The text a row lends to the keys of the rows near it, or "" when that text can change."""
    label, loc = fields["label"], fields["loc"]
    if not label or fields["holds_value"] or (_strong_loc(loc) and not _names_by_text(loc, label)):
        return ""
    # A window or page title changes with the document: an editor marks it unsaved, a player names the track.
    return "" if fields["cls"].lower() in _TITLED_CONTAINERS else fold(label)


def _contexts(labels: list[str]) -> list[tuple[tuple, tuple[str, ...]]]:
    """Each row's context: the unique texts above it plus a count of repeated ones, and those below it."""
    counts = Counter(labels)
    marks = [i for i, text in enumerate(labels) if text and counts[text] == 1]
    before: list[str] = []
    since = 0
    out: list[tuple[tuple, tuple[str, ...]]] = []
    for i, text in enumerate(labels):
        after = bisect.bisect_right(marks, i)
        out.append(((*before[-_CONTEXT_ROWS:], since), tuple(labels[j] for j in marks[after:after + _CONTEXT_ROWS])))
        if text and counts[text] == 1:
            before.append(text)
            since = 0
        elif text:
            since += 1
    return out


def _ref_ranges(refs: Iterable[str]) -> str:
    runs: list[list[int]] = []
    for n in sorted(int(r[1:]) for r in refs):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ", ".join(f"e{a}" if a == b else f"e{a}–e{b}" for a, b in runs)


def _matches(row: Row, query: str) -> bool:
    """A row whose ref is the query, or whose label, name, id or role holds it ("menu", "text field")."""
    if REF_RE.match(query):
        return row.ref == query
    needle = fold(query)
    role = row.cls.replace("_", " ").casefold()
    texts = (fold(row.label), fold(row.name or ""), row.rid.rsplit("/", 1)[-1].casefold(), role)
    return any(needle in text for text in texts)


def _is_menu(row: Row) -> bool:
    return "menu" in row.cls.casefold()


def _look(fields: dict) -> tuple[str, str]:
    """What tells a row apart to the eye; rows with the same look in different areas show their area."""
    return fields["cls"], fold(fields["label"])


def _describe(row: Row) -> str:
    return f'"{clean_label(row.label)}" {row.cls}' if row.label else f"{row.cls}, no text"


class RefTable:
    """Allocates refs for one session from each row's look in the current read; refs only grow."""

    def __init__(self) -> None:
        self._next = 1
        self._refs_by_key: dict[tuple, list[str]] = {}
        self._ocr_places: dict[str, list[tuple[str, Box | None]]] = {}
        self._issued: dict[str, Row] = {}
        self.latest: Snapshot | None = None

    def _new_ref(self) -> str:
        self._next += 1
        return f"e{self._next - 1}"

    def _ref(self, key: tuple, occurrence: int) -> str:
        keyed = self._refs_by_key.setdefault(key, [])
        if occurrence == len(keyed):
            keyed.append(self._new_ref())
        return keyed[occurrence]

    def _ocr_refs(self, read: list[tuple[str, Box | None]]) -> list[str]:
        """Refs for OCR rows by text and place, so a ref never moves to another row that reads the same."""
        refs = [""] * len(read)
        groups: dict[str, list[int]] = {}
        for i, (text, _) in enumerate(read):
            groups.setdefault(text, []).append(i)
        for text, now in groups.items():
            before = self._ocr_places.get(text, [])
            if len(before) == len(now) == 1:
                refs[now[0]] = before[0][0]
                continue
            free = list(before)
            for i in now:
                near = _nearest(free, read[i][1])
                if near is not None:
                    free.remove(near)
                    refs[i] = near[0]
        refs = [ref or self._new_ref() for ref in refs]
        for text, now in groups.items():
            self._ocr_places[text] = [(refs[i], read[i][1]) for i in now]
        return refs

    def _ocr_fields(self, ref: str, fields: dict) -> dict:
        """The row's fields, with the text it was first read as when OCR now reads it with other punctuation."""
        earlier = self._issued.get(ref)
        if earlier is not None and _same_reading(earlier.label, fields["label"]):
            return {**fields, "label": earlier.label, "name": earlier.name}
        return fields

    def snapshot(self, elements: list[dict], *, max_rows: int = 80, query: str = "") -> Snapshot:
        read = _normalized(elements)
        seen: Counter = Counter()
        every: list[Row] = []
        ids = Counter(fields["rid"] for _, fields in read if fields["rid"])
        locs = Counter(fields["loc"] for _, fields in read if fields["loc"])
        areas: dict[tuple[str, str], set[str]] = {}
        for _, fields in read:
            areas.setdefault(_look(fields), set()).add(fields["area"])
        boxes = [_bounds(el.get(_WINDOW_BOUNDS, el.get("bounds"))) for el, _ in read]
        # Between camera frames OCR boxes move, so a read row is keyed by its letters and digits and its place.
        ocr_refs = iter(self._ocr_refs([(_ocr_key(f["label"]), box) for (_, f), box in zip(read, boxes) if f["ocr"]]))
        for (_, fields), bounds, (context, following) in zip(read, boxes, _contexts([_context_label(f) for _, f in read])):
            if len(areas[_look(fields)]) < 2 or fold(fields["area"]) in fold(fields["label"]):
                fields["area"] = ""
            if fields["ocr"]:
                ref = next(ocr_refs)
                fields = self._ocr_fields(ref, fields)
            else:
                key = _identity(fields, bounds, context, following, ids[fields["rid"]] == 1, locs[fields["loc"]] == 1)
                ref = self._ref(key, seen[key])
                seen[key] += 1
            row = Row(ref=ref, window_bounds=bounds, **fields)
            self._issued[row.ref] = row
            every.append(row)
        pool = [r for r in every if _matches(r, query)] if query else every
        actionable_first = sorted(range(len(pool)), key=lambda i: not pool[i].act)
        rows = tuple(pool[i] for i in sorted(actionable_first[:max_rows]))
        self.latest = Snapshot(rows=rows, digest=digest(every), all_rows=tuple(every), hidden=len(pool) - len(rows))
        return self.latest

    def _resolve_ref(self, ref: str) -> Row:
        snap = self.latest
        row = snap.row(ref) if snap else None
        if row is not None:
            return row
        if ref in self._issued:
            raise TargetError(f"{ref} ({_describe(self._issued[ref])}) is not on the current screen.", kind="stale_ref")
        refs = _ref_ranges(r.ref for r in (snap.all_rows if snap else ()))
        hint = f"current refs are {refs}" if refs else "the current screen has no refs"
        raise TargetError(f"No {ref}; {hint}.", kind="unknown_ref")

    def found_by_place(self, ref: str) -> bool:
        """True when the first locator of the row of ``ref`` does not name it: it finds what is at that place now."""
        row = self.latest.row(ref) if self.latest else None
        first = _locator_rungs(row, self.latest)[:1] if row else []
        return any(not _strong_loc(rung) for rung in first)

    def _place_key(self, ref: str) -> tuple:
        """The key of ``ref`` without what a shift of the page changes: the bounds of a ``pos`` row, the text near a ``loc`` row."""
        key = next((key for key, refs in self._refs_by_key.items() if ref in refs), ("",))
        if key[0] == "pos":
            return key[2:]
        return key[:2] if key[0] == "loc" else key

    def same_place(self, ref: str, now: "RefTable") -> bool:
        """True when the locators of the row of ``ref`` find that row on the screen that ``now`` read."""
        rungs = _locator_rungs(self.latest.row(ref), self.latest)
        there = [r for r in now.latest.all_rows if _locator_rungs(r, now.latest) == rungs]
        return len(there) == 1 and self._place_key(ref) == now._place_key(there[0].ref)

    def resolve(self, target: str) -> Row | None:
        """The row a ref or an exact label names; None means: pass the raw target through."""
        target = (target or "").strip()
        snap = self.latest
        current = snap.all_rows if snap else ()
        if REF_RE.match(target):
            return self._resolve_ref(target)
        if not target:
            return None
        matches = [r for r in current if fold(r.name) == fold(target)]
        if len(matches) > 1:
            matches = [r for r in matches if r.act] or matches
        if len(matches) > 1:
            # An open menu is in front of the screen, so its item is the one meant (Spotify's Create > Playlist).
            menu = [r for r in matches if _is_menu(r)]
            matches = menu if len(menu) == 1 else matches
        if len(matches) > 1:
            listed = ", ".join(f'{r.ref} "{clean_label(r.label)}"{_area_part(r)}' for r in matches[:8])
            raise TargetError(f'"{target}" matches {len(matches)} rows: {listed}. Pass one ref.', kind="ambiguous")
        return matches[0] if matches else None


def diff(prev: Snapshot | None, cur: Snapshot) -> Diff:
    if prev is None:
        return Diff(True, True, cur.all_rows, (), ())
    before = {r.ref: r for r in prev.all_rows}
    after = {r.ref: r for r in cur.all_rows}
    added = tuple(r for r in cur.all_rows if r.ref not in before)
    removed = tuple(r for r in prev.all_rows if r.ref not in after)
    relabelled = tuple(
        (r, before[r.ref].label) for r in cur.all_rows
        if r.ref in before and (before[r.ref].label, before[r.ref].state) != (r.label, r.state)
    )
    changed = bool(added or removed or relabelled) or prev.digest != cur.digest
    if prev.all_rows:
        new_screen = len(removed) * 2 > len(prev.all_rows) and len(added) * 2 > len(cur.all_rows)
    else:
        new_screen = bool(cur.all_rows)
    return Diff(changed, new_screen, added, removed, relabelled)


def _names_a_row(text: str, *snaps: Snapshot | None) -> bool:
    wanted = fold(text)
    return any(fold(r.label) == wanted for s in snaps if s is not None for r in s.all_rows)


def _on_screen(snap: Snapshot, text: str, whole: bool = False) -> bool:
    """A ref, a whole label when ``whole``, else a word or phrase inside any label."""
    if REF_RE.match(text):
        return snap.row(text) is not None
    wanted = fold(text)
    if whole:
        return any(fold(r.label) == wanted for r in snap.all_rows)
    return any(re.search(rf"(?<!\w){re.escape(wanted)}(?!\w)", fold(r.label)) for r in snap.all_rows if r.label)


def verify(
    ok: bool, before: Snapshot | None, after: Snapshot | None, present: Sequence[str] = (),
    absent: Sequence[str] = (), *, typed: str = "", strategy: str | None = None, exact: bool = True,
) -> Verdict:
    """Judge one action; ``after`` is None when unreadable, and an inexact target found by vision never passes."""
    vision = not exact and strategy in ("OCR", "Image")
    if after is None:
        return Verdict("unknown" if ok else "fail", (), (), None, vision)
    checks = [_check(text.strip(), expect, before, after)
              for expect, texts in (("present", present), ("absent", absent)) for text in texts or [] if text.strip()]
    untested = tuple(
        c for c in checks if fold(typed) and not c.met and c.expect == "present" and fold(c.text) == fold(typed)
    )
    kept = tuple(c for c in checks if c not in untested)
    d = diff(before, after)
    return Verdict(_verified(ok, kept, d, vision), kept, untested, d, vision)


def _check(text: str, expect: str, before: Snapshot | None, after: Snapshot) -> Check:
    # A text that is a whole label names that control, so "Send" is gone with the Send button although "release to send" stays.
    want = expect == "present"
    whole = not want and _names_a_row(text, before, after)
    return Check(text, expect, _on_screen(after, text, whole) == want,
                 before is not None and _on_screen(before, text, whole) == want)


def _verified(ok: bool, kept: tuple[Check, ...], d: Diff, vision: bool) -> Verified:
    if not ok:
        return "fail"
    if not kept:
        return "unknown"
    if not all(c.met for c in kept):
        return "unknown" if d.changed else "fail"
    # A check already met before the action proves nothing about it.
    proven = d.changed or any(c.expect == "present" and not c.met_before for c in kept)
    return "pass" if proven and not vision else "unknown"


def _locator_rungs(row: Row, snap: Snapshot) -> list[str]:
    rungs: list[str] = []
    if not _finds_by_typed_value(row):
        rungs = list(dict.fromkeys((*row.locators, *([row.loc] if row.loc else ()))))
    if _rid_is_unique(row, snap):
        rung = _rid_rung(row)
        if rung not in rungs and rung.removeprefix("css=") not in rungs:
            rungs.append(rung)
    return rungs


def _finds_by_typed_value(row: Row) -> bool:
    """A loc that finds an input by its typed value will not match on a replay."""
    return (
        "input" in row.act and row.name != row.label
        and bool(_VALUE_ATTR_RE.search(_unquoted(row.loc))) and _names_by_text(row.loc, row.label)
    )


def _rid_is_unique(row: Row, snap: Snapshot) -> bool:
    """A native loc that is not unique by name means the rid is on other nodes too."""
    rid_shared = bool(row.loc) and not row.web and not _names_one_element(row.loc)
    return bool(row.rid) and not rid_shared and sum(r.rid == row.rid for r in snap.all_rows) == 1


def _rid_rung(row: Row) -> str:
    """The locator of the row's id, with the id quoted for the CSS or XPath engine."""
    if not row.web:
        return f"//*[@{row.rid_attr}={utils.xpath_literal(row.rid)}]"
    if _CSS_ID_RE.match(row.rid):
        return f"css=#{row.rid}"
    quoted = row.rid.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\a ")
    return f'css=[id="{quoted}"]'


def _holds_secret(row: Row) -> bool:
    return row.secret and "input" in row.act


def _promote_unique_rid(row: Row, rungs: list[str]) -> list[str]:
    if not rungs or loc_stable(rungs[0]) or not row.rid:
        return rungs
    rid_rung = _rid_rung(row)
    if rid_rung in rungs[1:] and loc_stable(rid_rung):
        return [rid_rung, *(r for r in rungs if r != rid_rung)]
    return rungs


def _saved_rungs(row: Row, rungs: list[str]) -> list[str]:
    """``rungs`` with a unique id rung first when the first is unstable, then the row's name unless it is a secret."""
    saved = _promote_unique_rid(row, list(rungs))
    if row.name and not (row.name == row.label and _holds_secret(row)) and _text_rung(row.name) not in saved:
        saved.append(_text_rung(row.name))
    return saved


def _no_locator(row: Row) -> TargetError:
    return TargetError(f"{row.ref} ({_describe(row)}) has no unique locator; observe again or pass a locator.",
                       kind="no_locator")


def _label_rung(row: Row, snap: Snapshot) -> str:
    """One rung from the label of a row the source gave no locator; never from a typed value."""
    if not row.label or row.name != row.label:
        raise _no_locator(row)
    if row.ocr:
        return _text_rung(row.found_as[0] or row.label)
    same = [r for r in snap.all_rows if r.label == row.label]
    if len(same) == 1:
        return _text_rung(row.label)
    if not row.web:
        raise TargetError(f"{row.ref} has no unique locator; pick another row or pass a locator.", kind="no_locator")
    index = next(i for i, r in enumerate((r for r in same if r.cls == row.cls), 1) if r.ref == row.ref)
    return f"xpath=(//{row.cls}[normalize-space()={utils.xpath_literal(' '.join(row.label.split()))}])[{index}]"


def ladder(row: Row, snap: Snapshot, act_only: bool = False) -> Ladder:
    """The locators of ``row``; without a locator it acts by its label, unless ``act_only``."""
    live = _locator_rungs(row, snap)
    if not live and act_only:
        raise _no_locator(row)
    act = live or [_label_rung(row, snap)]
    save = _saved_rungs(row, live)
    if not live:
        save = [*act, *(r for r in save if r not in act)]
    unique = bool(row.label) and sum(r.label == row.label for r in snap.all_rows) == 1
    replay = save[-1] if unique and not loc_stable(save[0]) else save[0]
    return Ladder(act, save, not live, replay, 0 if live else row.found_as[1])


def _locator_key(locator: str) -> str:
    return "".join(locator.strip().removeprefix(_XPATH).removeprefix("css=").replace("'", '"').split())


def is_secret(row: Row | None, snap: Snapshot | None, raw: str = "") -> bool:
    """True when a value typed into ``row``, ``raw`` or, with neither, an unknown field must not be recorded."""
    if snap is not None:
        key = _locator_key(raw)
        if row is None and key:
            row = next(
                (r for r in snap.all_rows if key in {_locator_key(x) for x in (r.rid, *_locator_rungs(r, snap)) if x}),
                None,
            )
        if row is not None:
            unknown = "input" not in row.act
        else:
            unknown = not key or utils.determine_element_type(raw) in ("XPath", "CSS")
        # A value typed into no known input goes into the focused field, so any secret field on the screen counts.
        if unknown and any(_holds_secret(r) for r in snap.all_rows):
            return True
    return (row is not None and row.secret) or "SecureTextField" in raw or _names_secret(raw)


def _text_rung(label: str) -> str:
    return label if utils.determine_element_type(label) == "Text" else f"text={label}"


def recordable_present(present: Sequence[str], snap: Snapshot) -> tuple[list[str], list[str]]:
    """``present`` items as ``assert_presence`` elements, and notes for the items left out."""
    items: list[str] = []
    notes: list[str] = []
    for item in (raw.strip() for raw in present):
        if item:
            element, note = _recordable(item, snap)
            items += [element] if element else []
            notes += [note] if note else []
    return items, notes


def _recordable(item: str, snap: Snapshot) -> tuple[str, str]:
    """One ``present`` item as an element, or the note on why it is left out."""
    if REF_RE.match(item):
        row = snap.row(item)
        rungs = _saved_rungs(row, _locator_rungs(row, snap)) if row is not None else []
        if rungs:
            return rungs[0], ""
        why = "is not on the screen" if row is None else "has no locator or text"
        return "", f"{item} {why}, so it was not recorded"
    if utils.is_terminal_locator(item) or utils.determine_element_type(item) != "Text":
        return item, ""
    text = fold(item.removeprefix("text="))
    row = next((r for r in snap.all_rows if r.label and fold(r.label) == text), None)
    if row is not None:
        return _text_rung(row.label), ""
    return "", f'"{item}" is not the whole text of a row, so it was not recorded'


def snake_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text).lower())


def element_name(row: Row, taken: set[str]) -> str:
    """A unique snake_case element name such as ``sign_in_button``; never a secret input's own label."""
    own = "" if _holds_secret(row) and row.name == row.label else row.name
    words = _name_words(row, own)
    suffix = snake_words(row.cls)
    if suffix and words[-len(suffix):] != suffix:
        words += suffix
    base = "_".join(words) or "element"
    name, n = base, 2
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    return name


def _name_words(row: Row, own: str) -> list[str]:
    words = [w for w in re.findall(r"[a-z0-9]+", own.lower()) if not w.isdigit()][:_NAME_MAX_WORDS]
    return words or _GLYPH_WORDS.get(own.strip(), "").split() or snake_words(row.rid.rsplit("/", 1)[-1]) or snake_words(row.hint)


def clean_label(label: str, limit: int = 80, keep_lines: bool = False) -> str:
    """``label`` on one line; ``keep_lines`` shows each line break of a field's text as \\n."""
    lines = [" ".join(line.split()) for line in label.splitlines()] if keep_lines else [" ".join(label.split())]
    text = "\\n".join(line for line in lines if line).replace('"', "'")
    return text[:limit] + "…" if len(text) > limit else text


def _label_part(label: str, keep_lines: bool = False) -> str:
    return f'"{clean_label(label, keep_lines=keep_lines)}"' if label.strip() else "(no text)"


def hide(text: str, secret: str) -> str:
    return text.replace(secret, REDACTED) if secret else text


def effect(d: Diff, secret: str) -> str:
    """What a step changed, for the NL history: relabelled rows first, then rows added and removed."""
    if d.new_screen:
        return "new screen"
    if not d.changed:
        return "screen unchanged"

    def shown(text: str) -> str:
        return f'"{clean_label(hide(text, secret), 40)}"'

    items = [f"{shown(old)}→{shown(row.label)}" for row, old in d.relabelled]
    items += [f"+{shown(r.label)}" for r in d.added if r.label] + [f"-{shown(r.label)}" for r in d.removed if r.label]
    rest = len(d.added) + len(d.removed) + len(d.relabelled) - len(items[:3])
    return "changed " + ", ".join([*items[:3], *([f"{rest} more"] if rest else [])])


def _area_part(row: Row) -> str:
    return f' in "{clean_label(row.area)}"' if row.area else ""


def render_row(row: Row) -> str:
    act = f"[{','.join(row.act)}]" if row.act else ""
    rid = f"#{row.rid.rsplit('/', 1)[-1]}" if row.rid else ""
    offscreen = "(off-screen)" if row.offscreen else ""
    parts = (row.ref, row.cls, _label_part(row.label, row.holds_value), act, row.state, rid, offscreen)
    return " ".join(p for p in parts if p) + _area_part(row)


def _row_lines(snap: Snapshot) -> list[str]:
    lines = [render_row(r) for r in snap.rows]
    if snap.hidden:
        lines.append(f'… {snap.hidden} more rows hidden; observe(query="…") to find one')
    return lines


def render_rows(snap: Snapshot) -> str:
    count = len(snap.rows)
    return "\n".join([f"screen {snap.digest} · {count} row{'' if count == 1 else 's'}", *_row_lines(snap)])


def prompt_rows(snap: Snapshot) -> list[str]:
    """``snap`` for an LLM prompt: its rows, then a line for the rows left out."""
    lines = [render_rows(snap.showing(snap.rows, 0))]
    if snap.hidden:
        lines.append(f"… {snap.hidden} more rows not listed; `target` also takes an element's exact visible text.")
    return lines


def listed_added(d: Diff) -> tuple[Row, ...]:
    """The added rows a reply lists: at most ``DIFF_ROWS``, controls before text, in screen order."""
    order = sorted(range(len(d.added)), key=lambda i: (not d.added[i].act, not _is_menu(d.added[i]), d.added[i].offscreen))
    return tuple(d.added[i] for i in sorted(order[:DIFF_ROWS]))


def render_diff(d: Diff, cur: Snapshot) -> str:
    if d.new_screen:
        return "\n".join([f"screen {cur.digest} · new screen", *_row_lines(cur)])
    if not d.changed:
        return f"screen {cur.digest} · unchanged"
    lines = [f"screen {cur.digest} · changed (+{len(d.added)} -{len(d.removed)} ~{len(d.relabelled)})"]
    added = listed_added(d)
    # A changed row is what the action did to a control, so it comes first.
    lines += [f"~ {render_row(r)}" + (f" (was {_label_part(old)})" if old != r.label else "") for r, old in d.relabelled]
    lines += [f"+ {render_row(r)}" for r in added]
    if len(d.added) > len(added):
        lines.append(f'… {len(d.added) - len(added)} more added rows; observe(query="…") to find one')
    lines += [f"- {r.ref} {_label_part(r.label)}" for r in d.removed[:REMOVED_ROWS]]
    if len(d.removed) > REMOVED_ROWS:
        lines.append(f"- … {len(d.removed) - REMOVED_ROWS} more removed rows")
    return "\n".join(lines)


def read_screen(action_keyword: Any, png: bytes | None = None) -> list[dict] | None:
    """Compact screen elements, each with unscaled ``window_bounds`` for ref identity, or None; E0106 if dead."""
    if action_keyword is None:
        return None
    try:
        elements = action_keyword.strategy_manager.get_interactive_elements(None, compact=True)
    except OpticsError as exc:
        raise_if_session_dead(exc)
        if exc.code == Code.E0305:
            raise
        internal_logger.debug("Structured screen elements unavailable: %s", exc)
        return None
    for el in elements or []:
        if isinstance(el, dict) and "bounds" in el:
            el[_WINDOW_BOUNDS] = el["bounds"]
    element_source = action_keyword.element_source
    utils.scale_interactive_element_bounds(elements, element_source, _scaling_frame(element_source, png))
    return elements


def _scaling_frame(element_source: Any, png: bytes | None) -> Any:
    """The decoded screenshot Appium bounds are scaled against, or None."""
    if not png or not utils.is_appium_source(element_source):
        return None
    try:
        return decode_image(png)
    except OpticsError as exc:
        internal_logger.debug("Bounds left unscaled: %s", exc)
        return None
