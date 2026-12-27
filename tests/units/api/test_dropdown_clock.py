"""Dropdown waits follow elapsed time even when the system wall clock changes."""
import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.api import action_keyword, verifier
from optics_framework.common import strategies, agent_core
from tests.units.fakes import FakeTime, Layer, Node, Phone, PhoneDriver, phone_keywords


class Clock(FakeTime):
    def __init__(self, jump):
        super().__init__()
        self.jump, self.reads = jump, 0

    def time(self):
        self.reads += 1
        return self.monotonic() + (self.jump if self.reads >= 2 else 0)


class ChangingPhone(Phone):
    def page_source(self):
        source = super().page_source()
        return source + f"<!-- animation frame {self.source_reads} -->"


@pytest.mark.parametrize(("jump", "appears"), [(-3600, False), (3600, True)])
def test_dropdown_polling_survives_a_wall_clock_adjustment(tmp_path, monkeypatch, jump, appears):
    clock = Clock(jump)
    for module in (action_keyword, verifier, strategies, agent_core):
        monkeypatch.setattr(module, "time", clock)
    menu = Layer([Node("First", (50, 40)), Node("List", (50, 70), kind="android.widget.ListView")])
    phone = ChangingPhone([Node("Menu", (50, 20), opens=menu)])
    original = PhoneDriver.swipe

    def swipe(driver, *args, **kwargs):
        original(driver, *args, **kwargs)
        if len(phone.swipes) > 3:
            raise RuntimeError("A wall clock change must not prolong the dropdown wait")
        if appears:
            menu.nodes.append(Node("Wanted", (50, 90), closes=True))

    monkeypatch.setattr(PhoneDriver, "swipe", swipe)
    action = phone_keywords(phone, tmp_path).action_keyword
    if appears:
        action.select_dropdown_option("Menu", "Wanted", timeout="2")
        assert phone.taps[-1] == (50, 90)
    else:
        with pytest.raises(OpticsError) as caught:
            action.select_dropdown_option("Menu", "Wanted", timeout="2")
        assert caught.value.code == Code.E0201
        assert len(phone.swipes) <= 2
