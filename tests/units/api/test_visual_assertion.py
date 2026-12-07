"""The SDK forwards visual assertions through the real verifier and registered template resolver."""
from types import SimpleNamespace

import numpy as np
import pytest

from optics_framework.api.verifier import Verifier
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_manager import SessionTemplateResolver
from optics_framework.common.visual_regression import write_new_png
from optics_framework.optics import Optics
from tests.units.fakes import Node, Phone, PhoneBuilder, optics_over


def _facade(tmp_path, captures, duplicate=False):
    baseline = np.full((100, 100, 3), 255, dtype=np.uint8)
    write_new_png(tmp_path / "approved.png", baseline)
    if duplicate:
        other = tmp_path / "other"
        other.mkdir()
        write_new_png(other / "approved.png", baseline)
    phone = Phone([])
    optics = Optics()
    config = Config(execution_output_path=str(tmp_path), save_captures=captures)
    builder = PhoneBuilder(phone, config)
    session = SimpleNamespace(templates=optics.discover_templates(str(tmp_path)))
    session._template_resolver = SessionTemplateResolver(session)
    builder.session = session
    return optics_over(verifier=Verifier(builder)), phone


@pytest.mark.parametrize("captures", [True, False])
def test_sdk_visual_assertion_respects_capture_policy(tmp_path, captures):
    optics, phone = _facade(tmp_path, captures)
    assert optics.assert_visual_match("approved.png")
    phone.app.append(Node("Changed", (5, 20)))
    with pytest.raises(OpticsError, match="Visual regression detected") as caught:
        optics.assert_visual_match("approved.png", max_changed_fraction="0")
    assert caught.value.code == Code.E0401
    assert bool(list(tmp_path.glob("visual_diff_*.png"))) is captures


@pytest.mark.parametrize("baseline,duplicate,reason", [
    ("../outside.png", False, "not a registered"),
    ("approved.png", True, "ambiguous"),
])
def test_sdk_visual_assertion_refuses_invalid_identity_before_capture(tmp_path, baseline, duplicate, reason):
    optics, phone = _facade(tmp_path, False, duplicate)
    with pytest.raises(OpticsError, match=reason) as caught:
        optics.assert_visual_match(baseline)
    assert caught.value.code == Code.E0403
    assert phone.captures == 0
