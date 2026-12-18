"""A press of a button on an iOS system alert, which the page source leaves out, goes through the driver."""
import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Node, Phone, phone_keywords

LOCATION = ("Allow “Maps” to use your location?", ["Allow Once", "Allow While Using App", "Don’t Allow"])


def phone_with_alert(alert=LOCATION):
    phone = Phone([Node("Welcome", (50, 10))])
    phone.alert = alert
    return phone


class TestPressingAnAlertButton:
    @pytest.mark.parametrize("label, pressed", [
        ("Allow While Using App", "Allow While Using App"),
        ("allow while using app", "Allow While Using App"),
        ("Don't Allow", "Don’t Allow"),
    ])
    def test_press_element_answers_the_button_it_names(self, tmp_path, label, pressed):
        phone = phone_with_alert()
        phone_keywords(phone, tmp_path).action_keyword.press_element(label)
        assert (phone.answered, phone.taps, phone.alert) == ([pressed], [], None)

    def test_detect_and_press_answers_it_without_waiting_out_the_timeout(self, tmp_path):
        phone = phone_with_alert()
        phone_keywords(phone, tmp_path).action_keyword.detect_and_press("Allow Once", "30")
        assert (phone.answered, phone.taps) == (["Allow Once"], [])

    @pytest.mark.parametrize("alert", [None, ("Update available", ["Later", "Install"])])
    def test_a_button_that_is_not_on_an_alert_still_fails_the_step(self, tmp_path, alert):
        phone = phone_with_alert(alert)
        keywords = phone_keywords(phone, tmp_path).action_keyword
        with pytest.raises(OpticsError) as missed:
            keywords.press_element("Allow While Using App")
        assert (missed.value.code, phone.answered) == (Code.E0201, [])

    def test_a_button_on_the_page_is_pressed_there_and_the_alert_is_left_alone(self, tmp_path):
        phone = phone_with_alert()
        phone.app.append(Node("Allow Once", (20, 20)))
        phone_keywords(phone, tmp_path).action_keyword.press_element("Allow Once")
        assert (phone.taps, phone.answered) == ([(20, 20)], [])
