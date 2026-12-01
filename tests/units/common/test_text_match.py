"""find_text: where a text locator appears among OCR detections, the same for every engine."""
import pytest

from optics_framework.common.text_match import TextMatch, find_text


def detection(text, left, top, right, bottom):
    return [(left, top), (right, top), (right, bottom), (left, bottom)], text, 0.9


def match(center, top_left, bottom_right):
    return TextMatch(center, (top_left, bottom_right))


GALAXY_S22 = []


@pytest.mark.parametrize(("detections", "text", "strict", "found"), [
    pytest.param([detection("A ١.٢", 0, 0, 100, 20)], "١", True,
                 [match((20, 10), (0, 0), (40, 20))], id="AN characters preserve separator positions"),
    pytest.param([detection("A (١)٢", 0, 0, 120, 20)], "١", True,
                 [match((60, 10), (40, 0), (80, 20))], id="paired brackets preserve AN positions"),
])
def test_bidi_numeric_positions(detections, text, strict, found):
    assert find_text(detections, text, strict) == found
