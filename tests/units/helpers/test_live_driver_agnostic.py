import os
import tempfile
import textwrap

import pytest

from optics_framework.helper import live as live_mod

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


def _project(body: str) -> str:
    """Create a temp project dir containing a config.yaml with ``body``."""
    d = tempfile.mkdtemp(prefix="optics_live_test_")
    with open(os.path.join(d, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(body))
    return d


_PLAYWRIGHT = """
driver_sources:
  - playwright: {enabled: true, capabilities: {browser: chromium}}
elements_sources:
  - playwright_find_element: {enabled: true}
"""


class TestComposeConfig:


    @pytest.mark.parametrize(("extra", "expected"), [("", True), ("ocr_while_waiting: false\n", False)], ids=["omitted", "off"])
    def test_ocr_while_waiting_in_config_yaml_reaches_the_live_session(self, extra, expected):
        assert live_mod._compose_config(_project(_PLAYWRIGHT + extra)).ocr_while_waiting is expected


class TestConfigErrorSurfacing:
    def test_optics_live_stops_on_a_bad_popup_rule_naming_the_rule_field_and_value(self, capsys):
        d = _project(_PLAYWRIGHT + """
popup_rules:
  - {name: Rate Us, detect: {text_contains: [rate us]}, action: {type: swipe, target: Later}}
""")
        with pytest.raises(SystemExit) as exc:
            live_mod.live_main(d)
        assert exc.value.code == 1
        error = capsys.readouterr().err
        assert "popup_rules['Rate Us'].action.type" in error
        assert "'swipe'" in error

    def test_optics_live_names_the_device_whose_stack_it_cannot_drive(self, capsys):
        d = _project("""
elements_sources:
  - playwright_find_element: {enabled: true}
devices:
  PH1:
    driver_sources:
      - playwright: {enabled: true}
  PH2:
    driver_sources:
      - playwright: {enabled: true}
      - selenium: {enabled: true}
""")
        with pytest.raises(SystemExit):
            live_mod.live_main(d)
        assert "Device PH2: optics live supports exactly one enabled driver; found: playwright, selenium." in " ".join(capsys.readouterr().err.split())
