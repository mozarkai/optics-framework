import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.runner.data_reader import (
    CSVDataReader,
    YAMLDataReader,
    parse_module_step,
    read_popup_rules,
)
from optics_framework.common.runner.printers import NullResultPrinter
from optics_framework.common.runner.test_runnner import TestRunner as _TestRunner
from tests.units.fakes import FakeSession, Node, Phone, RecordingEvents, phone_keywords


def _write(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


class TestCSVDataReader:
    reader = CSVDataReader()

    @pytest.mark.parametrize(("content", "read", "expected"), [
        (
            "module_name,module_step,param_1,param_2\nM,Is Element,${x},invisible,10\n",
            "read_modules",
            {"M": [("Is Element", ["${x}", "invisible", "10"])]},
        ),
        ("Element_Name,Element_ID\nok,Ok,OK,text=Ok\n", "read_elements", {"ok": ["Ok", "OK", "text=Ok"]}),
        ("test_case,test_step\nT,Open,,Check\n", "read_test_cases", {"T": ["Open", "Check"]}),
    ])
    def test_cells_past_the_header_are_kept_in_order(self, tmp_path, content, read, expected):
        assert getattr(self.reader, read)(_write(tmp_path, "f.csv", content)) == expected


class TestAnEmptyParamCell:
    async def seen(self, tmp_path, rows):
        phone = Phone([Node("Card", (10, 10)), Node("Card", (10, 30)), Node("Card", (10, 50)), Node("Name", (60, 60))])
        modules = CSVDataReader().read_modules(_write(tmp_path, "m.csv", "module_name,module_step,param_1,param_2\n" + rows))
        events = RecordingEvents()
        keyword_map = phone_keywords(phone, tmp_path, modules=modules).keyword_map
        await _TestRunner(FakeSession({"T": ["M"]}, modules), keyword_map, NullResultPrinter(), events).run_all()
        got = {"taps": phone.taps, "typed": phone.typed, "named": phone.named, "swipes": phone.swipes,
               "message": events.records()[-1]["message"]}
        return {name: value for name, value in got.items() if value}

    @pytest.mark.parametrize(("rows", "seen"), [
        ("M,Press Element,Card,,,,2\n", {"taps": [(10, 50)]}),
        ("M,Enter Text,Name,Ava,,,,,typed\n", {"typed": [((60, 60), "Ava")], "named": ["typed"]}),
        ("M,Swipe,50,50,,30\n", {"swipes": [(50, 50, "right", 30)]}),
        ("M,Swipe,50,50,,swipe_length=30,swiped\n", {"swipes": [(50, 50, "right", 30)]}),
        ("M,Enter Text,Name,,,,,,typed\n",
         {"message": "Enter Text cannot take these params: missing a required argument: 'text'"}),
    ])
    async def test_the_cells_after_it_keep_their_params(self, tmp_path, rows, seen):
        assert await self.seen(tmp_path, rows) == seen

    @pytest.mark.parametrize(("rows", "seen"), [
        ("M,Press Element,,Card\n", {"taps": [(10, 10)]}),
        ("M,Run Loop,Tap,,2\nTap,Press Element,Card\n", {"taps": [(10, 10), (10, 10)]}),
        ("M,Scroll,down,,scrolled\n", {"swipes": ["down"]}),
        ("M,Get Text,Name,,store_as=seen\nM,Enter Text,Name,${seen}\n", {"typed": [((60, 60), "Name")]}),
    ])
    async def test_cells_with_no_param_of_their_own_close_up_as_before(self, tmp_path, rows, seen):
        assert await self.seen(tmp_path, rows) == seen


class TestYAMLDataReader:
    reader = YAMLDataReader()

    def test_parse_module_step_prefers_a_module_of_the_same_name(self):
        assert parse_module_step("Sleep Well", {"Sleep Well"}) == ("Sleep Well", [])
        assert parse_module_step("Sleep Well") == ("Sleep", ["Well"])

    @pytest.mark.parametrize("step", ["Add Note now", "With Traceback now", "To Payload now", "Log now"])
    def test_parse_module_step_splits_only_at_a_keyword_a_session_can_run(self, step):
        assert parse_module_step(step) == (step, [])

    def test_read_modules_takes_module_names_from_other_files(self, tmp_path):
        caller = _write(tmp_path, "a.yaml", "Modules:\n  - Caller:\n      - Sleep Well\n")
        defined = _write(tmp_path, "b.yaml", "Modules:\n  - Sleep Well:\n      - Sleep 1\n")
        names = self.reader.read_module_names(caller) | self.reader.read_module_names(defined)
        assert names == {"Caller", "Sleep Well"}
        assert self.reader.read_modules(caller, names) == {"Caller": [("Sleep Well", [])]}


def test_read_popup_rules_rejects_duplicate_json_keys(tmp_path):
    popup_file = tmp_path / "popup_rules.json"
    popup_file.write_text(
        '[{"name": "Rate Us", "detect": {"text_contains": ["Rate"]}, '
        '"action": {"type": "tap", "target": "No"}, "action": {"type": "back"}}]',
        encoding="utf-8",
    )
    popup_path = str(popup_file)
    with pytest.raises(OpticsError) as caught:
        read_popup_rules(popup_path)
    assert caught.value.code == Code.E0501
    assert caught.value.message == (
        f"{popup_file}: 'action' is written twice in one object; only the last would be read. "
        "Rename one, or merge them into one entry."
    )
