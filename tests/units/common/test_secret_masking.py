import json

from optics_framework.common.logging_config import mask_secrets, register_secret
from optics_framework.common.models import ElementData
from optics_framework.common.utils import save_interactable_elements


def test_a_marked_element_stays_masked_after_the_first_stored_value():
    elements = ElementData()
    elements.add_element("pin", "@:5555")
    register_secret(elements.secrets, "title", "Backpack")

    assert mask_secrets("PIN 5555") == "PIN ****"


def test_a_secret_typed_on_the_screen_is_masked_in_the_saved_elements(tmp_path):
    elements = ElementData()
    register_secret(elements.secrets, "pin", "Backpack7")

    save_interactable_elements([{"label": "Backpack7", "bounds": [1, 2, 3, 4]}, {"label": "Login"}], str(tmp_path))

    saved = json.loads((tmp_path / "interactable_elements.json").read_text(encoding="utf-8"))
    assert saved == [{"label": "****", "bounds": [1, 2, 3, 4]}, {"label": "Login"}]
