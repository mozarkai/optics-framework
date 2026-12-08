"""Compare what was heard with what the step expects, as words."""
import re
import unicodedata
from dataclasses import dataclass

_UNITS = dict(zip("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(), range(20)))
_TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
_SCALES = {"hundred": 100, "thousand": 1000}
_CURRENCY = {"$": "dollars", "€": "euros", "£": "pounds", "₹": "rupees"}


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
        if place and (self.last in ("", "scale") or (self.last, place) == ("tens", "unit")):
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
        if (word == "a" and following in _SCALES) or number.takes(word, following):
            continue
        if number.last:
            out.append(str(number.total + number.current))
            number = _Number()
        if not number.takes(word, following) and word:
            out.append(word)
    return out


def words(text: str) -> list[str]:
    """``text`` as the words to compare: no case, no punctuation, numbers as digits."""
    text = re.sub(r"([$€£₹])\s*(\d[\d,.]*)", lambda found: f"{found[2]} {_CURRENCY[found[1]]}", text)
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"(?<=\d)[,](?=\d)", "", text)
    return _digits(re.findall(r"\d+(?:\.\d+)?|[^\W\d_]+(?:'[^\W\d_]+)?", text))


def _near(heard: str, wanted: str) -> bool:
    """One letter added, left out or changed, in a word of four letters or more: "rupee" for "rupees"."""
    if heard == wanted:
        return True
    if min(len(heard), len(wanted)) < 4 or abs(len(heard) - len(wanted)) > 1 or heard.isdigit() or wanted.isdigit():
        return False
    short, long = sorted((heard, wanted), key=len)
    if len(short) == len(long):
        return sum(a != b for a, b in zip(short, long)) == 1
    return any(short == long[:i] + long[i + 1:] for i in range(len(long)))


def holds(transcript: str, phrase: str, exact: bool = False) -> bool:
    """True when the words of ``phrase`` are in ``transcript``, in sequence."""
    heard, wanted = words(transcript), words(phrase)
    same = (lambda a, b: a == b) if exact else _near
    return bool(wanted) and any(
        all(same(h, w) for h, w in zip(heard[at:], wanted)) for at in range(len(heard) - len(wanted) + 1)
    )
