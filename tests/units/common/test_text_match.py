"""find_text: where a text locator appears among OCR detections, the same for every engine."""
import random
import string
from pathlib import Path

import pytest

from optics_framework.common.text_match import TextMatch, _levels, find_text

CONFORMANCE = Path(__file__).with_name("bidi_conformance.txt")


def conformance_cases():
    for line in CONFORMANCE.read_text(encoding="utf-8").splitlines():
        if line.startswith("#") or not line.strip():
            continue
        points, levels = line.split(";")
        text = "".join(chr(int(point, 16)) for point in points.split())
        yield pytest.param(text, [int(level) for level in levels.split()], id=points.strip())


@pytest.mark.parametrize(("text", "expected"), list(conformance_cases()))
def test_levels_follow_the_unicode_bidirectional_algorithm(text, expected):
    """Every character sits at the embedding level UAX #9 gives it, so it is drawn where a renderer draws it."""
    assert _levels(text) == expected


@pytest.mark.parametrize(("openers", "closing_bracket_level"), [(63, 1), (64, 0)])
def test_a_bracket_stack_overflow_leaves_no_pair_for_n0(openers, closing_bracket_level):
    """Past 63 open brackets BD16 gives up on the line, so the pair it had already found stops reordering too."""
    text = "a\u05d0(12)" + "(" * openers
    assert _levels(text)[:6] == [0, 1, 1, 2, 2, closing_bracket_level]


def detection(text, left, top, right, bottom):
    return [(left, top), (right, top), (right, bottom), (left, bottom)], text, 0.9


def match(center, top_left, bottom_right):
    return TextMatch(center, (top_left, bottom_right))


# Google Vision on a Galaxy S22: a Play Store dialog, and app drawer labels and an icon moved below it.
GALAXY_S22 = [detection(text, *box) for text, box in [
    ("Introducing", (244, 535, 592, 594)), ("Google", (612, 538, 841, 596)),
    ("Play", (380, 626, 504, 687)), ("Points", (516, 621, 703, 683)),
    ("Earn", (194, 1159, 275, 1199)), ("points", (290, 1159, 408, 1199)), ("on", (419, 1159, 464, 1199)),
    ("purchases", (480, 1159, 675, 1199)), (",", (675, 1159, 684, 1199)), ("including", (699, 1159, 872, 1199)),
    ("in", (192, 1224, 224, 1265)), ("-", (229, 1224, 245, 1265)), ("app", (246, 1224, 318, 1265)),
    ("items", (330, 1224, 432, 1265)), (".", (433, 1224, 443, 1265)),
    ("Learn", (426, 1536, 537, 1567)), ("more", (553, 1539, 656, 1569)),
    ("Not", (457, 1691, 531, 1722)), ("now", (542, 1694, 621, 1725)),
    ("Clock", (122, 1885, 206, 1908)), ("Contacts", (350, 1884, 479, 1909)),
    ("G", (90, 2050, 235, 2190)), ("Google", (111, 2230, 215, 2258)), ("Maps", (378, 2232, 454, 2258)),
]]


