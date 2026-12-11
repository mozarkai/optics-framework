"""Every image engine picks ``index`` the same way from the same scored hits (#2128)."""
import cv2
import numpy as np
import pytest

from optics_framework.common.models import TemplateData
from optics_framework.engines.vision_models.image_models import remote_oir, templatematch


def _rows_with_look_alikes() -> tuple[np.ndarray, np.ndarray]:
    """Twelve rows of one shape, two of them labelled like the template: copies among look-alikes."""
    frame = np.full((12 * 150 + 40, 940, 3), 245, np.uint8)
    for row in range(12):
        y = 20 + row * 150
        cv2.rectangle(frame, (20, y + 10), (900, y + 140), (200, 200, 200), 3)
        cv2.circle(frame, (90, y + 75), 40, (60, 120, 220), -1)
        label = "Pay" if row in (3, 8) else f"Row {row + 1}"
        cv2.putText(frame, label, (160, y + 95), cv2.FONT_HERSHEY_SIMPLEX, 2, (30, 30, 30), 5)
    y = 20 + 8 * 150
    return frame, frame[y : y + 150, 20:920].copy()


@pytest.mark.parametrize("index", [None, 0, 1, 2, 5])
def test_both_engines_pick_the_same_copy_from_the_same_hits(tmp_path, monkeypatch, index):
    frame, template = _rows_with_look_alikes()
    cv2.imwrite(str(tmp_path / "pay.png"), template)
    local = templatematch.TemplateMatchingHelper(config={"templates": TemplateData()})
    local.templates.add_template("pay.png", str(tmp_path / "pay.png"))
    seen = []
    monkeypatch.setattr(templatematch, "pick_copy", lambda hits, i: seen.append(hits) or remote_oir.pick_copy(hits, i))

    # A low bar lets the look-alike rows in as hits too; index must still count only the two copies.
    expected = local.find_element(frame, "pay.png", index=index, confidence_level=0.5)

    # The service returns the same hits, strongest last, so its own order cannot pick the copy.
    hits = sorted(seen[0], key=lambda h: h.score)
    assert len(hits) > 2, "the frame needs look-alikes among the hits"
    service = remote_oir.RemoteImageDetection(config={"templates": TemplateData()})
    monkeypatch.setattr(remote_oir, "load_template", lambda image, templates: template)
    monkeypatch.setattr(remote_oir, "save_match_annotation", lambda *args: None)
    monkeypatch.setattr(service, "detect_images", lambda *args: [
        {"center": h.match[1], "bbox": [(h.x, h.y), (h.x + h.w, h.y + h.h)], "confidence": h.score} for h in hits
    ])

    assert service.find_element(frame, "pay.png", index=index) == expected
    assert (expected is None) == (index in (2, 5))
