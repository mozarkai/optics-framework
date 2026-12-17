"""Exact matching of a text locator: against OCR detections, the same for every OCR engine, and against element labels."""
import math
import re
import unicodedata
from collections.abc import Container, Iterable, Sequence
from itertools import accumulate
from operator import itemgetter
from typing import NamedTuple

from rapidfuzz import fuzz

# Scripts written without spaces between words: each character is a token there.
_UNSPACED = (
    (0x0E00, 0x0EFF), (0x1000, 0x109F), (0x1780, 0x17FF), (0x3040, 0x30FF), (0x31F0, 0x31FF),
    (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0xFF66, 0xFF9F), (0x20000, 0x3FFFF),
)

Point = tuple[int, int]


# Bidi_Paired_Bracket pairs (Unicode BidiBrackets.txt), read as open, close, open, close, for rule N0.
_BRACKET_PAIRS = (
    "()[]{}\u0f3a\u0f3b\u0f3c\u0f3d\u169b\u169c\u2045\u2046\u207d\u207e\u208d\u208e\u2308\u2309\u230a\u230b"
    "\u2329\u232a\u2768\u2769\u276a\u276b\u276c\u276d\u276e\u276f\u2770\u2771\u2772\u2773\u2774\u2775"
    "\u27c5\u27c6\u27e6\u27e7\u27e8\u27e9\u27ea\u27eb\u27ec\u27ed\u27ee\u27ef\u2983\u2984\u2985\u2986"
    "\u2987\u2988\u2989\u298a\u298b\u298c\u298d\u2990\u298f\u298e\u2991\u2992\u2993\u2994\u2995\u2996"
    "\u2997\u2998\u29d8\u29d9\u29da\u29db\u29fc\u29fd\u2e22\u2e23\u2e24\u2e25\u2e26\u2e27\u2e28\u2e29"
    "\u2e55\u2e56\u2e57\u2e58\u2e59\u2e5a\u2e5b\u2e5c\u2e62\u2e63\u3008\u3009\u300a\u300b\u300c\u300d"
    "\u300e\u300f\u3010\u3011\u3014\u3015\u3016\u3017\u3018\u3019\u301a\u301b\ufe59\ufe5a\ufe5b\ufe5c"
    "\ufe5d\ufe5e\uff08\uff09\uff3b\uff3d\uff5b\uff5d\uff5f\uff60\uff62\uff63"
)
_OPEN_BRACKETS = {_BRACKET_PAIRS[i]: _BRACKET_PAIRS[i + 1] for i in range(0, len(_BRACKET_PAIRS), 2)}
_CLOSE_BRACKETS = frozenset(_OPEN_BRACKETS.values())
# BD16 pairs brackets under canonical equivalence; these are the only two that need it.
_CANONICAL_BRACKETS = {"\u2329": "\u3008", "\u232a": "\u3009"}
# Neutral and isolate formatting types (BD13): what rules N0-N2 resolve.
_NEUTRALS = frozenset({"B", "S", "WS", "ON", "FSI", "LRI", "RLI", "PDI"})
_ISOLATES = ("LRI", "RLI", "FSI", "PDI")
_SPACES = ("WS", *_ISOLATES)
_MAX_BRACKET_PAIRS = 63
# Rule X9: the explicit embedding codes, and the characters they hide, take no part in the rules.
_REMOVED = frozenset({"RLE", "LRE", "RLO", "LRO", "PDF", "BN"})
# Levels from rules I1 and I2, by the paragraph's own direction.
_LTR_LEVELS = {"L": 0, "R": 1, "EN": 2, "AN": 2}
_RTL_LEVELS = {"R": 1, "L": 2, "EN": 2, "AN": 2}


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
_JOINING_HYPHEN = re.compile(r"(?<=[^\W\d_])-(?=[^\W\d_])")
# A word with one of these in front reads as its opposite, though it is only a few letters away.
_OPPOSING_PREFIXES = ("un", "dis", "de", "in", "im", "ir", "il", "non", "mis", "re")


