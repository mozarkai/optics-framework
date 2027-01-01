"""Exact matching of a text locator: against OCR detections, the same for every OCR engine, and against element labels."""
import math
import re
import unicodedata
from collections.abc import Iterable, Sequence
from itertools import accumulate, takewhile
from operator import itemgetter
from typing import NamedTuple

# Scripts written without spaces between words: each character is a token there.
_UNSPACED = (
    (0x0E00, 0x0EFF), (0x1000, 0x109F), (0x1780, 0x17FF), (0x3040, 0x30FF), (0x31F0, 0x31FF),
    (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0xFF66, 0xFF9F), (0x20000, 0x3FFFF),
)

Point = tuple[int, int]


class TextMatch(NamedTuple):
    center: Point
    box: tuple[Point, Point]


class _Band(NamedTuple):
    """Where a detection's text runs: its midline from ``(x0, y0)`` to ``(x1, y1)``, and the box's horizontal extent,
    ``left`` to ``right``, over which the tokens share out the text."""
    x0: float
    y0: float
    x1: float
    y1: float
    left: float
    right: float

    @property
    def level(self) -> bool:
        return self.y0 == self.y1

    def along(self, x: float) -> float:
        """Where a point of the box's extent falls on the midline, as an x of the frame."""
        if self.right <= self.left:
            return x
        return self.x0 + (x - self.left) / (self.right - self.left) * (self.x1 - self.x0)

    def at(self, x: float) -> float:
        """The midline's y at ``x``."""
        return self.y0 + (self.y1 - self.y0) * (x - self.x0) / (self.x1 - self.x0) if self.x1 > self.x0 else self.y0


class _Token(NamedTuple):
    text: str
    left: float
    top: float
    right: float
    bottom: float
    detection: int
    order: int
    band: _Band


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


_LOOK_ALIKES = str.maketrans(
    dict.fromkeys("‘’‛′", "'") | dict.fromkeys("“”„″", '"')
    | dict.fromkeys("‐‑‒–—−", "-")
)
_CLOSING_PUNCTUATION = ".,:;!?…"
_BULLETS = "•·∙‣*"
_CHEVRONS = ">›»→"
# Signs that say something about the number beside them, such as a temperature or a price going down.
_NUMBER_SYMBOLS = "°▲△▴▼▽▾"
# Signs that belong to the word before them, as in ``A+``, ``C#`` or ``Terms &``.
_TRAILING_SIGNS = "+-#%&/="
# A word without tall letters, such as "no", has a box about two thirds as tall as its neighbour's.
_SHORT_WORD_ALLOWANCE = 1.5
_JOINING_HYPHEN = re.compile(r"(?<=[^\W\d_])-(?=[^\W\d_])")


def _visible(text: str) -> str:
    return "".join(char for char in _normalized(text) if unicodedata.category(char) != "Cf").translate(_LOOK_ALIKES)


def _label_key(text: str) -> str:
    """A label as a person reads it: no invisible characters; case, spacing, quotes, ``&`` and a hyphen inside a word
    folded; no closing punctuation."""
    folded = _JOINING_HYPHEN.sub("", _visible(text).casefold().replace("&", " and "))
    return " ".join(folded.split()).rstrip(_CLOSING_PUNCTUATION).rstrip()


def same_label(have: str, wanted: str) -> bool:
    """Whether two labels read the same: equal as written, else equal once normalized, with or without their spaces."""
    if have == wanted:
        return True
    have_key, wanted_key = _label_key(have), _label_key(wanted)
    return bool(wanted_key) and (have_key == wanted_key or have_key.replace(" ", "") == wanted_key.replace(" ", ""))


def holds_words(have: str, wanted: str, ignore_case: bool = True) -> bool:
    """Whether label ``have`` shows the words of ``wanted`` whole and side by side, so ``Sign in`` is in
    ``Sign in with email`` but ``Account Found`` is not in ``Account Not Found``."""
    have_words, wanted_words = _label_words(have, ignore_case), _label_words(wanted, ignore_case)
    size = len(wanted_words)
    return size > 0 and any(have_words[i:i + size] == wanted_words for i in range(len(have_words) - size + 1))


def holds_phrase(have: str, wanted: str, ignore_case: bool = True) -> bool:
    """``holds_words`` for a phrase of two or more words: one word alone, such as ``Login``, never picks a longer label
    such as ``Login, it appears you already have an account``."""
    words = _label_words(wanted, ignore_case)
    return sum(_in_word(word[0]) for word in words) >= 2 and holds_words(have, wanted, ignore_case)


