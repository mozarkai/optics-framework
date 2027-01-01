"""Compare what was heard with what the step expects, as words."""
import re
import unicodedata
from dataclasses import dataclass
from itertools import groupby
from operator import eq

from optics_framework.common.text_match import token_spans

_UNITS = dict(zip("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(), range(20)))
_TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
_SCALES = {"hundred": 100, "thousand": 1000}
_CURRENCY = {"$": "dollar", "€": "euro", "£": "pound", "₹": "rupee", "rs": "rupee"}
_ONE_OF = {"dollars": "dollar", "euros": "euro", "pounds": "pound", "rupees": "rupee", "cents": "cent"}
_MONEY = frozenset(_ONE_OF.values())


def _place(word: str) -> str:
    """The place that a number word fills: "tens", "unit" (one to nine), "teen" (zero, and ten to nineteen) or none."""
    if word in _TENS:
        return "tens"
    if word in _UNITS:
        return "unit" if 0 < _UNITS[word] < 10 else "teen"
    return ""


@dataclass
class _Number:
    """One number as it is spoken, word by word."""

    total: int = 0
    current: int = 0
    last: str = ""

    def takes(self, word: str, following: str) -> bool:
        """Add ``word`` to the number when it goes on with it: "six" after "forty", but not after "two"."""
        place = _place(word)
        next_hundred = self.last == "scale" and self.current >= 100 and following == "hundred"
        if place and not next_hundred and (self.last in ("", "scale") or (self.last, place) == ("tens", "unit")):
            self.current += _UNITS.get(word, 0) + _TENS.get(word, 0)
            self.last = place
        elif word in _SCALES:
            self.current = max(self.current, 1) * _SCALES[word]
            if word == "thousand":
                self.total, self.current = self.total + self.current, 0
            self.last = "scale"
        elif not (self.last == "scale" and word == "and" and _place(following)):
            return False
        return True


def _digits(words: list[str]) -> list[str]:
    """Number words as digits ("five hundred" is "500"), so a spoken and a written number are the same word."""
    out: list[str] = []
    number = _Number()
    for word, following in zip([*words, ""], [*words[1:], "", ""]):
        article = word == "a" and following in _SCALES
        if not article and number.takes(word, following):
            continue
        if number.last:
            out.append(str(number.total + number.current))
            number = _Number()
        if not article and not number.takes(word, following) and word:
            out.append(word)
    return out


def _decimals(words: list[str]) -> list[str]:
    """A spoken decimal as one number: "3", "point", "1", "4" is "3.14"."""
    out: list[str] = []
    at = 0
    while at < len(words):
        end = at + 1
        while words[at] == "point" and end < len(words) and words[end].isdigit():
            end += 1
        if end > at + 1 and out and out[-1].isdigit():
            out[-1] += "." + "".join(words[at + 1:end])
            at = end
        else:
            out.append(words[at])
            at += 1
    return out


def _tokens(text: str) -> list[str]:
    """Words and numbers with no punctuation; a decimal number is one token, and so is one character of a script without spaces."""
    out: list[str] = []
    spans = list(token_spans(text))
    skip = 0
    for i, (start, end) in enumerate(spans):
        if skip:
            skip -= 1
            continue
        token = text[start:end]
        if not any(unicodedata.category(char)[0] in "LN" for char in token):
            continue
        fraction = spans[i + 1:i + 3]
        if token.isdigit() and len(fraction) == 2 and text[end:fraction[1][1]].startswith(".") and text[fraction[1][0]:fraction[1][1]].isdigit() and fraction[1][0] == end + 1:
            token, skip = text[start:fraction[1][1]], 2
        out.append(_ONE_OF.get(token, token))
    return out


def words(text: str) -> list[str]:
    """``text`` as the words to compare: no case, no punctuation, numbers as digits."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"(?<![\w.])\.(\d+)", r"0.\1", text)
    text = re.sub(r"(?<![\w.])-(?=(?:rs\.?\s*|[$€£₹])?\d)", " minus ", text)
    # "500 Rs" before "Rs 500", so that the Rs after one amount does not go to the next amount.
    text = re.sub(r"(\d)\s*rs\b(?!\.\d)\.?", r"\1 rupee ", text)
    text = re.sub(r"((?<![^\W_])rs\.?|[$€£₹])\s*(\d[\d,.]*)", lambda found: f" {found[2]} {_CURRENCY[found[1].rstrip('.')]}", text)
    text = re.sub(r"(?<=\d),(?=\d)", "", text)
    text = re.sub(r"(?<![^\W\d_])(?<!['\u2019.])([ap])\.\s?m(?:\.(?!\w)|(?![\w.]))", r" \1m ", text)
    text = re.sub(r"(?<=\d)([ap])m\b", r" \1m", text)
    return _decimals(_digits(_tokens(text)))


def _near(heard: str, wanted: str) -> bool:
    """One letter added, left out or changed, in a word of four letters or more: "rupee" for "rupees"."""
    if heard == wanted:
        return True
    if min(len(heard), len(wanted)) < 4 or abs(len(heard) - len(wanted)) > 1 or any(char.isdigit() for char in heard + wanted):
        return False
    short, long = sorted((heard, wanted), key=len)
    if len(short) == len(long):
        return sum(a != b for a, b in zip(short, long)) == 1
    return any(short == long[:i] + long[i + 1:] for i in range(len(long)))


def _joined(words: list[str]) -> list[str]:
    """A code or phone number read out in parts as one number: "7", "3", "0", "2" is "7302", and "98765", "43210" is one.

    Parts before a currency stay apart, because one $100,000 bond is not $1,100,000, and so do parts longer than one
    digit that make fewer than seven, because one 500 point bonus is not 1500 points.
    """
    out: list[str] = []
    at = 0
    for numeric, run in groupby(words, str.isdigit):
        parts = list(run)
        at += len(parts)
        number = "".join(parts)
        read_out = (len(number) == len(parts) > 2 or len(number) >= 7) and not _MONEY.intersection(words[at:at + 1])
        out.extend([number] if numeric and read_out else parts)
    return out


def _cuts_number(words: list[str], at: int) -> bool:
    """Whether ``at`` is between two parts of one run of digits."""
    return 0 < at < len(words) and words[at - 1].isdigit() and words[at].isdigit()


def _in_sequence(heard: list[str], wanted: list[str], exact: bool, whole_numbers: bool = False) -> bool:
    same = eq if exact else _near
    return any(
        all(same(h, w) for h, w in zip(heard[at:], wanted))
        and not (whole_numbers and (_cuts_number(heard, at) or _cuts_number(heard, at + len(wanted))))
        for at in range(len(heard) - len(wanted) + 1)
    )


def holds(transcript: str, phrase: str, exact: bool = False) -> bool:
    """True when the words of ``phrase`` are in ``transcript``, in sequence."""
    heard, wanted = words(transcript), words(phrase)
    # As heard first, so that "three" is still found in "three, two, one".
    return bool(wanted) and (
        _in_sequence(heard, wanted, exact) or _in_sequence(_joined(heard), _joined(wanted), exact, whole_numbers=True)
    )
