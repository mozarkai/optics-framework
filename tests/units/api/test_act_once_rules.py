"""The act-once rules of a located step, pinned through Press Element on the fake phone.

A step acts on at most one element at a time, only through the driver that found it, and never again after an action
that ran (E0405), a dead session (E0106), a driver's refusal (E0105) or a blind camera (E0305). These hold however the
strategies look (in turn today), so a change that makes them look at once must keep every test here green (#843).
"""
from types import SimpleNamespace

import pytest

from optics_framework.api.keywords import build_keywords
from optics_framework.common.base_factory import InstanceFallback
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData, ModuleData
from tests.units.fakes import Node, Phone, PhoneBuilder, PhoneCamera, PhoneDriver, PhoneSource, ScriptedModel, phone_keywords

pytestmark = pytest.mark.white_box

PAY = (60, 80)


def _refusing(phone, *errors):
    """Each tap on ``phone`` is recorded, then raises the next of ``errors``; once they run out, taps land."""
    queue, tap = list(errors), phone.tap

    def refused(x, y):
        if not queue:
            return tap(x, y)
        phone.taps.append((x, y))
        raise queue.pop(0)

    phone.tap = refused


@pytest.fixture
def seen_twice(tmp_path, fake_time):
    """``Pay`` on a phone where the app lookup and OCR both find it, with a self-heal model that records any call."""
    phone, model = Phone([Node("Pay", PAY)]), ScriptedModel()
    action = phone_keywords(phone, tmp_path, llm=model, ocr=True).action_keyword
    return phone, model, action


def test_a_successful_act_is_the_only_act(seen_twice):
    phone, model, action = seen_twice

    action.press_element("Pay")

    assert phone.taps == [PAY]
    assert model.prompts == []


def test_a_failed_act_moves_to_the_next_found_result(seen_twice):
    phone, _, action = seen_twice
    _refusing(phone, RuntimeError("the tap did not land"))

    action.press_element("Pay")

    assert phone.taps == [PAY, PAY]


def test_an_action_that_ran_is_never_tried_again(seen_twice):
    phone, model, action = seen_twice
    _refusing(phone, OpticsError(Code.E0405, "the tap ran but the screen did not change"))

    with pytest.raises(OpticsError) as caught:
        action.press_element("Pay")

    assert caught.value.code == Code.E0405
    assert phone.taps == [PAY]
    assert model.prompts == []


def test_a_session_that_dies_during_the_act_stops_the_step(seen_twice):
    phone, model, action = seen_twice
    _refusing(phone, OpticsError(Code.E0106, "the session ended"))

    with pytest.raises(OpticsError) as caught:
        action.press_element("Pay")

    assert caught.value.code == Code.E0106
    assert phone.taps == [PAY]
    assert model.prompts == []


def test_a_driver_that_refuses_every_act_ends_the_step_with_its_refusal(seen_twice):
    phone, model, action = seen_twice
    refusal = OpticsError(Code.E0105, "this driver cannot press")
    _refusing(phone, refusal, refusal)

    with pytest.raises(OpticsError) as caught:
        action.press_element("Pay")

    assert caught.value.code == Code.E0105
    assert phone.taps == [PAY, PAY]
    assert model.prompts == []


def test_a_blind_camera_ends_the_step_as_blind(tmp_path, fake_time, monkeypatch):
    phone, model = Phone([Node("Pay", PAY, ocr=True)]), ScriptedModel()
    action = phone_keywords(phone, tmp_path, llm=model, ocr=True, camera=True).action_keyword

    def blind(self):
        raise OpticsError(Code.E0305, "the camera does not see the screen")

    monkeypatch.setattr(PhoneCamera, "capture", blind)

    with pytest.raises(OpticsError) as caught:
        action.press_element("Pay")

    assert caught.value.code == Code.E0305
    assert phone.taps == []
    assert model.prompts == []


def test_only_the_driver_that_found_the_element_acts(tmp_path, fake_time):
    first, second = Phone([Node("Menu", (10, 10))]), Phone([Node("Pay", PAY)])
    config = Config(execution_output_path=str(tmp_path))
    builder = PhoneBuilder(first, config)
    second_driver = PhoneDriver(second)
    builder._driver = InstanceFallback([*builder._driver.instances, second_driver])
    builder._source = InstanceFallback([*builder._source.instances, PhoneSource(second, second_driver)])
    session = SimpleNamespace(optics=builder, modules=ModuleData(modules={}), elements=ElementData(),
                              config_handler=ConfigHandler(config))

    build_keywords(session).action_keyword.press_element("Pay")

    assert first.taps == []
    assert second.taps == [PAY]
