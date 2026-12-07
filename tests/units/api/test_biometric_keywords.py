"""Enroll Biometrics and Answer Biometric Prompt through AppManagement and the Optics facade."""

import pytest

from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics
from tests.units.fakes import Node, Phone, optics_over, phone_keywords

pytestmark = pytest.mark.white_box

APPIUM_ONLY = {
    "driver_sources": [
        {"appium": {"enabled": True, "capabilities": {"platformName": "Android"}}}
    ],
    "elements_sources": [],
}


@pytest.fixture
def optics(tmp_path, fake_time):
    def build(phone=None, **options):
        phone = phone or Phone([Node("Home", (10, 10))])
        keywords = phone_keywords(phone, tmp_path, **options)
        return phone, optics_over(app_management=keywords.app_management, action_keyword=keywords.action_keyword)

    return build


def test_enroll_and_answer_biometric_prompt_round_trip(optics):
    phone, facade = optics()

    facade.enroll_biometrics("true")
    facade.answer_biometric_prompt("match", kind="face")
    facade.answer_biometric_prompt("no_match")

    assert phone.biometric_enrolled is True
    assert phone.biometric_answers == [(True, "face"), (False, None)]


def test_answer_biometric_prompt_refuses_unknown_result(optics):
    _, facade = optics()

    with pytest.raises(OpticsError) as failed:
        facade.answer_biometric_prompt("maybe")

    assert failed.value.code == Code.E0403
    assert "match or no_match" in str(failed.value)


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("enroll_biometrics", ()),
        ("answer_biometric_prompt", ("match",)),
    ],
)
def test_optics_biometric_keywords_raise_e0105_when_driver_lacks_them(method, args):
    class _Bare(DriverInterface):
        pass

    _Bare.__abstractmethods__ = frozenset()
    optics = Optics()
    optics.setup(config=APPIUM_ONLY)
    try:
        optics.app_management.driver = _Bare()
        call = getattr(optics, method)
        with pytest.raises(OpticsError) as excinfo:
            call(*args)
        assert excinfo.value.code == Code.E0105
    finally:
        optics.quit()
