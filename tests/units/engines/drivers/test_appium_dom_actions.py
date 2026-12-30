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



def test_disabled_ancestor_groups_do_not_make_descendant_controls_actionable():
    fieldset = etree.fromstring(
        b'<fieldset disabled><div><button id="disabled">Continue</button></div></fieldset>'
    )
    inert = etree.fromstring(b'<div inert><button id="inert">Continue</button></div>')
    aria_disabled = etree.fromstring(
        b'<div aria-disabled="true"><button id="aria-disabled">Continue</button></div>'
    )
    legend = etree.fromstring(
        b'<fieldset disabled><legend><button id="legend">Allowed</button></legend>'
        b'<button id="blocked">Blocked</button></fieldset>'
    )

    assert UIHelper._dom_actions(fieldset.xpath(".//*[@id='disabled']")[0]) == []
    assert UIHelper._dom_actions(inert.xpath(".//*[@id='inert']")[0]) == []
    assert UIHelper._dom_actions(aria_disabled.xpath(".//*[@id='aria-disabled']")[0]) == []
    assert UIHelper._dom_actions(legend.xpath(".//*[@id='legend']")[0]) == ["tap"]
    assert UIHelper._dom_actions(legend.xpath(".//*[@id='blocked']")[0]) == []