@pytest.mark.parametrize(("detections", "text", "strict", "found"), [
    pytest.param([detection("Sign in", 0, 0, 140, 20)], "   ", True, [], id="a locator of spaces"),
    pytest.param([], "Sign in", True, [], id="no detections"),
    pytest.param([detection("Payment", 0, 0, 140, 20)], "PAYMENT", True,
                 [match((70, 10), (0, 0), (140, 20))], id="a locator in other case"),
    pytest.param([detection("Sign in", 0, 0, 140, 20)], "Signin", True,
                 [match((70, 10), (0, 0), (140, 20))], id="a locator without its spaces"),
    pytest.param([detection("Sign      in", 0, 0, 120, 20)], "Sign in", True,
                 [match((60, 10), (0, 0), (120, 20))], id="extra spaces inside one detection"),
    pytest.param([detection("Sign", 0, 0, 80, 20), detection("in", 90, 0, 130, 20)], "Sign in", True,
                 [match((65, 10), (0, 0), (130, 20))], id="words from two detections on one row"),
    pytest.param([detection("Fix: plates!", 0, 0, 240, 20)], "plates", True,
                 [match((160, 10), (100, 0), (220, 20))], id="a word with punctuation around it"),
    pytest.param([detection("Ｓｉｇｎ", 0, 0, 80, 20)], "Sign", True,
                 [match((40, 10), (0, 0), (80, 20))], id="full-width letters"),
    pytest.param([detection("can't stop", 0, 0, 200, 20)], "can't", True,
                 [match((50, 10), (0, 0), (100, 20))], id="a word with an apostrophe"),
    pytest.param([detection("can't stop", 0, 0, 200, 20)], "can", True, [], id="strict, the part before an apostrophe"),
    pytest.param([detection("東京駅", 0, 0, 60, 20)], "東京", True,
                 [match((20, 10), (0, 0), (40, 20))], id="characters of a script without spaces"),
    pytest.param([detection("Payment", 0, 0, 140, 20)], "Pay", True, [], id="strict, a part of a word"),
    pytest.param([detection("Payment", 10, 10, 200, 40), detection("Pay", 10, 100, 90, 130)], "Pay", False,
                 [match((50, 115), (10, 100), (90, 130)), match((105, 25), (10, 10), (200, 40))],
                 id="loose, a whole word before a part of a word above it"),
    pytest.param([detection("no no", 0, 0, 100, 20)], "no", True,
                 [match((20, 10), (0, 0), (40, 20)), match((80, 10), (60, 0), (100, 20))],
                 id="a word twice in one detection"),
    pytest.param([detection("Home", 0, 100, 80, 120), detection("Home", 200, 0, 280, 20), detection("Home", 0, 0, 80, 20)],
                 "Home", True,
                 [match((40, 10), (0, 0), (80, 20)), match((240, 10), (200, 0), (280, 20)), match((40, 110), (0, 100), (80, 120))],
                 id="matches in reading order"),
    pytest.param([detection("Continue with", 0, 0, 260, 20), detection("Google", 0, 30, 120, 50)], "Continue with Google", True,
                 [match((130, 10), (0, 0), (260, 50))], id="text wrapped onto the next line"),
    pytest.param([detection("מספר 12 34", 0, 0, 200, 20)], "12", True,
                 [match((80, 10), (60, 0), (100, 20))], id="the first number in right-to-left text"),
    pytest.param([detection("מספר 12 34", 0, 0, 200, 20)], "34", True,
                 [match((20, 10), (0, 0), (40, 20))], id="the last number in right-to-left text"),
    pytest.param([detection("abc שלום 12", 0, 0, 220, 20)], "12", True,
                 [match((100, 10), (80, 0), (120, 20))], id="a number after right-to-left text in a left-to-right line"),
    pytest.param([detection("מספר 12/34", 0, 0, 200, 20)], "12", True,
                 [match((20, 10), (0, 0), (40, 20))], id="the first number of a pair joined by a slash"),
    pytest.param([detection("מספר 12/34", 0, 0, 200, 20)], "34", True,
                 [match((80, 10), (60, 0), (100, 20))], id="the second number of a pair joined by a slash"),
    pytest.param([detection("סכום 1,250", 0, 0, 200, 20)], "250", True,
                 [match((70, 10), (40, 0), (100, 20))], id="a grouped price in right-to-left text"),
    pytest.param([detection("وقت 12:30", 0, 0, 180, 20)], "12", True,
                 [match((20, 10), (0, 0), (40, 20))], id="the hour of a time in right-to-left text"),
    pytest.param([detection("שלום (abc) x", 0, 0, 240, 20)], "abc", True,
                 [match((90, 10), (60, 0), (120, 20))], id="left-to-right text bracketed inside a right-to-left line"),
    pytest.param([detection("סכום $1,250", 0, 0, 220, 20)], "1,250", True,
                 [match((70, 10), (20, 0), (120, 20))], id="a price and its currency sign in right-to-left text"),
    pytest.param([detection("שלום (עברית) x", 0, 0, 280, 20)], "עברית", True,
                 [match((110, 10), (60, 0), (160, 20))], id="right-to-left text bracketed inside a right-to-left line"),
])
def test_find_text(detections, text, strict, found):
    assert find_text(detections, text, strict) == found