def _visible(text: str) -> str:
    return "".join(char for char in _normalized(text) if unicodedata.category(char) != "Cf").translate(_LOOK_ALIKES)


def _label_key(text: str) -> str:
    """A label as a person reads it: no invisible characters; case, spacing, quotes, ``&`` and a hyphen inside a word
    folded; no closing punctuation."""
    folded = _JOINING_HYPHEN.sub("", _visible(text).casefold().replace("&", " and "))
    return " ".join(folded.split()).rstrip(".,:;!?…").rstrip()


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


def close_label(have: str, wanted: str) -> bool:
    """Whether ``have`` is ``wanted`` with typos: the same words in order, where each word that differs has four or more
    letters, scores 80 against its pair and is not its pair with a prefix such as ``un``. Numbers and signs must be equal."""
    have_words, wanted_words = _typo_words(have), _typo_words(wanted)
    return bool(wanted_words) and len(have_words) == len(wanted_words) and all(map(_typo, have_words, wanted_words))


def _typo_words(text: str) -> list[str]:
    key = _label_key(text)
    return [key[start:end] for start, end in token_spans(key) if not _droppable(key, start, end)]


def _droppable(key: str, start: int, end: int) -> bool:
    """A mark between words, such as a comma; a sign and a mark beside a digit, as in ``1.5`` or ``10:30``, are kept."""
    piece, beside = key[start:end], key[start - 1:start] + key[end:end + 1]
    return piece not in "%-" and all(unicodedata.category(char)[0] == "P" for char in piece) and not any(c.isdigit() for c in beside)


def _typo(have: str, wanted: str) -> bool:
    if have == wanted:
        return True
    if not (have.isalpha() and wanted.isalpha()) or min(len(have), len(wanted)) < 4:
        return False
    if any(have == prefix + wanted or wanted == prefix + have for prefix in _OPPOSING_PREFIXES):
        return False
    return round(fuzz.ratio(have, wanted)) >= 80


def _label_words(text: str, ignore_case: bool) -> list[str]:
    """Its words and signs, so ``A+`` and ``A-`` or ``₹500`` and ``$500`` stay apart, without closing punctuation."""
    visible = (_visible(text).casefold() if ignore_case else _visible(text)).rstrip(".,:;!?… ")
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


def _direction(text: str) -> int:
    """1 for left to right, -1 for right to left, 0 when the text has no letter that sets a direction."""
    strong = (unicodedata.bidirectional(char) for char in text)
    return next(({"L": 1, "R": -1, "AL": -1}[kind] for kind in strong if kind in ("L", "R", "AL")), 0)


def _strong_side(kind: str) -> str:
    """The side a resolved type counts as while brackets and neutrals resolve; a number counts as right to left."""
    if kind in ("R", "EN", "AN"):
        return "R"
    return "L" if kind == "L" else ""


def _runs_of(kinds: list[str], wanted: Container[str]) -> list[tuple[int, int]]:
    """The longest runs of ``wanted`` types, as half-open ranges."""
    runs: list[tuple[int, int]] = []
    i = 0
    while i < len(kinds):
        if kinds[i] not in wanted:
            i += 1
            continue
        end = i
        while end < len(kinds) and kinds[end] in wanted:
            end += 1
        runs.append((i, end))
        i = end
    return runs


def _rule_w1(kinds: list[str], side: str) -> None:
    """A combining mark takes the type of the character it sits on."""
    previous = side
    for i, kind in enumerate(kinds):
        if kind == "NSM":
            kinds[i] = "ON" if previous in _ISOLATES else previous
        previous = kinds[i]


def _rule_w2_w3(kinds: list[str], side: str) -> None:
    """A European number after an Arabic letter is an Arabic number, and an Arabic letter is right to left."""
    strong = side
    for i, kind in enumerate(kinds):
        if kind in ("L", "R", "AL"):
            strong = kind
            if kind == "AL":
                kinds[i] = "R"
        elif kind == "EN" and strong == "AL":
            kinds[i] = "AN"


