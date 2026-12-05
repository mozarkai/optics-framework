"""What ``candidates_for`` offers for a field, with OCR and image engines a CI browser journey has none of."""

import pytest

from optics_framework.common.locator_checks import Kind, target_at, candidates_for

pytestmark = pytest.mark.white_box

FIELD = {
    "text": "PIN", "bounds": {"x1": 0, "y1": 0, "x2": 100, "y2": 20}, "xpath": '//input[@id="code"]',
    "extra": {"tag": "input", "id": "code", "type": "password", "placeholder": "PIN", "value": "4711"},
}


@pytest.mark.parametrize(("extra", "offered"), [
    ({"type": "password"}, {Kind.ID, Kind.ATTRIBUTE}),
    ({"type": "search", "placeholder": "Find a store"}, {Kind.ID, Kind.ATTRIBUTE, Kind.TEXT, Kind.OCR, Kind.IMAGE}),
], ids=["password", "plain-field"])
def test_a_secret_field_gets_no_text_ocr_or_image_locator_and_no_value(extra, offered):
    row = {**FIELD, "text": extra.get("placeholder", FIELD["text"]), "extra": {**FIELD["extra"], **extra}}
    target = target_at([row], (50, 10))
    found = candidates_for(target, ocr=True, image="locator_0.png")

    assert {c.kind for c in found} == offered
    assert not any("4711" in c.locator for c in found)
