import pytest
from lxml import etree

from optics_framework.engines.drivers.appium_UI_helper import UIHelper


@pytest.mark.parametrize(
    "markup",
    [
        '<button id="disabled" disabled>Continue</button>',
        '<input id="disabled" type="button" disabled value="Continue"/>',
        '<button id="disabled" aria-disabled="true">Continue</button>',
        '<div id="disabled" role="button" aria-disabled="TRUE">Continue</div>',
        '<button id="disabled" inert>Continue</button>',
    ],
)
def test_disabled_dom_controls_are_not_actionable(markup):
    node = etree.fromstring(markup.encode("utf-8"))

    assert UIHelper._dom_actions(node) == []


def test_enabled_dom_control_remains_actionable():
    node = etree.fromstring(b'<button id="enabled">Continue</button>')

    assert UIHelper._dom_actions(node) == ["tap"]