def _rule_w4(kinds: list[str]) -> None:
    """One separator between two numbers of the same kind belongs to the number, as the ``/`` in ``12/05``."""
    for i in range(1, len(kinds) - 1):
        before, after = kinds[i - 1], kinds[i + 1]
        if before == after and before in ("EN", "AN") and (kinds[i] == "CS" or (kinds[i] == "ES" and before == "EN")):
            kinds[i] = before


def _rule_w5_w6(kinds: list[str]) -> None:
    """Currency signs beside a European number join it; the separators left over turn neutral."""
    for start, end in _runs_of(kinds, ("ET",)):
        if (start and kinds[start - 1] == "EN") or (end < len(kinds) and kinds[end] == "EN"):
            kinds[start:end] = ["EN"] * (end - start)
    for i, kind in enumerate(kinds):
        if kind in ("ET", "ES", "CS"):
            kinds[i] = "ON"


def _rule_w7(kinds: list[str], side: str) -> None:
    """A European number after left-to-right text reads as left-to-right text."""
    strong = side
    for i, kind in enumerate(kinds):
        if kind in ("L", "R"):
            strong = kind
        elif kind == "EN" and strong == "L":
            kinds[i] = "L"


def _bracket_pairs(text: str) -> list[tuple[int, int]]:
    """The bracket pairs of rule BD16, in the order they open.

    An opener with no room left on the 63 element stack ends BD16 for the whole line and returns no
    pairs at all, as BD16 asks. Keeping the pairs found before the overflow would let N0 still turn an
    earlier pair, which is the one thing the rule gives up on a line it cannot read.
    """
    stack: list[tuple[str, int]] = []
    pairs: list[tuple[int, int]] = []
    for i, char in enumerate(text):
        char = _CANONICAL_BRACKETS.get(char, char)
        if char in _OPEN_BRACKETS:
            if len(stack) == _MAX_BRACKET_PAIRS:
                return []
            stack.append((_OPEN_BRACKETS[char], i))
        elif char in _CLOSE_BRACKETS:
            _close_bracket(stack, pairs, char, i)
    return sorted(pairs)


def _close_bracket(stack: list[tuple[str, int]], pairs: list[tuple[int, int]], char: str, at: int) -> None:
    """Match a closing bracket with the newest opener waiting for it, dropping the openers it skipped."""
    for depth in range(len(stack) - 1, -1, -1):
        if stack[depth][0] == char:
            pairs.append((stack[depth][1], at))
            del stack[depth:]
            return


def _bracket_side(kinds: list[str], opens: int, closes: int, side: str) -> str | None:
    """The direction rule N0 gives a bracket pair, or None to leave the pair to the neutral rules."""
    other = "L" if side == "R" else "R"
    inside = {_strong_side(kind) for kind in kinds[opens + 1:closes]}
    if side in inside:
        return side
    if other not in inside:
        return None
    before = next((s for s in (_strong_side(kind) for kind in reversed(kinds[:opens])) if s), side)
    return other if before == other else side


def _resolve_brackets(text: str, kinds: list[str], original: list[str], side: str) -> None:
    """Rule N0: a bracket pair takes the direction of the strong text inside it, so it is drawn around that text."""
    for opens, closes in _bracket_pairs(text):
        if kinds[opens] != "ON" or kinds[closes] != "ON":
            continue
        resolved = _bracket_side(kinds, opens, closes, side)
        if resolved is None:
            continue
        kinds[opens] = kinds[closes] = resolved
        for bracket in (opens, closes):
            following = bracket + 1
            while following < len(kinds) and original[following] == "NSM":
                kinds[following] = resolved
                following += 1


def _resolve_neutrals(kinds: list[str], side: str) -> None:
    """Rules N1 and N2: a run of neutrals takes the direction found on both sides of it, else the paragraph's."""
    for start, end in _runs_of(kinds, _NEUTRALS):
        before = _strong_side(kinds[start - 1]) if start else side
        after = _strong_side(kinds[end]) if end < len(kinds) else side
        kinds[start:end] = [before if before == after else side] * (end - start)


