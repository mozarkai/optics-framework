"""Press Checkbox and Press Radio Button are deprecated aliases of Press Element: they must still press the same way."""
import pytest

from optics_framework.api import action_keyword
from tests.units.fakes import Node, Phone, phone_keywords

BOXES = (Node("Agree", (5, 50)), Node("Agree", (50, 20)), Node("Agree", (50, 80)))
ALIASES = [
    pytest.param("press_checkbox", "Press Checkbox", id="checkbox"),
    pytest.param("press_radio_button", "Press Radio Button", id="radio button"),
]


@pytest.fixture
def action(tmp_path, fake_time):
    def build(*nodes):
        phone = Phone(nodes)
        return phone, phone_keywords(phone, tmp_path).action_keyword
    return build


@pytest.mark.parametrize(("method", "title"), ALIASES)
class TestDeprecatedPressAliases:
    def test_the_first_match_is_pressed_by_default(self, action, method, title):
        phone, keywords = action(*BOXES)
        getattr(keywords, method)("Agree")
        assert phone.taps == [(5, 50)]

    def test_an_index_picks_the_match_to_press(self, action, method, title):
        phone, keywords = action(*BOXES)
        getattr(keywords, method)("Agree", index="2", event_name="agreed")
        assert (phone.taps, phone.named) == ([(50, 80)], ["agreed"])

    def test_the_area_of_interest_reaches_press_element(self, action, method, title, monkeypatch):
        # The fake phone has no screen area to crop, so check what the alias hands to Press Element.
        _, keywords = action(*BOXES)
        calls = []
        monkeypatch.setattr(keywords, "press_element", lambda element, **kwargs: calls.append((element, kwargs)))
        getattr(keywords, method)("Agree", aoi_x="10", aoi_y="20", aoi_width="30", aoi_height="40", index="1")
        assert calls == [("Agree", {"aoi_x": "10", "aoi_y": "20", "aoi_width": "30", "aoi_height": "40",
                                    "event_name": None, "index": "1"})]

    def test_it_says_which_keyword_replaces_it(self, action, method, title, monkeypatch):
        warnings = []
        monkeypatch.setattr(action_keyword.internal_logger, "warning", warnings.append)
        _, keywords = action(*BOXES)
        getattr(keywords, method)("Agree")
        assert any(title in text and "Press Element" in text for text in warnings)