def _label_words(text: str, ignore_case: bool) -> list[str]:
    """Its words and signs, so ``A+`` and ``A-`` or ``₹500`` and ``$500`` stay apart, without closing punctuation."""
    visible = (_visible(text).casefold() if ignore_case else _visible(text)).rstrip(_CLOSING_PUNCTUATION + " ")
    return [visible[start:end] for start, end in token_spans(visible)]


def _in_word(char: str) -> bool:
    return char == "_" or unicodedata.category(char)[0] in "LNM"


def _unspaced(char: str) -> bool:
    return any(low <= ord(char) <= high for low, high in _UNSPACED)


def _joins_word(char: str) -> bool:
    return _in_word(char) and not _unspaced(char)


def _word_goes_on(text: str, i: int) -> bool:
    """A letter, or an apostrophe between letters as in ``can't``."""
    return _joins_word(text[i]) or (text[i] in "'’" and i + 1 < len(text) and _joins_word(text[i + 1]))


def _bidi_class(char: str) -> str:
    """L or R for a letter, N for a number, empty for a neutral character."""
    kind = unicodedata.bidirectional(char)
    if kind in ("R", "AL"):
        return "R"
    if kind in ("EN", "AN"):
        return "N"
    return "L" if kind == "L" else ""


def _direction(text: str) -> int:
    """1 for left to right, -1 for right to left, 0 when the text has no letter that sets a direction."""
    strong = (unicodedata.bidirectional(char) for char in text)
    return next(({"L": 1, "R": -1, "AL": -1}[kind] for kind in strong if kind in ("L", "R", "AL")), 0)


def _levels(text: str) -> list[int]:
    """Embedding levels by the Unicode bidirectional rules W7, N1 and I1-I2, for text with no explicit embeddings."""
    base = "R" if _direction(text) < 0 else "L"
    kinds = [_bidi_class(char) for char in text]
    last = base
    for i, kind in enumerate(kinds):
        if kind in ("L", "R"):
            last = kind
        elif kind == "N" and last == "L":
            kinds[i] = "L"
    strong = ["R" if kind == "N" else kind for kind in kinds]
    for i, kind in enumerate(kinds):
        if not kind:
            before = next((k for k in reversed(strong[:i]) if k), base)
            after = next((k for k in strong[i + 1:] if k), base)
            kinds[i] = before if before == after else base
    level = {"L": {"L": 0, "R": 1, "N": 2}, "R": {"L": 2, "R": 1, "N": 2}}[base]
    return [level[kind] for kind in kinds]


def _reverse_runs(order: list[int], levels: list[int], level: int) -> None:
    i = 0
    while i < len(order):
        end = i
        while end < len(order) and levels[order[end]] >= level:
            end += 1
        order[i:end] = order[i:end][::-1]
        i = end + 1


def _slots(text: str) -> list[int]:
    """Each character's position from the left as drawn: rule L2 reverses every run at each level down to 1."""
    levels = _levels(text)
    order = list(range(len(text)))
    for level in range(max(levels, default=0), 0, -1):
        _reverse_runs(order, levels, level)
    slots = [0] * len(text)
    for position, i in enumerate(order):
        slots[i] = position
    return slots


def token_spans(text: str) -> Iterable[tuple[int, int]]:
    """A token is a word, or one character of an unspaced script or punctuation, with its combining marks."""
    end = 0
    while end < len(text):
        start, end = end, end + 1
        if text[start].isspace():
            continue
        word = _joins_word(text[start])
        while end < len(text) and (unicodedata.category(text[end])[0] == "M" or (word and _word_goes_on(text, end))):
            end += 1
        yield start, end


def _band(bbox: Sequence[Sequence[float]], left: float, top: float, right: float, bottom: float) -> _Band:
    """The text's band in a four-corner box, from the box's shape alone, so the order its corners come in does not matter."""
    level = _Band(left, (top + bottom) / 2, right, (top + bottom) / 2, left, right)
    if len(bbox) != 4:
        return level
    centre_x, centre_y = sum(p[0] for p in bbox) / 4, sum(p[1] for p in bbox) / 4
    ring = sorted(bbox, key=lambda p: math.atan2(p[1] - centre_y, p[0] - centre_x))
    edges = [(ring[i], ring[(i + 1) % 4]) for i in range(4)]
    middles = [((a[0] + b[0]) / 2, (a[1] + b[1]) / 2) for a, b in edges]
    # The text's two ends are the opposite edges whose middles lie furthest apart, so the band follows the text's length
    # even on a steep line; of two pairs as far apart, the one that runs further across the frame.
    ends = max((0, 2), (1, 3), key=lambda pair: (round(math.dist(middles[pair[0]], middles[pair[1]]), 6), abs(middles[pair[0]][0] - middles[pair[1]][0])))
    (left_x, left_y), (right_x, right_y) = sorted(middles[i] for i in ends)
    if right_x <= left_x:
        return level
    return _Band(left_x, left_y, right_x, right_y, left, right)


