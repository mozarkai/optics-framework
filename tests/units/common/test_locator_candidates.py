"""What ``candidates_for`` offers for a field, with OCR and image engines a CI browser journey has none of."""

import pytest

from optics_framework.common.locator_checks import REDACTED, Kind, target_at, candidates_for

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
    saved = ["id:code", "Pay now", "TEXT_ONLY:secret_ocr", "secret_btn.png"] if extra.get("type") == "password" else ()
    found = candidates_for(target, saved=saved, ocr=True, image="locator_0.png")

    assert {c.kind for c in found} == offered
    assert not any("4711" in c.locator for c in found)
    if saved:
        assert [c.locator for c in found if c.saved] == ["id:code"]


@pytest.mark.parametrize(("row", "secret", "label"), [
    ({"bounds": [0, 0, 100, 40], "text": "9999", "extra": {"password": "true"}}, True, REDACTED),
    ({"bounds": [0, 0, 100, 40], "cls": "XCUIElementTypeSecureTextField", "label": "abc"}, True, REDACTED),
    ({"bounds": [0, 0, 100, 40], "text": "123456", "extra": {"resource-id": "com.app:id/otp_input"}}, True, REDACTED),
    ({"bounds": [0, 0, 100, 40], "cls": "button", "label": "Checkout", "extra": {"tag": "button"}}, False, "Checkout"),
], ids=["android-password", "ios-secure", "otp-resource-id", "button"])
def test_target_at_redacts_native_password_ios_secure_and_secret_names(row, secret, label):
    target = target_at([row], (50, 20))
    assert (target is not None, target.secret, target.label) == (True, secret, label)