def _reset_separators(levels: list[int], original: list[str], base: int) -> None:
    """Rule L1: a separator, and the spaces before it or at the end of the line, return to the paragraph's level."""
    trailing = True
    for i in range(len(levels) - 1, -1, -1):
        if original[i] in ("S", "B"):
            levels[i], trailing = base, True
        elif original[i] in _SPACES:
            if trailing:
                levels[i] = base
        else:
            trailing = False


def _levels(text: str) -> list[int]:
    """Embedding levels by the Unicode bidirectional algorithm (UAX #9), for text with no explicit embeddings.

    W1-W7 resolve marks and numbers, N0-N2 brackets and neutrals, I1-I2 give each character its level, and
    L1 returns separators to the paragraph's direction.
    """
    base = 1 if _direction(text) < 0 else 0
    side = "R" if base else "L"
    # An unassigned code point has no type of its own; neutral leaves the text around it in charge.
    full = [unicodedata.bidirectional(char) or "ON" for char in text]
    kept = [i for i, kind in enumerate(full) if kind not in _REMOVED]        # X9
    original = [full[i] for i in kept]
    kinds = list(original)
    _rule_w1(kinds, side)
    _rule_w2_w3(kinds, side)
    _rule_w4(kinds)
    _rule_w5_w6(kinds)
    _rule_w7(kinds, side)
    _resolve_brackets("".join(text[i] for i in kept), kinds, original, side)
    _resolve_neutrals(kinds, side)
    level = _RTL_LEVELS if base else _LTR_LEVELS
    resolved = [level.get(kind, base) for kind in kinds]
    _reset_separators(resolved, original, base)
    levels = [base] * len(text)
    for at, i in enumerate(kept):
        levels[i] = resolved[at]
    for i, kind in enumerate(full):                                          # a removed character
        if kind in _REMOVED:                                                 # is drawn with the one before it
            levels[i] = levels[i - 1] if i else base
    return levels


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


def _runs(row: list[_Token]) -> list[list[_Token]]:
    """Cut a row between detections further apart than the text is tall: those belong to separate controls."""
    first: dict[int, float] = {}
    for token in row:
        first[token.detection] = min(first.get(token.detection, token.left), token.left)
    runs: list[list[_Token]] = []
    for token in sorted(row, key=lambda t: (first[t.detection], t.detection, t.left)):
        last = runs[-1][-1] if runs else None
        near = last and token.left - last.right <= max(token.bottom - token.top, last.bottom - last.top)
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


def _blocks(rows: list[list[_Token]]) -> list[list[_Token]]:
    """Join each line's runs with the runs they wrap onto, so wrapped text reads as one sequence.

    A line stays open past rows in other columns, until no later row starts near enough below it.
    """
    blocks: list[list[_Token]] = []
    open_runs: list[tuple[list[_Token], list[_Token]]] = []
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
            block.extend(run)
            added.append((run, block))
        open_runs += added
    return blocks


def _matches_in(tokens: list[_Token], wanted: str, strict: bool) -> Iterable[tuple[bool, _Token, TextMatch]]:
    """Each place ``wanted`` appears, with whether it is whole words; a part of a word counts only when not ``strict``."""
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
        if (whole or not strict) and (id(words[0]), id(words[-1])) not in seen:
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

    Case and the spaces between words are ignored, since OCR often gets both wrong. When ``strict``,
    only whole words count, so ``Pay`` does not find ``Payment``; otherwise a part of a word counts too.
    """
    wanted = "".join(_normalized(text).split()).casefold()
    if not wanted:
        return []
    tokens = [token for number, (bbox, detected, *_) in enumerate(detections) for token in _tokens(bbox, detected, number)]
    rows = _rows(tokens)
    row_of = {id(token): number for number, row in enumerate(rows) for token in row}
    found = [found for block in _blocks(rows) for found in _matches_in(block, wanted, strict)]
    return [match for _, _, match in sorted(found, key=lambda f: (not f[0], row_of[id(f[1])], f[1].left))]