def _tokens(bbox: Sequence[Sequence[float]], text: str, detection: int) -> list[_Token]:
    """Split one detection into tokens in reading order, sharing its box out by where each character is drawn."""
    text = _normalized(text)
    if not text or not bbox:
        return []
    xs, ys = [p[0] for p in bbox], [p[1] for p in bbox]
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
    step = (right - left) / len(text)
    slots = _slots(text)
    band = _band(bbox, left, top, right, bottom)
    tokens = []
    for order, (start, end) in enumerate(token_spans(text)):
        drawn = [slots[i] for i in range(start, end)]
        tokens.append(_Token(text[start:end].casefold(), left + min(drawn) * step, top, left + (max(drawn) + 1) * step, bottom, detection, order, band))
    return tokens


def _same_row(a: _Token, b: _Token) -> bool:
    """The shorter box's middle is inside the taller box's height, so a tight comma box stays on its line."""
    short, tall = sorted((a, b), key=lambda t: t.bottom - t.top)
    return tall.top <= (short.top + short.bottom) / 2 <= tall.bottom


def _beside(a: _Token, b: _Token) -> bool:
    """Near and on one line: each middle inside the other box, so a box two lines tall joins neither; a box of punctuation alone needs only its own."""
    gap = max(a.left - b.right, b.left - a.right)
    if a.detection != b.detection and gap > max(a.bottom - a.top, b.bottom - b.top):
        return False
    if not any(ch.isalnum() for ch in min(a, b, key=lambda t: t.bottom - t.top).text):
        return _same_row(a, b)
    return all(other.top <= (box.top + box.bottom) / 2 <= other.bottom for box, other in ((a, b), (b, a)))


def _rows(tokens: Iterable[_Token]) -> list[list[_Token]]:
    """Lines in top-to-bottom order: a token joins every line a neighbour of it is on, else the line its middle falls in."""
    rows: list[list[_Token]] = []
    bottoms: list[float] = []
    for token in sorted(tokens, key=lambda t: t.top + t.bottom):
        near = [i for i, row in enumerate(rows) if bottoms[i] >= token.top and any(_beside(token, t) for t in row)]
        if not near and rows and _same_row(token, rows[-1][0]):
            near = [len(rows) - 1]
        if not near:
            near = [len(rows)]
            rows.append([])
            bottoms.append(token.bottom)
        at = near[0]
        for i in reversed(near[1:]):
            rows[at] += rows.pop(i)
            bottoms[at] = max(bottoms[at], bottoms.pop(i))
        rows[at].append(token)
        bottoms[at] = max(bottoms[at], token.bottom)
    return rows


def _widest_space(a: _Token, b: _Token) -> float:
    """The widest gap inside one label: about the height of the smaller text, so a small badge stays apart from the
    large text beside it, or the height of the taller box beside a tight sign box."""
    smaller, taller = sorted((a.bottom - a.top, b.bottom - b.top))
    words = _in_word(a.text[0]) and _in_word(b.text[0])
    return min(taller, smaller * _SHORT_WORD_ALLOWANCE) if words else taller


def _runs(row: list[_Token]) -> list[list[_Token]]:
    """Cut a row between detections further apart than the text is tall: those belong to separate controls."""
    first: dict[int, float] = {}
    for token in row:
        first[token.detection] = min(first.get(token.detection, token.left), token.left)
    runs: list[list[_Token]] = []
    for token in sorted(row, key=lambda t: (first[t.detection], t.detection, t.left)):
        last = runs[-1][-1] if runs else None
        near = last and token.left - last.right <= _widest_space(last, token)
        if last and (near or token.detection == last.detection):
            runs[-1].append(token)
        else:
            runs.append([token])
    return [_reading_order(run) for run in runs]