@pytest.mark.parametrize("text", [
    pytest.param("Learn more Not now", id="two buttons one above the other"),
    pytest.param("G Google", id="an icon and the label below it"),
    pytest.param("Clock Contacts", id="two app labels on one row"),
])
def test_find_text_does_not_join_separate_controls(text):
    assert find_text(GALAXY_S22, text, strict=True) == []


def word_box(left, top, text):
    return detection(text, left, top, left + len(text) * 10, top + 20)


@pytest.mark.parametrize(("detections", "text"), [
    pytest.param([word_box(20, 18, "Pay"), word_box(60, 22, "now"), word_box(700, 10, "9:41")], "Pay now",
                 id="a line whose boxes differ by a few pixels, beside a higher box in another column"),
    pytest.param([word_box(520, 14, "uzewi"), word_box(230, 21, "beon"), word_box(20, 25, "kphkgjk mpfhps skpyx")],
                 "kphkgjk mpfhps skpyx beon", id="a line that reaches its higher end word from the left"),
    pytest.param([word_box(520, 13, "oxxnue"), word_box(20, 22, "gsz gebixa"), word_box(190, 26, "jecfqc"),
                  word_box(130, 26, "ovfgj")], "gsz gebixa ovfgj jecfqc", id="a line whose last box sorts before the middle one"),
    pytest.param([detection("Pay", 0, 0, 30, 20), detection("now", 40, 0, 70, 20), detection("Cancel", 0, 30, 60, 50),
                  detection("I", 80, 5, 100, 45)], "Pay now", id="a line beside a box as tall as it and the line below"),
    pytest.param([detection("AB", 20, 0, 80, 44), detection("Online now", 90, 24, 190, 44), detection("John Smith", 90, 0, 190, 20)],
                 "Smith Online", id="two stacked lines wrapped beside an avatar"),
    pytest.param([detection("Hello", 0, 2, 50, 22), detection(",", 52, 16, 56, 24), detection("world", 62, 0, 112, 20),
                  detection("9:41", 300, -4, 340, 16)], "Hello, world", id="a comma box below its line's middle"),
])
def test_find_text_keeps_a_line_whole_beside_another_column(detections, text):
    assert find_text(detections, text, strict=True)


def test_find_text_finds_every_phrase_of_jittered_lines_beside_another_column():
    """Seeded version of the fuzz in #1722: one to three wrapped lines split at random word
    boundaries, each box moved up to 5 px, beside an unrelated column."""
    rng = random.Random(1722)

    def column(left, top):
        words, boxes = [], []
        for line in range(rng.randint(1, 3)):
            written = ["".join(rng.choices(string.ascii_lowercase, k=rng.randint(2, 7))) for _ in range(rng.randint(1, 5))]
            words += written
            x, start = left, 0
            while start < len(written):
                end = rng.randint(start + 1, len(written))
                text = " ".join(written[start:end])
                boxes.append(word_box(x, top + line * 30 + rng.uniform(-5, 5), text))
                x, start = x + len(text) * 10 + 10, end
        return words, boxes

    for _ in range(500):
        words, boxes = column(20, 20)
        boxes += column(520, 20 + rng.uniform(-10, 10))[1]
        rng.shuffle(boxes)
        phrases = [" ".join(words[a:b]) for a in range(len(words)) for b in range(a + 1, len(words) + 1)]
        assert [p for p in phrases if not find_text(boxes, p, strict=True)] == [], boxes
