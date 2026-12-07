"""A dry run applies every declared keyword check without executing the keyword."""
import pytest

from optics_framework.common.error import Code, OpticsError

from optics_framework.common.runner.printers import NullResultPrinter
from optics_framework.common.runner.step_params import checked_in_dry_run
from optics_framework.common.runner.test_runnner import TestRunner as Runner
from tests.units.fakes import FakeSession, RecordingEvents


class CheckedKeyword:
    def __init__(self):
        self.checked = []
        self.executed = False

    def check_first(self, value):
        if value is not None:
            self.checked.append(("first", value))
        if value == "bad":
            raise OpticsError(Code.E0403, message="bad first")
        return ["one"]

    def check_second(self, value):
        if value is not None:
            self.checked.append(("second", value))
        if value == "bad":
            raise OpticsError(Code.E0403, message="bad second")
        return ["two"]

    @checked_in_dry_run("first", check_first)
    @checked_in_dry_run("second", check_second)
    def checked_keyword(self, first, second="default"):
        self.executed = True

    def use(self, first, second):
        self.executed = True


@pytest.mark.parametrize(("params", "expected", "status"), [
    (["custom"], [("second", "default"), ("first", "custom")], "PASS"),
    (["first=custom", "second=explicit"], [("second", "explicit"), ("first", "custom")], "PASS"),
    (["bad"], [("second", "default"), ("first", "bad")], "FAIL"),
    (["custom", "bad"], [("second", "bad")], "FAIL"),
])
async def test_all_checks_receive_bound_values_and_define_their_outputs(params, expected, status):
    keyword = CheckedKeyword()
    session = FakeSession({"T": ["M"]}, {"M": [("Checked Keyword", params), ("Use", ["${one}", "${two}"])]})
    events = RecordingEvents()
    runner = Runner(session, {"checked_keyword": keyword.checked_keyword, "use": keyword.use}, NullResultPrinter(), events)
    await runner.dry_run_all()
    assert events.records()[-1]["status"] == status
    assert keyword.checked == expected
    assert keyword.executed is False