def _reading_order(run: list[_Token]) -> list[_Token]:
    """Detections in the run's direction, each keeping its own words in the order they were read."""
    detections: dict[int, list[_Token]] = {}
    for token in run:
        detections.setdefault(token.detection, []).append(token)
    for words in detections.values():
        words.sort(key=lambda t: t.order)
    ordered = sorted(detections.values(), key=lambda words: min(t.left for t in words), reverse=sum(_direction(t.text) for t in run) < 0)
    return [token for words in ordered for token in words]


def _extent(run: list[_Token]) -> tuple[float, float, float, float]:
    return min(t.left for t in run), min(t.top for t in run), max(t.right for t in run), max(t.bottom for t in run)


def _overlap(above: list[_Token], below: list[_Token]) -> float:
    (a_left, _, a_right, _), (b_left, _, b_right, _) = _extent(above), _extent(below)
    return min(a_right, b_right) - max(a_left, b_left)


def _continues(above: list[_Token], below: list[_Token]) -> bool:
    """A run continues on the next line when the two overlap sideways and the line gap is no taller than the text."""
    (_, a_top, _, a_bottom), (_, b_top, _, b_bottom) = _extent(above), _extent(below)
    return _overlap(above, below) > 0 and b_top - a_bottom <= min(a_bottom - a_top, b_bottom - b_top)


def _within_reach(above: list[_Token], top: float) -> bool:
    _, a_top, _, a_bottom = _extent(above)
    return top - a_bottom <= a_bottom - a_top


def _blocks(rows: list[list[_Token]]) -> list[list[list[_Token]]]:
    """Join each line's runs with the runs they wrap onto, so wrapped text reads as one sequence of runs.

    A line stays open past rows in other columns, until no later row starts near enough below it.
    """
    blocks: list[list[list[_Token]]] = []
    open_runs: list[tuple[list[_Token], list[list[_Token]]]] = []
    later_tops = list(accumulate(reversed([min(t.top for t in row) for row in rows]), min))[::-1]
    for row, later_top in zip(rows, later_tops):
        open_runs = [(above, b) for above, b in open_runs if _within_reach(above, later_top)]
        added = []
        for run in _runs(row):
            eligible = [(_overlap(a, run), (a, b)) for a, b in reversed(open_runs) if _continues(a, run)]
            above = max(eligible, key=itemgetter(0), default=(0, None))[1]
            if above is None:
                block = []
                blocks.append(block)
            else:
                block = above[1]
                open_runs = [(a, b) for a, b in open_runs if b is not block]
            block.append(run)
            added.append((run, block))
        open_runs += added
    return blocks


def _leads_as_decoration(token: _Token, has_number: bool) -> bool:
    """A tick, bullet or icon before a label. Beside a number a sign such as ``-`` or ``₹`` is part of the label."""
    sign = token.text[0]
    return not _in_word(sign) and (not has_number or _is_ornament(sign))


def _trails_as_decoration(token: _Token, has_number: bool) -> bool:
    """Closing punctuation, an arrow or a star after a label, but not a sign that belongs to it, as in ``50%``."""
    sign = token.text[0].translate(_LOOK_ALIKES)
    if _in_word(sign):
        return False
    if sign in _CLOSING_PUNCTUATION or sign in _CHEVRONS or _is_ornament(sign):
        return True
    return not has_number and sign not in _TRAILING_SIGNS and unicodedata.category(sign) != "Sc"


def _is_ornament(sign: str) -> bool:
    return sign in _BULLETS or (unicodedata.category(sign) in ("So", "Cf") and sign not in _NUMBER_SYMBOLS)


def _decoration(run: list[_Token]) -> tuple[list[_Token], list[_Token]]:
    """The signs to leave off the start and, last one first, off the end of a run."""
    has_number = any(char.isdigit() for token in run for char in token.text)
    leading = list(takewhile(lambda token: _leads_as_decoration(token, has_number), run))
    if len(leading) == len(run):
        return [], list(takewhile(lambda token: token.text in _CLOSING_PUNCTUATION, reversed(run)))
    return leading, list(takewhile(lambda token: _trails_as_decoration(token, has_number), reversed(run)))


def _label_edges(block: list[list[_Token]]) -> tuple[set[int], set[int]]:
    """Where a label can start and end in the block's joined text: at the ends of a run, decoration aside."""
    starts, ends, offset = set(), set(), 0
    for run in block:
        leading, trailing = _decoration(run)
        starts |= set(accumulate((len(token.text) for token in leading), initial=offset))
        offset += sum(len(token.text) for token in run)
        ends |= set(accumulate((-len(token.text) for token in trailing), initial=offset))
    return starts, ends


def _matches_in(block: list[list[_Token]], wanted: str, strict: bool) -> Iterable[tuple[bool, _Token, TextMatch]]:
    """Each place ``wanted`` appears, with whether it is whole words; only a whole label counts when ``strict``."""
    tokens = [token for run in block for token in run]
    label_starts, label_ends = _label_edges(block)
    joined = "".join(t.text for t in tokens)
    starts, offset = {}, 0
    for i, token in enumerate(tokens):
        starts[offset] = i
        offset += len(token.text)
    ends = {o + len(tokens[i].text): i for o, i in starts.items()}
    seen = set()
    at = joined.find(wanted)
    while at != -1:
        end = at + len(wanted)
        whole = at in starts and end in ends
        words = [tokens[i] for o, i in starts.items() if o < end and o + len(tokens[i].text) > at]
        whole_label = whole and at in label_starts and end in label_ends
        if (whole_label or not strict) and (id(words[0]), id(words[-1])) not in seen:
            seen.add((id(words[0]), id(words[-1])))
            left, top = min(w.left for w in words), min(w.top for w in words)
            right, bottom = max(w.right for w in words), max(w.bottom for w in words)
            box = ((round(left), round(top)), (round(right), round(bottom)))
            # A wrapped match's middle falls between its lines, so the tap goes to the middle of its first line.
            line = [w for w in words if _same_row(w, words[0])]
            x, y = _tap(line)
            yield whole, words[0], TextMatch((round(x), round(y)), box)
        at = joined.find(wanted, at + 1)


def _tap(line: list[_Token]) -> tuple[float, float]:
    """The middle of a match's first line, taken along the text, so it lands on the text even when the line is tilted."""
    spans = [(w.band.along(w.left), w.band.along(w.right), w) for w in line]
    x = (min(start for start, _, _ in spans) + max(end for _, end, _ in spans)) / 2
    if all(w.band.level for w in line):
        return x, (min(w.top for w in line) + max(w.bottom for w in line)) / 2
    # On a tilted line the tap is read on the band of the word under it, never on a band carried past its own detection;
    # a middle that falls in a gap between words moves to the middle of the nearest one.
    start, end, under = min(spans, key=lambda span: max(span[0] - x, x - span[1], 0))
    if not start <= x <= end:
        x = (start + end) / 2
    return x, under.band.at(x)


def find_text(detections: Iterable[tuple], text: str, strict: bool = False) -> list[TextMatch]:
    """Every place ``text`` appears, on one line or wrapped onto the next: whole words first, each group in reading order.

    Case and the spaces between words are ignored, since OCR often gets both wrong. When ``strict``, only a whole
    label counts, so ``Paid`` does not find ``Not Paid``; otherwise a part of a label or of a word counts too. A label
    is the text of one line up to a gap wider than the text is tall, or of several lines it wraps onto. A tick, bullet,
    arrow or star at its ends does not count, so ``Paid`` finds ``✓ Paid``; a sign on a number, as in ``-500``, does.
    """
    wanted = "".join(_normalized(text).split()).casefold()
    if not wanted:
        return []
    tokens = [token for number, (bbox, detected, *_) in enumerate(detections) for token in _tokens(bbox, detected, number)]
    rows = _rows(tokens)
    row_of = {id(token): number for number, row in enumerate(rows) for token in row}
    found = [found for block in _blocks(rows) for found in _matches_in(block, wanted, strict)]
    return [match for _, _, match in sorted(found, key=lambda f: (not f[0], row_of[id(f[1])], f[1].left))]


def whole_labels(detections: Iterable[tuple]) -> list[tuple]:
    """The detections of each label joined into one, since some engines read every word on its own."""
    detections = list(detections)
    tokens = [token for number, (bbox, detected, *_) in enumerate(detections) for token in _tokens(bbox, detected, number)]
    labels = []
    for run in (run for row in _rows(tokens) for run in _runs(row)):
        parts = [detections[number] for number in dict.fromkeys(token.detection for token in run)]
        if len(parts) == 1:
            labels.append(parts[0])
            continue
        left, top, right, bottom = _extent(run)
        read = [confidence for _, _, confidence in parts if confidence is not None]
        box = [(left, top), (right, top), (right, bottom), (left, bottom)]
        labels.append((box, " ".join(text.strip() for _, text, _ in parts), min(read, default=None)))
    return labels
